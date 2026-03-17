#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
taskbar.py - Windows taskbar progress bar support for KSA.

Uses ITaskbarList3 COM interface via ctypes.
No pip dependencies - pure stdlib.

States:
    set_progress(hwnd, value, total)  -> green progress bar
    set_indeterminate(hwnd)           -> pulsing yellow bar (unknown duration)
    set_error(hwnd)                   -> red bar (merge failed etc.)
    clear(hwnd)                       -> remove bar

Usage:
    from taskbar import TaskbarProgress
    tb = TaskbarProgress()
    tb.set_progress(500, 1000)   # 50%
    tb.set_indeterminate()       # merging
    tb.clear()                   # done
"""

import sys
import ctypes

# Only meaningful on Windows
_IS_WINDOWS = sys.platform == "win32"

# ITaskbarList3 progress states
TBPF_NOPROGRESS    = 0x0  # no bar
TBPF_INDETERMINATE = 0x1  # pulsing
TBPF_NORMAL        = 0x2  # green
TBPF_ERROR         = 0x4  # red
TBPF_PAUSED        = 0x8  # yellow


def _get_console_hwnd() -> int | None:
    """
    Returns the HWND of the taskbar-visible terminal window, or None.

    GetConsoleWindow() returns a PseudoConsoleWindow under Windows Terminal
    (conpty) which has no taskbar button. In that case we fall back to finding
    the Windows Terminal host window (CASCADIA_HOSTING_WINDOW_CLASS) via
    EnumWindows, which is the actual icon shown in the taskbar.
    """
    if not _IS_WINDOWS:
        return None
    try:
        user32  = ctypes.windll.user32
        kernel  = ctypes.windll.kernel32

        hwnd = kernel.GetConsoleWindow()
        if not hwnd:
            return None

        # Check if this is a PseudoConsoleWindow (Windows Terminal / conpty)
        cls_buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls_buf, 64)
        if cls_buf.value != "PseudoConsoleWindow":
            return hwnd  # Classic console — hwnd is the real taskbar window

        # Windows Terminal: find CASCADIA_HOSTING_WINDOW_CLASS via EnumWindows
        result = ctypes.c_void_p(0)
        EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(h, _):
            if not user32.IsWindowVisible(h):
                return True
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(h, buf, 64)
            if buf.value == "CASCADIA_HOSTING_WINDOW_CLASS":
                result.value = h
                return False  # stop enumeration
            return True

        user32.EnumWindows(EnumProc(_cb), 0)
        return result.value if result.value else hwnd  # fall back to original if not found

    except Exception:
        return None


class _TaskbarList3:
    """
    Thin wrapper around ITaskbarList3 COM interface.
    Instantiated once and reused.
    """
    _CLSID = "{56FDF344-FD6D-11d0-958A-006097C9A090}"
    _IID   = "{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}"

    def __init__(self):
        self._taskbar = None
        if not _IS_WINDOWS:
            return
        try:
            from ctypes import HRESULT
            import comtypes.client  # type: ignore
            # comtypes is not always available - fall back to raw ctypes
        except ImportError:
            pass

        try:
            # Raw ctypes COM approach - no comtypes needed.
            # CoInitialize must be called before any COM usage.
            ctypes.windll.ole32.CoInitialize(None)

            clsid  = ctypes.c_buffer(16)
            iid    = ctypes.c_buffer(16)
            ctypes.windll.ole32.CLSIDFromString(self._CLSID, clsid)
            ctypes.windll.ole32.IIDFromString(self._IID, iid)

            obj = ctypes.c_void_p()
            hr  = ctypes.windll.ole32.CoCreateInstance(
                clsid, None, 0x17,  # CLSCTX_ALL — required for shell COM objects
                iid, ctypes.byref(obj)
            )
            if hr == 0:
                self._taskbar = obj
                self._hr_init()
        except Exception:
            self._taskbar = None

    def _hr_init(self):
        """Must call HrInit (vtable index 3) before any other ITaskbarList methods."""
        if not self._taskbar or not _IS_WINDOWS:
            return
        try:
            vtbl_ptr = ctypes.cast(self._taskbar, ctypes.POINTER(ctypes.c_void_p))
            vtbl     = ctypes.cast(vtbl_ptr[0], ctypes.POINTER(ctypes.c_void_p))
            func_ptr = ctypes.cast(vtbl[3], ctypes.c_void_p)
            func     = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p)(func_ptr.value)  # type: ignore[attr-defined]
            func(self._taskbar)
        except Exception:
            pass

    def _vtbl_call(self, index: int, hwnd: int, *args):
        """Calls a method by vtable index on the COM object."""
        if not self._taskbar or not _IS_WINDOWS:
            return
        try:
            vtbl_ptr = ctypes.cast(self._taskbar, ctypes.POINTER(ctypes.c_void_p))
            vtbl     = ctypes.cast(vtbl_ptr[0], ctypes.POINTER(ctypes.c_void_p))
            func_ptr = ctypes.cast(vtbl[index], ctypes.c_void_p)

            # Build the function prototype: HRESULT (IUnknown*, HWND, ...)
            # WINFUNCTYPE and wintypes.HWND are Windows-only
            HWND     = ctypes.c_void_p
            argtypes = [ctypes.c_void_p, HWND] + [type(a) for a in args]
            func     = ctypes.WINFUNCTYPE(ctypes.HRESULT, *argtypes)(func_ptr.value)  # type: ignore[attr-defined]
            func(self._taskbar, hwnd, *args)
        except Exception:
            pass

    def set_value(self, hwnd: int, completed: int, total: int):
        # ITaskbarList3::SetProgressValue - vtable index 9
        self._vtbl_call(9, hwnd,
                        ctypes.c_ulonglong(completed),
                        ctypes.c_ulonglong(total))

    def set_state(self, hwnd: int, state: int):
        # ITaskbarList3::SetProgressState - vtable index 10
        self._vtbl_call(10, hwnd, ctypes.c_int(state))


# Module-level singleton and hwnd cached at import time
_tbl: _TaskbarList3 | None = None
_cached_hwnd: int | None = _get_console_hwnd()  # resolved once, same for all instances

def _get_tbl() -> _TaskbarList3:
    global _tbl
    if _tbl is None:
        _tbl = _TaskbarList3()
    return _tbl


class TaskbarProgress:
    """
    High-level interface for KSA to update the taskbar progress bar.
    Safe to use on non-Windows (all calls are no-ops).

    Example:
        tb = TaskbarProgress()
        tb.set_progress(downloaded, total)  # backfill progress
        tb.set_indeterminate()              # ffmpeg merging
        tb.clear()                          # done
    """

    def __init__(self, hwnd: int | None = None):
        self._hwnd = hwnd or _cached_hwnd

    def _ready(self) -> bool:
        return _IS_WINDOWS and self._hwnd is not None

    def set_progress(self, completed: int, total: int):
        """Green progress bar. completed/total are segment counts or byte counts."""
        if not self._ready() or total <= 0:
            return
        tbl = _get_tbl()
        tbl.set_state(self._hwnd, TBPF_NORMAL)
        tbl.set_value(self._hwnd, max(0, min(completed, total)), total)

    def set_indeterminate(self):
        """Pulsing yellow bar - use when duration is unknown (e.g. ffmpeg merge)."""
        if not self._ready():
            return
        _get_tbl().set_state(self._hwnd, TBPF_INDETERMINATE)

    def set_error(self):
        """Red bar - use on failure."""
        if not self._ready():
            return
        _get_tbl().set_state(self._hwnd, TBPF_ERROR)

    def clear(self):
        """Remove the progress bar."""
        if not self._ready():
            return
        tbl = _get_tbl()
        tbl.set_value(self._hwnd, 0, 1)  # reset value first
        tbl.set_state(self._hwnd, TBPF_NOPROGRESS)
