# serial_plotter_status.py
# Application status bus: a thread-safe queue that ANY source (GUI, serial
# core, RX plugins, ...) can push human-readable status messages into, and
# the GUI drains into the "Status" text subwindow on its periodic tick.
#
# Usage from any module / plugin:
#     from serial_plotter_status import post_status
#     post_status("robot_servo", "PKT OK: cmd=TELEMETRY_TICK", level="ok")
#
# Message format (dict):
#     {"ts": float, "source": str, "level": str, "message": str}
# Levels: "info" (default), "ok" (green), "warn" (orange), "error" (red).

import queue
import time

# Single shared bus for the whole application
_status_queue = queue.Queue()

# GUI keeps at most this many lines in the Status widget
MAX_GUI_LINES = 1000

_LEVELS = ("info", "ok", "warn", "error")


def post_status(source, message, level="info"):
    """Push a status message from any source (thread-safe, non-blocking).

    Args:
        source: short origin tag, e.g. "robot_servo", "gui", "serial_port"
        message: human-readable text (may be multi-part, keep it single-line)
        level: "info" | "ok" | "warn" | "error" (drives the text colour)
    """
    _status_queue.put({
        "ts": time.time(),
        "source": str(source),
        "level": level if level in _LEVELS else "info",
        "message": str(message),
    })


def drain_status():
    """Drain ALL pending status messages (called from the GUI main thread).

    Returns:
        list of status dicts in arrival order (empty list if none pending).
    """
    items = []
    while True:
        try:
            items.append(_status_queue.get_nowait())
        except queue.Empty:
            return items
