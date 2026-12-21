# serial_plotter_core.py
# Core infrastructure classes for the Serial Plotter application.
# Contains: configuration, ExitSignal, ProcessStatusQueue, ShutdownManager,
# SerialPort, DataLogger, and shared GUI utility functions.

import threading
import time
import queue
import os
import json
import tkinter as tk
from dataclasses import replace
import serial
import serial.tools.list_ports
from serial_plotter_data_parser import process_packet as _process_packet
from serial_plotter_logger import DataLogger
from serial_plotter_framing import (
    FramingConfig, create_framer, DEFAULT_IDLE_GAP_MS,
)


# === CONFIGURATION ===
DEFAULT_PORT = "ttyUSB0"
MAX_POINTS = 200
UPDATE_DELAY_MS = 50
DEFAULT_BAUDRATE = 9600
BAUDRATES = [9600, 19200, 38400, 57600, 115200]
SHUTDOWN_TIMEOUT = 2.0  # seconds
DEBUG_RX_OUTPUT = 0  # Print raw RX data to terminal for debugging

# Packet merge threshold: if consecutive chunks arrive within this time (ms),
# they are merged into a single packet. Increase this if your device sends data
# in fragments (e.g., "ADC+UART DMA st" + "arted").
# Default: 100ms — works well for most USB-serial adapters at 9600-115200 baud.
# 0 disables merging: every chunk returned by the serial driver is treated as
# a complete, as-is packet.
DEFAULT_MERGE_THRESHOLD_MS = DEFAULT_IDLE_GAP_MS

# TX history persistence — anchored to the user's home directory so it works
# regardless of the process working directory (read-only install dirs, etc.).
TX_HISTORY_FILE = os.path.join(
    os.path.expanduser("~"), ".serial_plotter_tx_history.json"
)
TX_HISTORY_MAX = 100


def _put_drop_oldest(q, item):
    """Non-blocking put that drops the oldest entry if a bounded queue is full.

    Prevents a stalled GUI (or any slow consumer) from blocking the serial
    reader thread and overflowing the hardware RX buffer.
    """
    if q is None:
        return
    try:
        q.put_nowait(item)
    except queue.Full:
        try:
            q.get_nowait()
        except queue.Empty:
            pass
        try:
            q.put_nowait(item)
        except queue.Full:
            pass


# ====================================
# 🔹 ExitSignal: Thread-safe exit flag
# ====================================
class ExitSignal:
    """Thread-safe exit signal for coordinating shutdown across all processes."""
    def __init__(self):
        # threading.Event is already atomic and thread-safe — no extra lock.
        self._exit = threading.Event()

    def set(self):
        """Signal all processes to exit."""
        self._exit.set()

    def is_set(self):
        """Check if exit signal is set."""
        return self._exit.is_set()

    def wait(self, timeout=None):
        """Wait for exit signal to be set."""
        return self._exit.wait(timeout)

    def clear(self):
        """Clear the exit signal (for restart scenarios)."""
        self._exit.clear()


# ====================================
# 🔹 ProcessStatusQueue: Monitor process status
# ====================================
class ProcessStatusQueue:
    """Thread-safe queue for process status monitoring."""
    def __init__(self):
        self.queue = queue.Queue()
        self._processes = {}
        # Guards _processes: worker threads write it while the shutdown
        # thread iterates over it.
        self._lock = threading.Lock()

    def put_status(self, process_name, status, message=""):
        """Put a status update for a process."""
        entry = {
            "timestamp": time.time(),
            "process": process_name,
            "status": status,  # "started", "running", "exiting", "exited", "error"
            "message": message
        }
        self.queue.put(entry)
        with self._lock:
            self._processes[process_name] = entry

    def get_status(self, timeout=0.1):
        """Get a status update with timeout."""
        try:
            return self.queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def get_all_processes_status(self):
        """Get current status of all registered processes."""
        with self._lock:
            return self._processes.copy()

    def is_process_exited(self, process_name):
        """Check if a specific process has exited."""
        with self._lock:
            entry = self._processes.get(process_name)
        return entry and entry["status"] == "exited"

    def all_processes_exited(self):
        """Check if all registered processes have exited."""
        with self._lock:
            processes = self._processes.copy()
        if not processes:
            return True
        # Exclude shutdown_manager from the check because it's the coordinator
        # that exits last after confirming all others have exited
        filtered = {name: entry for name, entry in processes.items()
                   if name != "shutdown_manager"}
        if not filtered:
            return True
        return all(entry["status"] == "exited" for entry in filtered.values())

    def drain(self):
        """Discard pending status events (prevents stale log buildup)."""
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break


