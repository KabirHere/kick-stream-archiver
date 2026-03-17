#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KSA Automated Test Runner
Runs all non-live tests automatically. Optionally runs live tests interactively.

Usage:
    python3 test_ksa.py                  # automated tests only
    python3 test_ksa.py --live           # automated + interactive live tests
    python3 test_ksa.py -v               # verbose (show output on pass too)
    python3 test_ksa.py -k T06           # run specific test(s): -k "T03 T06 T20"
    python3 test_ksa.py --live -k T13    # run specific live test only
"""

import sys
import os
import re
import json
import time
import shutil
import signal
import tempfile
import argparse
import textwrap
import subprocess
import threading
from pathlib import Path
from datetime import datetime, timezone, timedelta

# Add project root to path so `ksa` package is importable
sys.path.insert(0, str(Path(__file__).parent.parent))

# On Windows with Python install manager, the active venv's site-packages
# may not be in sys.path even when VIRTUAL_ENV is set. Add it explicitly
# so direct imports like `from ksa.capture import ...` work correctly.
import os as _os
_venv = _os.environ.get("VIRTUAL_ENV")
if _venv:
    import site as _site
    _sp = str(Path(_venv) / "Lib" / "site-packages")   # Windows
    if _sp not in sys.path:
        sys.path.insert(1, _sp)


# ── Config ─────────────────────────────────────────────────────────────────────

def _venv_python() -> str:
    """
    Returns the venv python executable if one is active and has site-packages,
    otherwise falls back to sys.executable.
    On Windows, sys.executable may point to the global Python install manager
    even when a venv is active — this finds the correct venv interpreter.
    """
    import os
    venv = os.environ.get("VIRTUAL_ENV")
    if venv:
        from pathlib import Path as _Path
        candidates = [
            _Path(venv) / "Scripts" / "python.exe",   # Windows
            _Path(venv) / "bin" / "python",            # Unix
            _Path(venv) / "bin" / "python3",           # Unix alt
        ]
        for c in candidates:
            if c.exists():
                return str(c)
    return sys.executable

KSA        = [_venv_python(), str(Path(__file__).parent.parent / "ksa.py")]
TIMEOUT    = 30
RESULTS    = []
VERBOSE    = False
FILTER_IDS = set()
IS_WIN     = sys.platform == "win32"


# ── Colours ────────────────────────────────────────────────────────────────────

def _c(code, s): return f"\033[{code}m{s}\033[0m"
green  = lambda s: _c(32, s)
red    = lambda s: _c(31, s)
yellow = lambda s: _c(33, s)
cyan   = lambda s: _c(36, s)
bold   = lambda s: _c(1,  s)
dim    = lambda s: _c(2,  s)


# ── Core helpers ───────────────────────────────────────────────────────────────

class TestResult:
    def __init__(self, tid, name, passed, notes="", stdout=""):
        self.tid = tid; self.name = name; self.passed = passed
        self.notes = notes; self.stdout = stdout


def run_ksa(args, *, config=None, timeout=TIMEOUT, stdin_text=None,
            env=None, extra_path=None):
    cmd = KSA[:]
    if config:
        cmd += ["--config", str(config)]
    cmd += [str(a) for a in args]
    _env = os.environ.copy()
    if env:
        _env.update(env)
    if extra_path is not None:
        sep = ";" if IS_WIN else ":"
        _env["PATH"] = extra_path + sep + _env.get("PATH", "")
    p = subprocess.run(cmd, capture_output=True, text=True,
                       timeout=timeout, input=stdin_text, env=_env)
    return p.returncode, p.stdout, p.stderr


def ok_if(cond, msg):  return None if cond else msg
def err_if(cond, msg): return msg if cond else None
def has(t, s):         return s.lower() in t.lower()
def hasnt(t, s):       return s.lower() not in t.lower()
def no_tb(t):          return ok_if(hasnt(t, "Traceback"), "Unexpected traceback")


def record(tid, name, errors, stdout="", notes=""):
    errs = [e for e in errors if e]
    ok   = len(errs) == 0
    note = notes if notes else ("; ".join(errs) if errs else "")
    RESULTS.append(TestResult(tid, name, ok, note, stdout))
    icon = green("✓ PASS") if ok else red("✗ FAIL")
    print(f"  {icon}  {dim(tid)}  {name}")
    if not ok:
        for e in errs:
            print(f"        {red('↳')} {e}")
        if not VERBOSE and stdout.strip():
            for line in stdout.strip().splitlines()[-4:]:
                print(f"        {dim(line)}")
    elif VERBOSE and stdout.strip():
        for line in stdout.strip().splitlines()[:6]:
            print(f"        {dim(line)}")
    return ok


def skip(tid, name, reason):
    RESULTS.append(TestResult(tid, name, None, reason))
    print(f"  {yellow('- SKIP')}  {dim(tid)}  {name}  {dim('(' + reason + ')')}")


def group(name):
    print(f"\n{bold(cyan('▸ ' + name))}")


def make_cfg(tmp, channels=None, output_dir=None):
    cfg = {"output_dir": str(output_dir or (tmp / "recordings")), "channels": channels or []}
    p   = tmp / "watchlist.json"
    p.write_text(json.dumps(cfg, indent=2))
    return p


def fake_session(base, username="testuser", stream_id="12345678",
                 n=20, gap_after=None):
    ts   = datetime(2026, 3, 1, 10, 0, 0, tzinfo=timezone.utc)
    name = f"{username}_{stream_id}_20260301_100000"
    sd   = base / name
    segs = sd / "segments"
    segs.mkdir(parents=True)
    cur  = ts; times = []
    for i in range(n):
        if gap_after and i == gap_after:
            cur += timedelta(minutes=30)
        fname = f"seg_{cur.strftime('%Y%m%dT%H%M%S')}.000Z.ts"
        (segs / fname).write_bytes(b"\x47\x40\x00\x10" * 188)
        times.append(cur)
        cur += timedelta(seconds=4)
    (sd / "session.json").write_text(json.dumps({
        "username": username, "stream_id": stream_id,
        "started_at": ts.isoformat(), "session_dir": str(sd),
    }, indent=2))
    (sd / "state.json").write_text(json.dumps({
        "last_segment_time": times[-1].isoformat(),
        "segment_count": n, "bytes_downloaded": n * 188 * 4,
    }, indent=2))
    return sd


# ══════════════════════════════════════════════════════════════════════════════
# AUTOMATED TESTS
# ══════════════════════════════════════════════════════════════════════════════

def test_T01():
    tid, name = "T01", "Missing dependencies warning (venv)"
    if FILTER_IDS and tid not in FILTER_IDS: return
    venv = Path(tempfile.mkdtemp(prefix="ksa_venv_"))
    try:
        subprocess.run([sys.executable, "-m", "venv", str(venv)],
                       check=True, capture_output=True)
        py = venv / ("Scripts/python.exe" if IS_WIN else "bin/python")
        r  = subprocess.run([str(py), "ksa.py", "--help"],
                            capture_output=True, text=True, timeout=25)
        out = r.stdout + r.stderr
        record(tid, name, [
            ok_if(has(out, "Missing dependencies"), "No 'Missing dependencies' message"),
            ok_if(has(out, "curl_cffi"),            "curl_cffi not listed"),
            ok_if(has(out, "requirements.txt"),     "requirements.txt not mentioned"),
            no_tb(out),
        ], stdout=out)
    except Exception as e:
        record(tid, name, [str(e)])
    finally:
        shutil.rmtree(venv, ignore_errors=True)


def test_T02():
    tid, name = "T02", "Help text printed (deps satisfied)"
    if FILTER_IDS and tid not in FILTER_IDS: return
    rc, out, err = run_ksa(["--help"])
    s = out + err
    record(tid, name, [
        ok_if(has(s, "--add"),     "--add missing from help"),
        ok_if(has(s, "--merge"),   "--merge missing from help"),
        ok_if(has(s, "--quality"), "--quality missing from help"),
        no_tb(s),
    ], stdout=s)


def test_T03_to_T10():
    with tempfile.TemporaryDirectory(prefix="ksa_wl_") as _tmp:
        tmp = Path(_tmp)
        cfg = make_cfg(tmp)

        tid, name = "T03", "Add single channel"
        if not FILTER_IDS or tid in FILTER_IDS:
            run_ksa(["-a", "kick_clipz"], config=cfg)
            _, lo, _ = run_ksa(["-l"], config=cfg)
            record(tid, name, [ok_if(has(lo, "kick_clipz"), "kick_clipz not in list")])

        tid, name = "T04", "Add multiple channels at once"
        if not FILTER_IDS or tid in FILTER_IDS:
            run_ksa(["-a", "asmongold", "xqc", "ninadrama"], config=cfg)
            _, lo, _ = run_ksa(["-l"], config=cfg)
            record(tid, name, [
                ok_if(has(lo, "asmongold"), "asmongold missing"),
                ok_if(has(lo, "xqc"),       "xqc missing"),
                ok_if(has(lo, "ninadrama"), "ninadrama missing"),
            ])

        tid, name = "T05", "Duplicate add rejected"
        if not FILTER_IDS or tid in FILTER_IDS:
            _, out, _ = run_ksa(["-a", "kick_clipz"], config=cfg)
            _, lo, _  = run_ksa(["-l"], config=cfg)
            count     = lo.lower().count("kick_clipz")
            record(tid, name, [
                ok_if(has(out, "already"), "No 'already' warning shown"),
                ok_if(count == 1, f"kick_clipz appears {count}x, expected 1"),
            ])

        tid, name = "T06", "Invalid username rejected (no hang)"
        if not FILTER_IDS or tid in FILTER_IDS:
            try:
                rc, out, err = run_ksa(["-a", "invalid user!"], config=cfg,
                                       timeout=10, stdin_text="n\n")
                s = out + err
                _, lo, _ = run_ksa(["-l"], config=cfg)
                record(tid, name, [
                    no_tb(s),
                    ok_if(hasnt(lo, "invalid user!"), "Invalid username was added"),
                ])
            except subprocess.TimeoutExpired:
                record(tid, name, ["HUNG — format check must run before network call"])

        tid, name = "T07", "Remove single channel"
        if not FILTER_IDS or tid in FILTER_IDS:
            _, out, _ = run_ksa(["-r", "asmongold"], config=cfg)
            _, lo, _  = run_ksa(["-l"], config=cfg)
            record(tid, name, [
                ok_if(has(out,  "removed"),   "No 'removed' confirmation"),
                ok_if(hasnt(lo, "asmongold"), "asmongold still in list"),
                ok_if(has(lo,   "xqc"),       "xqc unexpectedly gone too"),
            ])

        tid, name = "T08", "Remove multiple channels at once"
        if not FILTER_IDS or tid in FILTER_IDS:
            _, out, _ = run_ksa(["-r", "xqc", "ninadrama"], config=cfg)
            _, lo, _  = run_ksa(["-l"], config=cfg)
            record(tid, name, [
                ok_if(hasnt(lo, "xqc"),       "xqc still in list"),
                ok_if(hasnt(lo, "ninadrama"), "ninadrama still in list"),
                no_tb(out),
            ])

        tid, name = "T09", "Remove non-existent channel"
        if not FILTER_IDS or tid in FILTER_IDS:
            rc, out, err = run_ksa(["-r", "doesnotexist"], config=cfg)
            record(tid, name, [
                ok_if(has(out + err, "not in the watchlist"), "No 'not in watchlist' message"),
                ok_if(rc == 0, f"Non-zero exit: {rc}"),
                no_tb(out + err),
            ])

        # T10: inline comment tokens — "#" must be silently skipped by cmd_remove
        tid, name = "T10", "Inline shell comment '#' silently skipped by -r"
        if not FILTER_IDS or tid in FILTER_IDS:
            (tmp / "t10").mkdir(exist_ok=True)
            cfg2 = make_cfg(tmp / "t10", channels=["testchan"],
                            output_dir=tmp / "t10" / "rec")
            rc, out, err = run_ksa(
                ["-r", "testchan", "#", "this", "is", "a", "comment"], config=cfg2)
            s = out + err
            cfg2_data = json.loads((tmp / "t10" / "watchlist.json").read_text())
            still_in  = "testchan" in cfg2_data.get("channels", [])
            hash_line = any("'#'" in line and "not in" in line
                            for line in s.splitlines())
            record(tid, name, [
                ok_if(not still_in,  "testchan was NOT removed"),
                ok_if(not hash_line, "BUG: '#' printed 'not in watchlist' — should be silent"),
                no_tb(s),
            ], stdout=s)


def test_T11():
    tid, name = "T11", "Monitor exits cleanly with empty watchlist"
    if FILTER_IDS and tid not in FILTER_IDS: return
    with tempfile.TemporaryDirectory(prefix="ksa_t11_") as tmp:
        cfg = make_cfg(Path(tmp))
        rc, out, err = run_ksa([], config=cfg, timeout=10)
        s = out + err
        record(tid, name, [
            ok_if(has(s, "empty"), "No 'empty' message shown"),
            ok_if(rc == 0, f"Non-zero exit: {rc}"),
            no_tb(s),
        ])


def test_T20_to_T23():
    with tempfile.TemporaryDirectory(prefix="ksa_info_") as _tmp:
        tmp  = Path(_tmp)
        recs = tmp / "recordings"; recs.mkdir()
        cfg  = make_cfg(tmp, channels=["testuser"], output_dir=recs)

        tid, name = "T20", "Info on valid session (full path)"
        if not FILTER_IDS or tid in FILTER_IDS:
            sd = fake_session(recs, n=20)
            rc, out, err = run_ksa(["--info", str(sd)], config=cfg)
            s = out + err
            record(tid, name, [
                ok_if(has(s, "Session"),   "No 'Session' header"),
                ok_if(has(s, "Segments"),  "No 'Segments' line"),
                ok_if(has(s, "Start"),     "No 'Start' timestamp"),
                ok_if(has(s, "Available"), "No 'Available' coverage"),
                ok_if(rc == 0, f"Non-zero exit: {rc}"),
                no_tb(s),
            ], stdout=s)

        tid, name = "T21", "Gap detection (1 injected gap → 1 reported)"
        if not FILTER_IDS or tid in FILTER_IDS:
            sd = fake_session(recs, username="gapuser", stream_id="99990001",
                              n=30, gap_after=10)
            rc, out, err = run_ksa(["--info", str(sd)], config=cfg)
            s = out + err
            m = re.search(r"Gaps \((\d+)\)", s)
            record(tid, name, [
                ok_if(m is not None,           "No 'Gaps (N)' section in output"),
                ok_if(m and int(m.group(1))==1, f"Expected 1 gap, got {m.group(1) if m else '?'}"),
                no_tb(s),
            ], stdout=s)

        tid, name = "T22", "Info resolves by username"
        if not FILTER_IDS or tid in FILTER_IDS:
            rc, out, err = run_ksa(["--info", "testuser"], config=cfg)
            s = out + err
            record(tid, name, [
                ok_if(has(s, "testuser"), "testuser not shown"),
                ok_if(rc == 0, f"Non-zero exit: {rc}"),
                no_tb(s),
            ])

        tid, name = "T23", "Info on non-existent path gives clean error"
        if not FILTER_IDS or tid in FILTER_IDS:
            rc, out, err = run_ksa(["--info", "/tmp/__ksa_no_such_dir_xyz__"], config=cfg)
            s = out + err
            record(tid, name, [
                no_tb(s),
                ok_if(rc != 0 or has(s, "not found") or has(s, "no sessions"),
                      "No error shown for non-existent path"),
            ])


def test_T29():
    tid, name = "T29", "Backfill on fake session — no crash (VOD unavailable)"
    if FILTER_IDS and tid not in FILTER_IDS: return
    with tempfile.TemporaryDirectory(prefix="ksa_t29_") as _tmp:
        tmp  = Path(_tmp)
        recs = tmp / "recordings"; recs.mkdir()
        cfg  = make_cfg(tmp, channels=["testuser"], output_dir=recs)
        sd   = fake_session(recs, n=5)
        try:
            rc, out, err = run_ksa(["--backfill", str(sd)], config=cfg, timeout=25)
            record(tid, name, [no_tb(out + err)], stdout=out,
                   notes="VOD unavailable from fake session — verified no crash")
        except subprocess.TimeoutExpired:
            record(tid, name, ["Timed out"], notes="May need network")


def test_T30_to_T33():
    ffmpeg = shutil.which("ffmpeg")
    with tempfile.TemporaryDirectory(prefix="ksa_merge_") as _tmp:
        tmp  = Path(_tmp)
        recs = tmp / "recordings"; recs.mkdir()
        cfg  = make_cfg(tmp, channels=["testuser"], output_dir=recs)
        sd   = fake_session(recs, n=50)

        tid, name = "T30", "Full merge (ffmpeg required)"
        if not FILTER_IDS or tid in FILTER_IDS:
            if not ffmpeg: skip(tid, name, "ffmpeg not on PATH")
            else:
                rc, out, err = run_ksa(["--merge", str(sd)], config=cfg,
                                       timeout=60, stdin_text="n\n")
                record(tid, name, [no_tb(out + err)], stdout=out,
                       notes="Fake .ts — checking clean exit only")

        tid, name = "T31", "Merge --start --end trim"
        if not FILTER_IDS or tid in FILTER_IDS:
            if not ffmpeg: skip(tid, name, "ffmpeg not on PATH")
            else:
                rc, out, err = run_ksa(
                    ["--merge", str(sd), "--start", "00:00:10", "--end", "00:01:00"],
                    config=cfg, timeout=60, stdin_text="n\n")
                record(tid, name, [
                    ok_if(has(out + err, "Trim"), "No trim info shown"),
                    no_tb(out + err),
                ])

        tid, name = "T32", "Merge --start --duration trim"
        if not FILTER_IDS or tid in FILTER_IDS:
            if not ffmpeg: skip(tid, name, "ffmpeg not on PATH")
            else:
                rc, out, err = run_ksa(
                    ["--merge", str(sd), "--start", "00:00:10", "--duration", "00:00:30"],
                    config=cfg, timeout=60, stdin_text="n\n")
                record(tid, name, [no_tb(out + err)])

        tid, name = "T33", "Merge out-of-range --start (no crash)"
        if not FILTER_IDS or tid in FILTER_IDS:
            if not ffmpeg: skip(tid, name, "ffmpeg not on PATH")
            else:
                rc, out, err = run_ksa(
                    ["--merge", str(sd), "--start", "99:00:00"],
                    config=cfg, timeout=60, stdin_text="n\n")
                record(tid, name, [no_tb(out + err)],
                       notes="Out-of-range trim — checking no crash")


def test_T34():
    tid, name = "T34", "Merge resolves by username"
    if FILTER_IDS and tid not in FILTER_IDS: return
    if not shutil.which("ffmpeg"): skip(tid, name, "ffmpeg not on PATH"); return
    with tempfile.TemporaryDirectory(prefix="ksa_t34_") as _tmp:
        tmp  = Path(_tmp)
        recs = tmp / "recordings"; recs.mkdir()
        cfg  = make_cfg(tmp, channels=["mergeuser"], output_dir=recs)
        fake_session(recs, username="mergeuser", stream_id="11112222", n=10)
        rc, out, err = run_ksa(["--merge", "mergeuser"],
                               config=cfg, timeout=60, stdin_text="n\n")
        s = out + err
        record(tid, name, [
            ok_if(has(s, "mergeuser"), "mergeuser not referenced"),
            no_tb(s),
        ])


def test_T36():
    tid, name = "T36", "Log file created with no Rich markup"
    if FILTER_IDS and tid not in FILTER_IDS: return
    tmp = Path(tempfile.mkdtemp(prefix="ksa_t36_"))
    try:
        recs = tmp / "recordings"; recs.mkdir()
        # Use a real channel — ksa needs channels to call init_logging
        cfg  = make_cfg(tmp, channels=["xqc"], output_dir=recs)
        cmd  = KSA + ["--config", str(cfg), "--no-backfill"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            time.sleep(4)   # enough to pass the "channels empty" check and init logger
        finally:
            # SIGINT not supported on Windows — use terminate() instead
            if IS_WIN:
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
            try: proc.wait(timeout=5)
            except subprocess.TimeoutExpired: proc.kill()
            # Wait a moment for the process to fully release file handles
            if IS_WIN:
                time.sleep(0.5)
        log_file = recs / "ksa.log"
        if not log_file.exists():
            record(tid, name, ["ksa.log not created after monitor start"])
            return
        log_text = log_file.read_text()
        record(tid, name, [
            ok_if(len(log_text) > 0,           "Log file is empty"),
            ok_if(hasnt(log_text, "[bold]"),   "Rich [bold] markup in log"),
            ok_if(hasnt(log_text, "[/]"),      "Rich [/] markup in log"),
            ok_if(hasnt(log_text, "[green]"),  "Rich [green] markup in log"),
        ], stdout=log_text[:300])
    finally:
        # Use ignore_errors on Windows to avoid file-lock issues during cleanup
        shutil.rmtree(tmp, ignore_errors=True)


def test_T37():
    tid, name = "T37", "Taskbar is silent no-op on non-Windows"
    if FILTER_IDS and tid not in FILTER_IDS: return
    if IS_WIN: skip(tid, name, "Mac/Linux only"); return
    rc, out, err = run_ksa(["--help"])
    s = out + err
    record(tid, name, [
        ok_if(hasnt(s, "windll"),          "windll referenced on Mac"),
        ok_if(hasnt(s, "AttributeError"),  "AttributeError on import"),
        no_tb(s),
    ])


def test_T39():
    tid, name = "T39", "Clean error when ffmpeg not on PATH"
    if FILTER_IDS and tid not in FILTER_IDS: return
    with tempfile.TemporaryDirectory(prefix="ksa_t39_") as _tmp:
        tmp  = Path(_tmp)
        recs = tmp / "recordings"; recs.mkdir()
        cfg  = make_cfg(tmp, channels=["testuser"], output_dir=recs)
        sd   = fake_session(recs, n=5)
        empty = tmp / "emptybin"; empty.mkdir()
        rc, out, err = run_ksa(["--merge", str(sd)], config=cfg,
                               timeout=20, stdin_text="n\n",
                               extra_path=str(empty))
        s = out + err
        record(tid, name, [
            no_tb(s),
            ok_if(hasnt(s, "FileNotFoundError"), "Raw FileNotFoundError shown"),
            ok_if(has(s, "ffmpeg") or rc != 0,   "No ffmpeg error and clean exit"),
        ])


# ══════════════════════════════════════════════════════════════════════════════
# UNIT TESTS — pure functions (no subprocess, no network, no disk)
# ══════════════════════════════════════════════════════════════════════════════

def test_unit_parse_hhmmss():
    """parse_hhmmss: HH:MM:SS, MM:SS, bare seconds, invalid input."""
    from ksa.capture import parse_hhmmss

    # HH:MM:SS
    record("U01a", "parse_hhmmss HH:MM:SS", [
        ok_if(parse_hhmmss("01:00:00") == 3600,  "01:00:00 != 3600"),
        ok_if(parse_hhmmss("00:30:00") == 1800,  "00:30:00 != 1800"),
        ok_if(parse_hhmmss("00:00:01") == 1,     "00:00:01 != 1"),
        ok_if(parse_hhmmss("05:04:08") == 18248, "05:04:08 != 18248"),
        ok_if(parse_hhmmss("00:00:00") == 0,     "00:00:00 != 0"),
    ])

    # MM:SS
    record("U01b", "parse_hhmmss MM:SS", [
        ok_if(parse_hhmmss("30:00") == 1800, "30:00 != 1800"),
        ok_if(parse_hhmmss("01:30") == 90,   "01:30 != 90"),
    ])

    # bare seconds
    record("U01c", "parse_hhmmss bare seconds", [
        ok_if(parse_hhmmss("60")  == 60, "60 != 60"),
        ok_if(parse_hhmmss("0")   == 0,  "0 != 0"),
    ])

    # leading/trailing whitespace
    record("U01d", "parse_hhmmss strips whitespace", [
        ok_if(parse_hhmmss("  01:00:00  ") == 3600, "whitespace not stripped"),
    ])

    # invalid input raises ValueError
    raised = False
    try:
        parse_hhmmss("not_a_time")
    except ValueError:
        raised = True
    record("U01e", "parse_hhmmss raises ValueError on bad input", [
        ok_if(raised, "no ValueError raised for 'not_a_time'"),
    ])


def test_unit_segment_filename():
    """segment_filename: with PDT, without PDT (seq fallback)."""
    from ksa.poller import segment_filename
    from datetime import datetime, timezone

    # With PDT — should produce ISO timestamp filename
    pdt = datetime(2026, 3, 8, 6, 10, 5, 178000, tzinfo=timezone.utc)
    fname = segment_filename(pdt, seq_fallback=0)
    record("U02a", "segment_filename with PDT", [
        ok_if(fname == "seg_20260308T061005.178Z.ts",
              f"got {fname!r}"),
    ])

    # Millisecond precision
    pdt2 = datetime(2026, 3, 8, 6, 10, 9, 345000, tzinfo=timezone.utc)
    fname2 = segment_filename(pdt2, seq_fallback=0)
    record("U02b", "segment_filename millisecond precision", [
        ok_if(fname2 == "seg_20260308T061009.345Z.ts",
              f"got {fname2!r}"),
    ])

    # Without PDT — should fall back to zero-padded sequence number
    fname3 = segment_filename(None, seq_fallback=42)
    record("U02c", "segment_filename seq fallback", [
        ok_if(fname3 == "seg_00000042.ts", f"got {fname3!r}"),
    ])

    # Seq fallback zero
    fname4 = segment_filename(None, seq_fallback=0)
    record("U02d", "segment_filename seq fallback zero", [
        ok_if(fname4 == "seg_00000000.ts", f"got {fname4!r}"),
    ])


def test_unit_parse_playlist():
    """parse_playlist: sequence, elapsed, segments, prefetch, endlist, PDT seed."""
    from ksa.poller import parse_playlist
    from datetime import datetime, timezone, timedelta

    # Basic playlist with sequence and two segments
    playlist_basic = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:100
#EXT-X-PROGRAM-DATE-TIME:2026-03-08T06:10:05.178Z
#EXTINF:4.000,
seg_001.ts
#EXTINF:4.000,
seg_002.ts
"""
    r = parse_playlist(playlist_basic)
    record("U03a", "parse_playlist sequence number", [
        ok_if(r["sequence"] == 100, f"sequence={r['sequence']}"),
    ])
    record("U03b", "parse_playlist segment count", [
        ok_if(len(r["segments"]) == 2, f"segments={len(r['segments'])}"),
    ])
    record("U03c", "parse_playlist first segment PDT", [
        ok_if(r["segments"][0][1] == "seg_001.ts", f"url={r['segments'][0][1]}"),
        ok_if(r["segments"][0][0] is not None,     "PDT is None"),
    ])
    pdt0 = r["segments"][0][0]
    pdt1 = r["segments"][1][0]
    record("U03d", "parse_playlist PDT advances across segments", [
        ok_if(pdt1 == pdt0 + timedelta(seconds=4),
              f"pdt1={pdt1} expected {pdt0 + timedelta(seconds=4)}"),
    ])

    # Elapsed secs tag
    playlist_elapsed = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXT-X-NET-LIVE-VIDEO-ELAPSED-SECS:18248.0
