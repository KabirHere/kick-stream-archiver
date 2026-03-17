#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA Poller
Polls a Kick.com HLS playlist and downloads segments as they appear.
Segment filenames are ISO wall-clock timestamps for reliable ordering.

Usage:
    python ksa_poller.py <m3u8_url> [output_dir]

Example:
    yt-dlp --get-url "https://kick.com/<username>"
    python ksa_poller.py "<url>" my_recording

Output:
    - Segments saved as: <output_dir>/segments/seg_<ISO_timestamp>.ts
    - State saved to:    <output_dir>/state.json  (crash recovery)
"""

import sys
import time
import json
import signal
import threading
import requests
from datetime import datetime, timezone, timedelta
from pathlib import Path


# --- Config -------------------------------------------------------------------

POLL_INTERVAL   = 2.0   # seconds - matches Kick's 2s segment duration
REQUEST_TIMEOUT = 10    # seconds for HTTP requests
MAX_RETRIES     = 5     # consecutive playlist failures before stopping
RETRY_DELAY     = 3.0   # seconds between retries


# --- Playlist Parser ----------------------------------------------------------

def parse_playlist(text: str, seed_pdt: datetime | None = None) -> dict:
    """
    Parses an HLS playlist.

    Args:
        text:     Raw playlist text
        seed_pdt: PDT from the last segment of the previous fetch.
                  Used to assign timestamps to segments that lack an
                  explicit EXT-X-PROGRAM-DATE-TIME tag.

    Returns:
        {
            "sequence": int,
            "elapsed":  float | None,
            "segments": [(datetime | None, url), ...],
            "prefetch": [(datetime | None, url), ...],
            "ended":    bool
        }
    """
    result = {
        "sequence": 0,
        "elapsed":  None,
        "segments": [],
        "prefetch": [],
        "ended":    False,
    }

    lines       = text.splitlines()
    current_pdt = seed_pdt   # seed from previous fetch - not None anymore

    for i, line in enumerate(lines):
        line = line.strip()

        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            result["sequence"] = int(line.split(":")[1])

        elif line.startswith("#EXT-X-NET-LIVE-VIDEO-ELAPSED-SECS:"):
            result["elapsed"] = float(line.split(":")[1])

        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            dt_str      = line.split(":", 1)[1]
            current_pdt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))

        elif line.startswith("#EXTINF:"):
            try:
                duration = float(line.split(":")[1].split(",")[0])
            except (IndexError, ValueError):
                duration = 2.0

            for j in range(i + 1, len(lines)):
                next_line = lines[j].strip()
                if next_line and not next_line.startswith("#"):
                    result["segments"].append((current_pdt, next_line))
                    # Advance PDT for next segment regardless of whether
                    # it has its own EXT-X-PROGRAM-DATE-TIME tag
                    if current_pdt is not None:
                        current_pdt = current_pdt + timedelta(seconds=duration)
                    break

        elif line.startswith("#EXT-X-PREFETCH:"):
            url = line.split(":", 1)[1]
            # Prefetch segments have no EXTINF tag - assign the current PDT
            # and advance by one segment duration
            result["prefetch"].append((current_pdt, url))
            if current_pdt is not None:
                current_pdt = current_pdt + timedelta(seconds=2.0)

        elif line == "#EXT-X-ENDLIST":
            result["ended"] = True

    return result


# --- Helpers ------------------------------------------------------------------

def sizeof_fmt(num_bytes: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} TB"


def segment_filename(pdt: datetime | None, seq_fallback: int) -> str:
    if pdt:
        ts = pdt.strftime("%Y%m%dT%H%M%S") + f".{pdt.microsecond // 1000:03d}Z"
        return f"seg_{ts}.ts"
    return f"seg_{seq_fallback:08d}.ts"


from ksa.logger import log as _ksa_log

def log(msg: str, username: str = "") -> None:
    _ksa_log(username or "poller", msg)


# --- Poller Class -------------------------------------------------------------

class Poller:
    """
    Self-contained poller - all state is instance-level.
    Safe to instantiate multiple times or reuse across sessions.

    Usage:
        poller = Poller(m3u8_url, output_dir)
        poller.run()          # blocks until stream ends or poller.stop() called
        last_time = poller.last_segment_time   # for VOD bridge handoff
    """

    def __init__(self, m3u8_url: str, output_dir: Path, username: str = "",
                 capture_duration: int | None = None,
                 capture_from:     int | None = None,
                 capture_to:       int | None = None):
        self.m3u8_url         = m3u8_url
        self.output_dir       = Path(output_dir)
        self.username         = username
        self.capture_duration = capture_duration  # stop after N elapsed seconds
        self.capture_from     = capture_from      # skip segments before this offset
        self.capture_to       = capture_to        # stop at this offset

        # Persisted state — seen_urls removed; deduplication uses last_sequence instead
        self._state = {
            "m3u8_url":          m3u8_url,
            "output_dir":        str(output_dir),
            "last_segment_time":   None,
            "last_sequence":       None,
            "last_media_sequence": 0,
            "segment_count":     0,
            "bytes_downloaded":  0,
            "started_at":        None,
            "last_speed_mbps":   0.0,
        }

        # Runtime dedup set — URLs seen in the current process lifetime.
        # On resume this is empty; sequence number handles cross-session dedup.
        self._seen_set    = set()
        self._stop_event  = threading.Event()
        self._last_pdt:   datetime | None = None   # PDT seed across fetches

    # -- Public properties for external access -----------------------------

    @property
    def last_segment_time(self) -> datetime | None:
        raw = self._state.get("last_segment_time")
        if raw:
            return datetime.fromisoformat(raw)
        return None

    @property
    def segment_count(self) -> int:
        return self._state["segment_count"]

    @property
    def bytes_downloaded(self) -> int:
        return self._state["bytes_downloaded"]

    @property
    def last_speed_mbps(self) -> float:
        return self._state.get("last_speed_mbps", 0.0)

    # -- Control -----------------------------------------------------------

    def stop(self):
        self._stop_event.set()

    @property
    def _running(self) -> bool:
        return not self._stop_event.is_set()

    # -- State persistence -------------------------------------------------

    def _state_path(self) -> Path:
        return self.output_dir / "state.json"

    def _save_state(self):
        path = self._state_path()
        tmp  = path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(self._state, f, indent=2)
        tmp.replace(path)

    def _load_state(self) -> bool:
        path = self._state_path()
        if not path.exists():
            return False
        with open(path) as f:
            saved = json.load(f)
        self._state.update(saved)
        # seen_urls no longer persisted — _seen_set starts empty on resume.
        # Deduplication across sessions is handled by last_sequence comparison
        # in the run loop (segments with seq < last_sequence are skipped).
        self._seen_set = set()
        # Restore PDT seed from last session
        if self._state["last_segment_time"]:
            self._last_pdt = datetime.fromisoformat(
                self._state["last_segment_time"]
            )
        log(f"Resumed: {self._state['segment_count']} segments, "
            f"last={self._state['last_segment_time']}", self.username)
        return True

    # -- Segment download --------------------------------------------------

    def _download(
        self,
        url:      str,
        filepath: Path,
        session:  requests.Session,
    ) -> tuple[int, float]:
        """Returns (bytes_downloaded, elapsed_seconds)."""
        t0   = time.monotonic()
        resp = session.get(url, timeout=REQUEST_TIMEOUT, stream=True)
        resp.raise_for_status()
        filepath.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        with open(filepath, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                f.write(chunk)
                total += len(chunk)
        return total, time.monotonic() - t0

    # -- Main loop ---------------------------------------------------------

    def run(self):
        segments_dir = self.output_dir / "segments"
        segments_dir.mkdir(parents=True, exist_ok=True)

        resumed = self._load_state()
        if not resumed:
            self._state["started_at"] = datetime.now(timezone.utc).isoformat()

        http = requests.Session()
        http.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/137.0.0.0 Safari/537.36"
            ),
            "Accept":          "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer":         "https://kick.com/",
        })

        if resumed:
            log(f"Poller running | resumed {self._state['segment_count']} segments | {self.output_dir}", self.username)
        else:
            log(f"Poller running | fresh session | {self.output_dir}", self.username)
        log(f"Interval: {POLL_INTERVAL}s | Timeout: {REQUEST_TIMEOUT}s", self.username)

        self._stop_event.clear()
        consecutive_fails   = 0
        seq_counter         = self._state.get("last_sequence") or 0

        while not self._stop_event.is_set():
            loop_start = time.monotonic()

            # -- Fetch playlist --------------------------------------------
            try:
                resp = http.get(self.m3u8_url, timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                consecutive_fails = 0
            except requests.RequestException as e:
                consecutive_fails += 1
                log(f"[WARN] Playlist fetch failed "
                    f"({consecutive_fails}/{MAX_RETRIES}): {e}", self.username)
                if consecutive_fails >= MAX_RETRIES:
                    log("[INFO] Max retries reached - stream likely ended.", self.username)
                    break
                time.sleep(RETRY_DELAY)
                continue

            # -- Parse with PDT seed ---------------------------------------
            playlist = parse_playlist(resp.text, seed_pdt=self._last_pdt)

            if playlist["ended"]:
                log("[INFO] EXT-X-ENDLIST - stream has ended.", self.username)
                break

            # -- Collect new segments + prefetch ---------------------------
            # Primary dedup: skip sequence numbers already downloaded (cross-session safe).
            # Secondary dedup: _seen_set catches re-appearances within current run.
            last_media_seq = self._state.get("last_media_sequence") or 0
            new_segments = [
                (pdt, url) for i, (pdt, url) in enumerate(playlist["segments"])
                if (playlist["sequence"] + i) > last_media_seq and url not in self._seen_set
            ]
            new_prefetch = [
                (pdt, url) for pdt, url in playlist["prefetch"]
                if url not in self._seen_set
            ]

            to_download = new_segments + new_prefetch

            for pdt, url in to_download:
                if not self._running:
                    break

                # Enforce capture window using stream elapsed time
                elapsed_secs = playlist["elapsed"]
                if elapsed_secs is not None:
                    # capture_from: skip segments before this offset
                    if self.capture_from is not None and elapsed_secs < self.capture_from:
                        self._seen_set.add(url)  # mark seen so we don't retry
                        continue
                    # capture_to / capture_duration: stop when limit reached
                    stop_at = None
                    if self.capture_to is not None:
                        stop_at = self.capture_to
                    if self.capture_duration is not None:
                        stop_at = self.capture_duration if stop_at is None \
                                  else min(stop_at, self.capture_duration)
                    if stop_at is not None and elapsed_secs >= stop_at:
                        def _fmt(s): return f"{int(s)//3600:02d}:{(int(s)%3600)//60:02d}:{int(s)%60:02d}"
                        log(f"Capture limit reached at {_fmt(elapsed_secs)} — stopping poller.",
                            self.username)
                        self._stop_event.set()
                        break

                filename  = segment_filename(pdt, seq_counter)
                filepath  = segments_dir / filename
                seq_counter += 1

                try:
                    nbytes, dl_secs = self._download(url, filepath, http)
                    speed_mbps = (nbytes / dl_secs / 1024 / 1024) if dl_secs > 0 else 0

                    # Health check — verify sync byte and non-zero size
                    from ksa.capture import _check_segment
                    if not _check_segment(filepath):
                        log(f"[WARN] Segment health check failed {filename} — retrying...", self.username)
                        filepath.unlink(missing_ok=True)
                        nbytes, dl_secs = self._download(url, filepath, http)
                        speed_mbps = (nbytes / dl_secs / 1024 / 1024) if dl_secs > 0 else 0
                        if not _check_segment(filepath):
                            log(f"[WARN] Segment {filename} still corrupt after retry — skipping.", self.username)
                            filepath.unlink(missing_ok=True)
                            continue

                    self._state["segment_count"]    += 1
                    self._state["bytes_downloaded"] += nbytes
                    self._state["last_speed_mbps"]   = round(speed_mbps, 2)
                    self._seen_set.add(url)
                    self._state["last_sequence"] = seq_counter

                    if pdt:
                        self._state["last_segment_time"] = pdt.isoformat()
                        self._last_pdt = pdt   # update seed for next fetch

                    elapsed_str = ""
                    if playlist["elapsed"] is not None:
                        e = int(playlist["elapsed"])
                        elapsed_str = (
                            f" | elapsed "
                            f"{e//3600:02d}:{(e%3600)//60:02d}:{e%60:02d}"
                        )

                    log(
                        f"[SEG {self._state['segment_count']:>5}] {filename} "
                        f"({sizeof_fmt(nbytes)} @ {speed_mbps:.1f} MB/s)"
                        f"{elapsed_str} | "
                        f"total {sizeof_fmt(self._state['bytes_downloaded'])}",
                        self.username
                    )

                except requests.RequestException as e:
                    log(f"[WARN] Segment download failed {filename}: {e}", self.username)
                    # Not added to seen_set - retried next poll

            # -- Update last seen media sequence (for cross-session dedup) -------
            if playlist["segments"]:
                self._state["last_media_sequence"] = (
                    playlist["sequence"] + len(playlist["segments"]) - 1
                )

            # -- Save state ------------------------------------------------
            self._save_state()

            # -- Sleep remainder of poll interval --------------------------
            elapsed   = time.monotonic() - loop_start
            sleep_for = max(0.0, POLL_INTERVAL - elapsed)
            if sleep_for > 0:
                # Use event.wait so stop() wakes us immediately
                self._stop_event.wait(timeout=sleep_for)

        # -- Shutdown ------------------------------------------------------
        self._save_state()
        log(f"Poller stopped | segments={self._state['segment_count']} | "
            f"data={sizeof_fmt(self._state['bytes_downloaded'])} | "
            f"last={self._state['last_segment_time']}", self.username)


# --- Standalone Entry Point ---------------------------------------------------

def _handle_exit(poller: "Poller"):
    def _handler(sig, frame):
        print("\n[KSA] Interrupt - stopping cleanly.")
        poller.stop()
    return _handler


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    m3u8_url   = sys.argv[1]
    output_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("ksa_output")

    poller = Poller(m3u8_url, output_dir)

    signal.signal(signal.SIGINT, _handle_exit(poller))
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_exit(poller))

    poller.run()