# ====================================
# 🔹 ShutdownManager: Coordinated shutdown
# ====================================
class ShutdownManager:
    """Manages graceful shutdown of all processes with timeout."""
    def __init__(self, exit_signal, status_queue):
        self.exit_signal = exit_signal
        self.status_queue = status_queue
        self._shutdown_started = False
        self._shutdown_lock = threading.Lock()
    
    def initiate_shutdown(self, reason="User requested"):
        """Initiate shutdown of all processes."""
        with self._shutdown_lock:
            if self._shutdown_started:
                return False
            self._shutdown_started = True
        
        print(f"[SHUTDOWN] Initiating shutdown: {reason}")
        # Drop stale events from earlier connect/disconnect cycles.
        self.status_queue.drain()
        self.status_queue.put_status("shutdown_manager", "exiting", reason)
        self.exit_signal.set()
        return True
    
    def wait_for_shutdown(self, timeout=SHUTDOWN_TIMEOUT):
        """Wait for all processes to exit within timeout."""
        start_time = time.time()
        while time.time() - start_time < timeout:
            if self.status_queue.all_processes_exited():
                print(f"[SHUTDOWN] All processes exited gracefully")
                self.status_queue.put_status("shutdown_manager", "exited", "Shutdown complete")
                return True
            
            # Check for status updates. get_status() already blocks up to
            # 100 ms, so no extra sleep is needed here.
            status = self.status_queue.get_status(timeout=0.1)
            if status:
                print(f"[SHUTDOWN] Process {status['process']}: {status['status']} - {status['message']}")
        
        # Timeout reached
        # Exclude shutdown_manager from remaining list since it's the coordinator
        remaining = [name for name, entry in self.status_queue.get_all_processes_status().items()
                    if entry["status"] != "exited" and name != "shutdown_manager"]
        print(f"[SHUTDOWN] Timeout reached. Processes still running: {remaining}")
        self.status_queue.put_status("shutdown_manager", "error", f"Timeout: {remaining}")
        return False
    
    def force_shutdown(self):
        """Force shutdown by terminating threads."""
        print("[SHUTDOWN] Force shutdown initiated")
        with self._shutdown_lock:
            self._shutdown_started = True
        # In a more complex system, we would terminate threads here
        # For now, we just signal exit and return
        self.exit_signal.set()
        # Update shutdown manager status to exited after forcing shutdown
        self.status_queue.put_status("shutdown_manager", "exited", "Forced shutdown complete")
        return True


