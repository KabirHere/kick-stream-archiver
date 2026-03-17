#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA - Kick Stream Archiver
Monitors a watchlist of Kick channels and automatically archives every stream.

Usage:
    python ksa.py                                          # monitor and archive
    python ksa.py --no-backfill                            # skip auto-backfill for this run
    python ksa.py -o /path/to/output                       # override output directory
    python ksa.py --quality best                           # stream quality (default)
    python ksa.py --quality 720p60                         # specific quality
    python ksa.py --quality list                           # list available qualities (needs live channel)
    python ksa.py --workers 16                             # backfill download threads (default: 8)
    python ksa.py -a <kick_username>                       # add Kick channel to watchlist
    python ksa.py -r <kick_username>                       # remove Kick channel
    python ksa.py -l                                       # show watchlist
    python ksa.py --info <username>                        # show coverage and gaps
    python ksa.py --backfill <username>                    # fill missing segments from VOD
    python ksa.py --backfill <username> --last 00:30:00    # backfill only last 30 minutes
    python ksa.py --backfill <username> --from 01:00:00 --to 02:00:00
    python ksa.py --merge <username>                       # merge segments into .mp4
    python ksa.py --merge <username> --start 01:30:00 --end 03:00:00

Watchlist config (watchlist.json):
    {
        "output_dir": "recordings",
        "auto_merge": true,
        "backfill": true,
        "channels": [
            "channel1",
            "channel2"
        ]
    }

Requires:
    pip install -r requirements.txt
    ffmpeg on PATH
"""

import sys
import json
import time
import signal
import argparse
import threading
from pathlib import Path
from datetime import datetime, timezone

# Force UTF-8 output on Windows (default is cp1252 which can't encode Rich box chars)
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# --- Dependency check ---------------------------------------------------------
# Must run before importing any third-party modules so we can give a clean
# error message instead of a raw ModuleNotFoundError traceback.

def _check_dependencies():
    missing = []
    for module, package in [
        ("curl_cffi",    "curl_cffi>=0.7.0"),
        ("requests",     "requests>=2.31.0"),
        ("rich",         "rich>=13.0.0"),
        ("portalocker",  "portalocker>=2.8.0"),
    ]:
        try:
            __import__(module)
        except ImportError:
            missing.append(package)

    if not missing:
        return

    is_windows = sys.platform == "win32"
    pip        = "pip" if is_windows else "pip3"
    cmd        = f"{pip} install -r requirements.txt"

    print()
    print("  [KSA] Missing dependencies detected:")
    for pkg in missing:
        print(f"    - {pkg}")
    print()
    print(f"  Run the following command to install them:")
    print(f"    {cmd}")
    print()
    sys.exit(1)

_check_dependencies()

# --- Third-party imports (safe after dependency check) ------------------------

from rich.table import Table
from rich.panel import Panel
from rich.live import Live
from rich.progress import Progress, BarColumn, TaskProgressColumn, TimeRemainingColumn, MofNCompleteColumn, TextColumn, SpinnerColumn
from rich.console import Group as RichGroup
from rich import box

from ksa.monitor import Monitor
from ksa.capture import CaptureSession, CaptureConfig, merge_segments, _cleanup_segments
from ksa.logger import ksa_console as console, set_live, set_progress, init_file_logger, flush_log_queue, flush_taskbar_queue, set_taskbar
from ksa.version import __version__, check_for_updates
from ksa.taskbar import TaskbarProgress
_tb = TaskbarProgress()  # single instance, hwnd resolved once at startup
set_taskbar(_tb)         # register for queue-based main-thread flushing


# --- Config -------------------------------------------------------------------

DEFAULT_CONFIG = Path(__file__).parent / "watchlist.json"

DEFAULT_WATCHLIST = {
    "output_dir": "recordings",
    "channels":   [],
}


# --- Watchlist Normalization --------------------------------------------------

def normalize_channels(raw: list) -> list[dict]:
    """
    Accepts mixed watchlist entries — plain strings or objects — and
    returns a uniform list of dicts with 'username' and optional 'priority'.

    Both formats are valid and can be mixed:
        "streamer1"
        {"username": "streamer1"}
        {"username": "streamer1", "priority": 1}
    """
    result = []
    for entry in raw:
        if isinstance(entry, str):
            result.append({"username": entry.lower().strip(), "priority": None})
        elif isinstance(entry, dict) and "username" in entry:
            result.append({
                "username": entry["username"].lower().strip(),
                "priority": entry.get("priority", None),
            })
    return result


def channel_names(config: dict) -> list[str]:
    """Returns just the username strings from a config's channels list."""
    return [e["username"] for e in normalize_channels(config.get("channels", []))]


# --- Config Helpers -----------------------------------------------------------

def load_config(config_path: Path) -> dict:
    if not config_path.exists():
        print(f"[KSA] No config found at {config_path}")
        print("[KSA] Creating default watchlist.json...")
        save_config(DEFAULT_WATCHLIST, config_path)
        return dict(DEFAULT_WATCHLIST)
    with open(config_path) as f:
        return json.load(f)


def save_config(config: dict, config_path: Path):
    with open(config_path, "w") as f:
        json.dump(config, f, indent=2)


def resolve_session(arg: str, config_path: Path) -> Path:
    """
    Resolves a --info / --backfill / --merge argument to a session directory Path.
    Accepts either:
      - A full path to an existing session directory, or
      - A Kick username - finds the most recent session for that user in output_dir
    Exits with an error message if nothing is found.
    """
    p = Path(arg)
    if p.exists() and p.is_dir():
        return p.resolve()

    # Treat as username - find latest matching session in output_dir
    username = arg.lower().strip()
    config   = load_config(config_path)
    output_dir = Path(config.get("output_dir", "recordings"))
    if not output_dir.is_absolute():
        output_dir = Path(__file__).parent / output_dir

    if not output_dir.exists():
        print(f"[KSA] Output directory not found: {output_dir}")
        sys.exit(1)

    # Session dirs are named: {username}_{stream_id}_{date}_{time}
    matches = sorted(
        [d for d in output_dir.iterdir()
         if d.is_dir() and d.name.startswith(f"{username}_")],
        key=lambda d: d.name,
        reverse=True,  # most recent first (lexicographic sort works with our naming)
    )

    if not matches:
        print(f"[KSA] No sessions found for '{username}' in {output_dir}")
        print(f"[KSA] Tip: pass the full session path if it's in a different directory.")
        sys.exit(1)

    if len(matches) > 1:
        print(f"[KSA] Multiple sessions found for '{username}' - using most recent:")
        for m in matches[:5]:
            print(f"        {m.name}")
        if len(matches) > 5:
            print(f"        ... and {len(matches) - 5} more")

    return matches[0].resolve()


