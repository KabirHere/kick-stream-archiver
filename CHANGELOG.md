# Changelog

<!-- markdownlint-disable MD024 -->

All notable changes to KSA will be documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/) with pre-release suffixes (alpha → beta → rc → stable).

---

## [Unreleased → 1.0.0-alpha.1]

### Added

**New commands:**

- `--gaps <session>` — standalone gap report, read-only, no locks needed
- `--status` — one-shot overview of all sessions (coverage, gaps, size, status)
- `--vod <username>` — download a past VOD without needing a live stream
- `--dry-run` — preview what `--merge` or `--backfill` would do without writing anything
- `--force` — merge even when gaps are detected
- `--fill` — attempt to fill gaps from VOD before merging
- `--watchlist`/`-w` — alias for `--config`, specify watchlist path directly
- `--capture-duration HH:MM:SS` — stop capturing after N hours of stream elapsed time
- `--capture-from HH:MM:SS` — skip live segments before this stream offset
- `--capture-to HH:MM:SS` — stop capturing at this stream offset

**Gap handling:**

- `detect_gaps()` extracted as reusable function in `capture.py`
- Black screen gap fill on merge — silent black `.ts` segments generated via ffmpeg `lavfi` for exact gap duration, inserted at correct positions
- VOD expiry warning — `check_vod_expiry()` checks VOD API and age heuristic, warns when > 5 days old or already expired

**Reliability:**

- Session-level file locking via `portalocker` — prevents concurrent writes from multiple processes
- Segment health check — validates sync byte (`0x47`) and non-zero size after every download, retries once on failure
- Duplicate stream warning when two instances detect the same `stream_id`
- `_active_streams` registry tracks active captures per stream ID within a process

**Worker system:**

- Auto-detect worker count: `min(max(cpu_count × 2, 8), 32)` replaces hardcoded 8
- Priority queue for backfill: `(channel_priority, index, segment)`
- `LIVE_WORKERS = 2` reserved slots that backfill workers cannot consume
- Global backfill budget semaphore caps total concurrent downloads across all sessions
- `set_global_worker_budget()` for programmatic override

**Watchlist:**

- Mixed format support — plain strings and objects with optional `priority` field
- `normalize_channels()` canonical parser handles both formats
- `channel_names()` extracts just usernames for backward-compatible operations
- `--list` shows priority if set

**Taskbar (Windows):**

- All taskbar calls moved to main-thread queue via `logger.tb_*()` functions and `flush_taskbar_queue()`
- Eliminates COM thread affinity issues
- `tb_indeterminate()` during: stream verification, quality resolution, VOD wait, active live capture
- `tb_progress()` during: backfill download, VOD wait, ffmpeg merge
- `tb_clear()` on: false positive, stream ended, backfill complete, merge complete

### Changed

- `--workers` default changed from hardcoded `8` to `None` (auto-detected)
- `_run_backfill_download()` — `taskbar=` parameter removed, uses queue functions directly
- `merge_segments()` — new `fill_gaps=True` parameter, black screen fill on by default
- `cmd_merge()` — gap check runs before merge, shows gap table, offers `--force`/`--fill`/prompt
- `cmd_info()` — uses `detect_gaps()` instead of inline logic, shows VOD expiry warning when gaps exist
- `cmd_backfill()` — shows VOD expiry warning before downloading
- `poll_for_vod()` — taskbar shows progress through attempts
- Monitor `ChannelWatcher` — taskbar reflects verification → confirmed → ended transitions

### Fixed

- Restructured project into `ksa/` package layout
- HLS playlist parsing deduplicated into `fetch_vod_playlist()` single canonical parser
- `CaptureConfig` dataclass replaces wide constructor signature
- VOD URL cached per `stream_id` to avoid redundant API calls
- Bridge segments write to `segments/` dir (same as live, no separate bridge dir)
- Queue-based log rendering fixes Rich Live display corruption from background thread prints
- Monitor logs "Watcher started/stopped" once rather than once per watcher thread
- `test_ksa.py` — `_venv_python()` correctly resolves venv interpreter on Windows with Python install manager
- `test_ksa.py` — venv `site-packages` injected into `sys.path` for direct imports in unit tests

### Known Issues

- Rich Live table renders with a duplicate top border when stdout is piped (test runner artifact only, no impact in direct terminal use)

---

## [0.9.0] - 2026-03-12

### Added

- Dual-capture strategy: live edge + VOD backfill running concurrently
- Automatic session resume after Ctrl+C or crash via `state.json`
- `--backfill` command with `--last`, `--from`, `--to` window support
- `--merge` command with `--start`, `--end`, `--duration` trim support
- `--info` command showing coverage %, gap detection, local timezone display
- Windows taskbar progress bar via ITaskbarList3 COM (raw ctypes)
- Rich terminal UI: live status table + progress bars for backfill and merge
- Overwrite prompt before re-merging existing `.mp4`
- Phase tracking on `CaptureSession` (idle/live/ended/vod_wait/merging/done)
- Update checker via GitHub Releases API (daily cached)
- Automated test suite: 44 tests, 100% pass rate on Windows and Mac
