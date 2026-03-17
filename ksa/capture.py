#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA Capture
Orchestrates the full capture pipeline for a single stream session:
    1. Receives live signal from monitor
    2. Starts segment poller immediately
    3. On stream end, waits for VOD to appear
    4. Downloads missing tail segments from VOD
    5. Merges everything into one final .mp4

Usage (standalone test - monitors and captures automatically):
    python capture.py <username> [output_dir]

Example:
    python capture.py streamer D:/Recordings

Requires:
    pip install curl_cffi requests
    ffmpeg on PATH
"""

import os
import sys
import re
import json
import time
import queue
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Callable

import portalocker
import requests as std_requests
from curl_cffi import requests as cffi_requests

# Import our modules
from ksa.monitor import Monitor, ChannelStatus
from ksa.poller import Poller


# --- Config -------------------------------------------------------------------

VOD_POLL_INTERVAL   = 10    # seconds between VOD availability checks
VOD_POLL_MAX        = 40    # max attempts before giving up (~20 minutes)
VOD_API_URL         = "https://kick.com/api/v2/channels/{username}/videos?page=1&limit=5"
FFMPEG_TIMEOUT      = 3600  # seconds - max time for merge operation (1 hour)
SEGMENT_DURATION    = 2.0   # seconds per segment (known from Kick/IVS)
LIVE_WORKERS        = 2     # always reserved for live segment downloads

def _default_workers() -> int:
    """Sensible I/O-bound default: 2x CPU cores, clamped to [8, 32]."""
    cores = os.cpu_count() or 4
    return min(max(cores * 2, 8), 32)

BACKFILL_WORKERS = _default_workers()

# Registry of active stream_id -> session_dir mappings across all CaptureSession
# instances in this process. Used to warn on duplicate stream captures.
_active_streams: dict[int, Path] = {}
_active_streams_lock = threading.Lock()

# Global worker budget — limits total concurrent backfill downloads across ALL
# sessions. Live segment workers (LIVE_WORKERS per session) are always outside
# this budget. When multiple channels are live simultaneously, backfill workers
# share this pool so one channel can't starve others.
# Budget = total workers * 2 so two concurrent sessions each get their full pool,
# but a third session degrades gracefully rather than being completely starved.
_global_backfill_budget: threading.Semaphore | None = None
_global_backfill_lock = threading.Lock()


def _get_global_budget() -> threading.Semaphore:
    """Returns the process-wide backfill semaphore, creating it on first call."""
    global _global_backfill_budget
    with _global_backfill_lock:
        if _global_backfill_budget is None:
            _global_backfill_budget = threading.Semaphore(BACKFILL_WORKERS * 2)
        return _global_backfill_budget


def set_global_worker_budget(total: int):
    """Override the global worker budget. Call before any sessions start."""
    global _global_backfill_budget
    with _global_backfill_lock:
        _global_backfill_budget = threading.Semaphore(total)


# --- Logging ------------------------------------------------------------------

from ksa.logger import (
    ksa_console, log, set_live, set_progress, get_progress,
    init_file_logger,
    tb_progress, tb_indeterminate, tb_error, tb_clear,
)


# --- Session Locking ----------------------------------------------------------

def _acquire_session_lock(session_dir: Path) -> "portalocker.Lock | None":
    """
    Acquires an exclusive advisory lock on session_dir/.lock.
    Returns the lock object on success, None if already held by another process.
    Non-blocking — caller decides what to do if locked.
    """
    session_dir.mkdir(parents=True, exist_ok=True)
    lock_path = session_dir / ".lock"
    lock = portalocker.Lock(str(lock_path), timeout=0, flags=portalocker.LOCK_EX | portalocker.LOCK_NB)
    try:
        lock.acquire()
        return lock
    except (portalocker.LockException, portalocker.AlreadyLocked):
        return None


def _release_session_lock(lock: "portalocker.Lock | None"):
    """Releases a previously acquired session lock. Safe to call with None."""
    if lock is not None:
        try:
            lock.release()
        except Exception:
            pass







# --- Segment Health Check -----------------------------------------------------

def _check_segment(filepath: Path) -> bool:
    """
    Validates a downloaded .ts segment file.
    Checks:
      1. File exists and size > 0
      2. First byte is the MPEG-TS sync byte 0x47
    Returns True if healthy, False if corrupt/empty.
    """
    try:
        if not filepath.exists() or filepath.stat().st_size == 0:
            return False
        with open(filepath, "rb") as f:
            first_byte = f.read(1)
        return first_byte == b"\x47"
    except Exception:
        return False


def _cleanup_segments(session_dir: Path, username: str):
    """
    Deletes raw .ts segments after a successful merge.
    Keeps session.json and state.json for reference.
    """
    segments_dir = session_dir / "segments"
    deleted      = 0

    for ts_file in segments_dir.glob("*.ts"):
        try:
            ts_file.unlink()
            deleted += 1
        except Exception as e:
            log(username, f"[WARN] Could not delete {ts_file.name}: {e}")

    log(username, f"Cleanup: deleted {deleted} segments.")
    """
    Deletes raw .ts segments after a successful merge.
    Keeps session.json and state.json for reference.
    """
    segments_dir = session_dir / "segments"
    deleted      = 0

    for ts_file in segments_dir.glob("*.ts"):
        try:
            ts_file.unlink()
            deleted += 1
        except Exception as e:
            log(username, f"[WARN] Could not delete {ts_file.name}: {e}")

    log(username, f"Cleanup: deleted {deleted} segments.")


# --- VOD Discovery ------------------------------------------------------------

_cffi_session = cffi_requests.Session()

def poll_for_vod(stream_id: int, username: str,
                 interval: int = VOD_POLL_INTERVAL) -> dict | None:
    """
    Polls the Kick API until the VOD for stream_id becomes available.
    Checks immediately on first attempt, then waits `interval` seconds between retries.
    Returns the VOD data dict, or None if it never appeared.
    """
    log(username, f"[INFO] Waiting for VOD to appear (stream_id={stream_id}, "
                  f"checking every {interval}s, max {VOD_POLL_MAX} attempts)...")

    tb_indeterminate()  # show activity during VOD wait

    prog   = get_progress()
    task   = prog.add_task(f"[cyan]{username}[/] VOD Wait", total=VOD_POLL_MAX) if prog else None

    for attempt in range(1, VOD_POLL_MAX + 1):
        if prog and task is not None:
            prog.update(task, completed=attempt,
                        description=f"[cyan]{username}[/] VOD Wait  attempt {attempt}/{VOD_POLL_MAX}")
        tb_progress(attempt, VOD_POLL_MAX)
        try:
            resp = _cffi_session.get(
                VOD_API_URL.format(username=username),
                impersonate="chrome",
                timeout=10,
            )
        except Exception as e:
            log(username, f"[WARN] VOD API request failed (attempt {attempt}/{VOD_POLL_MAX}): {e}")
            time.sleep(interval)
            continue

        if resp.status_code != 200:
            log(username, f"[WARN] VOD API returned HTTP {resp.status_code} "
                          f"(attempt {attempt}/{VOD_POLL_MAX})")
            time.sleep(interval)
            continue

        try:
            videos = resp.json()
        except Exception:
            time.sleep(interval)
            continue

        # Match by stream_id
        for video in videos:
            if video.get("id") == stream_id:
                log(username, f"[INFO] VOD found on attempt {attempt}/{VOD_POLL_MAX} "
                              f"(stream_id={stream_id})")
                if prog and task is not None:
                    prog.update(task, completed=VOD_POLL_MAX,
                                description=f"[green]{username}[/] VOD Found")
                    prog.remove_task(task)
                tb_clear()
                return video

        log(username, f"[INFO] VOD not yet listed - attempt {attempt}/{VOD_POLL_MAX}, "
                      f"retrying in {interval}s...")
        time.sleep(interval)

    if prog and task is not None:
        prog.remove_task(task)
    tb_clear()
    log(username, "[ERROR] VOD never appeared after max attempts.")
    return None


# --- VOD Playlist Parser ------------------------------------------------------

def get_vod_best_url(vod_data: dict) -> str | None:
    """
    Gets the best quality playlist URL from VOD data.
    The 'source' field is the master m3u8 - we resolve the highest
    quality variant from it directly, returning a full absolute URL.
    """
    master_url = vod_data.get("source")
    if not master_url:
        return None

    master_base = master_url.rsplit("/", 1)[0] + "/"

    try:
        http = std_requests.Session()
        resp = http.get(master_url, timeout=10)
        resp.raise_for_status()
    except Exception:
        return master_url

    best_bandwidth = -1
    best_url       = None
    lines          = resp.text.splitlines()

    for i, line in enumerate(lines):
        line = line.strip()
        if line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"BANDWIDTH=(\d+)", line)
            if match:
                bandwidth = int(match.group(1))
                for j in range(i + 1, len(lines)):
                    next_line = lines[j].strip()
                    if next_line and not next_line.startswith("#"):
                        if bandwidth > best_bandwidth:
                            best_bandwidth = bandwidth
                            # Resolve relative -> absolute
                            if next_line.startswith("http"):
                                best_url = next_line
                            else:
                                best_url = master_base + next_line
                        break

    return best_url or master_url


def fetch_vod_playlist(
    vod_m3u8_url: str,
    http_session: std_requests.Session,
) -> list[tuple[datetime, str]]:
    """
    Fetches a VOD m3u8 playlist and returns ALL segments as (pdt, url) tuples
    in chronological order. Resolves relative URLs to absolute.
    Returns empty list on any fetch/parse error.
    """
    try:
        resp = http_session.get(vod_m3u8_url, timeout=15)
        resp.raise_for_status()
    except Exception:
        return []

    base_url = vod_m3u8_url.rsplit("/", 1)[0] + "/"
    segments: list[tuple[datetime, str]] = []
    lines    = resp.text.splitlines()
    curr_pdt: datetime | None = None

    for i, line in enumerate(lines):
        line = line.strip()

        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            dt_str   = line.split(":", 1)[1]
            curr_pdt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))

        elif line.startswith("#EXTINF:"):
            try:
                duration = float(line.split(":")[1].split(",")[0])
            except (IndexError, ValueError):
                duration = SEGMENT_DURATION

            for j in range(i + 1, len(lines)):
                next_line = lines[j].strip()
                if next_line and not next_line.startswith("#"):
                    if curr_pdt is not None:
                        url = next_line if next_line.startswith("http") else base_url + next_line
                        segments.append((curr_pdt, url))
                        curr_pdt = curr_pdt + timedelta(seconds=duration)
                    break

    return segments


def fetch_vod_segments_after(
    vod_m3u8_url: str,
    after_time:   datetime,
    http_session: std_requests.Session,
) -> list[tuple[datetime, str]]:
    """Returns segments with PDT >= after_time."""
    return [
        (pdt, url) for pdt, url in fetch_vod_playlist(vod_m3u8_url, http_session)
        if pdt >= after_time
    ]


def fetch_vod_segments_between(
    vod_m3u8_url: str,
    from_time:    datetime,
    to_time:      datetime,
    http_session: std_requests.Session,
) -> list[tuple[datetime, str]]:
    """Returns segments with PDT in [from_time, to_time)."""
    return [
        (pdt, url) for pdt, url in fetch_vod_playlist(vod_m3u8_url, http_session)
        if from_time <= pdt < to_time
    ]


def download_bridge_segments(
    segments:     list[tuple[datetime, str]],
    output_dir:   Path,
    username:     str,
    http_session: std_requests.Session,
) -> None:
    """
    Downloads bridge segments directly into output_dir/segments/.
    Uses the same seg_<ISO_timestamp>.ts naming as the live poller,
    so they sort correctly alongside live segments with no special handling.
    """
    segments_dir = output_dir / "segments"
    segments_dir.mkdir(parents=True, exist_ok=True)

    downloaded = 0
    log(username, f"Downloading {len(segments)} bridge segments...")

    for pdt, url in segments:
        ts       = pdt.strftime("%Y%m%dT%H%M%S") + f".{pdt.microsecond // 1000:03d}Z"
        filename = f"seg_{ts}.ts"
        filepath = segments_dir / filename

        if filepath.exists() and _check_segment(filepath):
            downloaded += 1
            continue

        try:
            resp = http_session.get(url, timeout=15, stream=True)
            resp.raise_for_status()
            nbytes = 0
            with open(filepath, "wb") as f:
                for chunk in resp.iter_content(chunk_size=65536):
                    f.write(chunk)
                    nbytes += len(chunk)
            if nbytes == 0:
                filepath.unlink(missing_ok=True)
            elif not _check_segment(filepath):
                log(username, f"[WARN] Bridge segment health check failed {filename} — retrying...")
                filepath.unlink(missing_ok=True)
                resp2 = http_session.get(url, timeout=15, stream=True)
                resp2.raise_for_status()
                nbytes = 0
                with open(filepath, "wb") as f:
                    for chunk in resp2.iter_content(chunk_size=65536):
                        f.write(chunk)
                        nbytes += len(chunk)
                if not _check_segment(filepath):
                    log(username, f"[WARN] Bridge segment {filename} still corrupt — skipping.")
                    filepath.unlink(missing_ok=True)
                else:
                    downloaded += 1
            else:
                downloaded += 1
        except Exception as e:
            filepath.unlink(missing_ok=True)
            log(username, f"[WARN] Failed to download bridge segment {filename}: {e}")

    log(username, f"Bridge download complete: {downloaded}/{len(segments)} segments.")


def parse_hhmmss(s: str) -> int:
    """Parse HH:MM:SS or MM:SS into total seconds."""
    parts = s.strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
        elif len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        else:
            return int(parts[0])
    except ValueError:
        raise ValueError(f"Invalid time format '{s}' - use HH:MM:SS or MM:SS")


def detect_gaps(segments_dir: Path) -> dict:
    """
    Scans a segments directory and returns gap analysis.

    Returns a dict:
    {
        "files":         list[Path],          # all valid segment files, sorted
        "times":         list[(Path, datetime)],
        "first_time":    datetime,
        "last_time":     datetime,
        "total_span":    float,               # seconds
        "typical_seg":   float,               # median segment duration
        "gaps":          list[(datetime, datetime, float)],  # (start, end, duration)
        "missing_sec":   float,
        "available_sec": float,
        "pct":           float,               # coverage %
        "total_bytes":   int,
    }
    Returns None if no valid segments found.
    """
    files = sorted(
        f for f in segments_dir.glob("seg_*.ts")
        if f.stat().st_size > 0
    ) if segments_dir.exists() else []

    if not files:
        return None

    def parse_ts(p: Path) -> datetime | None:
        try:
            stem  = p.stem[4:]  # strip "seg_"
            clean = stem.replace("Z", "+00:00")
            return datetime.fromisoformat(
                f"{clean[:4]}-{clean[4:6]}-{clean[6:8]}T"
                f"{clean[9:11]}:{clean[11:13]}:{clean[13:15]}"
                f".{clean[16:19]}+00:00"
            )
        except Exception:
            return None

    times = [(f, parse_ts(f)) for f in files]
    times = [(f, t) for f, t in times if t is not None]

    if not times:
        return None

    first_time = times[0][1]
    last_time  = times[-1][1]
    total_span = (last_time - first_time).total_seconds()

    # Detect typical segment duration from median of consecutive deltas
    deltas = []
    for i in range(1, min(51, len(times))):
        d = (times[i][1] - times[i-1][1]).total_seconds()
        if 0 < d < 60:
            deltas.append(d)
    deltas.sort()
    typical_seg = deltas[len(deltas) // 2] if deltas else 10.0

    gap_threshold = typical_seg * 2.0
    gaps = []
    for i in range(1, len(times)):
        delta = (times[i][1] - times[i-1][1]).total_seconds()
        if delta > gap_threshold:
            gaps.append((times[i-1][1], times[i][1], delta))

    missing_sec   = max(0, sum(d for _, _, d in gaps) - len(gaps) * typical_seg)
    available_sec = total_span - missing_sec
    pct           = (available_sec / total_span * 100) if total_span > 0 else 0
    total_bytes   = sum(f.stat().st_size for f, _ in times)

    return {
        "files":         files,
        "times":         times,
        "first_time":    first_time,
        "last_time":     last_time,
        "total_span":    total_span,
        "typical_seg":   typical_seg,
        "gaps":          gaps,
        "missing_sec":   missing_sec,
        "available_sec": available_sec,
        "pct":           pct,
        "total_bytes":   total_bytes,
    }


def check_vod_expiry(username: str, stream_id: int,
                     started_at: str | None = None) -> dict:
    """
    Checks VOD accessibility and estimates expiry risk.

    Returns a dict:
    {
        "status":    "ok" | "expiring_soon" | "expired" | "unknown",
        "message":   str,
        "days_old":  float | None,
    }
    """
    import time as _time
    from datetime import datetime, timezone, timedelta

    days_old = None

    # Calculate age from started_at if available
    if started_at:
        try:
            start_dt = datetime.fromisoformat(started_at)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=timezone.utc)
            days_old = (datetime.now(timezone.utc) - start_dt).total_seconds() / 86400
        except Exception:
            pass

    # Try a HEAD request on the VOD URL to check accessibility
    try:
        resp = _cffi_session.get(
            VOD_API_URL.format(username=username),
            impersonate="chrome",
            timeout=5,
        )
        if resp.status_code == 200:
            videos = resp.json()
            vod_found = any(v.get("id") == stream_id for v in videos)
            if not vod_found:
                return {
                    "status":   "expired",
                    "message":  "VOD no longer listed in channel's video API — likely expired or deleted.",
                    "days_old": days_old,
                }
            # VOD is listed — check age
            if days_old is not None:
                if days_old > 6:
                    return {
                        "status":   "expiring_soon",
                        "message":  f"VOD is {days_old:.1f} days old — Kick VODs typically expire after 7 days.",
                        "days_old": days_old,
                    }
                elif days_old > 5:
                    return {
                        "status":   "expiring_soon",
                        "message":  f"VOD is {days_old:.1f} days old — may expire within 24–48 hours.",
                        "days_old": days_old,
                    }
            return {
                "status":   "ok",
                "message":  f"VOD is accessible{f' ({days_old:.1f} days old)' if days_old else ''}.",
                "days_old": days_old,
            }
        elif resp.status_code in (403, 404):
            return {
                "status":   "expired",
                "message":  f"VOD API returned HTTP {resp.status_code} — VOD may be expired or unavailable.",
                "days_old": days_old,
            }
    except Exception as e:
        pass

    # Age-only fallback if network unavailable
    if days_old is not None:
        if days_old > 6:
            return {
                "status":   "expiring_soon",
                "message":  f"VOD is {days_old:.1f} days old — likely expired (no network check).",
                "days_old": days_old,
            }
    return {
        "status":   "unknown",
        "message":  "Could not determine VOD status.",
        "days_old": days_old,
    }


def segments_in_range(
    segments_dir: Path,
    start_sec:    int | None,
    end_sec:      int | None,
) -> list[Path]:
    """
    Returns sorted segment files filtered to the requested time window.
    start_sec and end_sec are offsets from the first segment (stream start).
    Granularity is one segment = 10 seconds (VOD) or 2 seconds (live).
    """
    all_files = sorted(f for f in segments_dir.glob("seg_*.ts")
                       if f.stat().st_size > 0)
    if not all_files:
        return []

    if start_sec is None and end_sec is None:
        return all_files

    # Parse timestamps from filenames: seg_20260305T002128.027Z.ts
    def seg_datetime(p: Path) -> datetime:
        stem = p.stem  # seg_20260305T002128.027
        dt_str = stem[4:]  # 20260305T002128.027
        # Normalize to isoformat
        dt_str = dt_str.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(
                f"{dt_str[:4]}-{dt_str[4:6]}-{dt_str[6:8]}T"
                f"{dt_str[9:11]}:{dt_str[11:13]}:{dt_str[13:15]}"
                f".{dt_str[16:19]}+00:00"
            )
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)

    times    = [seg_datetime(f) for f in all_files]
    origin   = times[0]
    last_off = (times[-1] - origin).total_seconds()
    filtered = []

    for f, t in zip(all_files, times):
        offset = (t - origin).total_seconds()
        if start_sec is not None and offset < start_sec:
            continue
        if end_sec is not None and offset > end_sec:
            break
        filtered.append(f)

    # Warn if the requested range extends beyond available segments
    if start_sec is not None and start_sec > last_off:
        print(f"[WARN] --start {start_sec}s is beyond the last segment "
              f"({int(last_off)}s). No segments in range.")
    elif end_sec is not None and end_sec > last_off:
        actual_end = int((seg_datetime(filtered[-1]) - origin).total_seconds()) if filtered else 0
        print(f"[WARN] --end {end_sec}s is beyond the last segment "
              f"({int(last_off)}s). Output will end at {actual_end}s.")
    elif start_sec is not None and not filtered:
        print(f"[WARN] No segments found between {start_sec}s and "
              f"{end_sec or int(last_off)}s.")

    return filtered


def _generate_black_segment(output_path: Path, duration_sec: float,
                             width: int = 1920, height: int = 1080) -> bool:
    """
    Generates a silent black .ts segment of the given duration using ffmpeg.
    Used to fill gaps in merge output so the timeline stays accurate.
    Returns True on success.
    """
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"color=black:size={width}x{height}:rate=30",
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", str(duration_sec),
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
        "-c:a", "aac", "-b:a", "32k",
        "-f", "mpegts",
        str(output_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=30)
        return result.returncode == 0 and output_path.exists()
    except Exception:
        return False


# --- FFmpeg Merge -------------------------------------------------------------

def merge_segments(
    live_segments_dir: Path,
    output_path:       Path,
    username:          str,
    start_sec:         int | None = None,
    end_sec:           int | None = None,
    fill_gaps:         bool = True,
) -> bool:
    """
    Concatenates all segments in live_segments_dir into one .mp4 file.
    Bridge segments are already in segments/ dir (same naming convention),
    so no separate bridge_segments parameter is needed.
    Optionally trims to [start_sec, end_sec] offset from stream start.
    If fill_gaps=True (default), inserts silent black segments where data
    is missing so the output timeline is always accurate.
    Returns True on success, False on failure.
    """
    import tempfile as _tempfile
    import shutil as _shutil

    # Collect and optionally filter segments
    live_files = segments_in_range(live_segments_dir, start_sec, end_sec)

    if not live_files:
        log(username, "[ERROR] No segments found in requested range.")
        return False

    # Detect gaps and insert black filler segments
    gap_info = detect_gaps(live_segments_dir)
    filler_dir = None
    total_files = list(live_files)

    if fill_gaps and gap_info and gap_info["gaps"]:
        gaps        = gap_info["gaps"]
        typical_seg = gap_info["typical_seg"]
        first_time  = gap_info["first_time"]

        # Detect resolution from first segment via ffprobe if available
        width, height = 1920, 1080
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", str(live_files[0])],
                capture_output=True, text=True, timeout=10,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                parts = probe.stdout.strip().split(",")
                if len(parts) == 2:
                    width, height = int(parts[0]), int(parts[1])
        except Exception:
            pass

        filler_dir = Path(_tempfile.mkdtemp(prefix="ksa_filler_"))
        filler_map: dict[float, Path] = {}  # gap_start_offset -> filler path

        for i, (gap_start, gap_end, gap_dur) in enumerate(gaps):
            # Net missing duration = gap - one typical segment (boundary overlap)
            fill_dur = max(gap_dur - typical_seg, typical_seg)
            filler_path = filler_dir / f"gap_{i:04d}.ts"
            ok = _generate_black_segment(filler_path, fill_dur, width, height)
            if ok:
                start_off = (gap_start - first_time).total_seconds()
                filler_map[start_off] = filler_path
                log(username, f"Gap {i+1}: inserting {fill_dur:.1f}s black screen at "
                              f"{int(start_off)//3600:02d}:{(int(start_off)%3600)//60:02d}:{int(start_off)%60:02d}")
            else:
                log(username, f"[WARN] Could not generate black filler for gap {i+1} — gap will be silent jump")

        if filler_map:
            # Rebuild file list interleaving fillers at gap positions
            # Each filler goes after the segment just before the gap
            merged_files = []
            gap_starts = sorted(filler_map.keys())

            def seg_offset(p: Path) -> float:
                try:
                    stem  = p.stem[4:]
                    clean = stem.replace("Z", "+00:00")
                    dt    = datetime.fromisoformat(
                        f"{clean[:4]}-{clean[4:6]}-{clean[6:8]}T"
                        f"{clean[9:11]}:{clean[9+2:11+2]}:{clean[9+4:11+4]}"  # noqa
                        f".{clean[16:19]}+00:00"
                    )
                    return (dt - first_time).total_seconds()
                except Exception:
                    return 0.0

            # Simpler approach: walk segments, insert filler after each gap boundary
            inserted = set()
            for seg_file in live_files:
                merged_files.append(seg_file)
                seg_off = (gap_info["times"][[f for f, _ in gap_info["times"]].index(seg_file)][1]
                           - first_time).total_seconds() if seg_file in [f for f, _ in gap_info["times"]] else -1
                for gs in gap_starts:
                    if gs not in inserted and seg_off >= gs - typical_seg * 0.5:
                        merged_files.append(filler_map[gs])
                        inserted.add(gs)
            total_files = merged_files
            log(username, f"Gap fill: inserted {len(filler_map)} black segment(s)")

    trim_info = ""
    if start_sec is not None or end_sec is not None:
        s = f"from {start_sec}s" if start_sec else "from start"
        e = f"to {end_sec}s"    if end_sec   else "to end"
        trim_info = f" [{s} {e}]"

    log(username, f"Merging {len(total_files)} segments{trim_info}...")

    # Write concat list for FFmpeg
    concat_path = output_path.parent / "concat_list.txt"
    with open(concat_path, "w", encoding="utf-8") as f:
        for filepath in total_files:
            safe_path = str(filepath.resolve()).replace("\\", "/")
            f.write(f"file '{safe_path}'\n")

    cmd = [
        "ffmpeg",
        "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_path),
        "-c", "copy",
        "-movflags", "+faststart",
        str(output_path),
    ]

    log(username, f"Running FFmpeg merge -> {output_path.name} ({len(total_files)} segments)")

    tb_indeterminate()  # show activity while ffmpeg starts

    # Progress bar — track by output file size vs total input size
    total_size = sum(f.stat().st_size for f in total_files)
    prog    = get_progress()
    mg_task = None
    if prog:
        mg_task = prog.add_task(
            f"[cyan]{username}[/] Merge  0.0/{total_size/1024/1024/1024:.1f} GB",
            total=total_size,
        )

    _ffmpeg_proc = None
    try:
        _ffmpeg_proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        # Monitor output file size to update progress bar
        stop_monitor = threading.Event()
        def _monitor_progress():
            t0 = time.monotonic()
            while not stop_monitor.is_set():
                time.sleep(0.5)
                if output_path.exists():
                    try:
                        written = output_path.stat().st_size
                        elapsed = time.monotonic() - t0
                        speed   = (written / elapsed / 1024 / 1024) if elapsed > 0 else 0
                        if prog and mg_task is not None:
                            prog.update(
                                mg_task,
                                completed=min(written, total_size),
                                description=(
                                    f"[cyan]{username}[/] Merge  "
                                    f"{written/1024/1024/1024:.1f}/"
                                    f"{total_size/1024/1024/1024:.1f} GB  "
                                    f"{speed:.1f} MB/s"
                                ),
                            )
                            try:
                                prog.refresh()
                            except Exception:
                                pass
                        if not stop_monitor.is_set():
                            tb_progress(min(written, total_size), total_size)
                    except Exception:
                        pass

        monitor_thread = threading.Thread(target=_monitor_progress, daemon=True)
        monitor_thread.start()

        try:
            stdout, stderr = _ffmpeg_proc.communicate(timeout=FFMPEG_TIMEOUT)
        except subprocess.TimeoutExpired:
            _ffmpeg_proc.kill()
            _ffmpeg_proc.communicate()
            stop_monitor.set()
            tb_error()
            log(username, "[ERROR] FFmpeg timed out.")
            if output_path.exists():
                output_path.unlink(missing_ok=True)
            concat_path.unlink(missing_ok=True)
            if filler_dir and filler_dir.exists(): _shutil.rmtree(filler_dir, ignore_errors=True)
            return False

        stop_monitor.set()
        monitor_thread.join(timeout=2)
        tb_clear()

        if prog and mg_task is not None:
            prog.remove_task(mg_task)

        class _Result:
            def __init__(self, rc, out, err):
                self.returncode = rc
                self.stdout     = out
                self.stderr     = err
        result = _Result(_ffmpeg_proc.returncode,
                         stdout.decode("utf-8", errors="replace"),
                         stderr.decode("utf-8", errors="replace"))

    except KeyboardInterrupt:
        if _ffmpeg_proc:
            _ffmpeg_proc.kill()
            _ffmpeg_proc.communicate()
        tb_clear()
        if prog and mg_task is not None:
            prog.remove_task(mg_task)
        log(username, "[INFO] Merge cancelled by user.")
        if output_path.exists():
            output_path.unlink(missing_ok=True)
            log(username, "[INFO] Partial output file removed. Raw segments intact.")
        concat_path.unlink(missing_ok=True)
        if filler_dir and filler_dir.exists(): _shutil.rmtree(filler_dir, ignore_errors=True)
        return False
    except FileNotFoundError:
        tb_error()
        log(username, "[ERROR] ffmpeg not found - is it installed and on PATH?")
        if filler_dir and filler_dir.exists(): _shutil.rmtree(filler_dir, ignore_errors=True)
        return False

    if result.returncode != 0:
        tb_error()
        concat_path.unlink(missing_ok=True)
        log(username, f"[ERROR] FFmpeg failed:\n{result.stderr[-500:]}")
        if filler_dir and filler_dir.exists(): _shutil.rmtree(filler_dir, ignore_errors=True)
        return False

    # Validate output
    if not output_path.exists() or output_path.stat().st_size == 0:
        tb_error()
        concat_path.unlink(missing_ok=True)
        log(username, "[ERROR] Output file is missing or empty.")
        if filler_dir and filler_dir.exists(): _shutil.rmtree(filler_dir, ignore_errors=True)
        return False

    # Get duration via ffprobe
    duration_str = ""
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "quiet",
                "-print_format", "json",
                "-show_format",
                str(output_path),
            ],
            capture_output=True, text=True,
        )
        if probe.returncode == 0:
            try:
                probe_data = json.loads(probe.stdout)
                duration   = float(probe_data["format"]["duration"])
                h = int(duration) // 3600
                m = (int(duration) % 3600) // 60
                s = int(duration) % 60
                duration_str = f" | duration {h:02d}:{m:02d}:{s:02d}"
            except Exception as e:
                log(username, f"[WARN] ffprobe duration parse failed: {e}")
    except KeyboardInterrupt:
        pass  # merge already succeeded - duration is cosmetic, don't fail

    size_mb = output_path.stat().st_size / (1024 * 1024)
    log(username, f"Merge complete: {output_path.name} ({size_mb:.1f} MB{duration_str})")

    # Clean up concat list and any filler segments
    concat_path.unlink(missing_ok=True)
    if filler_dir and filler_dir.exists():
        _shutil.rmtree(filler_dir, ignore_errors=True)
    return True


# --- Session Orchestrator -----------------------------------------------------

from dataclasses import dataclass, field


# --- CaptureConfig ------------------------------------------------------------

@dataclass
class CaptureConfig:
    """
    Configuration for a CaptureSession.
    Keeps CaptureSession.__init__ clean and makes it easy to add
    new options without widening the constructor signature.
    """
    auto_merge:        bool       = True
    backfill:          bool       = True
    backfill_window:   str | None = None
    quality:           str        = "best"
    workers:           int        = BACKFILL_WORKERS
    vod_poll_interval: int        = VOD_POLL_INTERVAL
    priority:          int | None = None  # None = equal/default, lower int = higher priority
    capture_duration:  int | None = None  # stop after N seconds of stream elapsed
    capture_from:      int | None = None  # skip segments before this stream offset (seconds)
    capture_to:        int | None = None  # stop at this stream offset (seconds)


class CaptureSession:
    """
    Manages the full lifecycle of one stream capture:
        monitor detects live -> poller runs -> stream ends ->
        VOD bridge -> FFmpeg merge -> done
    """

    def __init__(self, username: str, output_base: Path, config: CaptureConfig | None = None):
        self.username    = username
        self.output_base = output_base

        cfg = config or CaptureConfig()
        self.auto_merge         = cfg.auto_merge
        self.backfill           = cfg.backfill
        self.backfill_window    = cfg.backfill_window
        self.quality            = cfg.quality
        self.workers            = cfg.workers
        self.vod_poll_interval  = cfg.vod_poll_interval
        self.priority           = cfg.priority if cfg.priority is not None else 999
        self.capture_duration   = cfg.capture_duration  # seconds, or None
        self.capture_from       = cfg.capture_from      # seconds, or None
        self.capture_to         = cfg.capture_to        # seconds, or None
        self._stop_event        = threading.Event()
        self._on_live_lock      = threading.Lock()
        self._poller:           Poller | None = None
        self._poller_thread:    threading.Thread | None = None
        self._phase:            str = "idle"   # idle|live|ended|vod_wait|merging|done
        self._last_stream_id:   int | None = None
        self._vod_url_cache:    dict[int, str] = {}  # stream_id -> resolved VOD URL
        self._session_lock:     "portalocker.Lock | None" = None  # held while writing
        self._http              = std_requests.Session()
        self._http.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/137.0.0.0 Safari/537.36"
            ),
            "Referer": "https://kick.com/",
        })

    def stop(self):
        """Signal all threads (poller + backfill) to stop."""
        self._stop_event.set()
        if self._poller:
            self._poller.stop()
        _release_session_lock(self._session_lock)
        self._session_lock = None
        if self._last_stream_id is not None:
            with _active_streams_lock:
                _active_streams.pop(self._last_stream_id, None)

    def _session_dir(self, stream_id: int) -> Path:
        # Check if a session for this stream_id already exists
        if self.output_base.exists():
            matches = [
                d for d in self.output_base.iterdir()
                if d.is_dir() and f"_{stream_id}_" in d.name
            ]
            if matches:
                existing = max(matches, key=lambda d: d.stat().st_mtime)
                log(self.username, f"Resuming existing session -> {existing.name}")
                self._current_session_dir = existing
                return existing

        # No existing session - create new
        date_str = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        d = self.output_base / f"{self.username}_{stream_id}_{date_str}"
        self._current_session_dir = d
        return d

    def on_live(self, status: ChannelStatus):
        """Called by monitor when stream goes live."""
        # Guard against re-detection of a stream we just finished capturing.
        if self._last_stream_id == status.stream_id and self._phase in ("ended", "vod_wait", "merging", "done"):
            log(self.username, f"[INFO] Ignoring re-detection of finished stream_id={status.stream_id}")
            return

        # Guard against double-fire with a lock — prevents TOCTOU race where two
        # threads both pass the is_alive() check before either sets _poller_thread.
        with self._on_live_lock:
            if self._poller_thread and self._poller_thread.is_alive():
                return
            # Set a sentinel so any concurrent on_live call sees a non-None
            # _poller_thread and exits before we finish setup below.
            self._poller_thread = threading.Thread()  # placeholder, never started

        log(self.username, f"Starting capture session (stream_id={status.stream_id})")

        session_dir = self._session_dir(status.stream_id)
        session_dir.mkdir(parents=True, exist_ok=True)

        # Acquire session-level write lock — non-blocking
        lock = _acquire_session_lock(session_dir)
        if lock is None:
            log(self.username,
                f"[WARN] Session {session_dir.name} is locked by another process. "
                f"Skipping capture. Use --info to inspect without interrupting.")
            self._poller_thread = None
            return
        self._session_lock = lock

        # Warn if another instance in this process is already capturing same stream_id
        with _active_streams_lock:
            if status.stream_id in _active_streams:
                other = _active_streams[status.stream_id]
                log(self.username,
                    f"[WARN] stream_id={status.stream_id} is already being captured "
                    f"-> {other.name}. Redundant capture will proceed in a new directory.")
            _active_streams[status.stream_id] = session_dir
        meta = {
            "username":    self.username,
            "stream_id":   status.stream_id,
            "stream_slug": status.stream_slug,
            "start_time":  status.start_time.isoformat() if status.start_time else None,
            "detected_at": status.detected_at.isoformat() if status.detected_at else None,
            "best_url":    status.best_url,
            "session_dir": str(session_dir),
        }
        with open(session_dir / "session.json", "w") as f:
            json.dump(meta, f, indent=2)

        # Create fresh Poller instance - no shared global state
        self._poller = Poller(
            status.best_url, session_dir,
            username         = self.username,
            capture_duration = self.capture_duration,
            capture_from     = self.capture_from,
            capture_to       = self.capture_to,
        )

        if self.capture_duration:
            h, r = divmod(self.capture_duration, 3600)
            m, s = divmod(r, 60)
            log(self.username, f"Capture limit: {h:02d}:{m:02d}:{s:02d} duration")
        if self.capture_from or self.capture_to:
            def _fmt(sec): return f"{sec//3600:02d}:{(sec%3600)//60:02d}:{sec%60:02d}"
            log(self.username,
                f"Capture window: {_fmt(self.capture_from) if self.capture_from else 'start'}"
                f" → {_fmt(self.capture_to) if self.capture_to else 'end'}")

        def poller_target():
            self._poller.run()

        self._poller_thread = threading.Thread(
            target=poller_target,
            daemon=True,
            name=f"poller-{self.username}",
        )
        self._poller_thread.start()
        self._phase          = "live"
        self._last_stream_id = status.stream_id
        log(self.username, f"Poller thread spawned -> {session_dir.name}")

        # Check if stream was already running before we detected it
        if self.backfill and status.start_time:
            elapsed = (datetime.now(timezone.utc) - status.start_time).total_seconds()
            if elapsed > 60:
                h = int(elapsed) // 3600
                m = (int(elapsed) % 3600) // 60
                s = int(elapsed) % 60
                log(self.username,
                    f"Stream was already running for {h:02d}:{m:02d}:{s:02d} - "
                    f"starting backfill from VOD...")
                threading.Thread(
                    target=self._backfill,
                    args=(status, session_dir),
                    daemon=True,
                    name=f"backfill-{self.username}",
                ).start()
        elif not self.backfill and status.start_time:
            elapsed = (datetime.now(timezone.utc) - status.start_time).total_seconds()
            if elapsed > 60:
                log(self.username, "Backfill disabled - skipping past content.")

    def _backfill(self, status: ChannelStatus, session_dir: Path):
        """
        Downloads VOD segments from stream start (or within window) up to detected_at.
        Runs in parallel with the live poller.
        """
        username  = self.username
        stream_id = status.stream_id

        log(username, "Backfill: fetching VOD source...")

        vod_url = self._resolve_vod_url(stream_id, username)
        if not vod_url:
            log(username, "[WARN] Backfill: could not resolve VOD URL - skipping.")
            return

        cutoff_time = status.detected_at
        start_time  = status.start_time

        # Apply backfill_window - only fetch last N seconds of elapsed content
        if self.backfill_window:
            window_sec = parse_hhmmss(self.backfill_window)
            if window_sec is not None:
                windowed_start = cutoff_time - timedelta(seconds=window_sec)
                if windowed_start > start_time:
                    log(username, f"Backfill window: last {self.backfill_window} "
                        f"(from {windowed_start.strftime('%H:%M:%S')} UTC)")
                    start_time = windowed_start

        log(username, f"Backfill: downloading from {start_time} -> {cutoff_time}")

        backfill_segs = fetch_vod_segments_between(
            vod_url, start_time, cutoff_time, self._http,
        )

        if not backfill_segs:
            log(username, "Backfill: no segments found in range.")
            return

        self._run_backfill_download(backfill_segs, session_dir, username)

    def _run_backfill_download(
        self,
        segments:    list[tuple],
        session_dir: Path,
        username:    str,
    ):
        """
        Core concurrent downloader used by both auto-backfill and --backfill command.
        Skips segments already on disk. Respects stop_event for clean shutdown.
        """
        segments_dir = session_dir / "segments"
        segments_dir.mkdir(parents=True, exist_ok=True)

        downloaded_count = 0
        total_bytes      = 0
        real_downloaded  = 0  # non-cached downloads, for speed reporting
        lock             = threading.Lock()

        budget = _get_global_budget()

        def download_one(args):
            pdt, url = args
            if self._stop_event.is_set():
                return None, 0, False, 0.0

            ts       = pdt.strftime("%Y%m%dT%H%M%S") + f".{pdt.microsecond // 1000:03d}Z"
            filename = f"seg_{ts}.ts"
            filepath = segments_dir / filename

            if filepath.exists() and filepath.stat().st_size > 0:
                return filename, filepath.stat().st_size, True, 0.0

            budget.acquire()
            try:
                sess = std_requests.Session()
                sess.headers.update(self._http.headers)
                t0   = time.monotonic()
                resp = sess.get(url, timeout=20, stream=True)
                resp.raise_for_status()
                nbytes = 0
                with open(filepath, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if self._stop_event.is_set():
                            break
                        f.write(chunk)
                        nbytes += len(chunk)
                elapsed = time.monotonic() - t0
                # Delete if nothing was written (interrupted or empty response)
                if nbytes == 0:
                    filepath.unlink(missing_ok=True)
                    return filename, 0, False, 0.0
                # Health check — verify sync byte
                if not _check_segment(filepath):
                    log(username, f"[WARN] Segment health check failed {filename} — retrying...")
                    filepath.unlink(missing_ok=True)
                    # Retry once
                    try:
                        t0 = time.monotonic()
                        resp = sess.get(url, timeout=20, stream=True)
                        resp.raise_for_status()
                        nbytes = 0
                        with open(filepath, "wb") as f:
                            for chunk in resp.iter_content(chunk_size=65536):
                                if self._stop_event.is_set():
                                    break
                                f.write(chunk)
                                nbytes += len(chunk)
                        elapsed = time.monotonic() - t0
                        if not _check_segment(filepath):
                            log(username, f"[WARN] Segment {filename} still corrupt after retry — skipping.")
                            filepath.unlink(missing_ok=True)
                            return filename, 0, False, 0.0
                    except Exception as e:
                        filepath.unlink(missing_ok=True)
                        log(username, f"[WARN] Retry failed {filename}: {e}")
                        return filename, 0, False, 0.0
                return filename, nbytes, False, elapsed
            except Exception as e:
                filepath.unlink(missing_ok=True)
                if not self._stop_event.is_set():
                    log(username, f"[WARN] Backfill segment failed {filename}: {e}")
                return filename, 0, False, 0.0
            finally:
                budget.release()

        log(username, f"Backfill: {len(segments)} segments to download | workers={self.workers}.")

        # Reserve LIVE_WORKERS slots for live segment downloads.
        # Backfill gets the remainder, minimum 2.
        backfill_pool_size = max(self.workers - LIVE_WORKERS, 2)

        # Priority queue: (channel_priority, index, segment)
        # Lower channel_priority = dequeued first. Index preserves FIFO within same priority.
        pq: queue.PriorityQueue = queue.PriorityQueue()
        for idx, seg in enumerate(segments):
            pq.put((self.priority, idx, seg))

        # Rich progress bar
        prog = get_progress()
        bf_task = None
        if prog:
            bf_task = prog.add_task(
                f"[cyan]{username}[/] Backfill",
                total=len(segments),
            )

        try:
            with ThreadPoolExecutor(max_workers=backfill_pool_size) as executor:
                futures = {}
                # Drain queue and submit all items to executor
                while not pq.empty():
                    _, _, seg = pq.get_nowait()
                    f = executor.submit(download_one, seg)
                    futures[f] = seg

                recent_bytes    = 0.0
                recent_elapsed  = 0.0
                try:
                    for future in as_completed(futures):
                        if self._stop_event.is_set():
                            executor.shutdown(wait=False, cancel_futures=True)
                            break
                        filename, nbytes, was_cached, dl_secs = future.result()
                        if nbytes == 0 and not was_cached:
                            continue
                        with lock:
                            downloaded_count += 1
                            total_bytes      += nbytes
                            if not was_cached:
                                real_downloaded += 1
                                recent_bytes    += nbytes
                                recent_elapsed  += dl_secs
                            tb_progress(downloaded_count, len(segments))
                            if prog and bf_task is not None:
                                speed = (recent_bytes / recent_elapsed / 1024 / 1024) if recent_elapsed > 0 else 0
                                size_gb = total_bytes / 1024 / 1024 / 1024
                                prog.update(
                                    bf_task,
                                    completed=downloaded_count,
                                    description=(
                                        f"[cyan]{username}[/] Backfill  "
                                        f"{downloaded_count}/{len(segments)} segs  "
                                        f"{size_gb:.2f} GB  "
                                        f"{speed:.1f} MB/s"
                                    ),
                                )
                                try:
                                    prog.refresh()
                                except Exception:
                                    pass
                except KeyboardInterrupt:
                    log(username, "Backfill interrupted - stopping workers...")
                    self._stop_event.set()
                    executor.shutdown(wait=False, cancel_futures=True)
        except KeyboardInterrupt:
            pass

        tb_clear()
        if prog and bf_task is not None:
            prog.remove_task(bf_task)

        cached_count = downloaded_count - real_downloaded
        cached_note  = f" ({cached_count} already on disk)" if cached_count > 0 else ""
        status = "complete" if downloaded_count == len(segments) else f"interrupted at {downloaded_count}/{len(segments)}, resume anytime"
        log(username,
            f"Backfill: {downloaded_count}/{len(segments)} segments done, "
            f"{total_bytes / 1024 / 1024 / 1024:.2f} GB - {status}{cached_note}")

    def manual_backfill(self, session_dir: Path,
                        window_from_sec: int | None = None,
                        window_to_sec:   int | None = None,
                        window_last_sec: int | None = None):
        """
        Called by --backfill command. Reads session.json to get stream metadata,
        fetches the full VOD playlist, downloads only segments missing from disk.
        Supports optional time window via window_from_sec/window_to_sec/window_last_sec.
        """
        username = self.username

        # Load session metadata
        session_json = session_dir / "session.json"
        if not session_json.exists():
            log(username, f"[ERROR] No session.json found in {session_dir}")
            return False

        with open(session_json) as f:
            meta = json.load(f)

        stream_id  = meta.get("stream_id")
        start_time = meta.get("start_time")

        if not stream_id or not start_time:
            log(username, "[ERROR] session.json missing stream_id or start_time")
            return False

        start_dt = datetime.fromisoformat(start_time)
        log(username, f"Manual backfill: stream_id={stream_id}, start={start_dt}")

        # Get VOD URL
        vod_url = self._resolve_vod_url(stream_id, username)
        if not vod_url:
            log(username, "[WARN] Could not resolve VOD URL - stream may be too old.")
            return False

        # Fetch full VOD playlist
        log(username, "Fetching full VOD playlist...")
        all_segs = fetch_vod_playlist(vod_url, self._http)

        if not all_segs:
            log(username, "[ERROR] No segments found in VOD playlist.")
            return False

        # Apply time window filter if specified
        stream_end = all_segs[-1][0]  # last segment PDT = approximate stream end

        if window_last_sec is not None:
            # --last N: take only the last N seconds of VOD
            cutoff = stream_end - timedelta(seconds=window_last_sec)
            all_segs = [(pdt, url) for pdt, url in all_segs if pdt >= cutoff]
            log(username, f"Window: last {window_last_sec//3600:02d}:{(window_last_sec%3600)//60:02d}:{window_last_sec%60:02d} "
                f"-> {len(all_segs)} segments in range")
        elif window_from_sec is not None or window_to_sec is not None:
            # --from / --to: offsets from stream start
            stream_start = all_segs[0][0]
            from_dt = stream_start + timedelta(seconds=window_from_sec) if window_from_sec else stream_start
            to_dt   = stream_start + timedelta(seconds=window_to_sec)   if window_to_sec   else stream_end
            all_segs = [(pdt, url) for pdt, url in all_segs if from_dt <= pdt <= to_dt]
            log(username, f"Window: {from_dt.strftime('%H:%M:%S')} -> {to_dt.strftime('%H:%M:%S')} UTC "
                f"-> {len(all_segs)} segments in range")

        if not all_segs:
            log(username, "[ERROR] No segments found in specified window.")
            return False

        # Filter to only segments not already on disk
        segments_dir = session_dir / "segments"
        segments_dir.mkdir(parents=True, exist_ok=True)

        missing = []
        for pdt, url in all_segs:
            ts       = pdt.strftime("%Y%m%dT%H%M%S") + f".{pdt.microsecond // 1000:03d}Z"
            filepath = segments_dir / f"seg_{ts}.ts"
            if not filepath.exists():
                missing.append((pdt, url))

        log(username,
            f"VOD has {len(all_segs)} segments total, "
            f"{len(all_segs) - len(missing)} already on disk, "
            f"{len(missing)} to download.")

        if not missing:
            log(username, "Nothing to download - session is already complete.")
            return True

        self._run_backfill_download(missing, session_dir, username)
        return True

    def on_offline(self, status: ChannelStatus):
        """Called by monitor when stream ends. Triggers bridge + merge."""
        self._phase = "ended"
        log(self.username, "Stream ended - stopping poller.")

        if self._poller:
            self._poller.stop()

        if self._poller_thread and self._poller_thread.is_alive():
            self._poller_thread.join(timeout=15)

        log(self.username, "Poller stopped.")

        # Get last segment time directly from poller instance
        last_segment_time = self._poller.last_segment_time if self._poller else None
        if last_segment_time:
            log(self.username, f"Last live segment: {last_segment_time}")

        session_dir = self._find_session_dir(status.stream_id)
        if not session_dir:
            log(self.username, "[ERROR] Could not find session directory.")
            return

        # Bridge + merge in background thread
        threading.Thread(
            target=self._bridge_and_merge,
            args=(status, session_dir, last_segment_time),
            daemon=True,
            name=f"bridge-{self.username}",
        ).start()

    def _bridge_and_merge(
        self,
        status:            ChannelStatus,
        session_dir:       Path,
        last_segment_time: datetime | None,
    ):
        """Runs in background: VOD discovery -> bridge download -> FFmpeg merge."""
        username  = self.username
        stream_id = status.stream_id

        # Phase 1: Wait for VOD
        self._phase = "vod_wait"
        vod_data = poll_for_vod(stream_id, username, interval=self.vod_poll_interval)

        bridge_segments = []  # kept for logging only

        if vod_data and last_segment_time:
            vod_url = self._resolve_vod_url(stream_id, username)

            if vod_url:
                log(username, f"Fetching VOD segments after {last_segment_time}...")
                bridge_segs = fetch_vod_segments_after(
                    vod_url,
                    last_segment_time,
                    self._http,
                )

                if bridge_segs:
                    log(username, f"Found {len(bridge_segs)} bridge segments to download.")
                    download_bridge_segments(
                        bridge_segs,
                        session_dir,
                        username,
                        self._http,
                    )
                    bridge_segments = bridge_segs  # for count logging
                else:
                    log(username, "No bridge segments needed - live capture reached stream end.")
            else:
                log(username, "[WARN] Could not resolve VOD URL - skipping bridge.")
        elif not vod_data:
            log(username, "[WARN] VOD unavailable - merging live segments only.")

        # Phase 3: FFmpeg merge (skipped if auto_merge is disabled)
        self._phase = "merging"
        if not self.auto_merge:
            log(username,
                f"Auto-merge disabled - segments saved in {session_dir / 'segments'}\n"
                f"  Merge manually with: python ksa.py --merge \"{session_dir}\"")
            return

        date_str    = datetime.now(timezone.utc).strftime("%Y%m%d")
        output_name = f"{username}_{stream_id}_{date_str}.mp4"
        output_path = session_dir / output_name

        success = merge_segments(
            live_segments_dir = session_dir / "segments",
            output_path       = output_path,
            username          = username,
        )

        if success:
            self._phase = "done"
            log(username, f"[OK] Archive complete: {output_path}")
            # Auto-delete raw segments to free disk space
            _cleanup_segments(session_dir, username)
        else:
            log(username, f"[FAIL] Archive failed. Raw segments preserved in {session_dir}")

    def _resolve_vod_url(self, stream_id: int, username: str) -> str | None:
        """
        Gets the best quality VOD playlist URL directly from the Kick API.
        Result is cached per stream_id for the lifetime of this session.
        """
        if stream_id in self._vod_url_cache:
            return self._vod_url_cache[stream_id]
        try:
            resp = _cffi_session.get(
                VOD_API_URL.format(username=username),
                impersonate="chrome",
                timeout=10,
            )
            if resp.status_code == 200:
                videos = resp.json()
                for video in videos:
                    if video.get("id") == stream_id:
                        url = get_vod_best_url(video)
                        if url:
                            self._vod_url_cache[stream_id] = url
                        return url
        except Exception as e:
            log(username, f"[WARN] VOD URL resolve failed: {e}")
        return None

    def _find_session_dir(self, stream_id: int) -> Path | None:
        """Returns the session dir created in on_live, or falls back to newest match."""
        if hasattr(self, "_current_session_dir") and self._current_session_dir.exists():
            return self._current_session_dir
        # Fallback: find newest directory matching stream_id
        if not self.output_base.exists():
            return None
        matches = [
            d for d in self.output_base.iterdir()
            if d.is_dir() and f"_{stream_id}_" in d.name
        ]
        return max(matches, key=lambda d: d.stat().st_mtime) if matches else None


# --- Entry Point --------------------------------------------------------------

if __name__ == "__main__":
    username   = sys.argv[1] if len(sys.argv) > 1 else None
    output_dir = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("ksa_recordings")

    if not username:
        print("Usage: python capture.py <username> [output_dir]")
        sys.exit(1)

    session = CaptureSession(username, output_dir)
    monitor = Monitor()
    monitor.add(
        username,
        on_live    = session.on_live,
        on_offline = session.on_offline,
    )

    def handle_exit(sig, frame):
        print("\n[KSA] Shutting down...")
        monitor.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, handle_exit)

    print(f"[KSA] Monitoring {username} -> recordings in {output_dir}/")
    print(f"[KSA] Will auto-capture when live. Press Ctrl+C to stop.\n")

    monitor.start()

    while True:
        time.sleep(1)
