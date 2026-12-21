# python_c_serial.py
# FastSerialPort: ctypes binding around the native fast_serial C engine.
#
# The native library is optional. When build/libfast_serial.so (or the
# platform equivalent) is missing or cannot be loaded, FastSerialPort
# transparently falls back to the standard pyserial-based SerialPort so the
# application keeps working without any error.

import ctypes
import os
import platform
import queue
import threading
import time

from serial_plotter_core import (
    SerialPort,
    DEFAULT_MERGE_THRESHOLD_MS,
    _put_drop_oldest,
)
from serial_plotter_framing import create_framer

# uint16 length prefix in the native engine.
FS_MAX_PACKET = 65535


# ---------------------------------------------------------------------------
# Native library discovery / loading
# ---------------------------------------------------------------------------
def _lib_filename():
    system = platform.system()
    if system == "Windows":
        return "fast_serial.dll"
    if system == "Darwin":
        return "libfast_serial.dylib"
    return "libfast_serial.so"


def _candidate_paths():
    """Return candidate locations for the native library, most specific first."""
    here = os.path.dirname(os.path.abspath(__file__))
    name = _lib_filename()
    return [
        os.path.join(here, "build", name),
        os.path.join(here, name),
    ]


_LIB_CACHE = {"loaded": False, "lib": None, "path": None, "error": None}


def _configure_library(lib):
    """Declare ctypes signatures for the exported C API."""
    lib.fs_open.restype = ctypes.c_void_p
    lib.fs_open.argtypes = [
        ctypes.c_char_p, ctypes.c_int, ctypes.c_int,
        ctypes.c_char_p, ctypes.c_int,
    ]
    lib.fs_close.restype = None
    lib.fs_close.argtypes = [ctypes.c_void_p]
    lib.fs_write.restype = ctypes.c_int
    lib.fs_write.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int]
    lib.fs_read_packet.restype = ctypes.c_int
    lib.fs_read_packet.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
    ]
    lib.fs_set_idle_gap_ms.restype = None
    lib.fs_set_idle_gap_ms.argtypes = [ctypes.c_void_p, ctypes.c_int]


def load_fast_library():
    """Load the native library once.

    Returns:
        (lib, path) when available, otherwise (None, None). The result is
        cached so repeated calls do not hit the filesystem or dlopen again.
    """
    if _LIB_CACHE["loaded"]:
        return _LIB_CACHE["lib"], _LIB_CACHE["path"]

    _LIB_CACHE["loaded"] = True
    for path in _candidate_paths():
        if not os.path.isfile(path):
            continue
        try:
            lib = ctypes.CDLL(path)
            _configure_library(lib)
            _LIB_CACHE.update(lib=lib, path=path, error=None)
            return lib, path
        except Exception as e:  # missing symbol / wrong arch / permissions
            _LIB_CACHE["error"] = f"{path}: {e}"
    return None, None


def fast_backend_available():
    """True when the native fast serial library is present and loadable."""
    lib, _ = load_fast_library()
    return lib is not None


def fast_backend_status():
    """Return a human-readable status string for the fast backend."""
    lib, path = load_fast_library()
    if lib is not None:
        return f"available ({path})"
    err = _LIB_CACHE.get("error")
    if err:
        return f"unavailable ({err})"
    return "unavailable (build/libfast_serial.* not found)"


