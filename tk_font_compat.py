# tk_font_compat.py
"""Xft / font-compatibility helpers for the UART visual terminal.

Anaconda's Tk is frequently built without Xft (``--enable-xft``), so Tk
falls back to the legacy X11 *core* bitmap fonts (``nimbus sans l``).  Those
ignore the requested family, render jagged, and can inflate widget heights
enough to push the Ввод TX controls off the bottom of the window.

This module detects that situation, optionally restarts the process under a
system Python that ships an Xft-enabled Tk, and otherwise shrinks the bitmap
fonts / resets ``tk scaling`` so the layout still fits.

Environment switches:
    UARTVIS_SYSTEM_PYTHON=<path>  interpreter to re-exec into
                                  (default /usr/bin/python3)
    UARTVIS_NO_REEXEC=1           disable the automatic re-exec
    UARTVIS_REEXEC=1              set internally to stop re-exec loops
"""
import os
import subprocess
import sys
import tkinter as tk
import tkinter.font as tkfont

_REEXEC_FLAG = "UARTVIS_REEXEC"
_NO_REEXEC_FLAG = "UARTVIS_NO_REEXEC"
_DEFAULT_SYSTEM_PYTHON = "/usr/bin/python3"
# Named fonts the app reconfigures in SerialPlotter._setup_fonts().
_FONT_NAMES = (
    "TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
    "TkCaptionFont", "TkTooltipFont", "TkFixedFont",
)


def xft_available(root):
    """Return True when Tk uses the antialiased Xft font backend."""
    try:
        return root.tk.call("::tk::pkgconfig", "get", "fontsystem") == "xft"
    except tk.TclError:
        # Older/custom Tk builds (e.g. Anaconda) lack ::tk::pkgconfig.
        return False


def configure_tk_fonts(root, auto_reexec=True, fallback_size=8):
    """Make the app usable when Tk lacks Xft.

    1. If Xft is present, do nothing and return True.
    2. Else, if *auto_reexec* is set, restart under the system Python (which
       has an Xft-enabled Tk) when that interpreter can import the app's
       dependencies.  On success the process is replaced (never returns).
    3. Else, reset ``tk scaling`` to 1.0 and shrink the named fonts to
       *fallback_size* so the bitmap fonts stop inflating the widgets.

    Returns True when running under Xft, False when the compact-font fallback
    was applied.
    """
    if xft_available(root):
        return True

    if auto_reexec and _reexec_with_system_python(root):
        return True  # not reached: os.execv replaced the process

    _apply_compact_fonts(root, fallback_size)
    return False


def _system_python():
    """Interpreter to re-exec into (override with UARTVIS_SYSTEM_PYTHON)."""
    return os.environ.get("UARTVIS_SYSTEM_PYTHON", _DEFAULT_SYSTEM_PYTHON)


def _reexec_with_system_python(root):
    """Best-effort restart under a system Python that has Xft.

    Returns True only when ``os.execv`` was attempted; returns False (without
    restarting) when re-exec is disabled, already done, impossible, or the
    target interpreter cannot import the app's dependencies.  The temporary
    root window is destroyed just before the switch so no window flickers and
    no X11 socket is inherited by the re-exec'd process.
    """
    target = _system_python()
    if os.environ.get(_NO_REEXEC_FLAG):
        return False
    if os.environ.get(_REEXEC_FLAG):
        return False  # already restarted once -> never loop
    if getattr(sys, "frozen", False):
        return False  # PyInstaller/AppImage: no separate interpreter
    try:
        if os.path.realpath(sys.executable) == os.path.realpath(target):
            return False  # already running under the target interpreter
    except OSError:
        return False
    if not (os.path.exists(target) and os.access(target, os.X_OK)):
        return False
    if not _can_import_deps(target):
        return False

    os.environ[_REEXEC_FLAG] = "1"
    # Close the temporary X11 connection before replacing the process image:
    # no window flicker, no dangling X socket in the new process.
    try:
        root.destroy()
    except tk.TclError:
        pass
    try:
        os.execv(target, [target, *sys.argv])
    except OSError as exc:
        print("[tk_font_compat] re-exec failed: %s" % exc, file=sys.stderr)
        return False
    return True


def _can_import_deps(python):
    """True when *python* can import the app's heavy dependencies."""
    try:
        result = subprocess.run(
            [python, "-c", "import tkinter, serial, matplotlib, numpy"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _apply_compact_fonts(root, size):
    """Reset scaling to 1.0 and shrink the Tk named fonts to *size*."""
    try:
        root.tk.call("tk", "scaling", 1.0)
    except tk.TclError:
        pass
    for name in _FONT_NAMES:
        try:
            tkfont.nametofont(name).configure(size=size)
        except tk.TclError:
            pass