#EXTINF:4.000,
seg_001.ts
"""
    r2 = parse_playlist(playlist_elapsed)
    record("U03e", "parse_playlist elapsed secs", [
        ok_if(r2["elapsed"] == 18248.0, f"elapsed={r2['elapsed']}"),
    ])

    # EXT-X-ENDLIST
    playlist_ended = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:1
#EXTINF:4.000,
seg_001.ts
#EXT-X-ENDLIST
"""
    r3 = parse_playlist(playlist_ended)
    record("U03f", "parse_playlist endlist flag", [
        ok_if(r3["ended"] is True, "ended should be True"),
    ])

    # No PDT tag — segments should have None PDT
    playlist_no_pdt = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:5
#EXTINF:2.000,
seg_001.ts
"""
    r4 = parse_playlist(playlist_no_pdt)
    record("U03g", "parse_playlist no PDT tag yields None", [
        ok_if(r4["segments"][0][0] is None, "expected None PDT"),
    ])

    # PDT seed propagation — no PDT tag but seed provided
    seed = datetime(2026, 3, 8, 6, 10, 5, 0, tzinfo=timezone.utc)
    r5 = parse_playlist(playlist_no_pdt, seed_pdt=seed)
    record("U03h", "parse_playlist seed_pdt used when no PDT tag", [
        ok_if(r5["segments"][0][0] == seed, f"got {r5['segments'][0][0]}"),
    ])

    # Prefetch segments
    playlist_prefetch = """#EXTM3U
