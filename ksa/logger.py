#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA Logger
Centralised logging for all KSA modules.

When a Rich Live context is active, log() enqueues messages into a
thread-safe queue. The main loop calls flush_log_queue() on each tick,
which drains the queue by printing above the Live display using
live.console.print() — the correct Rich API for printing above a Live
renderable without corrupting it.

When no Live context is active, log() prints directly.
"""

import logging as _logging
import queue
from rich.console import Console
from rich.progress import Progress
from rich.text import Text

# ── Shared console ─────────────────────────────────────────────────────────────
ksa_console = Console(highlight=False)

# ── Active Rich Live / Progress ────────────────────────────────────────────────
_live     = None
_progress = None
_log_queue: queue.Queue = queue.Queue()

def set_live(live) -> None:
    global _live
    _live = live

def set_progress(p) -> None:
    global _progress
    _progress = p

def get_progress() -> "Progress | None":
    return _progress

def flush_log_queue() -> None:
    """
    Drain pending log lines and print them above the Live display.
    Must be called from the main thread inside the Live loop.
    """
    if _live is None:
        return
    while True:
        try:
            line = _log_queue.get_nowait()
            _live.console.print(line)
        except queue.Empty:
            break


# ── Taskbar queue (main-thread-only COM calls) ─────────────────────────────────
# Each item is a tuple: ("progress", completed, total)
#                    or ("indeterminate",)
#                    or ("error",)
#                    or ("clear",)
_taskbar_queue: queue.Queue = queue.Queue()
_taskbar_instance = None  # set by ksa.py after creating TaskbarProgress


def set_taskbar(tb) -> None:
    """Register the main-thread TaskbarProgress instance."""
    global _taskbar_instance
    _taskbar_instance = tb


def tb_progress(completed: int, total: int) -> None:
    """Thread-safe: queue a green progress update."""
    _taskbar_queue.put(("progress", completed, total))


def tb_indeterminate() -> None:
    """Thread-safe: queue an indeterminate state."""
    _taskbar_queue.put(("indeterminate",))


def tb_error() -> None:
    """Thread-safe: queue an error state."""
    _taskbar_queue.put(("error",))


def tb_clear() -> None:
    """Thread-safe: queue a clear."""
    _taskbar_queue.put(("clear",))


def flush_taskbar_queue() -> None:
    """
    Drain pending taskbar commands and apply them on the main thread.
    Must be called from the main thread.
    """
    if _taskbar_instance is None:
        while not _taskbar_queue.empty():
            try: _taskbar_queue.get_nowait()
            except queue.Empty: break
        return
    while True:
        try:
            cmd = _taskbar_queue.get_nowait()
        except queue.Empty:
            break
        if cmd[0] == "progress":
            _taskbar_instance.set_progress(cmd[1], cmd[2])
        elif cmd[0] == "indeterminate":
            _taskbar_instance.set_indeterminate()
        elif cmd[0] == "error":
            _taskbar_instance.set_error()
        elif cmd[0] == "clear":
            _taskbar_instance.clear()


# ── File logger ────────────────────────────────────────────────────────────────
_file_logger = None

def init_file_logger(log_path) -> None:
    global _file_logger
    from pathlib import Path
    Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    handler = _logging.FileHandler(log_path, encoding="utf-8")
    handler.setFormatter(_logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))
    logger = _logging.getLogger("ksa")
    logger.setLevel(_logging.DEBUG)
    logger.addHandler(handler)
    logger.propagate = False
    _file_logger = logger


# ── Colour helpers ─────────────────────────────────────────────────────────────
_TAG_STYLES = {
    "[ERROR]": "bold red",
    "[WARN]":  "yellow",
    "[INFO]":  "dim",
}

_MILESTONE_FRAGMENTS = (
    "LIVE confirmed", "Merge complete", "Backfill complete",
    "Backfill done", "Poller stopped", "Resuming existing",
)

_SEG_PREFIX = "[SEG"


def _colorize(msg: str) -> str:
    for tag, style in _TAG_STYLES.items():
        if tag in msg:
            return f"[{style}]{msg}[/]"
    if msg.lstrip().startswith(_SEG_PREFIX):
        return f"[cyan]{msg}[/]"
    for frag in _MILESTONE_FRAGMENTS:
        if frag in msg:
            return f"[green]{msg}[/]"
    return msg


def _strip_markup(msg: str) -> str:
    import re
    return re.sub(r"\[/?[a-zA-Z_ ]*\]", "", msg)


# ── Main log function ──────────────────────────────────────────────────────────

def log(username: str, msg: str) -> None:
    import time
    timestamp = time.strftime("%H:%M:%S")
    plain_msg = f"{timestamp} [{username}] {msg}"
    rich_line  = Text.from_markup(_colorize(f"{timestamp} \\[{username}] {msg}"))

    if _file_logger:
        _file_logger.info(_strip_markup(plain_msg))

    if _live is not None:
        _log_queue.put(rich_line)
    else:
        ksa_console.print(rich_line)
