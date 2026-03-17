# KSA Command Reference

## Monitoring

```bash
# Start monitoring all channels in watchlist
python3 ksa.py

# Use a specific watchlist file
python3 ksa.py --watchlist /path/to/watchlist.json
python3 ksa.py -w /path/to/watchlist.json

# Override output directory for this run
python3 ksa.py -o /path/to/output

# Disable auto-backfill for this run
python3 ksa.py --no-backfill

# Cap auto-backfill to last 1 hour of elapsed content
python3 ksa.py --backfill-window 01:00:00

# Override worker count (default: auto-detected from CPU cores)
python3 ksa.py --workers 16

# Stop capturing after 6 hours of stream elapsed time
python3 ksa.py --capture-duration 06:00:00

# Only capture a specific window of the stream
python3 ksa.py --capture-from 01:00:00 --capture-to 03:00:00
python3 ksa.py --capture-to 02:00:00
```

---

## Watchlist Management

```bash
python3 ksa.py -a <username>              # add a channel
python3 ksa.py -a xqc clavicular         # add multiple at once
python3 ksa.py -r <username>              # remove a channel
python3 ksa.py -l                         # show current watchlist
```

---

## Session Overview

```bash
# Show all sessions: coverage, gaps, disk usage, status
python3 ksa.py --status
python3 ksa.py --status -o /path/to/recordings
```

---

## Session Inspection

```bash
# Show coverage, gaps, and disk usage for a session
python3 ksa.py --info clavicular
python3 ksa.py --info recordings/clavicular_100374994_20260312_053008

# Show gap report only (read-only, no locks)
python3 ksa.py --gaps clavicular
```

---

## Backfill

```bash
# Fill all missing segments from VOD
python3 ksa.py --backfill clavicular

# Fill only the last 30 minutes
python3 ksa.py --backfill clavicular --last 00:30:00

# Fill a specific time range (offsets from stream start)
python3 ksa.py --backfill clavicular --from 01:00:00 --to 02:00:00

# Preview what would be downloaded without downloading
python3 ksa.py --backfill clavicular --dry-run
```

---

## Merge

```bash
# Merge all segments into a single .mp4
python3 ksa.py --merge clavicular

# Merge with time trim (offsets from stream start)
python3 ksa.py --merge clavicular --start 01:30:00 --end 03:00:00
python3 ksa.py --merge clavicular --start 01:30:00 --duration 00:30:00

# Preview merge without writing any files
python3 ksa.py --merge clavicular --dry-run

# Merge even if gaps are detected (gaps become silent black frames)
python3 ksa.py --merge clavicular --force

# Attempt to fill gaps from VOD before merging
python3 ksa.py --merge clavicular --fill
```

---

## VOD Download

```bash
# Download the most recent VOD (no live stream needed)
python3 ksa.py --vod clavicular

# Download a specific time range from the VOD
python3 ksa.py --vod clavicular --last 00:30:00
python3 ksa.py --vod clavicular --from 01:00:00 --to 02:00:00

# Download to a specific directory
python3 ksa.py --vod clavicular -o /path/to/output
```

---

## Quality Selection

```bash
# List available stream qualities (requires a live channel)
python3 ksa.py --quality list

# Use a specific quality
python3 ksa.py --quality 720p60
python3 ksa.py --quality best    # default
python3 ksa.py --quality worst
```

---

## Session Directory Structure

```text
recordings/
└── clavicular_100374994_20260312_053008/
    ├── .lock               (file lock, held while writing)
    ├── session.json        (stream metadata)
    ├── state.json          (poller crash-recovery state)
    ├── segments/
    │   ├── seg_20260312T053008.123Z.ts
    │   └── ...
    └── clavicular_100374994_20260312_053008.mp4
```

Directory name format: `{username}_{stream_id}_{detection_date}_{detection_time}`