def cmd_add(username: str, config_path: Path):
    config   = load_config(config_path)
    username = username.lower().strip()

    # Validate format before touching the network — Kick usernames are
    # alphanumeric + underscores, 3-25 chars.
    import re as _re
    if not _re.fullmatch(r"[a-z0-9_]{1,25}", username):
        print(f"[KSA] Invalid username '{username}'. "
              f"Kick usernames may only contain letters, numbers, and underscores (max 25 chars).")
        return

    if username in channel_names(config):
        print(f"[KSA] '{username}' is already in the watchlist.")
        return

    # Validate username exists on Kick
    print(f"[KSA] Checking '{username}' on Kick...")
    try:
        from ksa.monitor import api_get
        data, error = api_get(username)
        if error or not data:
            print(f"[KSA] Could not verify '{username}' - channel may not exist or Kick is unreachable.")
            answer = input("[KSA] Add anyway? [y/N] ").strip().lower()
            if answer != "y":
                return
    except Exception as e:
        print(f"[KSA] Validation failed: {e}")
        answer = input("[KSA] Add anyway? [y/N] ").strip().lower()
        if answer != "y":
            return

    config["channels"].append(username)
    save_config(config, config_path)
    print(f"[KSA] Added '{username}' to watchlist.")


def cmd_remove(username: str, config_path: Path):
    import re as _re
    config   = load_config(config_path)
    username = username.lower().strip()

    # Silently skip tokens that aren't valid Kick usernames (e.g. shell comment
    # tokens like "#", "this", "is", "a", "comment" that argparse nargs='+' eats
    # when the user writes:  python ksa.py -r channel  # inline comment
    if not _re.fullmatch(r"[a-z0-9_]{1,25}", username):
        return

    if username not in channel_names(config):
        print(f"[KSA] '{username}' is not in the watchlist.")
        return
    # Remove matching entry regardless of format (string or object)
    config["channels"] = [
        e for e in config["channels"]
        if (e if isinstance(e, str) else e.get("username", "")).lower().strip() != username
    ]
    save_config(config, config_path)
    print(f"[KSA] Removed '{username}' from watchlist.")


def cmd_list(config_path: Path):
    config   = load_config(config_path)
    channels = normalize_channels(config.get("channels", []))
    print(f"\n[KSA] Watchlist ({config_path})")
    print(f"  Output dir : {config['output_dir']}")
    if not channels:
        print("  Channels   : (empty)")
    else:
        for i, ch in enumerate(channels, 1):
            pri = f"  [priority {ch['priority']}]" if ch['priority'] is not None else ""
            print(f"  {i:>3}. {ch['username']}{pri}")
    print()


# --- Main ---------------------------------------------------------------------

def make_status_table(sessions: dict, channels: list) -> Table:
    """Builds the live status table shown while monitoring."""
    now = datetime.now(timezone.utc)

    table = Table(
        box=box.ROUNDED,
        show_header=True,
        header_style="bold cyan",
        expand=True,
    )
    table.add_column("Channel",   style="bold white", min_width=14)
    table.add_column("Status",    min_width=8)
    table.add_column("Elapsed",   min_width=9)
    table.add_column("Segs",      min_width=6)
    table.add_column("Size",      min_width=9)
    table.add_column("Speed",     min_width=9)
    table.add_column("Backfill",  min_width=10)

    for username in channels:
        session = sessions.get(username)
        poller  = session._poller if session else None

        phase = getattr(session, "_phase", "idle") if session else "idle"

        if poller and poller._running:
            status   = "[bold green]* LIVE[/]"
            elapsed  = _fmt_elapsed(session)
            segs     = str(poller.segment_count)
            size     = _fmt_bytes(poller.bytes_downloaded)
            spd      = f"[cyan]{poller.last_speed_mbps:.1f} MB/s[/]" if poller.last_speed_mbps > 0 else "[dim]-[/]"
            backfill = _backfill_status(session)
        elif phase == "ended":
            status   = "[dim yellow]~ ENDED[/]"
            elapsed  = _fmt_elapsed(session)
            segs     = str(poller.segment_count) if poller else "-"
            size     = _fmt_bytes(poller.bytes_downloaded) if poller else "-"
            spd      = "[dim]-[/]"
            backfill = _backfill_status(session)
        elif phase == "vod_wait":
            status   = "[cyan]~ VOD WAIT[/]"
            elapsed  = _fmt_elapsed(session)
            segs     = str(poller.segment_count) if poller else "-"
            size     = _fmt_bytes(poller.bytes_downloaded) if poller else "-"
            spd      = "[dim]-[/]"
            backfill = _backfill_status(session)
        elif phase == "merging":
            status   = "[cyan]~ MERGING[/]"
            elapsed  = _fmt_elapsed(session)
            segs     = str(poller.segment_count) if poller else "-"
            size     = _fmt_bytes(poller.bytes_downloaded) if poller else "-"
            spd      = "[dim]-[/]"
            backfill = "[dim]-[/]"
        elif phase == "done":
            status   = "[bold green]v DONE[/]"
            elapsed  = _fmt_elapsed(session)
            segs     = str(poller.segment_count) if poller else "-"
            size     = _fmt_bytes(poller.bytes_downloaded) if poller else "-"
            spd      = "[dim]-[/]"
            backfill = "[dim green]complete[/]"
        elif session and session._stop_event.is_set():
            status   = "[dim red]_ STOPPED[/]"
            elapsed  = "-"
            segs     = "-"
            size     = "-"
            spd      = "-"
            backfill = "-"
        else:
            status   = "[dim yellow]o WAITING[/]"
            elapsed  = "-"
            segs     = "-"
            size     = "-"
            spd      = "-"
            backfill = "-"

        table.add_row(username, status, elapsed, segs, size, spd, backfill)

    return table

def _fmt_elapsed(session) -> str:
    try:
        sd = getattr(session, "_current_session_dir", None)
        if not sd:
            return "-"
        sj = sd / "session.json"
        if sj.exists():
            with open(sj) as f:
                meta = json.load(f)
            start = meta.get("start_time")
            if start:
                dt      = datetime.fromisoformat(start)
                elapsed = int((datetime.now(timezone.utc) - dt).total_seconds())
                h, r    = divmod(elapsed, 3600)
                m, s    = divmod(r, 60)
                return f"{h:02d}:{m:02d}:{s:02d}"
    except Exception:
        pass
    return "-"