# ====================================
# 🔹 SerialPort: Handles serial I/O
# ====================================
class SerialPort:
    def __init__(self, data_queue, log_queue, send_queue, exit_signal, status_queue,
                 merge_threshold_ms=DEFAULT_MERGE_THRESHOLD_MS, rx_processor=None,
                 framing_config=None, framing_queue=None):
        self.data_queue = data_queue    # For parsed data (plotting)
        self.log_queue = log_queue      # For RX/TX log lines
        self.send_queue = send_queue    # From GUI to serial
        self.exit_signal = exit_signal  # Shared exit signal
        self.status_queue = status_queue  # Process status monitoring
        # Optional queue receiving per-frame diagnostics from the binary
        # (length + CRC-8) framer — rendered by the GUI frame inspector.
        self.framing_queue = framing_queue
        # Optional zero-arg callable returning the active RX packet processor
        # (rx_packet, data_queue, log_queue) — or None for the default parser.
        # Provided by the GUI so plugin selection applies live, per packet.
        self.rx_processor = rx_processor
        self.ser = None
        self.running = False
        self.thread = None
        self.port = None
        self.baudrate = 9600
        self.process_name = "serial_port"
        self._cleaned_up = False
        # Guards framing_config / merge_threshold_ms against concurrent
        # updates from the GUI thread and the serial reader thread.
        self._config_lock = threading.Lock()
        # RX framing (idle / length+crc / newline) — see serial_plotter_framing.
        if framing_config is None:
            framing_config = FramingConfig(mode="idle",
                                           merge_gap_ms=merge_threshold_ms)
        self.framing_config = FramingConfig().normalized()
        self.merge_threshold_ms = DEFAULT_MERGE_THRESHOLD_MS
        self.set_framing_config(framing_config)

    def set_merge_threshold_ms(self, value):
        """Update the idle-mode packet merge gap (ms) at runtime.

        0 (or any negative value) disables merging: each chunk returned by
        the serial driver is processed as a separate, as-is packet.

        Args:
            value: Merge gap in milliseconds.

        Returns:
            The normalized value actually stored (>= 0).
        """
        try:
            value = int(value)
        except (TypeError, ValueError):
            value = DEFAULT_MERGE_THRESHOLD_MS
        with self._config_lock:
            self.merge_threshold_ms = max(0, value)
            self.framing_config = replace(
                self.framing_config, merge_gap_ms=self.merge_threshold_ms
            )
            return self.merge_threshold_ms

    def _emit_framing_event(self, event):
        """Forward one framer diagnostic event to the GUI (thread-safe).

        Drops the oldest event when the queue is full so a flood of corrupt
        frames can never block or grow memory without bound.
        """
        q = self.framing_queue
        if q is None:
            return
        try:
            q.put_nowait(event)
        except queue.Full:
            try:
                q.get_nowait()
            except queue.Empty:
                pass
            try:
                q.put_nowait(event)
            except queue.Full:
                pass
        except Exception:
            pass

    def set_framing_config(self, config):
        """Update the RX framing configuration at runtime.

        Accepts a FramingConfig (or a mapping with the same fields). The
        serial reader detects the change on its next loop iteration,
        flushes any pending packet, and rebuilds its framer.

        Args:
            config: FramingConfig or dict with its fields.

        Returns:
            The normalized FramingConfig actually stored.
        """
        if isinstance(config, FramingConfig):
            cfg = config
        elif isinstance(config, dict):
            try:
                cfg = FramingConfig(**config)
            except TypeError:
                cfg = FramingConfig()
        else:
            cfg = FramingConfig()
        cfg = cfg.normalized()
        with self._config_lock:
            self.framing_config = cfg
            self.merge_threshold_ms = cfg.merge_gap_ms
            return self.framing_config

    def _get_packet_timeout(self, baudrate, symbols=2):
        """Calculate timeout for packet detection based on baudrate.
        
        Args:
            baudrate: Baud rate in bits per second
            symbols: Number of symbol times to wait (default 2)
        
        Returns:
            Timeout in seconds
        """
        # 1 byte ≈ 10 bits (1 start + 8 data + 1 stop)
        bits_per_byte = 10
        seconds_per_byte = bits_per_byte / baudrate
        return seconds_per_byte * symbols

    def connect(self, port_name, baudrate):
        if self.running:
            return False
        try:
            # Re-arm cleanup so a reconnect can close its own port.
            self._cleaned_up = False

            # Normalize the port: accept "ttyUSB0", "/dev/ttyUSB0" or "COM3".
            port = port_name
            if not port.startswith(("/dev/", "COM")):
                port = f"/dev/{port}"

            self.ser = serial.Serial(
                port=port,
                baudrate=baudrate,
                # Short timeout keeps the loop responsive. POSIX rounds any
                # non-zero inter_byte_timeout below 100 ms up to 100 ms, so
                # inter-byte packet boundaries are handled by the framer.
                timeout=0.01,
                inter_byte_timeout=None,
            )
            self.port = port_name
            self.baudrate = baudrate
            self.running = True
            # Drop stale TX commands queued before a (re)connect so they are
            # not replayed to the newly opened device.
            while True:
                try:
                    self.send_queue.get_nowait()
                except queue.Empty:
                    break
            self.status_queue.put_status(self.process_name, "started", f"Connected to {port_name}")
            self.thread = threading.Thread(target=self._reader, daemon=True)
            self.thread.start()
            return True
        except Exception as e:
            _put_drop_oldest(self.log_queue, {"error": str(e)})
            self.status_queue.put_status(self.process_name, "error", str(e))
            return False

    def _reader(self):
        self.status_queue.put_status(self.process_name, "running", "Serial reader started")

        framer = create_framer(self.framing_config, self._emit_framing_event)
        applied_config = self.framing_config

        try:
            while self.running and not self.exit_signal.is_set():
                # 0. Apply live framing changes from the GUI (no reconnect).
                config = self.framing_config
                if config != applied_config:
                    for packet in framer.flush():
                        self._process_packet(packet)
                    framer = create_framer(config, self._emit_framing_event)
                    applied_config = config
                    if DEBUG_RX_OUTPUT:
                        print(f"[DEBUG_FRAMING] mode={config.mode}")

                # 1. Handle TX (Send Queue)
                try:
                    while True:
                        msg = self.send_queue.get_nowait()
                        if self.ser and self.ser.is_open:
                            # Support both string and bytes transmission
                            if isinstance(msg, str):
                                # Preserve non-ASCII (UTF-8) and avoid double
                                # line endings when the caller already added one.
                                payload = msg if msg.endswith(("\n", "\r")) else f"{msg}\n"
                                if DEBUG_RX_OUTPUT:
                                    print(f"[DEBUG_SERIAL] Sending TX: {payload!r}")
                                self.ser.write(payload.encode("utf-8", errors="replace"))
                                _put_drop_oldest(self.log_queue, {"tx": msg.rstrip("\r\n")})
                            else:
                                # Assume bytes
                                if DEBUG_RX_OUTPUT:
                                    print(f"[DEBUG_SERIAL] Sending TX bytes: {msg.hex(' ')}")
                                self.ser.write(msg)
                                _put_drop_oldest(self.log_queue, {"tx": msg})
                except queue.Empty:
                    pass
                except serial.SerialException as e:
                    # Serial hardware error on send — stop the reader loop
                    error_msg = f"Serial send error: {e}"
                    print(f"[SERIAL] {error_msg}")
                    _put_drop_oldest(self.log_queue, {"error": error_msg})
                    self.status_queue.put_status(self.process_name, "error", error_msg)
                    self.running = False
                    break
                except Exception as e:
                    # Transient send errors — log but don't flood
                    print(f"[SERIAL] Transient send error: {e}")
                    _put_drop_oldest(self.log_queue, {"error": f"Send: {e}"})

                # 2. Handle RX (framing strategy owns buffering/timeouts)
                if self.ser and self.ser.is_open:
                    try:
                        # Read whatever is buffered (at least 1 byte, blocking up
                        # to `timeout`). The framer handles idle-gap boundaries.
                        rx_chunk = self.ser.read(self.ser.in_waiting or 1)
                        now = time.time()
                        # feed() handles an empty chunk by polling idle timeouts.
                        for packet in framer.feed(rx_chunk, now):
                            self._process_packet(packet)

                    except serial.SerialException as e:
                        # Serial hardware error — log once and stop the reader loop
                        error_msg = f"Serial read error: {e}"
                        print(f"[SERIAL] {error_msg}")
                        _put_drop_oldest(self.log_queue, {"error": error_msg})
                        self.status_queue.put_status(self.process_name, "error", error_msg)
                        self.running = False
                        break
                    except Exception as e:
                        # Transient errors (e.g., decoding) — log to queue but don't flood
                        print(f"[SERIAL] Transient read error: {e}")
                        _put_drop_oldest(self.log_queue, {"error": f"Read: {e}"})

                # No sleep needed here; ser.read() with timeout acts as the loop pacer
        finally:
            # Always release the port, even if the loop exits via an exception.
            for packet in framer.flush():
                self._process_packet(packet)
            self._cleanup()

    def _process_packet(self, rx_packet):
        """Route an RX packet through the active plugin or the default parser.

        The GUI-provided rx_processor (if any) is queried per packet, so
        plugin selection changes apply immediately without reconnecting.
        """
        processor = None
        if callable(self.rx_processor):
            try:
                processor = self.rx_processor()
            except Exception as e:
                print(f"[PLUGINS] Processor selection failed: {e}")
                processor = None
        if processor is None:
            processor = _process_packet
        processor(rx_packet, self.data_queue, self.log_queue)

    def _cleanup(self):
        """Cleanup resources before exit."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        
        if self.ser and self.ser.is_open:
            self.ser.close()
        self.running = False
        self.status_queue.put_status(self.process_name, "exited", "Serial port closed")

    def disconnect(self):
        if self.running:
            self.running = False
            # Unblock a reader stuck in ser.read() so the thread can exit and
            # close the port itself (avoids cross-thread ser.close()).
            ser = self.ser
            if ser is not None:
                try:
                    ser.cancel_read()
                except Exception:
                    pass
            if self.thread:
                self.thread.join(timeout=1)
            self._cleanup()


# ============================================================
# 🔹 Shared GUI Utility Functions (moved from SerialPlotter)
# ============================================================

def format_rx_data(data, rx_format="ascii", packet_split="8", is_bytes=False):
    """Format RX data according to selected format and packet splitting.

    Args:
        data: Either string or bytes
        rx_format: "ascii" or "hex"
        packet_split: Bit width used for hex grouping ("8", "16", "32", "64", ...)
        is_bytes: If True, data is a bytes object; otherwise a string

    Returns:
        Formatted string representation
    """
    is_raw = is_bytes or isinstance(data, (bytes, bytearray, memoryview))

    if rx_format == "hex":
        raw = bytes(data) if is_raw else str(data).encode("utf-8", errors="replace")
        hex_str = raw.hex().upper()
        # One hex digit per 4 bits; fall back to byte grouping (2) for
        # invalid or non-byte-aligned widths.
        try:
            bits = int(packet_split)
            step = max(2, bits // 4) if bits % 8 == 0 else 2
        except (TypeError, ValueError):
            step = 2
        return " ".join(hex_str[i:i + step] for i in range(0, len(hex_str), step))

    # ASCII mode - return as text
    if is_raw:
        return bytes(data).decode("utf-8", errors="replace")
    return str(data)


def format_packet_for_gui(formatted_hex, hex_values_per_line=8):
    """Split formatted hex string into lines with limited hex values per line.
    
    Args:
        formatted_hex: Hex string with spaces between groups (e.g., "41 42 43")
        hex_values_per_line: Maximum number of hex groups per line
    
    Returns:
        String with newlines separating lines
    """
    if not formatted_hex:
        return ""
    
    # Split by spaces to get individual hex values/groups
    parts = formatted_hex.split()
    if not parts:
        return ""
    
    lines = []
    for i in range(0, len(parts), hex_values_per_line):
        line = ' '.join(parts[i:i + hex_values_per_line])
        lines.append(line)
    
    return '\n'.join(lines)


def copy_text_from_widget(widget, root):
    """Copy text from a tkinter Text widget to clipboard.

    Copies the current selection; if nothing is selected, the WHOLE widget
    content is copied (previously Ctrl+C silently did nothing).
    """
    if isinstance(widget, tk.Text):
        try:
            text = widget.get("sel.first", "sel.last")
        except tk.TclError:
            text = ""  # no selection
        if not text:
            text = widget.get("1.0", "end-1c")
        if text:
            root.clipboard_clear()
            root.clipboard_append(text)
    return "break"


# Reusable context menu (created once per root window) — recreating it on
# every right-click can destroy it before the Copy callback fires on X11/macOS.
_CONTEXT_MENU = None
_CONTEXT_MENU_ROOT = None


def show_context_menu(event, root):
    """Show right-click context menu with copy option."""
    global _CONTEXT_MENU, _CONTEXT_MENU_ROOT
    if _CONTEXT_MENU is None or _CONTEXT_MENU_ROOT is not root:
        _CONTEXT_MENU = tk.Menu(root, tearoff=0)
        _CONTEXT_MENU_ROOT = root
    _CONTEXT_MENU.delete(0, tk.END)
    _CONTEXT_MENU.add_command(
        label="Copy",
        command=lambda: copy_text_from_widget(event.widget, root),
    )
    try:
        _CONTEXT_MENU.tk_popup(event.x_root, event.y_root)
    finally:
        try:
            _CONTEXT_MENU.grab_release()
        except tk.TclError:
            pass


def load_tx_history(tx_history_file=TX_HISTORY_FILE, max_entries=TX_HISTORY_MAX):
    """Load TX history from file. Returns (history_list, index)."""
    if not os.path.exists(tx_history_file):
        return [], 0
    try:
        with open(tx_history_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            raise ValueError("Not a list")
        history = [str(item) for item in data if isinstance(item, str)]
        history = history[-max_entries:]
        return history, len(history)
    except Exception:
        # File is damaged — clear it
        try:
            with open(tx_history_file, "w", encoding="utf-8") as f:
                json.dump([], f)
        except Exception:
            pass
        return [], 0


def save_tx_history(history, tx_history_file=TX_HISTORY_FILE, max_entries=TX_HISTORY_MAX):
    """Save TX history to file (up to max_entries entries)."""
    try:
        trimmed = history[-max_entries:]
        with open(tx_history_file, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, ensure_ascii=False)
    except Exception:
        pass