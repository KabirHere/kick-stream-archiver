# KSA - Kick Stream Archiver

A command-line tool for automatically archiving live streams from [Kick.com](https://kick.com). KSA monitors a watchlist of channels, captures the live stream as it happens, backfills any missed content from the VOD, and merges everything into a single `.mp4` when the stream ends.

**Designed for clippers and archivists who need 100% stream completeness.**

---

## Preview

![Live monitoring dashboard with backfill progress](docs/screenshots/dashboard.png)
*Live monitoring dashboard with backfill progress*

![Session coverage and gap report](docs/screenshots/info.png)
*Session coverage and gap report*

![Multi-session status overview](docs/screenshots/status.png)
*Multi-session status overview*

---

## Requirements

- Python 3.10+
- [FFmpeg](https://ffmpeg.org/download.html) on PATH
- Dependencies: `pip install -r requirements.txt`

> **Windows:** Use `python` instead of `python3`.

---

## Installation

```bash
git clone https://github.com/KabirHere/kick-stream-archiver.git
cd kick-stream-archiver
pip install -r requirements.txt
```

---

## Quick Start

```bash
# Add a channel and start monitoring
python3 ksa.py -a <username>
python3 ksa.py
```

KSA polls every 60 seconds. When a stream goes live, capture starts automatically. When it ends, all segments merge into a single `.mp4`.

---

## Commands

```bash
python3 ksa.py                          # monitor all channels in watchlist
python3 ksa.py -a <username>            # add channel
python3 ksa.py -r <username>            # remove channel
python3 ksa.py -l                       # list watchlist
python3 ksa.py --status                 # overview of all sessions
python3 ksa.py --info <username>        # session coverage + gap report
python3 ksa.py --gaps <username>        # gap report only (read-only)
python3 ksa.py --backfill <username>    # fill missing segments from VOD
python3 ksa.py --merge <username>       # merge segments into .mp4
python3 ksa.py --vod <username>         # download past VOD (no live needed)
```

See [docs/commands.md](docs/commands.md) for the full command reference.

---

## Configuration

`watchlist.json` is created automatically on first run:

```json
{
    "output_dir": "recordings",
    "auto_merge": true,
    "backfill": true,
    "channels": [
        "streamer1",
        {"username": "streamer2", "priority": 1}
    ]
}
```

See [docs/configuration.md](docs/configuration.md) for all options.

---

## How It Works

When KSA detects a stream that has been running for more than 60 seconds, it starts two concurrent downloads: a live track polling the HLS edge every 2s, and a backfill track downloading all missed VOD segments in parallel. Both write to the same `segments/` directory. When the stream ends, ffmpeg merges everything into a single `.mp4`. Any gaps are filled with silent black frames so the output timeline is always accurate.

See [docs/architecture.md](docs/architecture.md) for internals.

---

## Disclaimer

For personal archiving only. Respect Kick's Terms of Service and the rights of content creators.

## License

MIT — see [LICENSE](LICENSE)