def _fmt_bytes(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _backfill_status(session) -> str:
    import threading as _threading
    for t in _threading.enumerate():
        if t.name.startswith(f"backfill-{session.username}") and t.is_alive():
            return "[cyan]\u2193 running[/]"
    if not session.backfill:
        return "[dim]disabled[/]"
    return "[dim green]done / n/a[/]"


def make_progress() -> Progress:
    """Creates a shared Rich Progress instance for backfill/merge/VOD wait."""
    return Progress(
        TextColumn("{task.description}"),
        BarColumn(bar_width=24),
        TaskProgressColumn(),
        TimeRemainingColumn(),
        console=console,
        transient=False,
    )


def make_info_footer(output_dir: Path, quality: str, workers: int,
                     do_backfill: bool, auto_merge: bool,
                     vod_poll_interval: int) -> "RichGroup":
    """Info panel + version line pinned at bottom of live dashboard."""
    from rich.table import Table as RichTable
    from rich.text import Text
    from rich.console import Group as _G
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")

    bf  = "[green]on[/]"  if do_backfill else "[yellow]off[/]"
    am  = "[green]on[/]"  if auto_merge  else "[yellow]off[/]"

    row1 = RichTable.grid(padding=(0, 3))
    row1.add_column(); row1.add_column(); row1.add_column()
    row1.add_column(); row1.add_column()
    row1.add_row(
        f"[dim]Quality:[/] [cyan]{quality}[/]",
        f"[dim]Workers:[/] [cyan]{workers}[/]",
        f"[dim]VOD poll:[/] [cyan]{vod_poll_interval}s[/]",
        f"[dim]Backfill:[/] {bf}",
        f"[dim]Auto-merge:[/] {am}",
    )

    panel = Panel(
        _G(
            f"[dim]Output:[/] [white]{output_dir.resolve()}[/]",
            row1,
        ),
        border_style="dim",
        padding=(0, 1),
    )

    version_line = Text(
        f"KSA v{__version__}  ·  {now}",
        style="dim",
        justify="center",
    )

    return _G(panel, version_line)


def run(config_path: Path, no_backfill: bool = False,
        output_dir_override: Path | None = None,
        backfill_window: str | None = None,
        quality: str = "best",
        workers: int | None = None,
        vod_poll_interval: int = 10,
        capture_duration: int | None = None,
        capture_from: int | None = None,
        capture_to: int | None = None):
    from ksa.capture import _default_workers, set_global_worker_budget
    config = load_config(config_path)

    channel_entries = normalize_channels(config.get("channels", []))
    channels        = [e["username"] for e in channel_entries]
    output_dir      = Path(output_dir_override) if output_dir_override else Path(config.get("output_dir", "recordings"))
    auto_merge      = config.get("auto_merge", True)
    do_backfill     = config.get("backfill", True) and not no_backfill
    effective_workers = workers if workers is not None else _default_workers()

    # Set global backfill budget — total concurrent downloads across all sessions.
    # Budget = workers * max(2, num_channels) so each channel gets a fair share.
    set_global_worker_budget(effective_workers * max(2, len(channels)))

    if not channels:
        console.print("[yellow]Watchlist is empty.[/]")
        console.print(f"[dim]Add channels with:[/]  python ksa.py --add <username>")
        sys.exit(0)

    output_dir.mkdir(parents=True, exist_ok=True)

    init_file_logger(output_dir / 'ksa.log')

    # Version + update check
    console.print(Panel(
        f"[bold cyan]KSA - Kick Stream Archiver[/]  [dim]v{__version__}[/]\n"
        f"[dim]Watching :[/] {', '.join(channels)}\n"
        f"[dim]Output   :[/] {output_dir.resolve()}\n"
        f"[dim]Quality  :[/] [cyan]{quality}[/]"
        f"  [dim]Backfill:[/] {'[green]enabled[/]' if do_backfill else '[yellow]disabled[/]'}"
        f"  [dim]Workers:[/] [cyan]{effective_workers}[/]  [dim]VOD poll:[/] [cyan]{vod_poll_interval}s[/]"
        f"  [dim]Auto-merge:[/] {'[green]yes[/]' if auto_merge else '[yellow]no[/]'}",
        title="[bold]Starting[/]",
        border_style="cyan",
    ))

    update_available, latest = check_for_updates(cache_dir=output_dir)
    if update_available:
        console.print(f"[yellow]_  Update available: v{latest}[/]  "
                      f"[dim](you have v{__version__})[/]\n")

    monitor  = Monitor()
    sessions = {}

    for entry in channel_entries:
        uname = entry["username"]
        cfg   = CaptureConfig(
            auto_merge        = auto_merge,
            backfill          = do_backfill,
            backfill_window   = backfill_window,
            quality           = quality,
            workers           = effective_workers,
            vod_poll_interval = vod_poll_interval,
            priority          = entry["priority"],
            capture_duration  = capture_duration,
            capture_from      = capture_from,
            capture_to        = capture_to,
        )
        session = CaptureSession(uname, output_dir, config=cfg)
        sessions[uname] = session
        monitor.add(
            uname,
            on_live    = session.on_live,
            on_offline = session.on_offline,
            quality    = quality,
        )

    _shutdown = threading.Event()

    def handle_exit(sig, frame):
        _shutdown.set()

    signal.signal(signal.SIGINT, handle_exit)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, handle_exit)

    progress = make_progress()
    set_progress(progress)

    def make_group():
        footer = make_info_footer(output_dir, quality, effective_workers, do_backfill,
                                  auto_merge, vod_poll_interval)
        return RichGroup(
            make_status_table(sessions, channels),
            progress,
            footer,
        )

    from rich.text import Text as _Text
    live = Live(
        _Text(""),
        refresh_per_second=4,
        console=console,
        transient=False,
        vertical_overflow="visible",
        auto_refresh=False,
    )
    live.start()
    set_live(live)
    with live._lock:
        live.update(make_group(), refresh=True)

    monitor.start()
    try:
        while not _shutdown.is_set():
            with live._lock:
                flush_log_queue()
                flush_taskbar_queue()
                live.update(make_group(), refresh=True)
            time.sleep(1)
    finally:
        with live._lock:
            flush_log_queue()
            flush_taskbar_queue()
            live.update(make_group(), refresh=True)
        set_live(None)
        live.stop()

    set_progress(None)

    # Clean shutdown after Live context exits
    console.print("\n[yellow]Shutting down - stopping all watchers...[/]")
    monitor.stop()
    for sess in sessions.values():
        sess.stop()

    for sess in sessions.values():
        t = getattr(sess, "_poller_thread", None)
        if t and t.is_alive():
            t.join(timeout=10)

    console.print("[dim]Done.[/]")


