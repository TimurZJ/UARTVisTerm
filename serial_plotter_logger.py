# serial_plotter_logger.py
# Logging infrastructure for the Serial Plotter.
# Contains: DataLogger (in-memory + file log), LogHandler (GUI log display).

import re
import os
import datetime
import tkinter as tk
from tkinter import messagebox, filedialog
import queue

from serial_plotter_i18n import tr

# === CONFIGURATION ===
DEBUG_RX_OUTPUT = 0  # Print raw RX data to terminal for debugging


def _build_tx_bytes(parse_tx_input_func, format_tx_bytes_func, text,
                    tx_format, tx_split, lsb_first):
    """Convert TX input text into (tx_bytes, display_text).

    Supports both legacy parsers that return a bare ``bytes`` object and
    plugin TX hooks that return a ``(bytes, display_text)`` tuple. The
    plugin-supplied display text overrides the generic byte formatting, so
    a binary-protocol plugin can show the complete wire packet instead of
    the raw user input.
    """
    parsed = parse_tx_input_func(
        text,
        tx_format=tx_format,
        lsb_first=lsb_first,
        packet_split=tx_split
    )
    if isinstance(parsed, tuple):
        tx_bytes, display_text = parsed
    else:
        tx_bytes = parsed
        display_text = format_tx_bytes_func(
            tx_bytes,
            hex_mode=(tx_format == "hex"),
            packet_split=tx_split,
            lsb_first=lsb_first
        )
    return tx_bytes, display_text


# ====================================
# 🔹 DataLogger: In-memory + file log
# ====================================
class DataLogger:
    def __init__(self):
        self.log_buffer = []  # [{"time": "...", "dir": "RX"/"TX", "data": "..."}]
        self.pure_rx_data = []
        self.pure_tx_data = []

    def log(self, direction, data):
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.log_buffer.append({
            "time": timestamp,
            "dir": direction,
            "data": data
        })

    def clear(self):
        self.log_buffer.clear()
        self.pure_rx_data.clear()
        self.pure_tx_data.clear()

    def save_log(self, parent):
        if not self.log_buffer:
            messagebox.showinfo(tr("log.save_title"), tr("log.empty"))
            return

        filepath = filedialog.asksaveasfilename(
            title=tr("log.save_as"),
            defaultextension=".log",
            filetypes=[(tr("log.ft_log"), "*.log"),
                       (tr("log.ft_text"), "*.txt"),
                       (tr("log.ft_all"), "*.*")]
        )
        if not filepath:
            return

        try:
            with open(filepath, 'w', encoding='utf-8') as f:
                f.write(f"# Serial Log Export: {datetime.datetime.now()}\n")
                f.write(f"# Entries: {len(self.log_buffer)}\n\n")
                for entry in self.log_buffer:
                    f.write(f"[{entry['time']}] {entry['dir']}: {entry['data']}\n")
            messagebox.showinfo(tr("log.save_title"),
                                tr("log.saved", name=os.path.basename(filepath)))
        except Exception as e:
            messagebox.showerror(tr("log.save_error"), str(e))

        # Save pure data
        self.save_pure_data()

    def save_pure_data(self):
        if not self.pure_rx_data and not self.pure_tx_data:
            return

        dir_path = filedialog.askdirectory(title=tr("log.pure_dir"))
        if not dir_path:
            return

        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        try:
            if self.pure_rx_data:
                path = os.path.join(dir_path, f"rx_{timestamp}.csv")
                with open(path, 'w', encoding='utf-8') as f:
                    for row in self.pure_rx_data:
                        f.write(",".join(map(str, row)) + "\n")

            if self.pure_tx_data:
                path = os.path.join(dir_path, f"tx_{timestamp}.txt")
                with open(path, 'w', encoding='utf-8') as f:
                    for line in self.pure_tx_data:
                        f.write(line + "\n")
        except Exception as e:
            print(f"[Pure] Save failed: {e}")


