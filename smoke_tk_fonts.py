#!/usr/bin/env python3
"""Smoke test for tk_font_compat (detection, fallback, re-exec).

Run under the interpreter you want to test, e.g. Anaconda's python:

    /home/mylabpc2/anaconda3/bin/python smoke_tk_fonts.py

Checks:
  [1] xft_available() reports the current interpreter's backend.
  [2] configure_tk_fonts(auto_reexec=False) shrinks fonts + scaling.
  [3] configure_tk_fonts(auto_reexec=True) in a child process either
      re-execs into /usr/bin/python3 (Xft OK) or falls back in place.
"""
import os
import subprocess
import sys
import tkinter as tk
import tkinter.font as tkfont

import tk_font_compat as fc


def check_detection():
    root = tk.Tk()
    try:
        print("[1] interpreter  :", sys.executable)
        print("[1] xft_available:", fc.xft_available(root))
    finally:
        root.destroy()


def check_fallback():
    root = tk.Tk()
    try:
        fc.configure_tk_fonts(root, auto_reexec=False)
        sizes = {n: tkfont.nametofont(n).cget("size")
                 for n in ("TkDefaultFont", "TkTextFont", "TkMenuFont")}
        print("[2] scaling      :", root.tk.call("tk", "scaling"))
        print("[2] font sizes   :", sizes)
    finally:
        root.destroy()


def check_reexec():
    """Spawn a child that calls auto_reexec=True and reports where it lands."""
    env = dict(os.environ)
    env["SMOKE_REEXEC_CHILD"] = "1"
    result = subprocess.run([sys.executable, os.path.abspath(__file__)],
                            env=env, capture_output=True, text=True, timeout=90)
    out = (result.stdout + result.stderr).strip()
    print("[3]", out or "<no output>")
    print("[3] returncode   :", result.returncode)


def _reexec_child():
    """Child entry: exercise the auto re-exec path once."""
    root = tk.Tk()
    try:
        fc.configure_tk_fonts(root, auto_reexec=True)
        print("after_reexec     :", sys.executable,
              "xft=", fc.xft_available(root))
    finally:
        # configure_tk_fonts() destroys the root itself just before re-exec,
        # so this is only reached on the non-re-exec / fallback path.
        try:
            root.destroy()
        except tk.TclError:
            pass


if __name__ == "__main__":
    if os.environ.get("SMOKE_REEXEC_CHILD"):
        _reexec_child()
        raise SystemExit(0)
    print("=== tk_font_compat smoke test ===")
    print("cwd              :", os.getcwd())
    check_detection()
    check_fallback()
    check_reexec()