def cmd_backfill(session_dir: Path, bf_from: str | None = None,
                 bf_to: str | None = None, bf_last: str | None = None,
                 dry_run: bool = False):
    """Fills missing segments in a session directory from the VOD."""
    from ksa.capture import CaptureSession, parse_hhmmss, fetch_vod_playlist, \
                            get_vod_best_url, _cffi_session, VOD_API_URL

    session_dir = session_dir.resolve()
    if not session_dir.exists():
        print(f"[KSA] Directory not found: {session_dir}")
        sys.exit(1)

    session_json = session_dir / "session.json"
    if not session_json.exists():
        print(f"[KSA] No session.json found - cannot determine stream metadata.")
        sys.exit(1)

    import json
    with open(session_json) as f:
        meta = json.load(f)

    username   = meta.get("username") or session_dir.name.split("_")[0]
    output_dir = session_dir.parent

    # Validate window args
    if bf_last and (bf_from or bf_to):
        print("[KSA] --last cannot be combined with --from/--to.")
        sys.exit(1)

    window_from_sec = parse_hhmmss(bf_from) if bf_from else None
    window_to_sec   = parse_hhmmss(bf_to)   if bf_to   else None
    window_last_sec = parse_hhmmss(bf_last)  if bf_last else None

    if window_from_sec is not None or window_to_sec is not None or window_last_sec is not None:
        if window_last_sec:
            print(f"[KSA] Backfill window: last {bf_last}")
        else:
            f = bf_from or "00:00:00"
            t = bf_to   or "end"
            print(f"[KSA] Backfill window: {f} -> {t}")

    if dry_run:
        from ksa.capture import _cffi_session, VOD_API_URL, get_vod_best_url, \
                                fetch_vod_playlist
        from datetime import timedelta
        stream_id  = meta.get("stream_id")
        start_time = meta.get("start_time")
        console.print(f"\n[dim]--- DRY RUN (no downloads will occur) ---[/]")
        console.print(f"  Session   : [white]{session_dir.name}[/]")
        console.print(f"  Username  : [white]{username}[/]")
        console.print(f"  Stream ID : [white]{stream_id}[/]")
        if window_last_sec:
            console.print(f"  Window    : last {bf_last}")
        elif window_from_sec or window_to_sec:
            console.print(f"  Window    : {bf_from or '00:00:00'} → {bf_to or 'end'}")
        else:
            console.print(f"  Window    : full VOD")
        # Try to resolve segment count from VOD
        try:
            resp = _cffi_session.get(
                VOD_API_URL.format(username=username),
                impersonate="chrome", timeout=10,
            )
            if resp.status_code == 200:
                for v in resp.json():
                    if v.get("id") == stream_id:
                        vod_url = get_vod_best_url(v)
                        if vod_url:
                            import requests as _req
                            http = _req.Session()
                            all_segs = fetch_vod_playlist(vod_url, http)
                            on_disk  = sum(
                                1 for pdt, _ in all_segs
                                if (session_dir / "segments" /
                                    (f"seg_{pdt.strftime('%Y%m%dT%H%M%S')}"
                                     f".{pdt.microsecond//1000:03d}Z.ts")).exists()
                            )
                            console.print(f"  VOD segs  : [white]{len(all_segs)}[/]  "
                                          f"[dim]({on_disk} already on disk, "
                                          f"{len(all_segs)-on_disk} would download)[/]")
                        break
        except Exception as e:
            console.print(f"  [dim]VOD check skipped: {e}[/]")
        console.print(f"[dim]--- End dry run ---[/]\n")
        return

    init_file_logger(output_dir / 'ksa.log')

    # VOD expiry check before starting download
    stream_id  = meta.get("stream_id")
    started_at = meta.get("start_time")
    if stream_id:
        from ksa.capture import check_vod_expiry
        expiry = check_vod_expiry(username, stream_id, started_at)
        if expiry["status"] == "expired":
            console.print(f"[bold red][KSA] ⚠ VOD EXPIRED:[/] {expiry['message']}")
            console.print(f"[dim]Attempting backfill anyway — segments already on disk will be preserved.[/]")
        elif expiry["status"] == "expiring_soon":
            console.print(f"[yellow][KSA] ⚠ VOD expiring soon:[/] {expiry['message']}")

    session  = CaptureSession(username, output_dir)
    progress = make_progress()
    set_progress(progress)

    with progress:
        success = session.manual_backfill(
            session_dir,
            window_from_sec = window_from_sec,
            window_to_sec   = window_to_sec,
            window_last_sec = window_last_sec,
        )

    set_progress(None)

    if success:
        console.print(f"\n[KSA] Backfill complete.")
        answer = input("[KSA] Merge all segments now? [y/N] ").strip().lower()
        if answer == "y":
            from ksa.capture import merge_segments, _cleanup_segments, parse_hhmmss
            output_name = f"{session_dir.name}.mp4"
            output_path = session_dir / output_name
            progress2 = make_progress()
            set_progress(progress2)
            with progress2:
                ok = merge_segments(
                    live_segments_dir = session_dir / "segments",
                    output_path       = output_path,
                    username          = username,
                )
            set_progress(None)
            if ok:
                console.print(f"[KSA] [OK] Merge complete: {output_path}")
                answer2 = input("[KSA] Delete raw segments? [y/N] ").strip().lower()
                if answer2 == "y":
                    _cleanup_segments(session_dir, username)
    else:
        console.print(f"[KSA] [FAIL] Backfill failed.")
        sys.exit(1)


