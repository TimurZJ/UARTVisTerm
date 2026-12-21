# serial_plotter_modular_app.py
# Main application entry point with signal handler.
# Contains: main() function


import signal
import tkinter as tk
from tkinter import messagebox
import queue

from serial_plotter_core import (
    ExitSignal, ProcessStatusQueue, ShutdownManager,
)
from serial_plotter_i18n import tr
from serial_plotter_logger import DataLogger
from serial_plotter_modular_gui import SerialPlotter
from serial_plotter_core import copy_text_from_widget
from serial_plotter_core import show_context_menu as _show_ctx_menu_core
from tk_font_compat import configure_tk_fonts


def main():
    """Application entry point — creates all components and starts the GUI."""
    root = tk.Tk()

    # Anaconda's Tk is often built without Xft and falls back to legacy X11
    # bitmap fonts that inflate every widget and push the Ввод TX controls off
    # the bottom.  Re-exec under system Python (Xft) when possible, otherwise
    # shrink the bitmap fonts so the layout still fits.
    if not configure_tk_fonts(root, auto_reexec=True):
        print("[MAIN] Xft font backend unavailable; using compact bitmap fonts.")

    # Shared coordination objects
    exit_signal = ExitSignal()
    status_queue = ProcessStatusQueue()
    shutdown_manager = ShutdownManager(exit_signal, status_queue)

    # Shared queues
    data_queue = queue.Queue()    # Plot data
    log_queue = queue.Queue()     # Log lines
    send_queue = queue.Queue()    # Outgoing messages
    # Per-frame diagnostics for the GUI frame inspector (binary length+CRC
    # framing). Bounded: the reader drops the oldest event when it is full.
    framing_queue = queue.Queue(maxsize=500)

    # Components
    logger = DataLogger()
    app = SerialPlotter(root, data_queue, log_queue, send_queue, logger,
                        exit_signal, status_queue, shutdown_manager,
                        framing_queue=framing_queue)

    # Register signal handler for Ctrl+C
    def signal_handler(sig, frame):
        print("\n[MAIN] Ctrl+C received, initiating shutdown...")
        root.after_idle(lambda: app.on_closing())

    signal.signal(signal.SIGINT, signal_handler)

    # Start main loop
    status_queue.put_status("main", "running", "Application started")
    print("[MAIN] Application started. Press Ctrl+C to exit.")
    root.mainloop()

    # After mainloop exits
    status_queue.put_status("main", "exited", "Application terminated")
    print("[MAIN] Application terminated.")


def on_closing(app):
    """Handle window closing without freezing.
    
    Args:
        app: SerialPlotter instance
    """
    print("[GUI] Window closing...")

    # Persist options/flags + window geometry + paned sash positions so the
    # layout is restored on the next start.
    if hasattr(app, 'save_settings'):
        try:
            app.save_settings(show_status=False)
        except Exception as e:
            print(f"[GUI] Settings save failed: {e}")

    # Cancel any pending cyclic TX tick BEFORE shutdown
    if hasattr(app, 'stop_cyclic_tx'):
        app.stop_cyclic_tx()

    # Close the live log file, if open
    if hasattr(app, 'log_handler'):
        app.log_handler.close_file_log()

    # Cancel the periodic update_plot callback BEFORE shutdown
    # This prevents "invalid command name <lambda>" errors after window destruction
    if hasattr(app, 'update_id') and app.update_id:
        try:
            app.root.after_cancel(app.update_id)
        except Exception:
            pass
        app.update_id = None

    app.shutdown_manager.initiate_shutdown("Window closed")
    app.root.after(100, lambda: _finalize_shutdown(app))


def _finalize_shutdown(app):
    """Finalize shutdown after giving threads a chance to exit.
    
    Args:
        app: SerialPlotter instance
    """
    if not app.shutdown_manager.wait_for_shutdown(timeout=0.5):
        print("[GUI] Some processes didn't exit gracefully, forcing shutdown")
        app.shutdown_manager.force_shutdown()

    # Cancel any remaining after callbacks before destroying the window
    if hasattr(app, 'update_id') and app.update_id:
        try:
            app.root.after_cancel(app.update_id)
        except Exception:
            pass
        app.update_id = None

    app.status_queue.put_status("gui", "exited", "GUI destroyed")
    app.root.quit()
    app.root.destroy()


def copy_text(app, event=None):
    """Copy selected text to clipboard (delegates to core utility).
    
    Args:
        app: SerialPlotter instance
        event: Tkinter event
    """
    widget = event.widget if event else app.root.focus_get()
    return copy_text_from_widget(widget, app.root)


def show_context_menu(app, event):
    """Show right-click context menu with copy option (delegates to core utility).
    
    Args:
        app: SerialPlotter instance
        event: Tkinter event
    """
    _show_ctx_menu_core(event, app.root)


def on_history_up(app):
    """Navigate TX history up.
    
    Args:
        app: SerialPlotter instance
        
    Returns:
        str: "break" to prevent default handling
    """
    if app.tx_history:
        app.tx_history_index = max(0, app.tx_history_index - 1)
        app.tx_input.delete(1.0, tk.END)
        app.tx_input.insert(1.0, app.tx_history[app.tx_history_index])
    return "break"