# ---------------------------------------------------------------------------
# FastSerialPort
# ---------------------------------------------------------------------------
class FastSerialPort(SerialPort):
    """Serial backend backed by the native C engine.

    API-compatible with SerialPort. If the native library is unavailable (or
    fails to open the port), all calls delegate to the standard pyserial
    implementation so the caller never has to special-case the fallback.
    """

    def __init__(self, *args, **kwargs):
        # Initialise fast-state first: overridden set_framing_config() is
        # invoked from SerialPort.__init__ and must find these attributes.
        self._lib = None
        self._handle = None
        self._fast_active = False
        super().__init__(*args, **kwargs)

    # -- configuration -----------------------------------------------------
    def _apply_idle_gap(self):
        """Push the current idle gap to the native engine (live update)."""
        if not getattr(self, "_fast_active", False):
            return
        h = getattr(self, "_handle", None)
        lib = getattr(self, "_lib", None)
        if h and lib:
            try:
                lib.fs_set_idle_gap_ms(h, int(self.merge_threshold_ms))
            except Exception:
                pass

    def set_framing_config(self, config):
        result = super().set_framing_config(config)
        self._apply_idle_gap()
        return result

    def set_merge_threshold_ms(self, value):
        result = super().set_merge_threshold_ms(value)
        self._apply_idle_gap()
        return result

    def set_rx_processor(self, rx_processor):
        """Set the zero-arg callable returning the active RX processor."""
        self.rx_processor = rx_processor

    # -- lifecycle ---------------------------------------------------------
    def connect(self, port_name, baudrate):
        lib, _path = load_fast_library()
        if lib is None:
            # Graceful fallback: behave exactly like the standard backend.
            self.status_queue.put_status(
                self.process_name, "running",
                "Fast backend unavailable; using standard pyserial",
            )
            return super().connect(port_name, baudrate)

        self._lib = lib
        port = port_name
        if not port.startswith(("/dev/", "COM")):
            port = f"/dev/{port}"

        errbuf = ctypes.create_string_buffer(256)
        gap_ms = int(getattr(self, "merge_threshold_ms",
                             DEFAULT_MERGE_THRESHOLD_MS) or 0)
        handle = lib.fs_open(
            port.encode("utf-8", errors="replace"),
            int(baudrate),
            gap_ms,
            errbuf,
            len(errbuf),
        )
        if not handle:
            msg = errbuf.value.decode("utf-8", errors="replace") or "fs_open failed"
            _put_drop_oldest(self.log_queue, {"error": msg})
            self.status_queue.put_status(self.process_name, "error", msg)
            # Fall back so a broken native lib does not break the app.
            return super().connect(port_name, baudrate)

        self._handle = handle
        self._fast_active = True
        self.port = port_name
        self.baudrate = baudrate
        self.running = True
        self._cleaned_up = False

        # Drop stale TX commands queued before a (re)connect.
        while True:
            try:
                self.send_queue.get_nowait()
            except queue.Empty:
                break

        self.status_queue.put_status(
            self.process_name, "started", f"Connected (fast C) to {port_name}")
        self.thread = threading.Thread(target=self._fast_reader, daemon=True)
        self.thread.start()
        return True

    def disconnect(self):
        if not self._fast_active:
            return super().disconnect()
        if self.running:
            self.running = False
            if self.thread:
                self.thread.join(timeout=1)
            self._cleanup_fast()

    # -- internals ---------------------------------------------------------
    def _cleanup_fast(self):
        if self._cleaned_up:
            return
        self._cleaned_up = True
        h = self._handle
        self._handle = None
        self._fast_active = False
        if h and self._lib:
            try:
                self._lib.fs_close(h)
            except Exception:
                pass
        self.running = False
        self.status_queue.put_status(self.process_name, "exited", "Serial port closed")

    def _fast_drain_tx(self):
        """Move queued TX commands into the native TX ring."""
        lib = self._lib
        h = self._handle
        try:
            while True:
                msg = self.send_queue.get_nowait()
                if isinstance(msg, str):
                    payload = msg if msg.endswith(("\n", "\r")) else f"{msg}\n"
                    data = payload.encode("utf-8", errors="replace")
                    _put_drop_oldest(self.log_queue, {"tx": msg.rstrip("\r\n")})
                else:
                    data = bytes(msg)
                    _put_drop_oldest(self.log_queue, {"tx": msg})
                if data:
                    cbuf = (ctypes.c_char * len(data)).from_buffer_copy(data)
                    lib.fs_write(h, cbuf, len(data))
        except queue.Empty:
            pass
        except Exception as e:
            _put_drop_oldest(self.log_queue, {"error": f"Send: {e}"})

    def _fast_reader(self):
        lib = self._lib
        h = self._handle
        self.status_queue.put_status(
            self.process_name, "running", "Fast serial reader started")

        buf = ctypes.create_string_buffer(FS_MAX_PACKET)
        applied = self.framing_config
        framer = create_framer(applied, self._emit_framing_event)

        try:
            while self.running and not self.exit_signal.is_set():
                # 0. Apply live framing changes (no reconnect).
                config = self.framing_config
                if config != applied:
                    try:
                        for packet in framer.flush():
                            self._process_packet(packet)
                    except Exception:
                        pass
                    framer = create_framer(config, self._emit_framing_event)
                    applied = config
                    self._apply_idle_gap()

                # 1. TX
                self._fast_drain_tx()

                # 2. RX: the native engine already slices IDLE packets.
                n = lib.fs_read_packet(h, buf, FS_MAX_PACKET, 20)
                if n > 0:
                    chunk = bytes(buf.raw[:n])
                    now = time.time()
                    if applied.mode == "idle":
                        # Native IDLE framing is authoritative: no extra merge
                        # delay from the Python framer.
                        self._process_packet(chunk)
                    else:
                        for packet in framer.feed(chunk, now):
                            self._process_packet(packet)
                elif n < 0:
                    error_msg = "Fast serial read error"
                    _put_drop_oldest(self.log_queue, {"error": error_msg})
                    self.status_queue.put_status(
                        self.process_name, "error", error_msg)
                    self.running = False
                    break
                # n == 0 -> timeout, loop again
        finally:
            try:
                for packet in framer.flush():
                    self._process_packet(packet)
            except Exception:
                pass
            self._cleanup_fast()