def cmd_info(session_dir: Path):
    """Shows coverage, gaps and missing duration for a session directory."""
    from ksa.capture import detect_gaps

    session_dir = session_dir.resolve()
    if not session_dir.exists():
        print(f"[KSA] Directory not found: {session_dir}")
        sys.exit(1)

    segments_dir = session_dir / "segments"
    info = detect_gaps(segments_dir)

    if not info:
        print(f"[KSA] No segments found in {segments_dir}")
        sys.exit(1)

    def fmt(secs: float) -> str:
        s = int(secs)
        return f"{s//3600:02d}:{(s%3600)//60:02d}:{s%60:02d}"

    def fmt_hms(secs: float) -> str:
        s = int(secs)
        h, rem = divmod(s, 3600)
        m, s   = divmod(rem, 60)
        if h > 0:   return f"{h}h {m:02d}m {s:02d}s"
        elif m > 0: return f"{m}m {s:02d}s"
        else:       return f"{s}s"

    def fmt_dt(dt: datetime) -> str:
        local      = dt.astimezone()
        offset     = local.strftime("%z")
        offset_fmt = f"{offset[:3]}:{offset[3:]}"
        return local.strftime(f"%Y-%m-%d %H:%M:%S ({offset_fmt})")

    from rich.console import Console
    from rich.table import Table
    from rich import box as rbox

    con      = Console(highlight=False)
    pct      = info["pct"]
    size_gb  = info["total_bytes"] / 1024 / 1024 / 1024
    gaps     = info["gaps"]
    first    = info["first_time"]

    if pct >= 99.9:   cov_color, cov_icon = "bold green", "[OK]"
    elif pct >= 80:   cov_color, cov_icon = "yellow",     "[PARTIAL]"
    else:             cov_color, cov_icon = "bold red",   "[INCOMPLETE]"

    con.print()
    con.rule(f"[bold cyan]Session Info[/]")
    con.print(f"  [dim]Session  :[/] [bold white]{session_dir.name}[/]")
    con.print(f"  [dim]Segments :[/] [white]{len(info['files'])} files[/]  [dim]({size_gb:.2f} GB on disk)[/]")
    con.rule(style="dim")
    con.print(f"  [dim]Start    :[/] [white]{fmt_dt(info['first_time'])}[/]")
    con.print(f"  [dim]End      :[/] [white]{fmt_dt(info['last_time'])}[/]")
    con.print(f"  [dim]Span     :[/] [white]{fmt(info['total_span'])}[/]")
    con.rule(style="dim")
    con.print(f"  [dim]Available:[/] [{cov_color}]{fmt(info['available_sec'])}  ({pct:.1f}%)  {cov_icon}[/]")
    if info["missing_sec"] > 0:
        con.print(f"  [dim]Missing  :[/] [red]{fmt(info['missing_sec'])}  ({100-pct:.1f}%)[/]")
    else:
        con.print(f"  [dim]Missing  :[/] [green]none[/]")

    if gaps:
        con.rule(style="dim")
        con.print(f"  [yellow]Gaps ({len(gaps)}):[/]")
        gap_table = Table(box=rbox.SIMPLE, show_header=True,
                          header_style="dim", padding=(0, 2))
        gap_table.add_column("#",         style="dim",         width=4)
        gap_table.add_column("Gap Start", style="white",       min_width=12)
        gap_table.add_column("Gap End",   style="white",       min_width=12)
        gap_table.add_column("Duration",  style="bold yellow", min_width=10)
        for i, (gap_start, gap_end, gap_dur) in enumerate(gaps, 1):
            start_off = (gap_start - first).total_seconds()
            end_off   = start_off + gap_dur
            gap_table.add_row(str(i), fmt_hms(start_off), fmt_hms(end_off), fmt_hms(gap_dur))
        con.print(gap_table)
        con.print(f"  [dim]Tip: run[/] [cyan]ksa.py --backfill {session_dir.name}[/] [dim]to fill gaps[/]")

        # VOD expiry check — only when there are gaps worth filling
        session_json = session_dir / "session.json"
        if session_json.exists():
            try:
                import json as _json
                from ksa.capture import check_vod_expiry
                meta       = _json.loads(session_json.read_text())
                stream_id  = meta.get("stream_id")
                started_at = meta.get("start_time")
                username_  = meta.get("username") or session_dir.name.split("_")[0]
                if stream_id:
                    expiry = check_vod_expiry(username_, stream_id, started_at)
                    if expiry["status"] == "expired":
                        con.print(f"  [bold red]⚠ VOD EXPIRED:[/] {expiry['message']}")
                    elif expiry["status"] == "expiring_soon":
                        con.print(f"  [yellow]⚠ VOD expiring:[/] {expiry['message']}")
            except Exception:
                pass
    else:
        con.rule(style="dim")

    con.rule(style="dim cyan")
    con.print()


def cmd_gaps(session_dir: Path):
    """Standalone gap report — read-only, no locks needed."""
    cmd_info(session_dir)


def cmd_merge(session_dir: Path, start: str | None, end: str | None,
              duration: str | None, force: bool = False, fill: bool = False,
              dry_run: bool = False):
    """Manually merges segments in a session directory into a .mp4."""
    from ksa.capture import parse_hhmmss, detect_gaps

    session_dir = session_dir.resolve()

    if not session_dir.exists():
        print(f"[KSA] Directory not found: {session_dir}")
        sys.exit(1)

    segments_dir = session_dir / "segments"
    if not segments_dir.exists() or not any(segments_dir.glob("seg_*.ts")):
        print(f"[KSA] No segments found in {segments_dir}")
        sys.exit(1)

    # Parse trim arguments
    start_sec = parse_hhmmss(start)    if start    else None
    end_sec   = parse_hhmmss(end)      if end      else None
    dur_sec   = parse_hhmmss(duration) if duration else None
    if dur_sec is not None:
        end_sec = (start_sec or 0) + dur_sec

    if dry_run:
        from ksa.capture import segments_in_range
        info     = detect_gaps(segments_dir)
        files    = segments_in_range(segments_dir, start_sec, end_sec)
        size     = sum(f.stat().st_size for f in files) / 1024 / 1024 / 1024

        def fmt(s): return f"{int(s)//3600:02d}:{(int(s)%3600)//60:02d}:{int(s)%60:02d}"

        if start_sec is not None or end_sec is not None:
            s = start or "00:00:00"
            e = end or (f"+{duration}" if duration else "end")
            out_name = f"{session_dir.name}_{s.replace(':','')}_{e.replace(':','')}.mp4"
        else:
            out_name = f"{session_dir.name}.mp4"

        console.print(f"\n[dim]--- DRY RUN (no files will be written) ---[/]")
        console.print(f"  Session   : [white]{session_dir.name}[/]")
        console.print(f"  Output    : [white]{out_name}[/]")
        console.print(f"  Segments  : [white]{len(files)}[/]  [dim]({size:.2f} GB input)[/]")
        if start_sec or end_sec:
            console.print(f"  Trim      : {start or '00:00:00'} → {end or 'end'}")
        if info and info["gaps"]:
            console.print(f"  [yellow]Gaps      : {len(info['gaps'])} gap(s) — "
                          f"{fmt(info['missing_sec'])} missing ({100-info['pct']:.1f}%)[/]")
            console.print(f"  Fill      : {'yes (black screen)' if not force else 'no (--force)'}")
        else:
            console.print(f"  Gaps      : [green]none[/]")
        console.print(f"[dim]--- End dry run ---[/]\n")
        return

    # Gap check before merging
    if not force:
        info = detect_gaps(segments_dir)
        if info and info["gaps"]:
            gaps     = info["gaps"]
            missing  = info["missing_sec"]
            pct      = info["pct"]
            def fmt(s): return f"{int(s)//3600:02d}:{(int(s)%3600)//60:02d}:{int(s)%60:02d}"
            console.print(f"\n[yellow][KSA] WARNING: {len(gaps)} gap(s) detected — {fmt(missing)} missing ({100-pct:.1f}%)[/]")
            for i, (gs, ge, gd) in enumerate(gaps, 1):
                first = info["first_time"]
                s_off = (gs - first).total_seconds()
                e_off = s_off + gd
                console.print(f"  [dim]{i}.[/] [white]{fmt(s_off)}[/] → [white]{fmt(e_off)}[/]  [yellow]({fmt(gd)} missing)[/]")
            console.print()
            if fill:
                console.print("[cyan][KSA] Attempting to fill gaps from VOD before merging...[/]")
                username = session_dir.name.split("_")[0]
                session_json = session_dir / "session.json"
                if session_json.exists():
                    import json as _json
                    meta = _json.loads(session_json.read_text())
                    from ksa.capture import CaptureSession, CaptureConfig
                    cfg  = CaptureConfig()
                    sess = CaptureSession(username, session_dir.parent, config=cfg)
                    prog = make_progress()
                    set_progress(prog)
                    with prog:
                        sess.manual_backfill(session_dir)
                    set_progress(None)
                else:
                    console.print("[yellow][KSA] No session.json found — cannot auto-fill. Proceeding anyway.[/]")
            else:
                console.print("[dim]Options: --force to merge anyway, --fill to attempt backfill first[/]")
                answer = input("[KSA] Merge anyway? [y/N] ").strip().lower()
                if answer != "y":
                    console.print("[dim]Cancelled.[/]")
                    return

    # Parse trim arguments (already done above for dry-run, reuse here)

    # Build output filename - include trim info if trimming
    if start_sec is not None or end_sec is not None:
        s = start or "0"
        e = end or (f"+{duration}" if duration else "end")
        output_name = f"{session_dir.name}_{s.replace(':','')}_{e.replace(':','')}.mp4"
    else:
        output_name = f"{session_dir.name}.mp4"

    output_path = session_dir / output_name
    username    = session_dir.name.split("_")[0]

    console.print(f"[KSA] Merging {session_dir.name} -> {output_name}")
    if start_sec or end_sec:
        console.print(f"[KSA] Trim: {start or '00:00:00'} -> {end or 'end'}")

    # Check if output already exists
    if output_path.exists():
        console.print(f"[yellow][KSA] Output already exists: {output_path.name}[/]")
        answer = input("[KSA] Overwrite? [y/N] ").strip().lower()
        if answer != "y":
            console.print("[dim]Cancelled.[/]")
            return

    progress = make_progress()
    set_progress(progress)
    with progress:
        success = merge_segments(
            live_segments_dir = segments_dir,
            output_path       = output_path,
            username          = username,
            start_sec         = start_sec,
            end_sec           = end_sec,
        )
    set_progress(None)

    # Clear taskbar on main thread (safe - no COM cross-thread issues)
    _tb.clear()

    if success:
        console.print(f"[KSA] [OK] Merge complete: {output_path}")
        if start_sec is None and end_sec is None:
            answer = input("[KSA] Delete raw segments? [y/N] ").strip().lower()
            if answer == "y":
                _cleanup_segments(session_dir, username)
    else:
        console.print(f"[KSA] [FAIL] Merge failed.")
        sys.exit(1)


