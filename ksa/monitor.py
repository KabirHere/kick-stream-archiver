#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA Monitor
Watches a list of Kick channels and fires a callback when one goes live.
Uses curl_cffi to bypass Cloudflare - no yt-dlp dependency.

Usage (standalone test):
    python monitor.py <username> [username2 ...]

Example:
    python monitor.py streamer1 streamer2

Requires:
    pip install curl_cffi
"""

import sys
import re
import time
import threading
from datetime import datetime, timezone
from typing import Callable

from curl_cffi import requests as cffi_requests


# --- Config -------------------------------------------------------------------

POLL_INTERVAL_IDLE   = 60   # seconds between checks when streamer is offline
POLL_INTERVAL_VERIFY = 10   # seconds between verification attempts
VERIFY_ATTEMPTS      = 2    # consecutive live confirmations required before firing
API_TIMEOUT          = 10   # seconds for API requests

KICK_API = "https://kick.com/api/v2/channels/{username}"


# --- Data ---------------------------------------------------------------------

class ChannelStatus:
    def __init__(self, username: str):
        self.username      = username
        self.is_live       = False
        self.stream_id     = None    # int - livestream ID, becomes VOD ID after stream
        self.stream_slug   = None    # str - full slug e.g. "9e428785-the-indian-..."
        self.start_time    = None    # datetime - when the stream started (UTC)
        self.best_url      = None    # str - highest quality m3u8 segment playlist URL
        self.detected_at   = None    # datetime - when KSA confirmed live
        self.last_checked  = None    # datetime - last successful API probe
        self.error         = None    # str - last error message if any

    def __repr__(self):
        return (
            f"ChannelStatus(username={self.username!r}, "
            f"is_live={self.is_live}, "
            f"stream_id={self.stream_id}, "
            f"best_url={'set' if self.best_url else 'None'})"
        )


# --- API Client ---------------------------------------------------------------

# One shared session - reuses TCP connections across all watchers
_session = cffi_requests.Session()

def api_get(username: str) -> tuple[dict | None, str | None]:
    """
    Fetches channel data from Kick API.

    Returns:
        (data, error)
        - data:  parsed JSON dict on success
        - error: error string on failure, None on success
    """
    url = KICK_API.format(username=username)
    try:
        resp = _session.get(
            url,
            impersonate="chrome",
            timeout=API_TIMEOUT,
        )
    except Exception as e:
        return None, f"Request failed: {e}"

    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code}"

    try:
        return resp.json(), None
    except Exception as e:
        return None, f"JSON parse error: {e}"


# --- Stream URL Resolution ----------------------------------------------------

def _parse_variants(master_text: str, master_base: str) -> list[dict]:
    """
    Parses a master HLS playlist and returns all variants as a list of dicts:
      { bandwidth, resolution, label, url }
    Sorted best (highest bandwidth) first.
    """
    variants = []
    lines    = master_text.splitlines()

    for i, line in enumerate(lines):
        line = line.strip()
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue

        bandwidth  = 0
        resolution = ""
        label      = ""

        bw_match = re.search(r"BANDWIDTH=(\d+)", line)
        if bw_match:
            bandwidth = int(bw_match.group(1))

        res_match = re.search(r"RESOLUTION=(\d+x\d+)", line)
        if res_match:
            resolution = res_match.group(1)   # e.g. "1920x1080"

        # Kick puts VIDEO="720p60" or similar in the tag
        name_match = re.search(r'VIDEO="([^"]+)"', line)
        if name_match:
            label = name_match.group(1)        # e.g. "1080p60", "720p", "source"
        elif resolution:
            # Derive label from resolution height e.g. 1920x1080 -> 1080p
            height = resolution.split("x")[1]
            label  = f"{height}p"

        # Find the URL line
        url = None
        for j in range(i + 1, len(lines)):
            next_line = lines[j].strip()
            if next_line and not next_line.startswith("#"):
                url = next_line if next_line.startswith("http") else master_base + next_line
                break

        if url:
            variants.append({
                "bandwidth":  bandwidth,
                "resolution": resolution,
                "label":      label,
                "url":        url,
            })

    # Sort best first
    variants.sort(key=lambda v: v["bandwidth"], reverse=True)
    return variants


def list_qualities(playback_url: str) -> list[dict] | None:
    """
    Returns available quality variants for a stream URL.
    Returns None on network failure.
    """
    try:
        resp = _session.get(playback_url, impersonate="chrome", timeout=API_TIMEOUT)
        resp.raise_for_status()
    except Exception as e:
        log("monitor", f"[WARN] list_qualities failed: {e}")
        return None

    master_base = playback_url.rsplit("/", 1)[0] + "/"
    return _parse_variants(resp.text, master_base)


def resolve_best_url(playback_url: str, quality: str = "best", retries: int = 3,
                     username: str = "monitor") -> str | None:
    """
    Fetches the master m3u8 playlist and returns the variant URL matching
    the requested quality. quality can be:
      "best"   - highest bandwidth (default)
      "worst"  - lowest bandwidth
      "1080p60", "720p", "source", etc. - matched against variant label
    Retries up to `retries` times on failure.
    """
    for attempt in range(1, retries + 1):
        try:
            resp = _session.get(
                playback_url,
                impersonate="chrome",
                timeout=API_TIMEOUT,
            )
            resp.raise_for_status()
        except Exception as e:
            if attempt < retries:
                time.sleep(2)
                continue
            log(username, f"[WARN] resolve_best_url failed after {retries} attempts: {e}")
            return None

        master_base = playback_url.rsplit("/", 1)[0] + "/"
        variants    = _parse_variants(resp.text, master_base)

        if not variants:
            if attempt < retries:
                time.sleep(2)
            continue

        # Select variant by quality
        if quality == "best":
            chosen = variants[0]
        elif quality == "worst":
            chosen = variants[-1]
        else:
            # Match by label - case-insensitive, partial match allowed
            q = quality.lower().strip()
            matched = [v for v in variants if q in v["label"].lower()]
            if matched:
                chosen = matched[0]  # first match = highest bandwidth among matches
            else:
                labels = ", ".join(v["label"] for v in variants) or "none found"
                log(username,
                    f"[WARN] Quality '{quality}' not found. "
                    f"Available: {labels}. Falling back to best.")
                chosen = variants[0]

        label = chosen["label"] or f"{chosen['bandwidth']//1000}kbps"
        log(username, f"Quality selected: {label} ({chosen['resolution']}, "
            f"{chosen['bandwidth']//1000} kbps)")
        return chosen["url"]

    log(username, "[WARN] resolve_best_url: no variant streams found in master playlist.")
    return None


def probe_channel(username: str) -> tuple[bool, dict | None, str | None]:
    """
    Probes a channel's current status via the Kick API.

    Returns:
        (is_live, livestream_data, error)
        - is_live:         True if currently streaming
        - livestream_data: the full livestream dict from API (or None)
        - error:           error string if something went wrong, else None
    """
    data, error = api_get(username)
    if error:
        return False, None, error

    livestream = data.get("livestream")

    if livestream is None:
        return False, None, None   # clean offline

    is_live = livestream.get("is_live", False)
    return is_live, livestream, None


# --- Helpers ------------------------------------------------------------------

def parse_start_time(start_time_str: str) -> datetime:
    """
    Parses Kick's start_time format: "2026-03-01 11:27:53"
    Returns a timezone-aware UTC datetime.
    """
    dt = datetime.strptime(start_time_str, "%Y-%m-%d %H:%M:%S")
    return dt.replace(tzinfo=timezone.utc)

from ksa.logger import log, tb_indeterminate, tb_clear  # noqa: E402


# --- Watcher (one thread per channel) ----------------------------------------

class ChannelWatcher(threading.Thread):
    """
    Polls a single Kick channel on a background thread.
    Fires on_live(status) when the channel goes live.
    Fires on_offline(status) when a previously-live channel goes offline.
    """

    def __init__(
        self,
        username:   str,
        on_live:    Callable[["ChannelStatus"], None],
        on_offline: Callable[["ChannelStatus"], None] | None = None,
        quality:    str = "best",
    ):
        super().__init__(daemon=True, name=f"watcher-{username}")
        self.username   = username
        self.on_live    = on_live
        self.on_offline = on_offline
        self.quality    = quality
        self.status     = ChannelStatus(username)
        self._stop_evt  = threading.Event()

    def stop(self):
        self._stop_evt.set()

    def run(self):
        was_live = False

        while not self._stop_evt.is_set():
            is_live, livestream, error = probe_channel(self.username)
            self.status.last_checked = datetime.now(timezone.utc)

            if error:
                log(self.username, f"[WARN] {error}")
                self._stop_evt.wait(POLL_INTERVAL_IDLE)
                continue

            # -- Transition: offline -> live --------------------------------
            if is_live and not was_live:
                log(self.username, "Possibly live - verifying...")
                tb_indeterminate()  # show activity during verification
                confirmed = 0
                last_data = livestream

                for _ in range(VERIFY_ATTEMPTS):
                    self._stop_evt.wait(POLL_INTERVAL_VERIFY)
                    if self._stop_evt.is_set():
                        tb_clear()
                        return
                    v_live, v_data, v_error = probe_channel(self.username)
                    if v_live and not v_error:
                        confirmed += 1
                        last_data = v_data
                    else:
                        log(self.username, "False positive - not live.")
                        tb_clear()
                        break

                if confirmed == VERIFY_ATTEMPTS:
                    # Resolve best quality URL from master playlist
                    data, _ = api_get(self.username)
                    playback_url = data.get("playback_url") if data else None
                    best_url = resolve_best_url(playback_url, quality=self.quality, username=self.username) if playback_url else None

                    if not best_url:
                        log(self.username,
                            "[WARN] Could not resolve stream URL - skipping this detection. "
                            "Will retry on next poll.")
                        tb_clear()
                        confirmed = 0
                        continue

                    # Populate status
                    self.status.is_live     = True
                    self.status.stream_id   = last_data.get("id")
                    self.status.stream_slug = last_data.get("slug")
                    self.status.best_url    = best_url
                    self.status.detected_at = datetime.now(timezone.utc)
                    self.status.error       = None

                    raw_start = last_data.get("start_time")
                    if raw_start:
                        self.status.start_time = parse_start_time(raw_start)

                    was_live = True
                    log(
                        self.username,
                        f"LIVE confirmed | stream_id={self.status.stream_id} | "
                        f"started={self.status.start_time}"
                    )
                    tb_indeterminate()  # live capture active
                    self.on_live(self.status)

            # -- Transition: live -> offline --------------------------------
            elif not is_live and was_live:
                self.status.is_live = False
                was_live = False
                log(self.username, "Stream ended.")
                tb_clear()
                if self.on_offline:
                    self.on_offline(self.status)

            # -- No change -------------------------------------------------
            else:
                state_str = "LIVE" if is_live else "offline"
                log(self.username, f"Status: {state_str}")

            self._stop_evt.wait(POLL_INTERVAL_IDLE)


# --- Monitor (manages multiple watchers) -------------------------------------

class Monitor:
    """
    Manages watchers for multiple Kick channels.

    Example:
        def on_live(status):
            print(f"{status.username} is live! URL: {status.best_url}")

        monitor = Monitor()
        monitor.add("streamer1", on_live=on_live)
        monitor.start()
    """

    def __init__(self):
        self._watchers: dict[str, ChannelWatcher] = {}

    def add(
        self,
        username:   str,
        on_live:    Callable[["ChannelStatus"], None],
        on_offline: Callable[["ChannelStatus"], None] | None = None,
        quality:    str = "best",
    ):
        username = username.lower().strip()
        if username in self._watchers:
            log(username, "Already being watched.")
            return
        watcher = ChannelWatcher(username, on_live, on_offline, quality=quality)
        self._watchers[username] = watcher

    def start(self):
        channels = ", ".join(self._watchers.keys())
        log("ksa", f"Watcher started. Monitoring: {channels}")
        for watcher in self._watchers.values():
            watcher.start()

    def stop(self):
        for watcher in self._watchers.values():
            watcher.stop()
        for watcher in self._watchers.values():
            watcher.join(timeout=5)
        log("ksa", "Watcher stopped.")

    def status_all(self) -> dict[str, ChannelStatus]:
        return {u: w.status for u, w in self._watchers.items()}


# --- Standalone Test ----------------------------------------------------------

if __name__ == "__main__":
    import signal

    usernames = sys.argv[1:] if len(sys.argv) > 1 else ["streamer1"]

    def on_live(status: ChannelStatus):
        print(f"\n{'='*60}")
        print(f"  _ {status.username.upper()} IS LIVE")
        print(f"  Stream ID   : {status.stream_id}")
        print(f"  Stream slug : {status.stream_slug}")
        print(f"  Started at  : {status.start_time}")
        print(f"  Detected at : {status.detected_at}")
        print(f"  Best URL    : {status.best_url[:70] if status.best_url else 'None'}...")
        print(f"{'='*60}\n")

    def on_offline(status: ChannelStatus):
        print(f"\n[{status.username}] Stream ended. stream_id={status.stream_id}\n")

    monitor = Monitor()
    for u in usernames:
        monitor.add(u, on_live=on_live, on_offline=on_offline)

    def handle_exit(sig, frame):
        print("\n[Monitor] Shutting down...")
        monitor.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_exit)

    print(f"[Monitor] Watching: {', '.join(usernames)}")
    print(f"[Monitor] Poll interval: {POLL_INTERVAL_IDLE}s | Press Ctrl+C to stop\n")

    monitor.start()

    while True:
        time.sleep(1)