# ====================================
# 🔹 LogHandler: GUI log display & processing
# ====================================
class LogHandler:
    """Handles log queue processing and display in the GUI.
    
    Encapsulates all log-related logic including:
    - Processing RX/TX/error messages from log queue
    - Formatting and displaying log entries in TX/RX widgets
    - Managing log buffer and pure data extraction
    """

    def __init__(self, logger, tx_text, rx_text, log_label,
                 file_log_var, log_mode_var, save_pure_data_var,
                 rx_format_var, packet_split_var,
                 tx_format_var, tx_split_var, lsb_first_var):
        self.logger = logger
        self.tx_text = tx_text
        self.rx_text = rx_text
        self.log_label = log_label
        self.file_log_var = file_log_var      # BooleanVar: live file logging on/off
        self.log_mode_var = log_mode_var      # StringVar: "rx" / "tx" / "rxtx"
        self.save_pure_data_var = save_pure_data_var
        self.rx_format_var = rx_format_var
        self.packet_split_var = packet_split_var
        self.tx_format_var = tx_format_var
        self.tx_split_var = tx_split_var
        self.lsb_first_var = lsb_first_var
        self._error_dialog_shown = False
        # Live file logging state
        self._file_log_fh = None
        self._file_log_path = None

    # ---------------------------------------------------------------
    # Live file logging (checkbox + scope dropdown)
    # ---------------------------------------------------------------

    def set_file_logging(self, enabled):
        """Open or close the live log file according to the checkbox.

        Re-opening with a changed scope (rx/tx/rxtx) creates a new file,
        the previous file is left untouched.
        """
        if enabled:
            self.close_file_log()
            self._open_file_log()
        else:
            self.close_file_log()

    def _open_file_log(self):
        if self._file_log_fh is not None:
            return
        mode = self.log_mode_var.get() or "rxtx"
        timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        path = os.path.join(os.getcwd(), f"{timestamp}_log-{mode}.log")
        try:
            self._file_log_fh = open(path, 'a', encoding='utf-8')
            self._file_log_path = path
            print(f"[LOG] File logging enabled: {path}")
        except Exception as e:
            self._file_log_fh = None
            self._file_log_path = None
            print(f"[LOG] Failed to open log file '{path}': {e}")

    def close_file_log(self):
        """Close the live log file (safe to call at any time)."""
        if self._file_log_fh is not None:
            try:
                self._file_log_fh.close()
            except Exception:
                pass
            print(f"[LOG] File logging closed: {self._file_log_path}")
            self._file_log_fh = None
            self._file_log_path = None

    def _file_log_write(self, direction, data):
        """Write one entry to the live log file if the scope matches.

        Args:
            direction: "RX" or "TX"
            data: formatted entry text
        """
        if self._file_log_fh is None:
            return
        mode = (self.log_mode_var.get() or "rxtx").lower()
        if mode != "rxtx" and mode != direction.lower():
            return
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        try:
            self._file_log_fh.write(f"[{timestamp}] {direction}: {data}\n")
            self._file_log_fh.flush()
        except Exception as e:
            print(f"[LOG] File log write failed: {e}")

    def process_log_queue(self, log_queue, format_rx_data, format_packet_for_gui, format_tx_bytes):
        """Process all pending messages from the log queue.
        
        Args:
            log_queue: Queue containing log messages
            format_rx_data: Function to format RX data (from serial_plotter_core)
            format_packet_for_gui: Function to format packets for GUI (from serial_plotter_core)
            format_tx_bytes: Function to format TX bytes (from serial_plotter_data_parser)
        """
        try:
            while True:
                msg = log_queue.get_nowait()
                self._handle_log_message(msg, log_queue, format_rx_data,
                                        format_packet_for_gui, format_tx_bytes)
            self.log_label.config(
                text=tr("log.entries", n=len(self.logger.log_buffer)))
        except queue.Empty:
            pass

    def _handle_log_message(self, msg, log_queue, format_rx_data,
                           format_packet_for_gui, format_tx_bytes):
        """Route a single log message to the appropriate handler."""
        if "error" in msg:
            self._handle_error(msg)
        elif "rx_bytes" in msg:
            self._handle_rx_bytes(msg, format_rx_data, format_packet_for_gui)
        elif "rx" in msg:
            self._handle_rx_text(msg, format_rx_data, format_packet_for_gui)
        elif "tx" in msg:
            self._handle_tx(msg, format_tx_bytes)

    def _handle_error(self, msg):
        """Handle error messages."""
        if not self._error_dialog_shown:
            self._error_dialog_shown = True
            messagebox.showerror("Serial Error", msg["error"])
        else:
            timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
            self.rx_text.insert(tk.END, f"[{timestamp}] ⚠ ERROR: {msg['error']}\n")
            self.rx_text.see(tk.END)

    def _handle_rx_bytes(self, msg, format_rx_data, format_packet_for_gui):
        """Handle binary RX data."""
        rx_bytes = msg["rx_bytes"]
        rx_text = msg.get("rx_text", "")

        if DEBUG_RX_OUTPUT:
            print(f"[DEBUG_RX] Raw bytes: {rx_bytes.hex() if rx_bytes else 'empty'}, Text: '{rx_text}'")

        if self.rx_format_var.get() == "hex":
            formatted_rx = format_rx_data(rx_bytes, rx_format="hex",
                                          packet_split=self.packet_split_var.get(), is_bytes=True)
            display_text = format_packet_for_gui(formatted_rx, hex_values_per_line=8)
        else:
            formatted_rx = format_rx_data(rx_text, rx_format="ascii", is_bytes=False)
            display_text = formatted_rx

        self._display_rx(display_text)

        # Always keep the in-memory buffer (dialog) up to date;
        # file writing is governed by the "Log to file" checkbox + scope.
        self.logger.log("RX", rx_text)
        self._file_log_write("RX", rx_text)
        if self.save_pure_data_var.get():
            vals = re.findall(r"[-+]?\d*\.\d+|\d+", rx_text)
            try:
                self.logger.pure_rx_data.append([float(v) for v in vals])
            except Exception:
                pass

    def _handle_rx_text(self, msg, format_rx_data, format_packet_for_gui):
        """Handle text-only RX data (backward compatibility)."""
        if DEBUG_RX_OUTPUT:
            print(f"[DEBUG_RX] Text only: '{msg['rx']}'")

        if self.rx_format_var.get() == "hex":
            formatted_rx = format_rx_data(msg["rx"], rx_format="hex",
                                          packet_split=self.packet_split_var.get(), is_bytes=False)
            display_text = format_packet_for_gui(formatted_rx, hex_values_per_line=8)
        else:
            formatted_rx = format_rx_data(msg["rx"], rx_format="ascii", is_bytes=False)
            display_text = formatted_rx

        self._display_rx(display_text)

        self.logger.log("RX", msg["rx"])
        self._file_log_write("RX", msg["rx"])
        if self.save_pure_data_var.get():
            vals = re.findall(r"[-+]?\d*\.\d+|\d+", msg["rx"])
            try:
                self.logger.pure_rx_data.append([float(v) for v in vals])
            except Exception:
                pass

    def _display_rx(self, display_text):
        """Display RX data in the RX text widget with timestamps."""
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        lines = display_text.split('\n')
        if lines:
            self.rx_text.insert(tk.END, f"[{timestamp}] {lines[0]}\n")
            for line in lines[1:]:
                if line.strip():
                    self.rx_text.insert(tk.END, f"          {line}\n")
        self.rx_text.insert(tk.END, "\n")
        self.rx_text.see(tk.END)

    def _handle_tx(self, msg, format_tx_bytes):
        """Handle TX data display and logging."""
        tx_data = msg["tx"]

        if DEBUG_RX_OUTPUT:
            if isinstance(tx_data, bytes):
                print(f"[DEBUG_TX] bytes: {tx_data.hex(' ')}")
            else:
                print(f"[DEBUG_TX] '{tx_data}'")

        if isinstance(tx_data, bytes):
            display_text = format_tx_bytes(
                tx_data,
                hex_mode=(self.tx_format_var.get() == "hex"),
                packet_split=self.tx_split_var.get()
            )
        else:
            display_text = str(tx_data)

        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.tx_text.insert(tk.END, f"[{timestamp}] {display_text}\n")
        self.tx_text.see(tk.END)

        self.logger.log("TX", display_text)
        self._file_log_write("TX", display_text)
        if self.save_pure_data_var.get():
            self.logger.pure_tx_data.append(display_text)

    def log_tx_direct(self, display_text):
        """Log TX data directly (used by on_send_tx).
        
        Args:
            display_text: Formatted TX display string
        """
        self.logger.log("TX", display_text)
        self._file_log_write("TX", display_text)
        if self.save_pure_data_var.get():
            self.logger.pure_tx_data.append(display_text)

    def display_tx_direct(self, display_text):
        """Display TX data directly in TX widget (used by on_send_tx).
        
        Args:
            display_text: Formatted TX display string
        """
        timestamp = datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self.tx_text.insert(tk.END, f"[{timestamp}] {display_text}\n")
        self.tx_text.see(tk.END)

    def clear_log(self):
        """Clear log buffer and UI widgets (the dialog RX/TX text windows).
        
        Called by GUI when user clicks Clear Log button.
        The live log file on disk is never touched by this operation.
        """
        self.logger.clear()
        self.log_label.config(text=tr("log.entries", n=0))
        self.tx_text.delete(1.0, tk.END)
        self.rx_text.delete(1.0, tk.END)

    def clear_tx_input(self, tx_input):
        """Clear the TX input widget.
        
        Args:
            tx_input: Tkinter Text widget for TX input
        """
        tx_input.delete(1.0, tk.END)

    def send_and_log_tx(self, tx_input, send_queue, tx_history, tx_history_index,
                        save_tx_history_func, parse_tx_input_func, format_tx_bytes_func,
                        tx_format_var=None, tx_split_var=None, lsb_first_var=None):
        """Send TX input and handle all logging/display.
        
        Args:
            tx_input: Tkinter Text widget for TX input
            send_queue: Queue for sending data to serial
            tx_history: List of previous TX messages
            tx_history_index: Current index in TX history
            save_tx_history_func: Function to save TX history
            parse_tx_input_func: Function to parse TX input text
            format_tx_bytes_func: Function to format TX bytes for display
            tx_format_var: Tkinter StringVar for TX format ("ascii"/"hex")
            tx_split_var: Tkinter StringVar for TX split ("8"/"16"/"32")
            lsb_first_var: Tkinter BooleanVar for LSB-first setting (optional)
            
        Returns:
            tuple: (new_tx_history, new_tx_history_index)
        """
        text = tx_input.get(1.0, tk.END).strip()
        if text:
            tx_format = tx_format_var.get() if tx_format_var else "ascii"
            tx_split = tx_split_var.get() if tx_split_var else "8"
            lsb_first = lsb_first_var.get() if lsb_first_var else True
            
            tx_bytes, display_text = _build_tx_bytes(
                parse_tx_input_func, format_tx_bytes_func, text,
                tx_format, tx_split, lsb_first
            )

            # A plugin may reject the input (empty bytes) — never send empty.
            if tx_bytes:
                send_queue.put(tx_bytes)

            tx_input.delete(1.0, tk.END)
            tx_history.append(text)
            new_history_index = len(tx_history)
            save_tx_history_func(tx_history)

            if display_text:
                self.display_tx_direct(display_text)
                self.log_tx_direct(display_text)

            return tx_history, new_history_index
        return tx_history, tx_history_index

    def send_cyclic_tx(self, text, send_queue,
                       parse_tx_input_func, format_tx_bytes_func,
                       tx_format_var=None, tx_split_var=None, lsb_first_var=None):
        """Send one cyclic TX tick: transmit and log/display like the Send button,
        but without clearing the TX input or touching TX history.

        Args:
            text: TX string to send (latest TX input content)
            send_queue: Queue for sending data to serial
            parse_tx_input_func: Function to parse TX input text
            format_tx_bytes_func: Function to format TX bytes for display
            tx_format_var: Tkinter StringVar for TX format ("ascii"/"hex")
            tx_split_var: Tkinter StringVar for TX split ("8"/"16"/"32")
            lsb_first_var: Tkinter BooleanVar for LSB-first setting (optional)
        """
        tx_format = tx_format_var.get() if tx_format_var else "ascii"
        tx_split = tx_split_var.get() if tx_split_var else "8"
        lsb_first = lsb_first_var.get() if lsb_first_var else True

        tx_bytes, display_text = _build_tx_bytes(
            parse_tx_input_func, format_tx_bytes_func, text,
            tx_format, tx_split, lsb_first
        )

        # A plugin may reject the input (empty bytes) — never send empty.
        if tx_bytes:
            send_queue.put(tx_bytes)

        if display_text:
            self.display_tx_direct(display_text)
            self.log_tx_direct(display_text)