def cmd_status(config_path: Path, output_dir_override: Path | None = None):
    """One-shot read-only overview of all sessions in the output directory."""
    from ksa.capture import detect_gaps
    from rich.console import Console as _Console
    from rich.table import Table as _Table
    from rich import box as _box

    config     = load_config(config_path)
    output_dir = Path(output_dir_override) if output_dir_override \
                 else Path(config.get("output_dir", "recordings"))
    if not output_dir.is_absolute():
        output_dir = Path(__file__).parent / output_dir

    if not output_dir.exists():
        print(f"[KSA] Output directory not found: {output_dir}")
        sys.exit(1)

    # Find all session directories (have session.json or segments/)
    sessions = sorted(
        [d for d in output_dir.iterdir()
         if d.is_dir() and ((d / "session.json").exists() or (d / "segments").exists())],
        key=lambda d: d.name,
        reverse=True,
    )

    if not sessions:
        print(f"[KSA] No sessions found in {output_dir}")
        sys.exit(0)

    con = _Console(highlight=False)
    con.print()
    con.rule(f"[bold cyan]KSA Status[/]  [dim]{output_dir}[/]")

    table = _Table(
        box=_box.ROUNDED,
        show_header=True,
        header_style="bold cyan",
        expand=True,
    )
    table.add_column("Session",   style="bold white",  min_width=20)
    table.add_column("Segments",  min_width=8,  justify="right")
    table.add_column("Size",      min_width=8,  justify="right")
    table.add_column("Span",      min_width=10)
    table.add_column("Coverage",  min_width=10)
    table.add_column("Gaps",      min_width=5,  justify="right")
    table.add_column("Status",    min_width=10)

    def fmt(secs: float) -> str:
        s = int(secs)
        return f"{s//3600:02d}:{(s%3600)//60:02d}:{s%60:02d}"

    for sd in sessions:
        segments_dir = sd / "segments"
        info = detect_gaps(segments_dir) if segments_dir.exists() else None

        # Determine status from session.json if available
        phase = "unknown"
        session_json = sd / "session.json"
        if session_json.exists():
            try:
                import json as _json
                meta  = _json.loads(session_json.read_text())
                phase = meta.get("source", "captured")
            except Exception:
                pass
        if (sd / f"{sd.name}.mp4").exists() or list(sd.glob("*.mp4")):
            phase = "merged"
        elif not segments_dir.exists() or not any(segments_dir.glob("seg_*.ts")):
            phase = "empty"

        if info:
            segs     = str(len(info["files"]))
            size     = f"{info['total_bytes']/1024/1024/1024:.2f} GB"
            span     = fmt(info["total_span"])
            pct      = info["pct"]
            gaps     = str(len(info["gaps"]))
            if pct >= 99.9:   cov = f"[green]{pct:.1f}%[/]"
            elif pct >= 80:   cov = f"[yellow]{pct:.1f}%[/]"
            else:             cov = f"[red]{pct:.1f}%[/]"
            gaps_col = f"[red]{gaps}[/]" if int(gaps) > 0 else "[green]0[/]"
        else:
            segs = gaps_col = span = "-"
            size = "-"
            cov  = "[dim]-[/]"

        if phase == "merged":      status = "[green]merged[/]"
        elif phase == "empty":     status = "[dim]empty[/]"
        elif phase == "vod":       status = "[cyan]vod[/]"
        else:                      status = "[dim]captured[/]"

        # Quick age-based expiry flag (no network call in status)
        if info and phase not in ("merged", "empty"):
            try:
                import json as _json
                if session_json.exists():
                    m = _json.loads(session_json.read_text())
                    from ksa.capture import check_vod_expiry
                    exp = check_vod_expiry.__wrapped__ if hasattr(check_vod_expiry, '__wrapped__') else None
                    # Age-only check via started_at
                    started = m.get("start_time")
                    if started:
                        from datetime import datetime, timezone
                        start_dt = datetime.fromisoformat(started)
                        if start_dt.tzinfo is None:
                            start_dt = start_dt.replace(tzinfo=timezone.utc)
                        days = (datetime.now(timezone.utc) - start_dt).total_seconds() / 86400
                        if days > 6:
                            status = "[bold red]VOD expired?[/]"
                        elif days > 5:
                            status = "[yellow]VOD expiring[/]"
            except Exception:
                pass

        table.add_row(sd.name[:40], segs, size, span, cov, gaps_col, status)

    con.print(table)
    con.print(f"  [dim]{len(sessions)} session(s) total[/]")
    con.print()


