# KSA Architecture

## Overview

KSA is a multi-threaded Python application. The main thread owns the UI and coordinates all background threads. Each background thread communicates back to the main thread via thread-safe queues — never by calling UI or COM functions directly.

```text
main thread
├── Rich Live UI loop (1s tick)
│   ├── flush_log_queue()       ← drains log messages from all threads
│   ├── flush_taskbar_queue()   ← drains Windows taskbar updates from all threads
│   └── live.update()           ← redraws status table + progress bars
│
├── Monitor (one ChannelWatcher thread per channel)
│   └── on_live() → spawns CaptureSession threads
│
└── CaptureSession (per channel, per stream)
    ├── Poller thread           ← live HLS segment downloader
    ├── Backfill thread         ← VOD segment downloader (concurrent workers)
    └── Bridge+Merge thread     ← post-stream gap fill + ffmpeg
```

---

## Module Map

| Module | Responsibility |
| --- | --- |
| `ksa.py` | Entry point, CLI parsing, Rich UI, command dispatch |
| `ksa/monitor.py` | Kick API polling, live detection, ChannelWatcher threads |
| `ksa/capture.py` | Capture orchestration, VOD backfill, ffmpeg merge, gap detection |
| `ksa/poller.py` | HLS playlist polling, segment downloading, state persistence |
| `ksa/logger.py` | Centralised logging + taskbar queue |
| `ksa/taskbar.py` | Windows ITaskbarList3 COM interface via ctypes |
| `ksa/version.py` | Version string, GitHub update checker |

---

## Capture Pipeline

A single stream capture goes through these phases:

```text
1. IDLE        Monitor polls Kick API every 60s
2. VERIFY      Two consecutive live confirmations before firing (anti-false-positive)
3. LIVE        Poller thread downloads HLS segments as they appear
               Backfill thread downloads missed VOD content simultaneously
4. ENDED       Stream offline detected, poller stops
5. VOD_WAIT    Poll VOD API until final segments appear (up to 20 min)
6. MERGING     ffmpeg concat, single .mp4, black screen fills for any gaps
7. DONE        Segments deleted, .mp4 preserved
```

### Dual-track download

When KSA detects a stream that has been running for > 60s, it starts two concurrent downloads:

- **Live track** — polls the live HLS edge URL every 2s, downloads new segments as they appear
- **Backfill track** — fetches the VOD playlist, downloads all segments from stream_start to now using N parallel workers

Both write to the same `segments/` directory using identical `seg_<ISO_timestamp>.ts` filenames. Since filenames are timestamps, they sort and merge correctly regardless of which track downloaded them.

---

## Session Directory

```text
recordings/
└── {username}_{stream_id}_{date}_{time}/
    ├── .lock           (portalocker file lock, held while writing)
    ├── session.json    (stream metadata)
    ├── state.json      (poller crash-recovery state)
    ├── segments/
    │   └── seg_YYYYMMDDTHHMMSS.mmmZ.ts
    └── {session_name}.mp4
```

Session naming: `{username}_{stream_id}_{detection_date}_{detection_time}`

The stream_id is from Kick's API — same stream always resumes the same directory.

---

## Segment Naming

Filenames encode the wall-clock UTC timestamp of each segment's start:

```text
seg_20260312T053008.123Z.ts
```

This allows chronological sort by filename alone, gap detection by diffing consecutive timestamps, and resume across restarts without re-downloading.

---

## Gap Detection

`detect_gaps(segments_dir)` in `capture.py`:

1. Sorts all segments by filename timestamp
2. Computes consecutive deltas
3. Takes median delta as `typical_seg_duration`
4. Any delta > `typical_seg × 2` is a gap
5. Returns gap list with `(start_time, end_time, duration)` tuples

Used by `--info`, `--gaps`, `--status`, and `--merge` (for black screen fill).

---

## Thread Safety

| Resource | Protection |
| --- | --- |
| `session.json` | `portalocker` file lock (cross-process) |
| `_active_streams` dict | `threading.Lock` |
| Log output | `queue.Queue`, main thread only |
| Taskbar COM calls | `queue.Queue`, main thread only |
| Global backfill budget | `threading.Semaphore` |
| `on_live()` re-entry | `threading.Lock` (`_on_live_lock`) |

---

## Worker Priority System

Each backfill download job is submitted to a `PriorityQueue` as `(channel_priority, index, segment)`. Live segment downloads bypass this queue — they run in a dedicated pool of `LIVE_WORKERS=2` threads per session that backfill workers cannot consume.

A process-wide `threading.Semaphore` caps total concurrent backfill downloads across all sessions. Budget = `workers × max(2, num_channels)`.

---

## Windows Taskbar

`TaskbarProgress` wraps `ITaskbarList3` via raw ctypes COM with no `comtypes` dependency. The hwnd is resolved once at startup by finding either the classic console window or the `CASCADIA_HOSTING_WINDOW_CLASS` window for Windows Terminal.

All taskbar calls from background threads go through `logger.tb_*()` queue functions. The main loop calls `flush_taskbar_queue()` each tick to apply them on the main thread, avoiding COM thread affinity issues.

---

## Known Limitations

- Rich Live table renders with a duplicate top border when stdout is piped (test runner artifact only, no impact in direct terminal use)
- Taskbar progress only works on Windows
- Capture window flags require `#EXT-X-NET-LIVE-VIDEO-ELAPSED-SECS` in the HLS playlist
- Black screen gap fill requires ffmpeg with `libx264` and `aac` encoders
