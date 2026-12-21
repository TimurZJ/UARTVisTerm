#!/usr/bin/env python3
"""Short Tkinter font / DPI diagnostic.

Run this on any machine to find out whether Tk is using antialiased
FreeType/Xft fonts or silently falling back to unaliased X11 *bitmap*
fonts.  Bitmap fallback (common with a Conda Python that lacks Xft) makes
every label/button taller, which squeezes the vertical PanedWindow and
pushes the TX controls off the bottom of the Ввод TX frame.

    python3 check_tk_fonts.py

Healthy  : font system "xft", a TrueType family (DejaVu Sans / Noto Sans),
           linespace ~15-19 px, tk scaling <= 1.4.
Suspicious: font system "x11", family "fixed"/"Helvetica"/"courier",
           linespace >= 24 px, tk scaling > 1.4, or a conda interpreter path.
"""
import sys
import tkinter as tk
import tkinter.font as tkfont

# Families that only exist as X11 core (non-antialiased) fonts.
_BITMAP_FAMILIES = {
    "fixed", "helvetica", "courier", "times", "new century schoolbook",
    "symbol", "lucida", "charter", "clean",
    # URW / Adobe core fonts (what a non-Xft Tk build falls back to).
    "nimbus sans l", "nimbus mono l", "nimbus roman", "nimbus roman no9 l",
    "adobe helvetica", "urw",
}


def main():
    print("Python      :", sys.executable)
    print("Tk version  :", tk.TkVersion, " (Tcl", tk.TclVersion, ")")
    if "conda" in sys.executable.lower() or "miniconda" in sys.executable.lower():
        print("              <-- conda interpreter: Xft support is often missing")

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        print("No display  :", exc)
        return 1

    try:
        try:
            windowing = root.tk.call("tk", "windowingsystem")
        except tk.TclError:
            windowing = "?"
        print("Windowing   :", windowing)

        # Tk 8.6 on X11: 'xft' == antialiased FreeType, 'x11' == bitmap core.
        try:
            fontsystem = root.tk.call("::tk::pkgconfig", "get", "fontsystem")
        except tk.TclError:
            fontsystem = "unknown"
        print("Font system :", fontsystem,
              "(xft = antialiased, x11 = bitmap fallback)")

        try:
            scaling = float(root.tk.call("tk", "scaling"))
        except (tk.TclError, ValueError):
            scaling = float("nan")
        print("tk scaling  : %.3f  (values > 1.4 inflate point-sized fonts)"
              % scaling)

        tall = False
        for name in ("TkDefaultFont", "TkTextFont", "TkFixedFont", "TkMenuFont"):
            try:
                font = tkfont.nametofont(name)
                actual = font.actual()
                family = str(actual.get("family", "?"))
                line = font.metrics("linespace")
                flags = []
                if family.lower() in _BITMAP_FAMILIES:
                    flags.append("BITMAP FALLBACK")
                if line and line >= 24:
                    flags.append("TALL")
                    tall = True
                suffix = ("  <-- " + ", ".join(flags)) if flags else ""
                print("%-13s: family=%-22s size=%-4s linespace=%s%s"
                      % (name, family, actual.get("size"), line, suffix))
            except tk.TclError as exc:
                print("%-13s: <error: %s>" % (name, exc))

        suspect = (fontsystem != "xft") or scaling > 1.4 or tall
        print("\nVerdict     :",
              "SUSPECT (bitmap / inflated) -> use system python3 with Xft"
              if suspect else "OK (antialiased, sane scaling)")
    finally:
        root.destroy()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
