#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA version info and update checker.
"""

__version__ = "1.0.0-alpha.1"
GITHUB_REPO = "Kabirhere/kick-stream-archiver"


def check_for_updates(cache_dir=None) -> tuple[bool, str]:
    """
    Checks GitHub releases for a newer version.
    Result is cached for 24 hours so it only hits the network once per day.
    Returns (update_available: bool, latest_version: str).
    Returns (False, __version__) silently on any error.
    """
    import json
    import time
    from pathlib import Path

    # Find a sensible cache location
    if cache_dir is None:
        cache_dir = Path.home() / ".cache" / "ksa"
    cache_file = Path(cache_dir) / "update_check.json"

    # Return cached result if it's less than 24 hours old
    try:
        if cache_file.exists():
            data = json.loads(cache_file.read_text())
            if time.time() - data.get("checked_at", 0) < 86400:
                latest = data.get("latest", __version__)
                return latest != __version__, latest
    except Exception:
        pass

    # Hit GitHub API
    try:
        import requests
        url     = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
        resp    = requests.get(url, timeout=5)
        if resp.status_code == 200:
            latest = resp.json().get("tag_name", "").lstrip("v")
            if latest:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps({
                    "checked_at": time.time(),
                    "latest":     latest,
                }))
                return latest != __version__, latest
    except Exception:
        pass

    return False, __version__