#EXT-X-MEDIA-SEQUENCE:10
#EXT-X-PROGRAM-DATE-TIME:2026-03-08T06:10:05.000Z
#EXT-X-PREFETCH:https://cdn.kick.com/prefetch_001.ts
#EXT-X-PREFETCH:https://cdn.kick.com/prefetch_002.ts
"""
    r6 = parse_playlist(playlist_prefetch)
    record("U03i", "parse_playlist prefetch segments", [
        ok_if(len(r6["prefetch"]) == 2, f"prefetch count={len(r6['prefetch'])}"),
        ok_if(r6["prefetch"][0][1] == "https://cdn.kick.com/prefetch_001.ts",
              f"url={r6['prefetch'][0][1]}"),
    ])
    p0 = r6["prefetch"][0][0]
    p1 = r6["prefetch"][1][0]
    record("U03j", "parse_playlist prefetch PDT advances", [
        ok_if(p1 == p0 + timedelta(seconds=2), f"p1={p1}"),
    ])

    # Empty playlist
    r7 = parse_playlist("")
    record("U03k", "parse_playlist empty input", [
        ok_if(r7["sequence"] == 0,       "sequence should be 0"),
        ok_if(r7["segments"] == [],      "segments should be empty"),
        ok_if(r7["prefetch"] == [],      "prefetch should be empty"),
        ok_if(r7["elapsed"]  is None,    "elapsed should be None"),
        ok_if(r7["ended"]    is False,   "ended should be False"),
    ])


# ══════════════════════════════════════════════════════════════════════════════
# INTERACTIVE LIVE TESTS
# ══════════════════════════════════════════════════════════════════════════════

def prompt(msg, default=""):
    try:
        val = input(msg).strip()
        return val if val else default
    except (EOFError, KeyboardInterrupt):
        return default


def ask_yn(question, default="y"):
    marker = "[Y/n]" if default == "y" else "[y/N]"
    ans = prompt(f"  {question} {marker}: ", default).lower()
    return ans in ("y", "yes", "")


def live_pass(tid, name, notes=""):
    RESULTS.append(TestResult(tid, name, True, notes))
    print(f"  {green('✓ PASS')}  {dim(tid)}  {name}")


def live_fail(tid, name, notes=""):
    RESULTS.append(TestResult(tid, name, False, notes))
    print(f"  {red('✗ FAIL')}  {dim(tid)}  {name}")
    if notes: print(f"        {red('↳')} {notes}")


def run_and_watch(cmd_args, cfg, duration=None):
    """
    Run ksa.py and stream its output to the terminal.
    On Unix: uses a PTY so Rich renders colors and table borders correctly.
    On Windows: falls back to subprocess.PIPE (Rich output will be plain text).
    Auto-stop after `duration` seconds if given.
    Returns (returncode, combined_output_str).
    """
    import os as _os, shutil as _shutil, sys as _sys

    cmd = KSA + ["--config", str(cfg)] + [str(a) for a in cmd_args]
    print(f"\n  {dim('$')} {' '.join(str(c) for c in cmd)}")
    print(f"  {dim('─' * 62)}")

    cols = _shutil.get_terminal_size().columns
    rows = _shutil.get_terminal_size().lines

    _env = _os.environ.copy()
    _env['COLUMNS']    = str(cols)
    _env['LINES']      = str(rows)
    _env['TERM']       = _os.environ.get('TERM', 'xterm-256color')
    _env['PYTHONUTF8'] = '1'  # ensure UTF-8 output on Windows

    buf = []

    if _sys.platform != 'win32':
        # Unix: PTY keeps Rich colours and table borders intact
        import pty as _pty, fcntl as _fcntl, termios as _termios, struct as _struct
        master_fd, slave_fd = _pty.openpty()
        win = _struct.pack('HHHH', rows, cols, 0, 0)
        _fcntl.ioctl(master_fd, _termios.TIOCSWINSZ, win)
        proc = subprocess.Popen(
            cmd, stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            close_fds=True, env=_env,
        )
        _os.close(slave_fd)

        def reader():
            import errno as _errno
            while True:
                try:
                    data = _os.read(master_fd, 4096)
                    if not data:
                        break
                    text = data.decode('utf-8', errors='replace')
                    print(text, end="", flush=True)
                    buf.append(text)
                except OSError as e:
                    if e.errno in (_errno.EIO, _errno.EBADF):
                        break

        t = threading.Thread(target=reader, daemon=True)
        t.start()

        def _stop():
            try: _os.close(master_fd)
            except OSError: pass
            t.join(timeout=3)

    else:
        # Windows: plain pipe — Rich output will lack colour but text is correct
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=_env, text=True, encoding='utf-8', errors='replace',
        )

        def reader():
            for line in proc.stdout:
                print(line, end="", flush=True)
                buf.append(line)

        t = threading.Thread(target=reader, daemon=True)
        t.start()

        def _stop():
            t.join(timeout=3)

    def _send_stop():
        # On Windows CTRL_C_EVENT propagates to the whole process group and
        # kills the test runner too — use terminate() instead.
        try:
            if _sys.platform == 'win32':
                proc.terminate()
            else:
                proc.send_signal(signal.SIGINT)
        except (ProcessLookupError, OSError):
            pass

    try:
        if duration:
            time.sleep(duration)
            _send_stop()
        else:
            print(f"\n  {yellow('Press Enter to stop...')}", flush=True)
            try: input()
            except (EOFError, KeyboardInterrupt): pass
            _send_stop()
    except KeyboardInterrupt:
        _send_stop()

    try: proc.wait(timeout=8)
    except subprocess.TimeoutExpired: proc.kill()
    except KeyboardInterrupt:
        proc.kill()
        raise

    _stop()
    print(f"  {dim('─' * 62)}")
    return proc.returncode, "".join(buf)


def live_cfg(channels, output_dir):
    t = Path(tempfile.mkdtemp(prefix="ksa_live_"))
    p = t / "watchlist.json"
    p.write_text(json.dumps({
        "output_dir": str(output_dir), "channels": channels,
        "auto_merge": True, "backfill": True,
    }, indent=2))
    return p


def find_latest_session(output_dir, username):
    """Return most recently modified session dir for username, or None."""
    if not output_dir.exists():
        return None
    matches = sorted(
        [d for d in output_dir.iterdir()
         if d.is_dir() and d.name.lower().startswith(username.lower() + "_")
         and (d / "segments").exists()],
        key=lambda d: d.stat().st_mtime,
        reverse=True,
    )
    return matches[0] if matches else None


def run_live_tests(live_ch, backfill_ch, session_path, real_output_dir):
    # Populated by T14 so T24-T28 can auto-discover the session.
    # session_path (manual) takes priority; used as fallback for isolated -k runs.
    _auto_session = [None]  # list so closure can write to it

    group("Group 3 — Monitor [LIVE]")

    # T12 ── Offline Rich UI
    tid, name = "T12", "Monitor offline channel — Rich UI renders, clean Ctrl+C"
    if not FILTER_IDS or tid in FILTER_IDS:
        print(f"\n  {cyan(tid)} {name}")
        print(f"  {dim('Auto-stopping after 30s. Channel: ksa_offline_test (guaranteed offline).')}")
        cfg = live_cfg(["ksa_offline_test"], real_output_dir)
        rc, out = run_and_watch(["--no-backfill"], cfg, duration=30)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        ok = ask_yn("Did the Rich table render (o WAITING row) and exit cleanly?")
        (live_pass if ok else live_fail)(tid, name)

    # T13 ── Live stream detected
    tid, name = "T13", "Monitor detects live stream, poller starts"
    if (not FILTER_IDS or tid in FILTER_IDS) and live_ch:
        print(f"\n  {cyan(tid)} {name}")
        print(f"  {dim('Channel:')} {live_ch}  {dim('— running 35s then auto-stopping.')}")
        cfg = live_cfg([live_ch], real_output_dir)
        rc, out = run_and_watch(["--no-backfill"], cfg, duration=35)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        ok = ask_yn("LIVE confirmed + Poller running messages? ● LIVE in table?")
        (live_pass if ok else live_fail)(tid, name)
    elif not live_ch:
        skip(tid, name, "no live channel provided")

    # T14 ── Auto-backfill alongside live
    tid, name = "T14", "Auto-backfill runs alongside live capture"
    if (not FILTER_IDS or tid in FILTER_IDS) and backfill_ch:
        print(f"\n  {cyan(tid)} {name}")
        print(f"  {dim('Channel:')} {backfill_ch}  {dim('— 60s run.')}")
        cfg = live_cfg([backfill_ch], real_output_dir)
        rc, out = run_and_watch([], cfg, duration=60)
        # Auto-discover the session created during T14 for use in T24-T28
        if _auto_session[0] is None:
            found = find_latest_session(real_output_dir, backfill_ch)
            if found:
                _auto_session[0] = found
                print(f"  {dim('Session captured for T24-T28:')} {found.name}")
        shutil.rmtree(cfg.parent, ignore_errors=True)
        checks = [
            ask_yn("'Stream was already running' + backfill started?"),
            ask_yn("'N segments to download | workers=8' shown?"),
            ask_yn("Table showed '↓ running' in Backfill column?"),
            ask_yn("Ctrl+C showed 'interrupted at N/total, resume anytime' (not 'complete')?"),
        ]
        (live_pass if all(checks) else live_fail)(tid, name,
            "" if all(checks) else "One or more checks failed")
    elif not backfill_ch:
        skip(tid, name, "no channel provided")

    # T15 ── Quality selection
    tid, name = "T15", "Quality selection (list / 720p60 / nonexistent)"
    if (not FILTER_IDS or tid in FILTER_IDS) and live_ch:
        print(f"\n  {cyan(tid)} {name}")
        cfg = live_cfg([live_ch], real_output_dir)

        print(f"  {dim('Step 1: --quality list (35s)')}")
        run_and_watch(["--quality", "list"], cfg, duration=35)
        q1 = ask_yn("Quality table shown with <-- best / <-- worst markers?")

        print(f"  {dim('Step 2: --quality 720p60 (25s)')}")
        run_and_watch(["--quality", "720p60", "--no-backfill"], cfg, duration=25)
        q2 = ask_yn("Log showed 'Quality selected: 720p60 (1280x720, ...)'?")

        print(f"  {dim('Step 3: --quality nonexistent (25s)')}")
        run_and_watch(["--quality", "nonexistent", "--no-backfill"], cfg, duration=25)
        q3 = ask_yn("WARN about quality not found + fallback to best?")

        shutil.rmtree(cfg.parent, ignore_errors=True)
        (live_pass if all([q1,q2,q3]) else live_fail)(tid, name,
            "" if all([q1,q2,q3]) else "One or more quality steps failed")
    elif not live_ch:
        skip(tid, name, "no live channel provided")

    # T16 ── Workers override
    tid, name = "T16", "Workers override (--workers 16)"
    if (not FILTER_IDS or tid in FILTER_IDS) and backfill_ch:
        print(f"\n  {cyan(tid)} {name}")
        cfg = live_cfg([backfill_ch], real_output_dir)
        run_and_watch(["--workers", "16"], cfg, duration=40)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        ok = ask_yn("Startup panel: 'Workers: 16'? Backfill log: 'workers=16'?")
        (live_pass if ok else live_fail)(tid, name)
    elif not backfill_ch:
        skip(tid, name, "no channel provided")

    # T17 ── Output dir override
    tid, name = "T17", "Output dir override (-o /tmp/ksa_test)"
    if (not FILTER_IDS or tid in FILTER_IDS) and live_ch:
        print(f"\n  {cyan(tid)} {name}")
        tmp_out = Path(tempfile.mkdtemp(prefix="ksa_out_"))
        cfg = live_cfg([live_ch], real_output_dir)
        run_and_watch(["-o", str(tmp_out), "--no-backfill"], cfg, duration=25)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        sessions = list(tmp_out.glob(f"{live_ch}_*"))
        ok = len(sessions) > 0
        if ok:   print(f"  {green('✓')} Session dir: {sessions[0].name}")
        else:    print(f"  {red('✗')} No session dir found under {tmp_out}")
        shutil.rmtree(tmp_out, ignore_errors=True)
        (live_pass if ok else live_fail)(tid, name,
            "" if ok else "No session dir created in override dir")
    elif not live_ch:
        skip(tid, name, "no live channel provided")

    # T18 ── Session resume
    tid, name = "T18", "Session resume continues from correct segment count"
    if (not FILTER_IDS or tid in FILTER_IDS) and live_ch:
        print(f"\n  {cyan(tid)} {name}")
        cfg = live_cfg([live_ch], real_output_dir)
        print(f"  {dim('Run 1: 60s capture')}")
        rc1, out1 = run_and_watch(["--no-backfill"], cfg, duration=60)
        m = re.search(r"segments=(\d+)", out1)
        seg_before = m.group(1) if m else "?"
        print(f"  {dim(f'Segments on first run: {seg_before}')}")
        print(f"  {dim('Run 2: resume (45s)')}")
        rc2, out2 = run_and_watch(["--no-backfill"], cfg, duration=45)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        resumed = has(out2, "Resuming existing session")
        cont    = has(out2, "resumed")
        (live_pass if resumed and cont else live_fail)(tid, name,
            "" if resumed and cont else
            f"resumed={resumed} cont={cont} (segs before: {seg_before})")
    elif not live_ch:
        skip(tid, name, "no live channel provided")

    # T19 ── Backfill window cap
    tid, name = "T19", "Backfill window cap (--backfill-window 00:30:00)"
    if (not FILTER_IDS or tid in FILTER_IDS) and backfill_ch:
        print(f"\n  {cyan(tid)} {name}")
        cfg = live_cfg([backfill_ch], real_output_dir)
        rc, out = run_and_watch(["--backfill-window", "00:30:00"], cfg, duration=45)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        ok = has(out, "Backfill window: last 00:30:00")
        (live_pass if ok else live_fail)(tid, name,
            "" if ok else "No 'Backfill window: last 00:30:00' in output")
    elif not backfill_ch:
        skip(tid, name, "no channel provided")

    group("Group 5 — Backfill [LIVE]")

    # Resolve which session to use for T24-T28:
    #   1. auto-captured by T14 (_auto_session[0])
    #   2. manually provided at startup (session_path) — used for isolated -k runs
    #   3. neither → skip with a hint
    _effective_session = _auto_session[0] or (Path(session_path) if session_path else None)

    if _effective_session:
        sd     = _effective_session
        uname  = sd.name.split("_")[0]
        tmp_cf = live_cfg([uname], real_output_dir)
        src    = "auto-captured" if _auto_session[0] else "manually provided"
        print(f"  {dim(f'Using session ({src}):')} {sd.name}")

        tid, name = "T24", "Manual --backfill on incomplete session"
        if not FILTER_IDS or tid in FILTER_IDS:
            print(f"\n  {cyan(tid)} {name}")
            run_and_watch(["--backfill", str(sd)], tmp_cf, duration=60)
            ok = ask_yn("Progress shown (N segs | X GB | Y MB/s), no 0.0 MB/s lines?")
            (live_pass if ok else live_fail)(tid, name)

        tid, name = "T25", "Backfill resume skips cached segments"
        if not FILTER_IDS or tid in FILTER_IDS:
            print(f"\n  {cyan(tid)} {name}")
            run_and_watch(["--backfill", str(sd)], tmp_cf, duration=30)
            ok = ask_yn("Output showed 'N already on disk' in the VOD summary line?")
            (live_pass if ok else live_fail)(tid, name)

        tid, name = "T26", "Backfill --last 00:30:00"
        if not FILTER_IDS or tid in FILTER_IDS:
            print(f"\n  {cyan(tid)} {name}")
            run_and_watch(["--backfill", str(sd), "--last", "00:30:00"], tmp_cf, duration=25)
            ok = ask_yn("Only last 30 minutes targeted?")
            (live_pass if ok else live_fail)(tid, name)

        tid, name = "T27", "Backfill --from 01:00:00 --to 02:00:00"
        if not FILTER_IDS or tid in FILTER_IDS:
            print(f"\n  {cyan(tid)} {name}")
            run_and_watch(["--backfill", str(sd), "--from", "01:00:00", "--to", "02:00:00"],
                          tmp_cf, duration=25)
            ok = ask_yn("Only 1h–2h segment range targeted?")
            (live_pass if ok else live_fail)(tid, name)

        tid, name = "T28", "Backfill by username"
        if not FILTER_IDS or tid in FILTER_IDS:
            print(f"\n  {cyan(tid)} {name}  (username: {uname})")
            run_and_watch(["--backfill", uname], tmp_cf, duration=20)
            ok = ask_yn("Username resolved to session, backfill started?")
            (live_pass if ok else live_fail)(tid, name)

        shutil.rmtree(tmp_cf.parent, ignore_errors=True)
    else:
        hint = "run full --live first, or use -k T24 and provide a session path"
        for tid, name in [("T24","Manual --backfill"), ("T25","Backfill resume"),
                          ("T26","Backfill --last"), ("T27","Backfill --from --to"),
                          ("T28","Backfill by username")]:
            if not FILTER_IDS or tid in FILTER_IDS:
                skip(tid, name, hint)

    group("Group 7 — End-to-End [LIVE]")

    tid, name = "T35", "Full end-to-end: capture → backfill → merge → play"
    if not FILTER_IDS or tid in FILTER_IDS:
        print(f"\n  {cyan(tid)} {name}")
        print(f"  {dim('This test requires a complete manual run. Steps:')}")
        print(f"  {dim('  1. python3 ksa.py                 (monitor live, 5+ mins)')}")
        print(f"  {dim('  2. python3 ksa.py --info <user>   (check coverage)')}")
        print(f"  {dim('  3. python3 ksa.py --backfill <u>  (if gaps remain)')}")
        print(f"  {dim('  4. python3 ksa.py --merge <user>  (produce .mp4)')}")
        print(f"  {dim('  5. Play the .mp4 — verify timestamps + no corruption')}")
        ok = ask_yn("Have you completed the full cycle and verified the .mp4?", default="n")
        (live_pass if ok else skip)(tid, name, "not yet completed" if not ok else "")

    group("Group 10 — Edge Cases [LIVE]")

    tid, name = "T40", "Network loss mid-backfill — warns, resumes"
    if not FILTER_IDS or tid in FILTER_IDS:
        ok = ask_yn("Tested network disconnect during backfill? "
                    "(WARN per seg, no crash, resumable)")
        (live_pass if ok else skip)(tid, name, "not yet tested" if not ok else "")

    tid, name = "T41", "Ctrl+C during ffmpeg merge — clean shutdown"
    if not FILTER_IDS or tid in FILTER_IDS:
        ok = ask_yn("Sent Ctrl+C mid-merge? (no traceback, taskbar clears)")
        (live_pass if ok else skip)(tid, name, "not yet tested" if not ok else "")

    tid, name = "T42", "Multiple channels — both rows in Rich table"
    if (not FILTER_IDS or tid in FILTER_IDS) and live_ch:
        print(f"\n  {cyan(tid)} {name}")
        cfg = live_cfg(["ksa_offline_test", live_ch], real_output_dir)
        run_and_watch(["--no-backfill"], cfg, duration=35)
        shutil.rmtree(cfg.parent, ignore_errors=True)
        ok = ask_yn("Two rows shown: one o WAITING (ksa_offline_test), one * LIVE?")
        (live_pass if ok else live_fail)(tid, name)
    elif not live_ch:
        skip(tid, name, "no live channel provided")


# ══════════════════════════════════════════════════════════════════════════════
# SUMMARY
# ══════════════════════════════════════════════════════════════════════════════

def print_summary():
    passed  = [r for r in RESULTS if r.passed is True]
    failed  = [r for r in RESULTS if r.passed is False]
    skipped = [r for r in RESULTS if r.passed is None]
    total   = len(passed) + len(failed)
    pct     = int(100 * len(passed) / total) if total else 0

    print(f"\n{'─'*60}")
    print(bold(f"  Results:  {green(str(len(passed)))} passed  "
               f"{red(str(len(failed)))} failed  "
               f"{yellow(str(len(skipped)))} skipped  ({pct}% pass rate)"))

    if failed:
        print(f"\n  {red(bold('Failed:'))}")
        for r in failed:
            print(f"    {dim(r.tid)}  {r.name}")
            if r.notes: print(f"         {dim('↳')} {r.notes}")

    if skipped:
        print(f"\n  {yellow('Skipped:')}")
        for r in skipped:
            print(f"    {dim(r.tid)}  {r.name}  {dim('(' + r.notes + ')')}")

    print()
    return len(failed) == 0


# ══════════════════════════════════════════════════════════════════════════════
# ENTRY POINT
# ══════════════════════════════════════════════════════════════════════════════

def main():
    global VERBOSE, FILTER_IDS

    parser = argparse.ArgumentParser(description="KSA Test Runner")
    parser.add_argument("--live", action="store_true", help="Run interactive live tests")
    parser.add_argument("-v",     action="store_true", help="Verbose output on pass")
    parser.add_argument("-k",     metavar="IDS",       help="Filter to specific test IDs")
    cli = parser.parse_args()

    VERBOSE = cli.v
    if cli.k:
        FILTER_IDS = set(cli.k.upper().split())

    if not (Path(__file__).parent.parent / "ksa.py").exists():
        print(red("ERROR: Run from the directory containing ksa.py"))
        sys.exit(1)

    print(bold(f"\n  KSA Test Runner  ·  {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"))
    print(dim(f"  Python: {sys.version.split()[0]}  ·  Platform: {sys.platform}"))
    if FILTER_IDS: print(dim(f"  Filter: {', '.join(sorted(FILTER_IDS))}"))
    mode = "automated + live" if cli.live else "automated only  (add --live for live tests)"
    print(dim(f"  Mode: {mode}"))

    group("Group 1 — Installation")
    test_T01(); test_T02()

    group("Group 2 — Watchlist Management")
    test_T03_to_T10()

    group("Group 3 — Monitor (offline portion)")
    test_T11()

    group("Group 4 — Info Command")
    test_T20_to_T23()

    group("Group 5 — Backfill (offline portion)")
    test_T29()

    group("Group 6 — Merge Command")
    test_T30_to_T33(); test_T34()

    group("Group 8 — Log File")
    test_T36()

    group("Group 9 — Cross-Platform")
    test_T37()

    group("Group 10 — Edge Cases")
    test_T39()

    group("Group 11 — Unit Tests (pure functions)")
    test_unit_parse_hhmmss()
    test_unit_segment_filename()
    test_unit_parse_playlist()

    if cli.live:
        print(f"\n{bold(cyan('═' * 60))}")
        print(bold(cyan('  LIVE TEST SETUP')))
        print(cyan('═' * 60))
        print(textwrap.dedent("""
          Each live test runs for a set duration and auto-stops.
          You just watch and answer Y/N questions.
        """))

        live_ch     = prompt("  Channel that is CURRENTLY LIVE (blank to skip live tests): ")
        backfill_ch = prompt(
            f"  Channel live for >10 min, for backfill tests (blank = {live_ch or 'skip'}): ",
            live_ch)
        # Only ask for a session path when running T24-T28 in isolation (-k).
        # In a full --live run, T14 auto-captures one.
        isolated_backfill = bool(FILTER_IDS) and FILTER_IDS.issubset({'T24','T25','T26','T27','T28'})
        session_path = None
        if isolated_backfill:
            session_path = prompt(
                "  Running backfill tests in isolation.\n"
                "  Path to an existing session dir (e.g. recordings/xqc_...) : ")
            if session_path and not Path(session_path).exists():
                print(f"  {yellow('Path not found — skipping T24-T28')}")
                session_path = None
        else:
            print(f"  {dim('T24-T28: session auto-captured during T14.')}")

        # Find actual output dir from real watchlist.json
        real_output_dir = Path("recordings")
        if Path("watchlist.json").exists():
            try:
                d = json.loads(Path("watchlist.json").read_text())
                real_output_dir = Path(d.get("output_dir", "recordings"))
            except Exception:
                pass

        run_live_tests(
            live_ch       = live_ch or "",
            backfill_ch   = backfill_ch or live_ch or "",
            session_path  = session_path or None,
            real_output_dir = real_output_dir,
        )

    ok = print_summary()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
