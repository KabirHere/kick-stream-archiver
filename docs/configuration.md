# KSA Configuration

## watchlist.json

Created automatically on first run in the KSA directory. Edit it directly to change global settings.

```json
{
    "output_dir": "recordings",
    "auto_merge": true,
    "backfill": true,
    "channels": [
        "asmongold",
        {"username": "clavicular", "priority": 1}
    ]
}
```

### Fields

| Key | Default | Description |
| --- | --- | --- |
| `output_dir` | `recordings` | Directory where session folders are created. Accepts absolute or relative paths. |
| `auto_merge` | `true` | Automatically merge segments into `.mp4` when the stream ends. |
| `backfill` | `true` | Automatically backfill missed content when joining a mid-stream. |
| `channels` | `[]` | List of channels to monitor. See channel format below. |

### Channel Format

Plain strings and objects can be mixed freely:

```json
"channels": [
    "asmongold",
    {"username": "clavicular"},
    {"username": "xqc", "priority": 1}
]
```

| Field | Required | Description |
| --- | --- | --- |
| `username` | Yes (if object) | Kick channel username (case-insensitive, stored lowercase) |
| `priority` | No | Integer, lower = higher priority. Omit for equal treatment. |

### Channel Priority

When multiple channels are live simultaneously, backfill workers are shared across all active sessions. Channels with lower priority numbers have their backfill jobs processed first. Live segment downloads are always highest priority regardless of channel priority and run in a dedicated worker pool.

Example:

```json
"channels": [
    {"username": "mainchannel", "priority": 1},
    {"username": "secondchannel", "priority": 2},
    "otherchannel"
]
```

---

## Using a Custom Watchlist Path

You can maintain multiple watchlists and specify which to use at runtime:

```bash
python3 ksa.py --watchlist /path/to/streamers.json
python3 ksa.py -w /path/to/sports.json
```

---

## Runtime Overrides

These flags override `watchlist.json` settings for a single run without modifying the file:

| Flag | Overrides |
| --- | --- |
| `-o /path` | `output_dir` |
| `--no-backfill` | `backfill: false` for this run |
| `--workers N` | Worker count (default: auto-detected) |
| `--quality LABEL` | Stream quality (default: best) |
| `--vod-poll-interval SEC` | Seconds between VOD availability checks after stream ends |
| `--backfill-window HH:MM:SS` | Cap auto-backfill to last N of elapsed content |
| `--capture-duration HH:MM:SS` | Stop after N hours of stream elapsed time |
| `--capture-from HH:MM:SS` | Skip segments before this stream offset |
| `--capture-to HH:MM:SS` | Stop at this stream offset |