def cmd_list_qualities(config_path: Path):
    """
    Probes the first live channel in the watchlist and prints available quality variants.
    Usage: python ksa.py --quality list
    """
    from ksa.monitor import api_get, list_qualities

    config   = load_config(config_path)
    channels = channel_names(config)

    if not channels:
        print("[KSA] Watchlist is empty - add a channel first.")
        sys.exit(1)

    found_any = False
    for username in channels:
        data, error = api_get(username)
        if error or not data:
            print(f"[KSA] [{username}] API error: {error}")
            continue

        playback_url = data.get("playback_url")
        if not playback_url:
            print(f"[KSA] [{username}] No playback_url (channel may be offline)")
            continue

        variants = list_qualities(playback_url)
        if not variants:
            print(f"[KSA] [{username}] Could not fetch quality list (stream offline or unreachable)")
            continue

        found_any = True
        print(f"\n[KSA] [{username}] Available qualities:")
        print(f"  {'Label':<14} {'Resolution':<14} {'Bandwidth':>12}  {'Flag'}")
        print(f"  {'-'*14} {'-'*14} {'-'*12}  {'-'*10}")
        for i, v in enumerate(variants):
            flag = "<-- best" if i == 0 else ("<-- worst" if i == len(variants) - 1 else "")
            print(f"  {v['label']:<14} {v['resolution']:<14} {v['bandwidth']//1000:>9} kbps  {flag}")
        print(f"\n  Use with:  python ksa.py --quality <label>")
        print(f"  Example :  python ksa.py --quality 720p60\n")
        break

    if not found_any:
        print("[KSA] No live channels found in watchlist to probe.")
        print("[KSA] Quality list requires at least one channel to be currently live.")


def cmd_vod(username: str, config_path: Path, output_dir_override: Path | None = None,
            workers: int | None = None, bf_from: str | None = None,
            bf_to: str | None = None, bf_last: str | None = None,
            auto_merge: bool = False):
    """Downloads the most recent VOD for a channel without needing a live stream."""
    from ksa.capture import (
        CaptureSession, CaptureConfig, _cffi_session,
        VOD_API_URL, get_vod_best_url, fetch_vod_playlist,
        parse_hhmmss, _default_workers,
    )
    import json as _json

    username = username.lower().strip()
    config   = load_config(config_path)
    output_dir = Path(output_dir_override) if output_dir_override \
                 else Path(config.get("output_dir", "recordings"))
    output_dir.mkdir(parents=True, exist_ok=True)

    effective_workers = workers if workers is not None else _default_workers()

    console.print(f"[KSA] Fetching VOD list for [cyan]{username}[/]...")

    try:
        resp = _cffi_session.get(
            VOD_API_URL.format(username=username),
            impersonate="chrome", timeout=10,
        )
        if resp.status_code != 200:
            console.print(f"[red][KSA] API error: HTTP {resp.status_code}[/]")
            sys.exit(1)
        videos = resp.json()
    except Exception as e:
        console.print(f"[red][KSA] Failed to fetch VODs: {e}[/]")
        sys.exit(1)

    if not videos:
        console.print(f"[yellow][KSA] No VODs found for '{username}'.[/]")
        sys.exit(0)

    # Show available VODs and let user pick, or default to most recent
    console.print(f"\n[KSA] Available VODs for [cyan]{username}[/]:")
    for i, v in enumerate(videos[:5], 1):
        vid_id    = v.get("id", "?")
        title     = v.get("session_title") or v.get("title") or "Untitled"
        duration  = v.get("duration", 0)
        dur_str   = f"{duration//3600:02d}:{(duration%3600)//60:02d}:{duration%60:02d}" if duration else "?"
        created   = v.get("created_at", "")[:10]
        console.print(f"  [dim]{i}.[/] [white]{title[:50]}[/]  [dim]{dur_str}  {created}  id={vid_id}[/]")

    console.print()
    choice = input(f"[KSA] Select VOD [1-{min(len(videos),5)}] (default 1): ").strip()
    idx    = (int(choice) - 1) if choice.isdigit() and 1 <= int(choice) <= min(len(videos), 5) else 0
    vod    = videos[idx]

    stream_id  = vod.get("id")
    title      = vod.get("session_title") or vod.get("title") or "vod"
    created_at = vod.get("created_at", "")[:10].replace("-", "")
    vod_url    = get_vod_best_url(vod)

    if not vod_url:
        console.print(f"[red][KSA] Could not resolve VOD URL.[/]")
        sys.exit(1)

    console.print(f"[KSA] VOD selected: [cyan]{title[:60]}[/]  [dim]id={stream_id}[/]")

    # Create session directory
    session_name = f"{username}_{stream_id}_{created_at}_vod"
    session_dir  = output_dir / session_name
    session_dir.mkdir(parents=True, exist_ok=True)

    # Write session.json
    meta = {
        "username":   username,
        "stream_id":  stream_id,
        "start_time": vod.get("created_at"),
        "session_dir": str(session_dir),
        "source":     "vod",
    }
    (session_dir / "session.json").write_text(_json.dumps(meta, indent=2))

    console.print(f"[KSA] Output: [white]{session_dir}[/]")

    # Parse time window
    window_from_sec = parse_hhmmss(bf_from) if bf_from else None
    window_to_sec   = parse_hhmmss(bf_to)   if bf_to   else None
    window_last_sec = parse_hhmmss(bf_last)  if bf_last else None

    # Fetch playlist and download
    from ksa.logger import init_file_logger
    init_file_logger(output_dir / "ksa.log")

    cfg  = CaptureConfig(workers=effective_workers, auto_merge=auto_merge)
    sess = CaptureSession(username, output_dir, config=cfg)

    progress = make_progress()
    set_progress(progress)
    with progress:
        success = sess.manual_backfill(
            session_dir,
            window_from_sec = window_from_sec,
            window_to_sec   = window_to_sec,
            window_last_sec = window_last_sec,
        )
    set_progress(None)

    if success:
        console.print(f"\n[KSA] [OK] VOD download complete: {session_dir}")
        if auto_merge:
            pass  # manual_backfill triggers merge via CaptureSession if auto_merge=True
        else:
            answer = input("[KSA] Merge segments into .mp4 now? [y/N] ").strip().lower()
            if answer == "y":
                from ksa.capture import merge_segments, _cleanup_segments
                output_path = session_dir / f"{session_name}.mp4"
                progress2   = make_progress()
                set_progress(progress2)
                with progress2:
                    ok = merge_segments(session_dir / "segments", output_path, username)
                set_progress(None)
                _tb.clear()
                if ok:
                    console.print(f"[KSA] [OK] Merge complete: {output_path}")
                    answer2 = input("[KSA] Delete raw segments? [y/N] ").strip().lower()
                    if answer2 == "y":
                        _cleanup_segments(session_dir, username)
    else:
        console.print(f"[KSA] [FAIL] VOD download failed.")
        sys.exit(1)



    """
    Probes the first live channel in the watchlist (or all channels) and
    prints available quality variants.
    Usage: python ksa.py --quality list
    """
    from ksa.monitor import api_get, list_qualities

    config   = load_config(config_path)
    channels = config.get("channels", [])

    if not channels:
        print("[KSA] Watchlist is empty - add a channel first.")
        sys.exit(1)

    found_any = False
    for username in channels:
        data, error = api_get(username)
        if error or not data:
            print(f"[KSA] [{username}] API error: {error}")
            continue

        playback_url = data.get("playback_url")
        if not playback_url:
            print(f"[KSA] [{username}] No playback_url (channel may be offline)")
            continue

        variants = list_qualities(playback_url)
        if not variants:
            print(f"[KSA] [{username}] Could not fetch quality list (stream offline or unreachable)")
            continue

        found_any = True
        print(f"\n[KSA] [{username}] Available qualities:")
        print(f"  {'Label':<14} {'Resolution':<14} {'Bandwidth':>12}  {'Flag'}")
        print(f"  {'-'*14} {'-'*14} {'-'*12}  {'-'*10}")
        for i, v in enumerate(variants):
            flag = "<-- best" if i == 0 else ("<-- worst" if i == len(variants) - 1 else "")
            print(f"  {v['label']:<14} {v['resolution']:<14} {v['bandwidth']//1000:>9} kbps  {flag}")
        print(f"\n  Use with:  python ksa.py --quality <label>")
        print(f"  Example :  python ksa.py --quality 720p60\n")
        break  # one live channel is enough

    if not found_any:
        print("[KSA] No live channels found in watchlist to probe.")
        print("[KSA] Quality list requires at least one channel to be currently live.")