def on_history_down(app):
    """Navigate TX history down.
    
    Args:
        app: SerialPlotter instance
        
    Returns:
        str: "break" to prevent default handling
    """
    if app.tx_history:
        if app.tx_history_index < len(app.tx_history) - 1:
            app.tx_history_index += 1
            app.tx_input.delete(1.0, tk.END)
            app.tx_input.insert(1.0, app.tx_history[app.tx_history_index])
        else:
            app.tx_input.delete(1.0, tk.END)
            app.tx_history_index = len(app.tx_history)
    return "break"


def refresh_ports_menu(app):
    """Refresh the ports menu with available serial ports.
    
    Args:
        app: SerialPlotter instance
    """
    import serial.tools.list_ports
    # Prefer the stored submenu reference (robust across menu rebuilds).
    menu = getattr(app, "ports_menu", None)
    if menu is None:
        try:
            menu = app.root.nametowidget(".!menu.!menu")
        except KeyError:
            return
    menu.delete(0, tk.END)
    ports = [port.device.split('/')[-1] for port in serial.tools.list_ports.comports()
             if 'USB' in port.device or 'ACM' in port.device]
    ports = sorted(ports)

    if not ports:
        menu.add_command(label=tr("ports.none"), state=tk.DISABLED)
    else:
        for p in ports:
            menu.add_command(label=p, command=lambda port=p: select_port(app, port))
        if not app.selected_port:
            app.selected_port = ports[0]
            if hasattr(app, "_refresh_port_label"):
                app._refresh_port_label()
            else:
                port_type = "USB" if "USB" in app.selected_port else "ACM" if "ACM" in app.selected_port else "Unknown"
                app.port_label.config(
                    text=tr("ctrl.port", port=app.selected_port, type=port_type))


def select_port(app, port):
    """Select a serial port.
    
    Args:
        app: SerialPlotter instance
        port: Port name to select
    """
    app.selected_port = port
    if hasattr(app, "_refresh_port_label"):
        app._refresh_port_label()
    else:
        port_type = "USB" if "USB" in port else "ACM" if "ACM" in port else "Unknown"
        app.port_label.config(text=tr("ctrl.port", port=port, type=port_type))


def toggle_connect(app):
    """Toggle connection state.
    
    Args:
        app: SerialPlotter instance
    """
    if app.connected:
        disconnect(app)
    else:
        connect(app)


def connect(app):
    """Connect to serial port.
    
    Args:
        app: SerialPlotter instance
    """
    from serial_plotter_backend import create_serial_port
    if not app.selected_port:
        return
    # Disconnect any existing connection first to prevent thread leaks
    if app.connected and app.serial:
        try:
            app.serial.disconnect()
        except Exception:
            pass
        app.connected = False
    app._error_dialog_shown = False
    # Validate the framing controls and pass the full config to the reader.
    framing_config = None
    if hasattr(app, "get_framing_config"):
        framing_config = app.get_framing_config()
        merge_ms = framing_config.merge_gap_ms
        framing_desc = framing_config.mode
    else:
        merge_ms = 100
        framing_desc = "idle"
        if hasattr(app, "get_merge_threshold_ms"):
            merge_ms = app.get_merge_threshold_ms()
    # Backend selector: "standard" (default, current pyserial implementation)
    # or "fast" (native C engine; silently falls back to standard if the
    # shared library is not present in build/).
    backend = "standard"
    if hasattr(app, "serial_backend"):
        try:
            backend = app.serial_backend.get()
        except Exception:
            backend = "standard"
    app.serial = create_serial_port(
        backend,
        app.data_queue, app.log_queue, app.send_queue,
        app.exit_signal, app.status_queue,
        merge_threshold_ms=merge_ms,
        rx_processor=app.get_rx_processor,
        framing_config=framing_config,
        framing_queue=getattr(app, "framing_queue", None),
    )
    if app.serial.connect(app.selected_port, app.baudrate.get()):
        app.connected = True
        update_status(app)
        extra = ""
        if framing_config is not None and framing_config.mode == "idle":
            extra = f", merge gap {merge_ms}ms"
            if merge_ms == 0:
                extra += " (off)"
        print(f"[SERIAL] Connected to /dev/{app.selected_port} "
              f"(framing: {framing_desc}{extra})")
    else:
        messagebox.showerror(tr("dlg.error"), tr("dlg.connect_failed"))


def disconnect(app):
    """Disconnect from serial port.
    
    Args:
        app: SerialPlotter instance
    """
    # Stop cyclic TX when the serial link goes down
    if hasattr(app, 'stop_cyclic_tx'):
        app.stop_cyclic_tx()
    if app.connected:
        app.serial.disconnect()
        app.connected = False
        update_status(app)


def update_status(app):
    """Update connection status display.
    
    Args:
        app: SerialPlotter instance
    """
    if app.connected:
        app.connect_btn.config(text=tr("btn.disconnect"))
        app.status_label.config(text=tr("status.connected"), foreground="green")
    else:
        app.connect_btn.config(text=tr("btn.connect"))
        app.status_label.config(text=tr("status.disconnected"), foreground="red")


if __name__ == "__main__":
    main()