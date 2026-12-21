# serial_plotter_backend.py
# Serial backend selection: standard pyserial (default) or the native fast C
# engine. Provides a factory used by the GUI/connect path and helpers for the
# menu/status display.

from serial_plotter_core import SerialPort

# Backend identifiers persisted in gui_settings.json.
BACKEND_STANDARD = "standard"
BACKEND_FAST = "fast"
DEFAULT_BACKEND = BACKEND_STANDARD

BACKEND_CHOICES = (BACKEND_STANDARD, BACKEND_FAST)


def normalize_backend(value):
    """Map a stored/UI value to a canonical backend identifier."""
    v = str(value or "").strip().lower()
    if v in ("fast", "fast_c", "c", "native", "fast c"):
        return BACKEND_FAST
    return BACKEND_STANDARD


def fast_available():
    """True when the native fast backend can be loaded.

    Never raises: a missing build/ folder or library simply returns False.
    """
    try:
        from python_c_serial import fast_backend_available
        return bool(fast_backend_available())
    except Exception:
        return False


def backend_status_text(backend):
    """Human-readable description of a backend and its availability."""
    backend = normalize_backend(backend)
    if backend == BACKEND_FAST:
        try:
            from python_c_serial import fast_backend_status
            return f"fast C: {fast_backend_status()}"
        except Exception as e:
            return f"fast C: unavailable ({e})"
    return "standard: pyserial"


def create_serial_port(backend, *args, **kwargs):
    """Create a serial backend instance for the requested mode.

    The fast backend transparently falls back to the standard implementation
    when the native library is absent, so this never fails due to a missing
    build/ directory.
    """
    backend = normalize_backend(backend)
    if backend == BACKEND_FAST:
        try:
            from python_c_serial import FastSerialPort
            return FastSerialPort(*args, **kwargs)
        except Exception as e:
            print(f"[BACKEND] Fast backend init failed, using standard: {e}")
    return SerialPort(*args, **kwargs)