# --- Entry Point --------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="KSA - Kick Stream Archiver",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--config", "-c", type=Path, default=DEFAULT_CONFIG,
        help="Path to watchlist config JSON (default: watchlist.json)"
    )
    parser.add_argument(
        "--watchlist", "-w", type=Path, default=None,
        help="Alias for --config: path to watchlist JSON file"
    )
    parser.add_argument("-a", "--add",    metavar="KICK_USERNAME", nargs="+", help="Add one or more Kick channels to watchlist")
    parser.add_argument("-r", "--remove", metavar="KICK_USERNAME", nargs="+", help="Remove one or more Kick channels from watchlist")
    parser.add_argument("-l", "--list",        action="store_true",     help="Show current watchlist")
    parser.add_argument("-o", "--output",      metavar="DIR",           help="Override output directory for this run", type=Path)
    parser.add_argument("--info",              metavar="SESSION",       help="Show coverage and gaps (username or session path)")
    parser.add_argument("--backfill",          metavar="SESSION",       help="Fill missing segments from VOD (username or session path)")
    parser.add_argument("--from",              metavar="HH:MM:SS",      help="Backfill start offset from stream start (used with --backfill)", dest="bf_from")
    parser.add_argument("--to",                metavar="HH:MM:SS",      help="Backfill end offset from stream start (used with --backfill)", dest="bf_to")
    parser.add_argument("--last",              metavar="HH:MM:SS",      help="Backfill only the last N duration (used with --backfill)", dest="bf_last")
    parser.add_argument("--no-backfill",       action="store_true",     help="Disable auto-backfill for this run")
    parser.add_argument("--backfill-window",   metavar="HH:MM:SS",      help="Max duration to auto-backfill from stream start (default: full stream)")
    parser.add_argument("--capture-duration",  metavar="HH:MM:SS",      help="Stop capturing after this stream duration (e.g. 06:00:00)")
    parser.add_argument("--capture-from",      metavar="HH:MM:SS",      help="Skip live segments before this stream offset")
    parser.add_argument("--capture-to",        metavar="HH:MM:SS",      help="Stop capturing at this stream offset")
    parser.add_argument("--quality",           metavar="QUALITY",       help="Stream quality: best (default), worst, 1080p60, 720p, source, etc. Use 'list' to probe available qualities")
    parser.add_argument("--workers",           metavar="N",             type=int, default=None, help="Parallel download threads for backfill (default: auto-detected)")
    parser.add_argument("--vod-poll-interval",  metavar="SEC",           type=int, default=10, help="Seconds between VOD availability checks after stream ends (default: 10)")
    parser.add_argument("--status",            action="store_true",     help="Show overview of all sessions in output directory")
    parser.add_argument("--vod",               metavar="USERNAME",      help="Download most recent VOD for a channel (no live stream needed)")
    parser.add_argument("--gaps",              metavar="SESSION",       help="Show gap report for a session (username or session path)")
    parser.add_argument("--merge",             metavar="SESSION",       help="Manually merge a session (username or session path)")
    parser.add_argument("--start",             metavar="HH:MM:SS",      help="Trim start offset (used with --merge)")
    parser.add_argument("--end",               metavar="HH:MM:SS",      help="Trim end offset (used with --merge)")
    parser.add_argument("--duration",          metavar="HH:MM:SS",      help="Trim duration from start (used with --merge)")
    parser.add_argument("--force",             action="store_true",     help="Merge even if gaps are detected")
    parser.add_argument("--fill",              action="store_true",     help="Attempt to fill gaps from VOD before merging")
    parser.add_argument("--dry-run",           action="store_true",     help="Show what would happen without doing anything", dest="dry_run")

    args = parser.parse_args()

    # --watchlist is an alias for --config
    config_path = args.watchlist if args.watchlist is not None else args.config

    if args.add:
        for u in args.add:
            cmd_add(u, config_path)
    elif args.remove:
        for u in args.remove:
            cmd_remove(u, config_path)
    elif args.list:
        cmd_list(config_path)
    elif args.status:
        cmd_status(config_path, output_dir_override=args.output)
    elif args.quality and args.quality.lower() == "list":
        cmd_list_qualities(config_path)
    elif args.vod:
        cmd_vod(args.vod, config_path,
                output_dir_override = args.output,
                workers             = args.workers,
                bf_from             = args.bf_from,
                bf_to               = args.bf_to,
                bf_last             = args.bf_last)
    elif args.gaps:
        cmd_gaps(resolve_session(args.gaps, config_path))
    elif args.info:
        cmd_info(resolve_session(args.info, config_path))
    elif args.backfill:
        cmd_backfill(resolve_session(args.backfill, config_path),
                     bf_from=args.bf_from, bf_to=args.bf_to, bf_last=args.bf_last,
                     dry_run=args.dry_run)
    elif args.merge:
        cmd_merge(resolve_session(args.merge, config_path), args.start, args.end,
                  args.duration, force=args.force, fill=args.fill,
                  dry_run=args.dry_run)
    else:
        from ksa.capture import parse_hhmmss as _p
        run(config_path,
            no_backfill       = args.no_backfill,
            output_dir_override = args.output,
            backfill_window   = args.backfill_window,
            quality           = args.quality or "best",
            workers           = args.workers,
            vod_poll_interval = args.vod_poll_interval,
            capture_duration  = _p(args.capture_duration) if args.capture_duration else None,
            capture_from      = _p(args.capture_from)     if args.capture_from     else None,
            capture_to        = _p(args.capture_to)       if args.capture_to       else None,
        )


if __name__ == "__main__":
    main()
