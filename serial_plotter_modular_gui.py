# serial_plotter_modular_gui.py
# SerialPlotter class with setup_gui and all GUI-related methods.
# Plotting methods are in serial_plotter_modular_plotting.py

import datetime
import json
import os
import platform
import queue

import tkinter as tk
from tkinter import ttk, Menu, messagebox
import tkinter.font as tkfont
import serial
import serial.tools.list_ports
import matplotlib.pyplot as plt
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg

from serial_plotter_core import (
    # Configuration
    DEFAULT_PORT, MAX_POINTS, UPDATE_DELAY_MS, DEFAULT_BAUDRATE, BAUDRATES,
    SHUTDOWN_TIMEOUT, DEFAULT_MERGE_THRESHOLD_MS,
    TX_HISTORY_FILE, TX_HISTORY_MAX,
    # Classes
    ExitSignal, ProcessStatusQueue, ShutdownManager, SerialPort,
    # Utility functions
    format_rx_data, format_packet_for_gui,
    copy_text_from_widget, show_context_menu,
    load_tx_history, save_tx_history,
)
from serial_plotter_data_parser import (
    parse_tx_input, format_tx_bytes,
)
from serial_plotter_logger import (
    DataLogger, LogHandler,
)
from serial_plotter_framing import (
    FramingConfig, DEFAULT_NEWLINE_TIMEOUT_MS, DEFAULT_MAX_FRAME_BYTES,
)
from serial_plotter_plugins import (
    discover_plugins, load_plugin, reload_plugin, load_tx_plugin, PLUGIN_PREFIX,
)
from serial_plotter_status import drain_status, MAX_GUI_LINES, post_status
from serial_plotter_i18n import translator, tr
from serial_plotter_backend import (
    BACKEND_STANDARD, BACKEND_FAST, DEFAULT_BACKEND,
    normalize_backend, backend_status_text, fast_available,
)
from serial_plotter_modular_plotting import (
    update_plot, process_data_queue, handle_new_data, _init_plot_channels,
    plot_on_wheel, plot_on_press, plot_on_motion, plot_on_release,
    plot_on_double_click,
)
from tk_font_compat import xft_available



def _detect_linux_desktop():
    """Return 'kde', 'gnome' or 'other' from the session environment."""
    desktop = (
        os.environ.get("XDG_CURRENT_DESKTOP", "")
        + ":"
        + os.environ.get("DESKTOP_SESSION", "")
    ).lower()

    if "kde" in desktop or "plasma" in desktop:
        return "kde"
    if "gnome" in desktop or "ubuntu" in desktop or "unity" in desktop:
        return "gnome"
    return "other"


def _pick_font(candidates, fallback):
    """Return the first available family from candidates, else fallback."""
    available = {f.lower(): f for f in tkfont.families()}
    for name in candidates:
        if name.lower() in available:
            return available[name.lower()]
    return fallback


class SerialPlotter:
    def __init__(self, root, data_queue, log_queue, send_queue, logger,
                 exit_signal, status_queue, shutdown_manager,
                 framing_queue=None):
        self.root = root
        self.data_queue = data_queue
        self.log_queue = log_queue
        self.send_queue = send_queue
        self.logger = logger
        self.exit_signal = exit_signal
        self.status_queue = status_queue
        self.shutdown_manager = shutdown_manager
        # Per-frame diagnostics from the binary length+CRC framer, rendered
        # in the coloured inspector panel below the main area.
        self.framing_queue = framing_queue
        # Size and framing mode of the previous packet shown in the
        # inspector, used for the current/previous frame-size ratio column.
        self._prev_packet_size = None
        self._prev_packet_mode = None
        # "Стоп разбор": when True the inspector drains events without
        # rendering them (RX/TX/status/logging keep working normally).
        self.inspector_paused = False

        self.sample_numbers = []
        self.channels = []
        self.lines = []
        # Dual-axis (left/right vector) plot state; right side stays empty
        # unless a plugin pushes {"left": [...], "right": [...]} messages.
        self.channels_right = []
        self.lines_right = []
        self.ax_right = None
        self.counter = 0

        self.connected = False
        self.selected_port = None
        self.baudrate = tk.IntVar(value=DEFAULT_BAUDRATE)
        # Serial backend: "standard" (current pyserial implementation, default)
        # or "fast" (native C engine; falls back to standard if unavailable).
        self.serial_backend = tk.StringVar(value=DEFAULT_BACKEND)
        # File logging: checkbox (off by default) + scope dropdown (rx / tx / rxtx)
        self.log_to_file = tk.BooleanVar(value=False)
        self.log_mode = tk.StringVar(value="rxtx")
        self.save_pure_data = tk.BooleanVar(value=False)

        # RX display format variables
        self.rx_format = tk.StringVar(value="ascii")
        self.packet_split = tk.StringVar(value="8")

        # TX input format variables (independent from RX)
        self.tx_format = tk.StringVar(value="ascii")
        self.tx_split = tk.StringVar(value="8")
        self.lsb_first = tk.BooleanVar(value=True)

        # Packet framing: mutually exclusive modes + per-mode parameters
        self.framing_mode = tk.StringVar(value="idle")
        # Mode 1: idle-time merging
        self.merge_threshold_ms = tk.IntVar(value=DEFAULT_MERGE_THRESHOLD_MS)
        # Mode 2: binary [header][length][payload][crc8]
        self.header_bytes = tk.IntVar(value=0)
        self.length_bits = tk.StringVar(value="8")
        self.max_frame_bytes = tk.IntVar(value=DEFAULT_MAX_FRAME_BYTES)
        self.length_little_endian = tk.BooleanVar(value=True)
        self.validate_crc = tk.BooleanVar(value=True)
        self.crc_covers_length = tk.BooleanVar(value=True)
        # Mode 3: newline framing
        self.newline_timeout_ms = tk.IntVar(value=DEFAULT_NEWLINE_TIMEOUT_MS)

        # RX plugin system (process_rx_custom_<name>.py files).
        # The plugin chosen in the dropdown is ALWAYS the active RX
        # processor (no separate "use" switch); the choice is persisted to
        # selected_plugin.txt on every dropdown change and restored at
        # startup.
        self.plugins = []
        # Default is NO plugin: RX data is received as-is (built-in parser).
        self.selected_plugin = tk.StringVar(value=self.NO_PLUGIN_LABEL)
        self.active_plugin = ""   # plugin actually loaded (None -> default parser)

        self.tx_history = []
        self.tx_history_index = -1
        self.serial = None

        # Cyclic TX state
        self.cyclic_interval_ms = tk.StringVar(value="1000")
        self.cyclic_tx_active = False
        self.cyclic_tx_after_id = None  # Tk after() handle for the repeating tick
        # Cyclic TX depth stack: rotate through the last 1..10 sent values
        self.cyclic_depth = tk.StringVar(value="1")
        self.cyclic_stack = []
        self.cyclic_stack_index = 0

        # Language / i18n: default Russian; registry of translatable widgets
        # so the whole UI can be re-rendered live when the language changes.
        self.language = tk.StringVar(value=translator.lang)
        self._tr_widgets = []
        self._tr_tabs = []          # (notebook, child, key) for tab captions
        self._syncing_framing = False  # re-entrancy guard (tab <-> format)

        # Bind plotting methods (bound to instance so self references work)
        self.update_plot = update_plot.__get__(self)
        self.process_data_queue = process_data_queue.__get__(self)
        self.handle_new_data = handle_new_data.__get__(self)
        self._init_plot_channels = _init_plot_channels.__get__(self)
        self.process_log_queue = self._process_log_queue.__get__(self)
        self.process_status_queue = self._process_status_queue.__get__(self)
        # Plot mouse-scaling handlers (defined in serial_plotter_modular_plotting)
        self._plot_on_wheel = plot_on_wheel.__get__(self)
        self._plot_on_press = plot_on_press.__get__(self)
        self._plot_on_motion = plot_on_motion.__get__(self)
        self._plot_on_release = plot_on_release.__get__(self)
        self._plot_on_double_click = plot_on_double_click.__get__(self)

        self.setup_gui()
        self._load_tx_history()

        # Initialize log handler
        self.log_handler = LogHandler(
            self.logger, self.tx_text, self.rx_text, self.log_label,
            self.log_to_file, self.log_mode, self.save_pure_data,
            self.rx_format, self.packet_split,
            self.tx_format, self.tx_split, self.lsb_first
        )

        # Restore saved options/flags/geometry/sashes (no-op on first run)
        self.load_settings(show_status=False)
        if self.log_to_file.get():
            self.log_handler.set_file_logging(True)

        self.status_queue.put_status("gui", "started", "GUI initialized")

    def setup_gui(self):
        self._setup_window()
        self._setup_fonts()
        self._setup_menu()
        main_frame = self._setup_main_frame()
        # Single top row: connection controls (Connect / status / Port) and
        # the file-logging options share the SAME line.
        top = self._setup_control(main_frame)
        self._setup_logging(top)

        # Outer vertical split: the whole working area on top, the coloured
        # frame inspector at the bottom. Dragging the horizontal sash resizes
        # the inspector; the position is persisted in gui_settings.json.
        body = ttk.PanedWindow(main_frame, orient=tk.VERTICAL)
        body.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 5))
        self.body_paned = body

        # Split the remaining area into a draggable left main column and a
        # draggable right-hand RX UART Input side panel (drag the vertical
        # sash to move/resize the divider between them).
        content = ttk.PanedWindow(body, orient=tk.HORIZONTAL)
        body.add(content, weight=4)
        self.content_paned = content

        # Full-width coloured frame inspector below everything else, added as
        # its own pane so it can be resized with the mouse.
        self._setup_framing_inspector(body)

        # Left column (top -> bottom): Real-Time Data plot, TX UART Output +
        # Status subframes, then the TX Input area.
        left = ttk.Frame(content)
        content.add(left, weight=3)

        # Right panel (top -> bottom): the whole RX UART Input (controls +
        # text), moved here in full.
        self._setup_rx_input(content)

        # Vertical paned window: drag the horizontal sash lines to resize the
        # Real-Time Data plot, the TX output/status subframes and the TX Input.
        vpaned = ttk.PanedWindow(left, orient=tk.VERTICAL)
        vpaned.pack(fill=tk.BOTH, expand=True)
        self.vpaned = vpaned
        self._setup_plot(vpaned)
        self._setup_data_display(vpaned)
        self._setup_tx_input(vpaned)

        # Give the short panes a floor (best-effort) so their controls can
        # never be squeezed out of view when fonts are oversized.
        self._enforce_pane_minsizes()

        self.refresh_ports_menu()
        self.refresh_plugins()
        self.update_id = self.root.after(UPDATE_DELAY_MS, self.update_plot)
        self.status_queue.put_status("gui", "running", "GUI mainloop started")

    def _setup_window(self):
        self.root.title(tr("app.title"))
        self.root.geometry("1100x850")
        # Floor the window large enough to show the TX control rows even with
        # oversized fonts; the panes above still absorb any further shrink.
        self.root.minsize(860, 660)
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

    def _setup_fonts(self):
        """Pick a native UI/monospace font for the current OS/desktop and
        apply it to Tk named fonts and ttk styles.

        Must run after the root window exists and before any widget is
        created so that tk.Text and ttk widgets inherit the chosen fonts.
        """
        # Normalise Tk's point->pixel scaling first: on high-DPI or
        # Conda/X11-bitmap-font setups Tk can compute an inflated factor
        # that makes every point-sized font (and thus every widget) too tall.
        self._normalize_tk_scaling()

        system = platform.system()

        if system == "Windows":
            ui_candidates = ("Segoe UI", "Tahoma", "Arial")
            mono_candidates = ("Consolas", "Cascadia Mono", "Courier New")
            ui_fallback, mono_fallback = "TkDefaultFont", "TkFixedFont"
            base_size = 9

        elif system == "Darwin":
            ui_candidates = ("SF Pro Text", "Helvetica Neue", "Helvetica")
            mono_candidates = ("SF Mono", "Menlo", "Monaco")
            ui_fallback, mono_fallback = "TkDefaultFont", "TkFixedFont"
            base_size = 11

        else:  # Linux / BSD
            de = _detect_linux_desktop()
            base_size = 10

            if de == "kde":
                # KDE Plasma native fonts first.
                ui_candidates = ("Noto Sans", "DejaVu Sans",
                                 "Liberation Sans", "Ubuntu")
                mono_candidates = ("Hack", "Noto Sans Mono",
                                   "DejaVu Sans Mono", "Liberation Mono")
            elif de == "gnome":
                # GNOME / Ubuntu native fonts first (avoids unaliased X11
                # bitmap fonts).
                ui_candidates = ("Cantarell", "Ubuntu", "Adwaita Sans",
                                 "DejaVu Sans", "Liberation Sans")
                mono_candidates = ("Ubuntu Mono", "Source Code Pro",
                                   "DejaVu Sans Mono", "Liberation Mono")
            else:
                # XFCE, Cinnamon, i3, Sway, etc.
                ui_candidates = ("DejaVu Sans", "Noto Sans",
                                 "Liberation Sans", "Ubuntu")
                mono_candidates = ("DejaVu Sans Mono", "Noto Sans Mono",
                                   "Liberation Mono", "Ubuntu Mono")

            ui_fallback, mono_fallback = "Sans", "Monospace"

        # Legacy X11 bitmap fonts (no Xft, e.g. Anaconda's Tk) ignore the
        # requested family and render taller; shrink the base size so the
        # window layout still fits.  See tk_font_compat.configure_tk_fonts().
        if not xft_available(self.root):
            base_size = min(base_size, 8)

        ui_family = _pick_font(ui_candidates, ui_fallback)
        mono_family = _pick_font(mono_candidates, mono_fallback)

        # 1. Override Tk named fonts (inherited by tk.Text, Menu, etc.).
        named_fonts = {
            "TkDefaultFont": (ui_family, base_size, "normal"),
            "TkTextFont": (ui_family, base_size, "normal"),
            "TkMenuFont": (ui_family, base_size, "normal"),
            "TkCaptionFont": (ui_family, base_size, "bold"),
            "TkHeadingFont": (ui_family, base_size, "bold"),
            "TkTooltipFont": (ui_family, max(base_size - 1, 8), "normal"),
            # Used by rx_text, tx_text, status_text and tx_input.
            "TkFixedFont": (mono_family, base_size, "normal"),
        }

        for font_name, (family, size, weight) in named_fonts.items():
            try:
                tkfont.nametofont(font_name).configure(
                    family=family, size=size, weight=weight
                )
            except tk.TclError:
                pass

        # 2. Make ttk widgets and LabelFrames follow the same font.
        style = ttk.Style(self.root)
        style.configure(".", font=(ui_family, base_size))
        style.configure("TLabelframe.Label",
                        font=(ui_family, base_size, "bold"))

    def _setup_menu(self):
        # Build the menu bar ONCE. Each labelled item is registered so a
        # language change can update its label IN PLACE (entryconfig).
        # Recreating the menu bar hides it while the window is maximized or
        # fullscreen, so we never rebuild it on language change.
        self._menu_items = []
        menu_bar = Menu(self.root)
        self.root.config(menu=menu_bar)
        self.menu_bar = menu_bar

        def add_label(menu, key, **kwargs):
            """Record the label of the menu item just added at 'end'."""
            self._menu_items.append((menu, menu.index("end"), key, kwargs))

        port_menu = Menu(menu_bar, tearoff=0)
        self.ports_menu = port_menu
        menu_bar.add_cascade(label=tr("menu.ports"), menu=port_menu)
        add_label(menu_bar, "menu.ports")
        menu_bar.add_command(label=tr("menu.refresh_ports"),
                             command=self.refresh_ports_menu)
        add_label(menu_bar, "menu.refresh_ports")
        menu_bar.add_command(label=tr("menu.refresh_plugins"),
                             command=self.refresh_plugins)
        add_label(menu_bar, "menu.refresh_plugins")

        # Top-level "Plugins" menu: lists every discovered
        # process_rx_custom_<name>.py plugin. It mirrors the RX-panel
        # dropdown (both share self.selected_plugin), so choosing a plugin
        # in either control updates the other and reloads it live.
        self.plugins_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.plugins"), menu=self.plugins_menu)
        add_label(menu_bar, "menu.plugins")

        # Copy / Clear menus replace the per-frame buttons: every text
        # output (RX, TX, status, frame inspector, TX input) is reachable.
        copy_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.copy"), menu=copy_menu)
        add_label(menu_bar, "menu.copy")
        for key, command in (
            ("copy.rx", self.on_copy_rx),
            ("copy.tx", self.on_copy_tx),
            ("copy.status", self.on_copy_status),
            ("copy.inspector", self.on_copy_inspector),
            ("copy.tx_input", self.on_copy_tx_input),
        ):
            copy_menu.add_command(label=tr(key), command=command)
            add_label(copy_menu, key)
        copy_menu.add_separator()
        copy_menu.add_command(label=tr("copy.all"), command=self.on_copy_all)
        add_label(copy_menu, "copy.all")

        clear_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.clear"), menu=clear_menu)
        add_label(menu_bar, "menu.clear")
        for key, command in (
            ("clear.rx", self.clear_rx),
            ("clear.tx", self.clear_tx_output),
            ("clear.status", self.clear_status),
            ("clear.inspector", self.clear_framing_inspector),
        ):
            clear_menu.add_command(label=tr(key), command=command)
            add_label(clear_menu, key)
        clear_menu.add_separator()
        clear_menu.add_command(label=tr("clear.all"),
                               command=self.clear_all_outputs)
        add_label(clear_menu, "clear.all")

        baud_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.baudrate"), menu=baud_menu)
        add_label(menu_bar, "menu.baudrate")
        for rate in BAUDRATES:
            baud_menu.add_radiobutton(label=str(rate), variable=self.baudrate, value=rate)

        # Serial backend switcher: standard pyserial (default) or native C.
        backend_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.backend"), menu=backend_menu)
        add_label(menu_bar, "menu.backend")
        backend_menu.add_radiobutton(
            label=tr("backend.standard"), variable=self.serial_backend,
            value=BACKEND_STANDARD, command=self.on_backend_changed)
        add_label(backend_menu, "backend.standard")
        backend_menu.add_radiobutton(
            label=tr("backend.fast"), variable=self.serial_backend,
            value=BACKEND_FAST, command=self.on_backend_changed)
        add_label(backend_menu, "backend.fast")

        # Packet framing is configured ONLY in the RX panel tabs (ASCII/HEX);
        # there is intentionally no top-level "Framing" menu.

        # Language selection (default: Russian).
        lang_menu = Menu(menu_bar, tearoff=0)
        menu_bar.add_cascade(label=tr("menu.language"), menu=lang_menu)
        add_label(menu_bar, "menu.language")
        lang_menu.add_radiobutton(label=tr("lang.ru"), variable=self.language,
                                  value="ru", command=self.on_language_changed)
        add_label(lang_menu, "lang.ru")
        lang_menu.add_radiobutton(label=tr("lang.en"), variable=self.language,
                                  value="en", command=self.on_language_changed)
        add_label(lang_menu, "lang.en")

        # About / О программе: author and license information.
        menu_bar.add_command(label=tr("menu.about"), command=self.show_about)
        add_label(menu_bar, "menu.about")

    def show_about(self):
        """Show the About dialog (application, author and license)."""
        body = "\n\n".join((
            tr("app.title"),
            tr("about.author"),
            tr("about.license"),
        ))
        messagebox.showinfo(tr("about.title"), body)

    def _retranslate_menu(self):
        """Update menu labels in place (keeps the menu visible when maximized)."""
        for menu, index, key, kwargs in getattr(self, "_menu_items", []):
            try:
                menu.entryconfig(index, label=tr(key, **kwargs))
            except tk.TclError:
                pass

    def _setup_main_frame(self):
        main_frame = ttk.Frame(self.root)
        main_frame.pack(fill=tk.BOTH, expand=True)
        return main_frame

    # ---------------------------------------------------------------
    # i18n helpers (live language switching)
    # ---------------------------------------------------------------

    def _tr(self, widget, key, **kwargs):
        """Register a widget's text for live retranslation and apply it now."""
        self._tr_widgets.append((widget, key, kwargs))
        try:
            widget.config(text=tr(key, **kwargs))
        except tk.TclError:
            pass
        return widget

    def _tr_tab(self, notebook, child, key):
        """Register a notebook tab caption for live retranslation."""
        self._tr_tabs.append((notebook, child, key))
        try:
            notebook.tab(child, text=tr(key))
        except tk.TclError:
            pass
        return child

    def on_language_changed(self):
        """Menu callback: switch language and refresh all on-screen texts."""
        translator.set_lang(self.language.get())
        # Defer so we are outside the menu's own command while retranslating.
        self.root.after(0, self._apply_language_change)

    def _apply_language_change(self):
        self.retranslate()
        self.save_settings(show_status=False)

    def on_backend_changed(self):
        """Menu callback: switch the serial backend and persist the choice.

        When connected, the active backend is disconnected cleanly and the
        selected backend is re-initialised and reconnected. The native fast
        backend falls back to pyserial if build/libfast_serial.* is missing.
        """
        backend = normalize_backend(self.serial_backend.get())
        self.serial_backend.set(backend)
        post_status("backend",
                    tr("status.backend_changed",
                       backend=tr(f"backend.{backend}")),
                    level="info")
        if getattr(self, "connected", False):
            from serial_plotter_modular_app import disconnect, connect
            try:
                disconnect(self)
                connect(self)
            except Exception as e:
                print(f"[BACKEND] Reconnect failed: {e}")
        self.save_settings(show_status=False)

    def retranslate(self):
        """Re-apply all translatable texts for the active language."""
        translator.set_lang(self.language.get())
        # Window title
        try:
            self.root.title(tr("app.title"))
        except tk.TclError:
            pass
        for widget, key, kwargs in self._tr_widgets:
            try:
                widget.config(text=tr(key, **kwargs))
            except tk.TclError:
                pass
        # Notebook tab captions (set via notebook.tab, not widget.config)
        for notebook, child, key in self._tr_tabs:
            try:
                notebook.tab(child, text=tr(key))
            except tk.TclError:
                pass
        # Update menu labels in place (no rebuild → the menu bar stays
        # visible when the window is maximized / fullscreen).
        self._retranslate_menu()
        self.refresh_ports_menu()
        # Rebuild the Plugins menu so its translated entries follow the
        # active language (plugin names themselves are not translated).
        self._populate_plugins_menu()
        # Plot axis labels
        try:
            self.ax.set_title(tr("plot.title"))
            self.ax.set_xlabel(tr("plot.xlabel"))
            self.ax.set_ylabel(tr("plot.ylabel"))
            self.canvas.draw_idle()
        except Exception:
            pass
        # Dynamic labels
        self._set_active_plugin_label(self.active_plugin)
        self._update_cyclic_status()
        self._update_inspector_button()
        self._refresh_port_label()
        try:
            self.update_status()
        except Exception:
            pass

    def _refresh_port_label(self):
        """Re-render the Port label in the active language."""
        if getattr(self, "selected_port", None):
            port = self.selected_port
            ptype = "USB" if "USB" in port else "ACM" if "ACM" in port else "Unknown"
            text = tr("ctrl.port", port=port, type=ptype)
        else:
            text = tr("ctrl.port_none")
        try:
            self.port_label.config(text=text)
        except tk.TclError:
            pass

    def _setup_control(self, main_frame):
        # Single top row shared with the logging controls (returned so
        # _setup_logging can pack into the same line).
        ctrl = ttk.Frame(main_frame)
        ctrl.pack(fill=tk.X, padx=10, pady=5)
        self.connect_btn = self._tr(
            ttk.Button(ctrl, text="", command=self.toggle_connect), "btn.connect")
        self.connect_btn.pack(side=tk.LEFT)
        self.status_label = self._tr(
            ttk.Label(ctrl, text="", foreground="red"), "status.disconnected")
        self.status_label.pack(side=tk.LEFT, padx=10)
        self.port_label = self._tr(
            ttk.Label(ctrl, text=""), "ctrl.port_none")
        self.port_label.pack(side=tk.LEFT, padx=10)
        return ctrl

    # ---------------------------------------------------------------
    # Frame inspector (binary "Длина + CRC-8" framing diagnostics)
    # ---------------------------------------------------------------

    def _setup_framing_inspector(self, parent):
        """Coloured per-frame read-out for the length+CRC framing mode.

        Placed below the main split area so it never steals space from the
        plot or the RX/TX text panes. Each line shows the timestamp, the
        header, the length field (with the decoded total), the payload and
        the CRC result — or a red rejection reason.
        """
        frame = self._tr(ttk.LabelFrame(parent, text="", padding=4),
                         "panel.framing_inspector")
        # ``parent`` is the vertical body PanedWindow: add as a pane so the
        # sash above it is draggable (height resize) instead of fixed-height.
        parent.add(frame, weight=1)
        self.inspector_frame = frame

        bar = ttk.Frame(frame)
        bar.pack(fill=tk.X, pady=(0, 2))
        # "Стоп разбор" pauses ONLY this panel; serial RX/TX/log keep running.
        self.inspector_toggle_btn = ttk.Button(
            bar, text=tr("btn.stop_inspector"),
            command=self.toggle_inspector_pause)
        self.inspector_toggle_btn.pack(side=tk.LEFT, padx=(0, 5))
        self._tr(ttk.Button(bar, text="", command=self.clear_framing_inspector),
                 "btn.clear_inspector").pack(side=tk.LEFT)
        self._tr(ttk.Label(bar, text="", foreground="gray"),
                 "inspector.legend").pack(side=tk.LEFT, padx=(8, 0))

        # fill=BOTH + expand=True both ways: the text area must follow the
        # pane height when the body sash is dragged, not stay at its
        # requested 5-line height.
        text_wrap = ttk.Frame(frame)
        text_wrap.pack(fill=tk.BOTH, expand=True)
        self.inspector_text = tk.Text(
            text_wrap, height=5, wrap="none", state=tk.DISABLED,
            font="TkFixedFont", background="#101418", foreground="#d6d6d6",
            insertbackground="#d6d6d6", borderwidth=0,
        )
        yscroll = ttk.Scrollbar(text_wrap, orient=tk.VERTICAL,
                                command=self.inspector_text.yview)
        self.inspector_text.configure(yscrollcommand=yscroll.set)
        self.inspector_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        yscroll.pack(side=tk.RIGHT, fill=tk.Y)

        for name, colour in (
            ("ts", "#8a8f98"),
            ("mode", "#39c5cf"),
            ("hdr", "#58a6ff"),
            ("len", "#d29922"),
            ("payload", "#3fb950"),
            ("crc", "#bc8cff"),
            ("ratio", "#ffa657"),
            ("ok", "#3fb950"),
            ("err", "#f85149"),
            ("muted", "#8a8f98"),
        ):
            self.inspector_text.tag_configure(name, foreground=colour)

    def toggle_inspector_pause(self):
        """Pause/resume rendering of the frame inspector only."""
        self.inspector_paused = not getattr(self, "inspector_paused", False)
        if not self.inspector_paused:
            # Restart the size baseline so the first packet after resume
            # shows "RATIO —" instead of comparing across the pause.
            self._prev_packet_size = None
            self._prev_packet_mode = None
        self._update_inspector_button()

    def _update_inspector_button(self):
        """Refresh the Stop/Start inspector button caption."""
        key = ("btn.start_inspector" if getattr(self, "inspector_paused", False)
               else "btn.stop_inspector")
        try:
            self.inspector_toggle_btn.config(text=tr(key))
        except (tk.TclError, AttributeError):
            pass

    def clear_framing_inspector(self):
        """Erase the frame inspector contents and reset the size baseline."""
        self._prev_packet_size = None
        self._prev_packet_mode = None
        widget = getattr(self, "inspector_text", None)
        if widget is None:
            return
        try:
            widget.config(state=tk.NORMAL)
            widget.delete("1.0", tk.END)
        except tk.TclError:
            pass
        finally:
            try:
                widget.config(state=tk.DISABLED)
            except tk.TclError:
                pass

    def _frame_ratio(self, size, mode=None):
        """Return the integer size relation as "quotient rem remainder".

        The two packet sizes are always divided larger/smaller, so the
        integer part is >= 1 regardless of packet order: 6 vs 2 and 2 vs 6
        both yield ``3 rem 0``. No floating point is used.

        The baseline is the size of the previous accepted packet *in the
        same framing mode*; switching mode restarts it. Returns ``None`` for
        the first packet or when a non-zero baseline is not available.
        """
        try:
            size = int(size)
        except (TypeError, ValueError):
            return None
        if mode is not None and mode != self._prev_packet_mode:
            self._prev_packet_mode = mode
            self._prev_packet_size = None
        prev = self._prev_packet_size
        if size > 0:
            self._prev_packet_size = size
        if not prev or size <= 0:
            return None
        big, small = (size, prev) if size >= prev else (prev, size)
        quotient, remainder = divmod(big, small)
        return f"{quotient} rem {remainder}"

    @staticmethod
    def _hex_preview(data, limit=None):
        """Return spaced uppercase hex, optionally truncated with a count."""
        if not data:
            return "—"
        data = bytes(data)
        if limit is not None and len(data) > limit:
            return (data[:limit].hex(" ").upper()
                    + f" …(+{len(data) - limit}B)")
        return data.hex(" ").upper()

    def _inspector_append(self, parts):
        """Append (text, tag) segments as one line and keep the log bounded."""
        widget = getattr(self, "inspector_text", None)
        if widget is None:
            return
        try:
            widget.config(state=tk.NORMAL)
            for text, tag in parts:
                if tag:
                    widget.insert(tk.END, text, tag)
                else:
                    widget.insert(tk.END, text)
            last_line = int(widget.index("end-1c").split(".")[0])
            if last_line > 400:
                widget.delete("1.0", f"{last_line - 400}.0")
            widget.see(tk.END)
        except tk.TclError:
            pass
        finally:
            try:
                widget.config(state=tk.DISABLED)
            except tk.TclError:
                pass

    def process_framing_queue(self):
        """Drain framing diagnostics and render them in the inspector."""
        q = getattr(self, "framing_queue", None)
        if q is None:
            return
        if getattr(self, "inspector_paused", False):
            # Discard everything while paused so resuming never replays a
            # backlog of old packets.
            try:
                while True:
                    q.get_nowait()
            except queue.Empty:
                pass
            return
        for _ in range(60):
            try:
                event = q.get_nowait()
            except queue.Empty:
                return
            except Exception:
                return
            try:
                self._render_framing_event(event)
            except Exception:
                pass

    def _render_framing_event(self, event):
        """Render one framer diagnostic event as a coloured line."""
        kind = event.get("kind")
        if kind not in ("frame", "crc_error", "length_error"):
            return
        try:
            stamp = datetime.datetime.fromtimestamp(
                float(event.get("time"))).strftime("%H:%M:%S.%f")[:-3]
        except (TypeError, ValueError, OSError):
            stamp = "--:--:--.---"

        header = event.get("header") or b""
        length_field = event.get("length_field") or b""
        total = event.get("total")
        payload = event.get("payload") or b""
        parts = [(f"[{stamp}] ", "ts")]

        # Idle / newline modes: no header, length field or CRC — show the
        # packet as-is with its framing mode and byte count.
        mode = event.get("mode")
        if kind == "frame" and mode in ("idle", "newline"):
            raw = event.get("raw") or b""
            parts.extend([
                (f"FRAME[{mode.upper()}] ", "mode"),
                (f"{len(raw)}B  ", "len"),
                (self._hex_preview(raw, 32), "payload"),
            ])
            delimiter = event.get("delimiter")
            if delimiter:
                parts.append((f"  DELIM {delimiter}", "muted"))
            ratio = self._frame_ratio(len(raw), mode)
            parts.append((f"  RATIO {ratio}" if ratio else "  RATIO —",
                          "ratio"))
            parts.append(("\n", None))
            self._inspector_append(parts)
            return

        if kind in ("frame", "crc_error"):
            crc_byte = event.get("crc_byte")
            crc_calc = event.get("crc_calc")
            crc_ok = event.get("crc_ok")
            parts.extend([
                ("FRAME ", "ok" if crc_ok else "err"),
                (f"HDR[{len(header)}B] ", "hdr"),
                (self._hex_preview(header) + "  ", "hdr"),
                (f"LEN[{len(length_field)}B] ", "len"),
                (self._hex_preview(length_field), "len"),
                (f" = {total}B  ", "len"),
                (f"PAYLOAD[{len(payload)}B] ", "payload"),
                (self._hex_preview(payload, 24) + "  ", "payload"),
            ])
            if crc_ok:
                parts.extend([(f"CRC 0x{crc_calc:02X} ", "crc"), ("OK", "ok")])
            elif crc_ok is False:
                parts.extend([(f"CRC 0x{crc_calc:02X} != 0x{crc_byte:02X} ",
                               "crc"), ("ERROR (dropped)", "err")])
            else:
                parts.append((f"CRC 0x{crc_byte:02X} unchecked", "muted"))
            # Rejected (CRC-error) candidates are not counted as packets:
            # they neither update the baseline nor get a ratio.
            ratio = (self._frame_ratio(
                total if total is not None else len(event.get("raw") or b""),
                "length") if kind == "frame" else None)
            parts.append((f"  RATIO {ratio}" if ratio else "  RATIO —",
                          "ratio"))
            parts.append(("\n", None))
        else:
            reason = event.get("reason")
            if reason == "below_min":
                msg = f"LEN ERROR: {total} < min {event.get('min_total')}"
            else:
                msg = f"LEN ERROR: {total} > max {event.get('max_total')}"
            parts.extend([
                ("FRAME ", "err"),
                (f"HDR[{len(header)}B] ", "hdr"),
                (self._hex_preview(header) + "  ", "hdr"),
                ("LEN field ", "len"),
                (self._hex_preview(length_field) + "  ", "len"),
                (msg + "  ", "err"),
                ("RAW ", "muted"),
                (self._hex_preview(event.get("raw") or b"", 16) + "  ", "muted"),
                ("RESYNC", "err"),
                ("\n", None),
            ])

        self._inspector_append(parts)

    def _setup_plot(self, parent):
        """Real-Time Data plot inside the vertical paned window, with
        mouse scaling: wheel = zoom, drag = pan, double-click = autoscale."""
        plt.style.use('default')
        self.fig, self.ax = plt.subplots(figsize=(10, 4))
        self.ax.set_title(tr("plot.title"))
        self.ax.set_xlabel(tr("plot.xlabel"))
        self.ax.set_ylabel(tr("plot.ylabel"))
        self.ax.grid(True)

        plot_frame = ttk.Frame(parent)
        parent.add(plot_frame, weight=3)
        self.canvas = FigureCanvasTkAgg(self.fig, master=plot_frame)
        self.canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)

        # Mouse scaling / panning bindings
        cw = self.canvas.get_tk_widget()
        cw.bind("<MouseWheel>", self._plot_on_wheel)   # Windows / macOS
        cw.bind("<Button-4>", self._plot_on_wheel)     # Linux wheel up
        cw.bind("<Button-5>", self._plot_on_wheel)     # Linux wheel down
        cw.bind("<ButtonPress-1>", self._plot_on_press)
        cw.bind("<B1-Motion>", self._plot_on_motion)
        cw.bind("<ButtonRelease-1>", self._plot_on_release)
        cw.bind("<Double-Button-1>", self._plot_on_double_click)
        self.plot_user_scaled = False
        self._plot_drag_start = None

    def _setup_data_display(self, parent):
        data_paned_window = ttk.PanedWindow(parent, orient=tk.HORIZONTAL)
        parent.add(data_paned_window, weight=2)
        self._setup_tx_output(data_paned_window)
        self._setup_status_output(data_paned_window)

    def _setup_status_output(self, paned):
        """Status text subwindow — fed from the shared status bus
        (serial_plotter_status); any source, including RX plugins, may push."""
        status_frame = self._tr(ttk.LabelFrame(paned, text="", padding=5),
                                "panel.status")
        paned.add(status_frame, weight=1)
        self.status_text = tk.Text(status_frame, height=8, wrap=tk.WORD)
        sb = ttk.Scrollbar(status_frame, orient=tk.VERTICAL, command=self.status_text.yview)
        self.status_text.configure(yscrollcommand=sb.set)
        self.status_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        # Colour tags per level
        self.status_text.tag_configure("ok", foreground="green")
        self.status_text.tag_configure("warn", foreground="darkorange")
        self.status_text.tag_configure("error", foreground="red")
        self.status_text.bind("<Control-c>", self.copy_text)
        self.status_text.bind("<Button-3>", self.show_context_menu)

    def _setup_tx_output(self, paned):
        tx_frame = self._tr(ttk.LabelFrame(paned, text="", padding=5),
                            "panel.tx_output")
        paned.add(tx_frame, weight=1)
        self.tx_text = tk.Text(tx_frame, height=8, wrap=tk.NONE)
        tx_scrollbar = ttk.Scrollbar(tx_frame, orient=tk.VERTICAL, command=self.tx_text.yview)
        self.tx_text.configure(yscrollcommand=tx_scrollbar.set)
        self.tx_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tx_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.tx_text.bind("<Control-c>", self.copy_text)
        self.tx_text.bind("<Control-C>", self.copy_text)
        self.tx_text.bind("<Button-3>", self.show_context_menu)

    def get_framing_config(self):
        """Build a validated FramingConfig from the framing controls.

        Empty/invalid Spinbox entries fall back to the defaults, negative
        values are clamped to 0. Mode-specific fields are always populated
        so switching modes at runtime keeps the last entered values.
        """
        try:
            merge_gap = int(self.merge_threshold_ms.get())
        except (tk.TclError, ValueError):
            merge_gap = DEFAULT_MERGE_THRESHOLD_MS
        merge_gap = max(0, merge_gap)
        try:
            self.merge_threshold_ms.set(merge_gap)
        except tk.TclError:
            pass

        try:
            newline_timeout = int(self.newline_timeout_ms.get())
        except (tk.TclError, ValueError):
            newline_timeout = DEFAULT_NEWLINE_TIMEOUT_MS
        newline_timeout = max(0, newline_timeout)
        try:
            self.newline_timeout_ms.set(newline_timeout)
        except tk.TclError:
            pass

        try:
            header_bytes = int(self.header_bytes.get())
        except (tk.TclError, ValueError):
            header_bytes = 0
        header_bytes = max(0, header_bytes)
        try:
            self.header_bytes.set(header_bytes)
        except tk.TclError:
            pass

        try:
            max_frame_bytes = int(self.max_frame_bytes.get())
        except (tk.TclError, ValueError):
            max_frame_bytes = DEFAULT_MAX_FRAME_BYTES
        max_frame_bytes = max(1, max_frame_bytes)
        try:
            self.max_frame_bytes.set(max_frame_bytes)
        except tk.TclError:
            pass

        try:
            length_bits = int(self.length_bits.get())
        except (tk.TclError, ValueError):
            length_bits = 8
        if length_bits not in (8, 16, 32):
            length_bits = 8

        # "Idle-пауза + объединение" is valid for BOTH formats. The other
        # mode is tab-specific: newline only for ASCII, length+CRC8 only for
        # HEX. Coerce here so the live reader never sees an impossible
        # combination (e.g. newline+hex), however the mode was changed.
        mode = self.framing_mode.get() or "idle"
        if self.rx_format.get() == "hex":
            if mode not in ("idle", "length"):
                mode = "idle"
        elif mode not in ("idle", "newline"):
            mode = "idle"
        if mode != (self.framing_mode.get() or "idle"):
            try:
                self.framing_mode.set(mode)
            except tk.TclError:
                pass

        return FramingConfig(
            mode=mode,
            merge_gap_ms=merge_gap,
            header_bytes=header_bytes,
            length_bits=length_bits,
            max_frame_bytes=max_frame_bytes,
            length_little_endian=bool(self.length_little_endian.get()),
            validate_crc=bool(self.validate_crc.get()),
            crc_covers_length=bool(self.crc_covers_length.get()),
            newline_timeout_ms=newline_timeout,
        ).normalized()

    def _apply_framing_config(self):
        """Apply framing settings to the live serial reader (no reconnect)."""
        config = self.get_framing_config()
        serial_port = getattr(self, "serial", None)
        if serial_port is not None and hasattr(serial_port, "set_framing_config"):
            serial_port.set_framing_config(config)

    def get_merge_threshold_ms(self):
        """Backward-compatible accessor for the idle merge gap."""
        return self.get_framing_config().merge_gap_ms

    def _apply_merge_threshold(self):
        """Backward-compatible alias for applying the idle merge gap."""
        self._apply_framing_config()

    # ---------------------------------------------------------------
    # ASCII / HEX framing tabs <-> RX format synchronisation
    # ---------------------------------------------------------------

    def _on_rx_format_changed(self):
        """RX Format radio changed: select the matching framing tab."""
        if not hasattr(self, "framing_notebook"):
            return
        self._sync_framing_ui()

    def _on_framing_tab_changed(self, _event=None):
        """Framing tab switched: update RX format and pick a valid mode."""
        if getattr(self, "_syncing_framing", False):
            return
        nb = getattr(self, "framing_notebook", None)
        if nb is None:
            return
        try:
            current = nb.select()
        except tk.TclError:
            return
        target = "ascii" if str(current) == str(self._framing_tab_ascii) else "hex"
        self._syncing_framing = True
        try:
            if self.rx_format.get() != target:
                self.rx_format.set(target)
            # "idle" exists in both tabs; keep it when switching. Only the
            # tab-specific mode is replaced when it does not belong here.
            if target == "hex":
                if self.framing_mode.get() not in ("idle", "length"):
                    self.framing_mode.set("idle")
            elif self.framing_mode.get() not in ("idle", "newline"):
                self.framing_mode.set("idle")
        finally:
            self._syncing_framing = False
        self._apply_framing_config()

    def _sync_framing_ui(self):
        """Keep the ASCII/HEX tab, RX format and framing mode coherent."""
        if getattr(self, "_syncing_framing", False):
            return
        self._syncing_framing = True
        try:
            fmt = self.rx_format.get()
            tab = self._framing_tab_ascii if fmt == "ascii" else self._framing_tab_hex
            try:
                if str(self.framing_notebook.select()) != str(tab):
                    self.framing_notebook.select(tab)
            except tk.TclError:
                pass
            mode = self.framing_mode.get()
            if fmt == "hex":
                if mode not in ("idle", "length"):
                    self.framing_mode.set("idle")
            elif mode not in ("idle", "newline"):
                self.framing_mode.set("idle")
        finally:
            self._syncing_framing = False
        self._apply_framing_config()

    def _setup_rx_input(self, parent):
        # Right-hand side panel: the whole RX UART Input (controls + text),
        # stacked top to bottom. Added as a pane so the vertical sash can
        # move/resize it against the left column.
        rx_frame = self._tr(ttk.LabelFrame(parent, text="", padding=5),
                            "panel.rx_input")
        parent.add(rx_frame, weight=1)
        # The RX display format (ASCII / HEX) is chosen by the framing tabs
        # below — there are no separate "Формат" radios or checkboxes here.
        # --- Packet framing: the two tabs ARE the RX display format.
        #     Each tab lists its own mode cases, and "Idle-пауза +
        #     объединение" appears in BOTH (it works for text and binary):
        #       ASCII tab -> idle merge  |  newline + timeout
        #       HEX   tab -> idle merge  |  length + CRC-8 (+ hex grouping)
        #     Only the tab-specific mode is rejected when it does not belong
        #     to the active tab (newline in HEX, length in ASCII -> idle).
        #     Changes apply live (no reconnect). ---
        framing_frame = self._tr(ttk.LabelFrame(rx_frame, text="", padding=4),
                                 "panel.framing")
        framing_frame.pack(fill=tk.X, padx=2, pady=(0, 5))

        framing_nb = ttk.Notebook(framing_frame)
        framing_nb.pack(fill=tk.X)
        self.framing_notebook = framing_nb

        ascii_tab = ttk.Frame(framing_nb, padding=4)
        hex_tab = ttk.Frame(framing_nb, padding=4)
        framing_nb.add(ascii_tab, text="")
        framing_nb.add(hex_tab, text="")
        self._framing_tab_ascii = ascii_tab
        self._framing_tab_hex = hex_tab
        self._tr_tab(framing_nb, ascii_tab, "tab.ascii")
        self._tr_tab(framing_nb, hex_tab, "tab.hex")
        framing_nb.bind("<<NotebookTabChanged>>", self._on_framing_tab_changed)

        # ---- ASCII tab: mode cases for text framing ----------------------
        # 1a) Idle time + merging (shared with the HEX tab; 0 = as-is).
        #     The "Пауза" spinbox sits on its own line under the mode.
        self._tr(ttk.Radiobutton(ascii_tab, text="", variable=self.framing_mode,
                                 value="idle", command=self._apply_framing_config),
                 "mode.idle").pack(anchor=tk.W)
        idle_row = ttk.Frame(ascii_tab)
        idle_row.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Label(idle_row, text=""),
                 "framing.gap").pack(side=tk.LEFT, padx=(0, 3))
        merge_spinbox = ttk.Spinbox(idle_row, from_=0, to=5000, increment=10,
                                    textvariable=self.merge_threshold_ms, width=5,
                                    command=self._apply_framing_config)
        merge_spinbox.pack(side=tk.LEFT)
        merge_spinbox.bind("<Return>", lambda _e: self._apply_framing_config())
        merge_spinbox.bind("<FocusOut>", lambda _e: self._apply_framing_config())
        self._tr(ttk.Label(idle_row, text=""),
                 "framing.ms_as_is").pack(side=tk.LEFT, padx=(2, 0))

        # 1b) Newline delimiter + optional idle timeout (ASCII only).
        self._tr(ttk.Radiobutton(ascii_tab, text="", variable=self.framing_mode,
                                 value="newline", command=self._apply_framing_config),
                 "mode.newline").pack(anchor=tk.W, pady=(6, 0))
        newline_row = ttk.Frame(ascii_tab)
        newline_row.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Label(newline_row, text=""),
                 "framing.timeout").pack(side=tk.LEFT, padx=(0, 3))
        newline_spinbox = ttk.Spinbox(newline_row, from_=0, to=5000, increment=10,
                                      textvariable=self.newline_timeout_ms, width=5,
                                      command=self._apply_framing_config)
        newline_spinbox.pack(side=tk.LEFT)
        newline_spinbox.bind("<Return>", lambda _e: self._apply_framing_config())
        newline_spinbox.bind("<FocusOut>", lambda _e: self._apply_framing_config())
        self._tr(ttk.Label(newline_row, text=""),
                 "framing.ms_wait").pack(side=tk.LEFT, padx=(2, 0))

        # ---- HEX tab: idle OR binary framing ----------------------------
        # 2a) Idle time + merging — valid for binary frames too (a burst may
        #     carry several frames; CRC is still validated per frame).
        self._tr(ttk.Radiobutton(hex_tab, text="", variable=self.framing_mode,
                                 value="idle", command=self._apply_framing_config),
                 "mode.idle").pack(anchor=tk.W)
        hex_idle_row = ttk.Frame(hex_tab)
        hex_idle_row.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Label(hex_idle_row, text=""),
                 "framing.gap").pack(side=tk.LEFT, padx=(0, 3))
        hex_merge_spinbox = ttk.Spinbox(hex_idle_row, from_=0, to=5000, increment=10,
                                        textvariable=self.merge_threshold_ms, width=5,
                                        command=self._apply_framing_config)
        hex_merge_spinbox.pack(side=tk.LEFT)
        hex_merge_spinbox.bind("<Return>", lambda _e: self._apply_framing_config())
        hex_merge_spinbox.bind("<FocusOut>", lambda _e: self._apply_framing_config())
        self._tr(ttk.Label(hex_idle_row, text=""),
                 "framing.ms_as_is").pack(side=tk.LEFT, padx=(2, 0))

        # 2b) Binary: [header][length][payload][crc8].
        #     Length = TOTAL frame size; header_bytes = bytes before it.
        self._tr(ttk.Radiobutton(hex_tab, text="", variable=self.framing_mode,
                                 value="length", command=self._apply_framing_config),
                 "mode.length").pack(anchor=tk.W, pady=(6, 0))
        length_row = ttk.Frame(hex_tab)
        length_row.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Label(length_row, text=""),
                 "framing.header").pack(side=tk.LEFT, padx=(0, 3))
        header_spinbox = ttk.Spinbox(length_row, from_=0, to=64, increment=1,
                                     textvariable=self.header_bytes, width=3,
                                     command=self._apply_framing_config)
        header_spinbox.pack(side=tk.LEFT)
        header_spinbox.bind("<Return>", lambda _e: self._apply_framing_config())
        header_spinbox.bind("<FocusOut>", lambda _e: self._apply_framing_config())
        self._tr(ttk.Label(length_row, text=""),
                 "framing.bytes").pack(side=tk.LEFT, padx=(2, 0))
        self._tr(ttk.Label(length_row, text=""),
                 "framing.max").pack(side=tk.LEFT, padx=(10, 3))
        max_spinbox = ttk.Spinbox(length_row, from_=1, to=1000000, increment=1,
                                  textvariable=self.max_frame_bytes, width=7,
                                  command=self._apply_framing_config)
        max_spinbox.pack(side=tk.LEFT)
        max_spinbox.bind("<Return>", lambda _e: self._apply_framing_config())
        max_spinbox.bind("<FocusOut>", lambda _e: self._apply_framing_config())
        self._tr(ttk.Label(length_row, text=""),
                 "framing.bytes").pack(side=tk.LEFT, padx=(2, 0))

        length_row2 = ttk.Frame(hex_tab)
        length_row2.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Label(length_row2, text=""),
                 "label.length").pack(side=tk.LEFT, padx=(0, 3))
        for bits in ("8", "16", "32"):
            self._tr(ttk.Radiobutton(length_row2, text="",
                                     variable=self.length_bits, value=bits,
                                     command=self._apply_framing_config),
                     "framing.bits", bits=bits).pack(side=tk.LEFT, padx=(0, 3))
        self._tr(ttk.Checkbutton(length_row2, text="",
                                 variable=self.length_little_endian,
                                 command=self._apply_framing_config),
                 "framing.le").pack(side=tk.LEFT, padx=(8, 3))

        length_row3 = ttk.Frame(hex_tab)
        length_row3.pack(fill=tk.X, padx=(20, 0))
        self._tr(ttk.Checkbutton(length_row3, text="", variable=self.validate_crc,
                                 command=self._apply_framing_config),
                 "framing.crc_check").pack(side=tk.LEFT, padx=(0, 3))
        self._tr(ttk.Checkbutton(length_row3, text="",
                                 variable=self.crc_covers_length,
                                 command=self._apply_framing_config),
                 "framing.crc_length").pack(side=tk.LEFT)

        # Hex display grouping (8/16/32-bit) — a HEX-tab display option.
        split_row = ttk.Frame(hex_tab)
        split_row.pack(fill=tk.X, pady=(6, 0))
        self._tr(ttk.Label(split_row, text=""),
                 "label.split").pack(side=tk.LEFT, padx=(0, 3))
        ttk.Combobox(split_row, width=4, state="readonly",
                     textvariable=self.packet_split,
                     values=("8", "16", "32")).pack(side=tk.LEFT)

        # --- RX plugin selection: the dropdown selection IS the active
        # plugin (switching it reloads + persists the choice immediately).
        # Kept on its own row so the active-plugin name is readable. ---
        plugin_frame = ttk.Frame(rx_frame)
        plugin_frame.pack(fill=tk.X, padx=2, pady=(0, 5))
        self._tr(ttk.Label(plugin_frame, text=""),
                 "label.plugin").pack(side=tk.LEFT, padx=(0, 5))
        self.plugin_combo = ttk.Combobox(plugin_frame, textvariable=self.selected_plugin,
                                         values=[], state=tk.DISABLED, width=22)
        self.plugin_combo.pack(side=tk.LEFT, padx=(0, 5))
        self.plugin_combo.bind("<<ComboboxSelected>>", self.on_plugin_selected)
        self.plugin_active_lbl = ttk.Label(plugin_frame, text="", foreground="gray")
        self.plugin_active_lbl.pack(side=tk.LEFT, padx=(0, 5))
        # Fixed-width text so the right side panel keeps a sane width.
        self.rx_text = tk.Text(rx_frame, height=10, width=40, wrap=tk.NONE)
        rx_scrollbar = ttk.Scrollbar(rx_frame, orient=tk.VERTICAL, command=self.rx_text.yview)
        self.rx_text.configure(yscrollcommand=rx_scrollbar.set)
        self.rx_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        rx_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.rx_text.bind("<Control-c>", self.copy_text)
        self.rx_text.bind("<Control-C>", self.copy_text)
        self.rx_text.bind("<Button-3>", self.show_context_menu)

        # Keep the framing tab in sync with the RX display format (the radio
        # buttons only change rx_format, so a trace drives the tab switch).
        self.rx_format.trace_add("write", lambda *_a: self._on_rx_format_changed())

    def _setup_tx_input(self, parent):
        # Movable pane in the left column's vertical paned window (drag its
        # sash to resize the TX Input area).
        input_frame = self._tr(ttk.LabelFrame(parent, text="", padding=5),
                               "panel.tx_input")
        parent.add(input_frame, weight=1)
        self.tx_input_frame = input_frame

        # Layout inside the Ввод TX frame (top -> bottom):
        #   * the text input window (expands and absorbs any vertical shrink)
        #   * the action controls, pinned to the BOTTOM edge.
        #
        # The controls are packed FIRST with side=BOTTOM, so Tk's packer
        # grants them their requested height before the text area.  When the
        # pane (or the whole window) is squeezed, the TEXT area collapses and
        # the Format / Split / LSB / Send / Cyclic rows stay visible.  A ttk
        # PanedWindow cannot enforce a per-pane minsize, so this bottom
        # anchoring is what keeps the TX buttons on screen on small or
        # high-DPI (oversized-font) displays.
        controls_frame = ttk.Frame(input_frame)
        controls_frame.pack(side=tk.BOTTOM, fill=tk.X)
        self.tx_controls_frame = controls_frame

        tx_btn_frame = ttk.Frame(controls_frame)
        tx_btn_frame.pack(fill=tk.X)
        tx_options_frame = ttk.Frame(tx_btn_frame)
        tx_options_frame.pack(side=tk.LEFT)

        # TX Format: ASCII / Hex
        self._tr(ttk.Label(tx_options_frame, text=""),
                 "label.format").pack(side=tk.LEFT, padx=(0, 4))
        self._tr(ttk.Radiobutton(tx_options_frame, text="",
                                 variable=self.tx_format, value="ascii"),
                 "fmt.ascii").pack(side=tk.LEFT, padx=(0, 3))
        self._tr(ttk.Radiobutton(tx_options_frame, text="",
                                 variable=self.tx_format, value="hex"),
                 "fmt.hex").pack(side=tk.LEFT, padx=(0, 8))

        # TX Split dropdown: 8 / 16 / 32
        self._tr(ttk.Label(tx_options_frame, text=""),
                 "label.split").pack(side=tk.LEFT, padx=(6, 4))
        ttk.Combobox(tx_options_frame, width=4, state="readonly",
                     textvariable=self.tx_split,
                     values=("8", "16", "32")).pack(side=tk.LEFT, padx=(0, 8))

        # LSB First checkbox
        self._tr(ttk.Checkbutton(tx_options_frame, text="",
                                 variable=self.lsb_first),
                 "tx.lsb_first").pack(side=tk.LEFT)

        self.send_tx_btn = self._tr(
            ttk.Button(tx_btn_frame, text="", command=self.on_send_tx),
            "btn.send_tx")
        self.send_tx_btn.pack(side=tk.LEFT, padx=(10, 5))
        self.resend_tx_btn = self._tr(
            ttk.Button(tx_btn_frame, text="", command=self.on_resend_tx),
            "btn.resend_tx")
        self.resend_tx_btn.pack(side=tk.LEFT, padx=(0, 5))
        self.clear_tx_btn = self._tr(
            ttk.Button(tx_btn_frame, text="", command=self.on_clear_tx),
            "btn.clear_tx")
        self.clear_tx_btn.pack(side=tk.LEFT, padx=(0, 5))

        self._tr(ttk.Label(tx_btn_frame, text=""),
                 "tx.hint").pack(side=tk.LEFT, padx=10)

        # Second line: Cyclic TX — Start / Stop periodic sending of the
        # last N sent values (depth stack)
        tx_cyclic_frame = ttk.Frame(controls_frame)
        tx_cyclic_frame.pack(fill=tk.X, pady=(3, 0))
        self._tr(ttk.Label(tx_cyclic_frame, text=""),
                 "tx.cyclic").pack(side=tk.LEFT, padx=(10, 5))
        self.cyclic_interval_entry = ttk.Entry(tx_cyclic_frame, width=6,
                                               textvariable=self.cyclic_interval_ms)
        self.cyclic_interval_entry.pack(side=tk.LEFT)
        self._tr(ttk.Label(tx_cyclic_frame, text=""),
                 "tx.ms").pack(side=tk.LEFT, padx=(2, 5))
        self._tr(ttk.Label(tx_cyclic_frame, text=""),
                 "tx.depth").pack(side=tk.LEFT, padx=(10, 3))
        self.cyclic_depth_spin = ttk.Spinbox(tx_cyclic_frame, from_=1, to=10, width=3,
                                             textvariable=self.cyclic_depth)
        self.cyclic_depth_spin.pack(side=tk.LEFT, padx=(0, 5))
        self.cyclic_start_btn = self._tr(
            ttk.Button(tx_cyclic_frame, text="", command=self.on_cyclic_start_tx),
            "btn.start")
        self.cyclic_start_btn.pack(side=tk.LEFT, padx=(0, 2))
        self.cyclic_stop_btn = self._tr(
            ttk.Button(tx_cyclic_frame, text="", command=self.on_cyclic_stop_tx,
                       state=tk.DISABLED), "btn.stop")
        self.cyclic_stop_btn.pack(side=tk.LEFT, padx=(0, 5))
        # Dynamic label (kept in sync by _update_cyclic_status).
        self.cyclic_status_lbl = ttk.Label(tx_cyclic_frame, text=tr("cyclic.off"))
        self.cyclic_status_lbl.pack(side=tk.LEFT, padx=(0, 5))

        # --- Text input fills the space above the controls ---
        # Packed AFTER the controls, so it is the widget that loses height
        # first when the pane is too short for both.
        text_frame = ttk.Frame(input_frame)
        text_frame.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(0, 4))
        self.tx_input = tk.Text(text_frame, height=4, width=50, wrap=tk.NONE)
        tx_input_scrollbar = ttk.Scrollbar(text_frame, orient=tk.VERTICAL, command=self.tx_input.yview)
        self.tx_input.configure(yscrollcommand=tx_input_scrollbar.set)
        self.tx_input.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        tx_input_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tx_input.bind("<Return>", self.on_send_tx)
        self.tx_input.bind("<Shift-Return>", self.on_send_tx)
        self.tx_input.bind("<Up>", self.on_history_up)
        self.tx_input.bind("<Down>", self.on_history_down)

    def _normalize_tk_scaling(self):
        """Clamp Tk's point->pixel scaling to a sane range.

        Without Xft (e.g. Anaconda's Tk) point sizes map straight onto legacy
        X11 bitmap pixels, so pin the factor to 1.0.  With Xft, clamp the
        high-DPI factor to a sane ceiling: an inflated value renders every
        point-sized font too tall and pushes the TX controls off the bottom.
        Set UARTVIS_TK_SCALING_MAX to override the ceiling.
        """
        if not xft_available(self.root):
            try:
                self.root.tk.call("tk", "scaling", 1.0)
            except tk.TclError:
                pass
            return
        try:
            scaling = float(self.root.winfo_fpixels("1i")) / 72.0
        except (tk.TclError, ValueError, ZeroDivisionError):
            return
        try:
            ceiling = float(os.environ.get("UARTVIS_TK_SCALING_MAX", "1.4"))
        except ValueError:
            ceiling = 1.4
        ceiling = max(ceiling, 1.0)
        clamped = min(max(scaling, 1.0), ceiling)
        try:
            self.root.tk.call("tk", "scaling", clamped)
        except tk.TclError:
            pass

    def _required_height(self, widget, default):
        """Return a widget's requested height in px (fallback *default*)."""
        if widget is None:
            return default
        try:
            self.root.update_idletasks()
            height = widget.winfo_reqheight()
        except tk.TclError:
            return default
        return height if height > 1 else default

    def _pane_set_minsize(self, paned, child, minsize):
        """Best-effort per-pane minimum size for a ttk.PanedWindow.

        ttk::panedwindow does not document a ``minsize`` pane option, so this
        tries ``paneconfigure`` and silently ignores the error on the Tk
        versions that reject it.  The bottom-anchored packing in
        ``_setup_tx_input`` is the primary guarantee that the TX controls
        stay visible; this only adds a floor where the toolkit supports one.
        """
        if paned is None or child is None:
            return
        try:
            paned.paneconfigure(child, minsize=int(minsize))
        except tk.TclError:
            pass

    def _enforce_pane_minsizes(self):
        """Give the short panes a floor so their controls cannot collapse."""
        tx_min = self._required_height(
            getattr(self, "tx_controls_frame", None), default=90)
        self._pane_set_minsize(
            self.vpaned, getattr(self, "tx_input_frame", None), tx_min)
        self._pane_set_minsize(
            self.body_paned, getattr(self, "inspector_frame", None), 60)

    def _setup_logging(self, log_frame):
        # Logging options share the SAME single top row as Connect/status/Port
        # (no second line); widgets pack to the left/right of that row.
        # File logging: checkbox + scope dropdown (off by default)
        self._tr(ttk.Checkbutton(log_frame, text="", variable=self.log_to_file,
                                 command=self.on_toggle_file_logging),
                 "log.to_file").pack(side=tk.LEFT)
        self._tr(ttk.Label(log_frame, text=""),
                 "log.scope").pack(side=tk.LEFT, padx=(10, 3))
        self.log_mode_combo = ttk.Combobox(log_frame, width=6, state="readonly",
                                           textvariable=self.log_mode,
                                           values=("rx", "tx", "rxtx"))
        self.log_mode_combo.pack(side=tk.LEFT)
        self.log_mode_combo.bind("<<ComboboxSelected>>", self.on_log_mode_changed)
        self._tr(ttk.Checkbutton(log_frame, text="", variable=self.save_pure_data),
                 "log.pure_data").pack(side=tk.LEFT, padx=10)

        # Copy / Clear actions live in the menu bar now (Copy and Clear
        # cascades), so no per-frame buttons are created on this row.
        # Dynamic label (kept in sync by the log handler).
        self.log_label = ttk.Label(log_frame, text=tr("log.entries", n=0))
        self.log_label.pack(side=tk.RIGHT, padx=10)

        # Settings persistence: save/load all options + flags (+ window
        # geometry and paned sash positions) to/from a JSON file.
        self.load_cfg_btn = self._tr(
            ttk.Button(log_frame, text="", command=self.load_settings),
            "btn.load_cfg")
        self.load_cfg_btn.pack(side=tk.RIGHT, padx=5)
        self.save_cfg_btn = self._tr(
            ttk.Button(log_frame, text="", command=self.save_settings),
            "btn.save_cfg")
        self.save_cfg_btn.pack(side=tk.RIGHT, padx=5)

    # ---------------------------------------------------------------
    # Settings persistence (options, flags, window geometry, sashes)
    # ---------------------------------------------------------------

    def _safe_int(self, var, default):
        """Read an IntVar/StringVar as int, returning default on bad input."""
        try:
            return int(var.get())
        except (tk.TclError, ValueError):
            return default

    def _collect_settings(self):
        """Return all user-changeable options/flags as a JSON-ready dict."""
        plugin = self.selected_plugin.get()
        if plugin == self.NO_PLUGIN_LABEL:
            plugin = ""
        return {
            "rx_format": self.rx_format.get(),
            "packet_split": self.packet_split.get(),
            "tx_format": self.tx_format.get(),
            "tx_split": self.tx_split.get(),
            "lsb_first": bool(self.lsb_first.get()),
            "framing_mode": self.framing_mode.get(),
            "merge_threshold_ms": self._safe_int(self.merge_threshold_ms,
                                                 DEFAULT_MERGE_THRESHOLD_MS),
            "header_bytes": self._safe_int(self.header_bytes, 0),
            "length_bits": self.length_bits.get(),
            "max_frame_bytes": self._safe_int(self.max_frame_bytes,
                                              DEFAULT_MAX_FRAME_BYTES),
            "length_little_endian": bool(self.length_little_endian.get()),
            "validate_crc": bool(self.validate_crc.get()),
            "crc_covers_length": bool(self.crc_covers_length.get()),
            "newline_timeout_ms": self._safe_int(self.newline_timeout_ms,
                                                 DEFAULT_NEWLINE_TIMEOUT_MS),
            "log_to_file": bool(self.log_to_file.get()),
            "log_mode": self.log_mode.get(),
            "save_pure_data": bool(self.save_pure_data.get()),
            "serial_backend": normalize_backend(self.serial_backend.get()),
            "plugin": plugin,
            "language": self.language.get(),
            "cyclic_interval_ms": self.cyclic_interval_ms.get(),
            "cyclic_depth": self.cyclic_depth.get(),
        }

    def _apply_settings(self, data):
        """Apply option/flag values from a settings dict (missing keys kept)."""
        var_map = {
            "rx_format": self.rx_format,
            "packet_split": self.packet_split,
            "tx_format": self.tx_format,
            "tx_split": self.tx_split,
            "lsb_first": self.lsb_first,
            "framing_mode": self.framing_mode,
            "merge_threshold_ms": self.merge_threshold_ms,
            "header_bytes": self.header_bytes,
            "length_bits": self.length_bits,
            "max_frame_bytes": self.max_frame_bytes,
            "length_little_endian": self.length_little_endian,
            "validate_crc": self.validate_crc,
            "crc_covers_length": self.crc_covers_length,
            "newline_timeout_ms": self.newline_timeout_ms,
            "log_to_file": self.log_to_file,
            "log_mode": self.log_mode,
            "save_pure_data": self.save_pure_data,
            "serial_backend": self.serial_backend,
            "cyclic_interval_ms": self.cyclic_interval_ms,
            "cyclic_depth": self.cyclic_depth,
        }
        for key, var in var_map.items():
            if key in data:
                try:
                    var.set(data[key])
                except (tk.TclError, ValueError):
                    pass
        if "language" in data:
            self.language.set(data["language"])
            translator.set_lang(data["language"])
        if "plugin" in data:
            self.selected_plugin.set(data["plugin"] or self.NO_PLUGIN_LABEL)
        # Restored values may disagree (e.g. saved mode=idle + format=hex):
        # re-sync tab, RX format and framing mode to a valid combination.
        if hasattr(self, "framing_notebook"):
            self._sync_framing_ui()

    def _get_sash_positions(self, paned):
        """Return current sash positions (px) of a ttk.PanedWindow."""
        try:
            count = len(paned.panes()) - 1
            return [int(paned.tk.call(str(paned), "sashpos", i))
                    for i in range(max(0, count))]
        except (tk.TclError, ValueError, AttributeError):
            return []

    def _set_sash_positions(self, paned, positions):
        """Apply sash positions (px) to a ttk.PanedWindow; ignore failures."""
        if not positions:
            return
        try:
            last = len(paned.panes()) - 1
            for i, pos in enumerate(positions):
                if i < last:
                    paned.tk.call(str(paned), "sashpos", i, int(pos))
        except (tk.TclError, ValueError, AttributeError):
            pass

    def save_settings(self, show_status=True):
        """Write options, flags, window geometry and sash positions to JSON."""
        self.root.update_idletasks()
        data = self._collect_settings()
        data["window_geometry"] = self.root.geometry()
        content_paned = getattr(self, "content_paned", None)
        vpaned = getattr(self, "vpaned", None)
        tx_paned = getattr(self, "tx_paned", None)
        body_paned = getattr(self, "body_paned", None)
        data["sashes"] = {
            "body": self._get_sash_positions(body_paned) if body_paned else [],
            "content": self._get_sash_positions(content_paned) if content_paned else [],
            "vertical": self._get_sash_positions(vpaned) if vpaned else [],
            "tx": self._get_sash_positions(tx_paned) if tx_paned else [],
        }
        try:
            with open(self.SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except OSError as e:
            if show_status:
                post_status("settings", tr("settings.save_failed", e=e), level="error")
            return False
        if show_status:
            post_status("settings",
                        tr("settings.saved", file=self.SETTINGS_FILE), level="info")
        return True

    def load_settings(self, show_status=True):
        """Read options/flags/geometry/sashes from JSON and apply them."""
        try:
            with open(self.SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return False
        self._apply_settings(data)
        # Re-activate plugin selection restored from the file
        self.refresh_plugins()
        # Re-render all texts in the restored language
        self.retranslate()
        # Restore window geometry (size + position)
        geom = data.get("window_geometry")
        if geom:
            try:
                self.root.geometry(geom)
            except tk.TclError:
                pass
        # Restore sash positions after the layout has been realized
        sashes = data.get("sashes") or {}
        self.root.after(150, lambda: self._restore_sashes(sashes))
        if show_status:
            post_status("settings",
                        tr("settings.loaded", file=self.SETTINGS_FILE), level="info")
        return True

    def _restore_sashes(self, sashes):
        """Apply saved sash positions once geometry has settled."""
        self.root.update_idletasks()
        for key, attr in (("body", "body_paned"),
                          ("content", "content_paned"),
                          ("vertical", "vpaned"),
                          ("tx", "tx_paned")):
            paned = getattr(self, attr, None)
            if paned is not None and key in sashes:
                self._set_sash_positions(paned, sashes.get(key))

    def refresh_ports_menu(self):
        """Refresh ports menu (delegates to app)."""
        from serial_plotter_modular_app import refresh_ports_menu as _r
        _r(self)

    # ---------------------------------------------------------------
    # RX plugin system (process_rx_custom_<name>.py)
    # ---------------------------------------------------------------

    PLUGIN_SELECTION_FILE = "selected_plugin.txt"
    SETTINGS_FILE = "gui_settings.json"
    # Dropdown entry meaning "no plugin": RX data is received as-is.
    NO_PLUGIN_LABEL = "(none - as-is)"

    def _save_selected_plugin_name(self):
        """Persist the active plugin name so it survives restarts.

        The "no plugin" dropdown entry is persisted as an empty string so
        the default (data received as-is) is restored on the next start.
        """
        name = self.selected_plugin.get()
        if name == self.NO_PLUGIN_LABEL:
            name = ""
        try:
            with open(self.PLUGIN_SELECTION_FILE, "w", encoding="utf-8") as f:
                f.write(name)
        except OSError:
            pass

    def _load_selected_plugin_name(self):
        """Restore the persisted plugin name (empty string if none)."""
        try:
            with open(self.PLUGIN_SELECTION_FILE, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""

    def _populate_plugins_menu(self):
        """(Re)build the top-level "Plugins" menu from discovered plugins.

        Mirrors the RX-panel dropdown: both controls are bound to the same
        self.selected_plugin variable, so a selection made in either one is
        reflected in the other. The leading "(default parser)" entry maps to
        NO_PLUGIN_LABEL, the same value the dropdown uses for "no plugin".
        """
        menu = getattr(self, "plugins_menu", None)
        if menu is None:
            return
        menu.delete(0, tk.END)
        menu.add_radiobutton(
            label=tr("menu.plugin_default"),
            variable=self.selected_plugin, value=self.NO_PLUGIN_LABEL,
            command=self.on_plugin_selected)
        if not self.plugins:
            menu.add_command(label=tr("menu.plugin_none_found"),
                             state=tk.DISABLED)
            return
        menu.add_separator()
        for name in self.plugins:
            menu.add_radiobutton(
                label=name, variable=self.selected_plugin, value=name,
                command=self.on_plugin_selected)

    def refresh_plugins(self):
        """Re-scan for process_rx_custom_<name>.py plugins and update UI.

        The dropdown always offers a leading "no plugin" entry, which is the
        DEFAULT: no processor is loaded and RX data is received as-is by the
        built-in parser. A persisted plugin selection (selected_plugin.txt)
        is restored only when that plugin still exists.
        """
        self.plugins = discover_plugins()
        values = [self.NO_PLUGIN_LABEL] + self.plugins
        current = self.selected_plugin.get()
        if current != self.NO_PLUGIN_LABEL and current not in self.plugins:
            saved = self._load_selected_plugin_name()
            if saved in self.plugins:
                self.selected_plugin.set(saved)
            else:
                self.selected_plugin.set(self.NO_PLUGIN_LABEL)
        self.plugin_combo.config(values=values, state="readonly")
        self._populate_plugins_menu()
        self._activate_selected_plugin()

    def on_plugin_selected(self, event=None):
        """Dropdown changed: load the new plugin and persist the choice."""
        self._activate_selected_plugin()

    def _activate_selected_plugin(self):
        """(Re)load the dropdown plugin, make it active and save its name.

        Selecting the "no plugin" entry deactivates any plugin so the RX
        data is received as-is (built-in parser). Called at startup and on
        every dropdown change.
        """
        name = self.selected_plugin.get()
        if name == self.NO_PLUGIN_LABEL or name not in self.plugins:
            # No plugin: built-in default parser, data received as-is.
            self.active_plugin = ""
            self._save_selected_plugin_name()
            self._set_active_plugin_label("")
            post_status("plugins", tr("status.rx_none"), level="info")
            return True
        # Persist first: the dropdown choice is the default plugin
        self._save_selected_plugin_name()
        try:
            reload_plugin(name)
        except Exception as e:
            self.active_plugin = ""
            print(f"[PLUGINS] Load failed: {e}")
            self._set_active_plugin_label("")
            post_status("plugins",
                        tr("status.plugin_failed", name=name, e=e),
                        level="error")
            messagebox.showerror(
                tr("dlg.plugin_error"),
                tr("dlg.plugin_failed", name=name, e=e))
            return False
        # Best-effort refresh of sibling plugins: cross-plugin imports
        # (e.g. encoders -> robot_servo frame decoder) must pick up file
        # edits too, without restarting the application.
        for other in self.plugins:
            if other == name:
                continue
            try:
                reload_plugin(other)
            except Exception as e:
                print(f"[PLUGINS] '{other}' refresh skipped: {e}")
        self.active_plugin = name
        self._set_active_plugin_label(name)
        print(f"[PLUGINS] Active RX plugin: {PLUGIN_PREFIX}{name}")
        post_status("plugins",
                    tr("status.plugin_active", name=f"{PLUGIN_PREFIX}{name}"),
                    level="info")
        return True

    def _set_active_plugin_label(self, name):
        """Show the currently active plugin next to the dropdown."""
        if name:
            self.plugin_active_lbl.config(text=tr("plugin.active", name=name),
                                          foreground="green")
        else:
            self.plugin_active_lbl.config(text=tr("plugin.default"),
                                          foreground="gray")

    def get_rx_processor(self):
        """Return the active RX packet processor (called from serial thread).

        The dropdown selection is always used when set; plugin switches
        therefore apply live, without reconnecting the serial port.

        Returns:
            Function with signature (rx_packet, data_queue, log_queue),
            or None to use the built-in default parser.
        """
        name = self.selected_plugin.get()
        if name and name != self.NO_PLUGIN_LABEL and name in self.plugins:
            try:
                return load_plugin(name)
            except Exception as e:
                print(f"[PLUGINS] '{name}' failed ({e}); using default parser")
                return None
        return None

    def get_tx_parser(self):
        """Return the TX input parser for the active plugin (or the default).

        A plugin may define ``process_tx_input(text, tx_format, lsb_first,
        packet_split)`` to convert the TX input into a protocol-specific
        packet (returning bytes, or a ``(bytes, display_text)`` tuple). When
        the active plugin has no such hook — or none is selected — the
        built-in ``parse_tx_input`` is used.
        """
        name = self.selected_plugin.get()
        if name and name != self.NO_PLUGIN_LABEL and name in self.plugins:
            try:
                func = load_tx_plugin(name)
                if func is not None:
                    return func
            except Exception as e:
                print(f"[PLUGINS] TX parser '{name}' failed ({e}); using default")
        return parse_tx_input

    def select_port(self, port):
        """Select a port (delegates to app)."""
        from serial_plotter_modular_app import select_port as _s
        _s(self, port)

    def toggle_connect(self):
        """Toggle connection (delegates to app)."""
        from serial_plotter_modular_app import toggle_connect as _t
        _t(self)

    def connect(self):
        """Connect to serial (delegates to app)."""
        from serial_plotter_modular_app import connect as _c
        _c(self)

    def disconnect(self):
        """Disconnect from serial (delegates to app)."""
        from serial_plotter_modular_app import disconnect as _d
        _d(self)

    def update_status(self):
        """Update status display (delegates to app)."""
        from serial_plotter_modular_app import update_status as _u
        _u(self)

    def _process_status_queue(self):
        """Drain the shared status bus into the Status subwindow.

        Called from the periodic update_plot tick; messages come from any
        source (GUI, serial core, RX plugins) via serial_plotter_status.
        """
        for item in drain_status():
            ts = datetime.datetime.fromtimestamp(item["ts"]).strftime("%H:%M:%S.%f")[:-3]
            line = f"[{ts}] [{item['source']}] {item['message']}\n"
            self.status_text.insert(tk.END, line, item["level"])
            # Cap the number of lines kept in the widget
            line_count = int(self.status_text.index('end-1c').split('.')[0])
            if line_count > MAX_GUI_LINES:
                self.status_text.delete("1.0", f"{line_count - MAX_GUI_LINES}.0")
            self.status_text.see(tk.END)

    def _process_log_queue(self):
        """Delegate log queue processing to LogHandler."""
        self.log_handler.process_log_queue(
            self.log_queue, format_rx_data, format_packet_for_gui, format_tx_bytes
        )

    def on_toggle_file_logging(self):
        """Enable/disable live file logging (checkbox callback)."""
        self.log_handler.set_file_logging(self.log_to_file.get())

    def on_log_mode_changed(self, event=None):
        """Scope (rx/tx/rxtx) changed: reopen the log file with the new mode."""
        if self.log_to_file.get():
            self.log_handler.set_file_logging(True)

    def on_copy_rx(self):
        """Copy the RX UART Output widget content to the clipboard."""
        self._copy_widget_to_clipboard(self.rx_text, tr("copy.rx"))

    def on_copy_tx(self):
        """Copy the TX UART Output widget content to the clipboard."""
        self._copy_widget_to_clipboard(self.tx_text, tr("copy.tx"))

    def on_copy_status(self):
        """Copy the Status subwindow content to the clipboard."""
        self._copy_widget_to_clipboard(self.status_text, tr("copy.status"))

    def on_copy_inspector(self):
        """Copy the frame inspector content to the clipboard."""
        self._copy_widget_to_clipboard(self.inspector_text, tr("copy.inspector"))

    def on_copy_tx_input(self):
        """Copy the TX Input widget content to the clipboard."""
        self._copy_widget_to_clipboard(self.tx_input, tr("copy.tx_input"))

    def on_copy_all(self):
        """Copy every I/O text frame to the clipboard, separated by headers."""
        sections = (
            (tr("copy.rx"), self.rx_text),
            (tr("copy.tx"), self.tx_text),
            (tr("copy.status"), self.status_text),
            (tr("copy.inspector"), self.inspector_text),
            (tr("copy.tx_input"), self.tx_input),
        )
        chunks = []
        for label, widget in sections:
            text = widget.get(1.0, tk.END).strip()
            if text:
                chunks.append(f"=== {label} ===\n{text}")
        if not chunks:
            return
        payload = "\n\n".join(chunks)
        self.root.clipboard_clear()
        self.root.clipboard_append(payload)
        self.log_label.config(
            text=tr("copy.copied", label=tr("copy.all"), n=len(payload)))

    def _copy_widget_to_clipboard(self, widget, label):
        text = widget.get(1.0, tk.END).strip()
        if not text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.log_label.config(text=tr("copy.copied", label=label, n=len(text)))

    # ---- Clear actions (menu) -------------------------------------

    def clear_rx(self):
        """Clear only the RX UART Input text frame."""
        self.rx_text.delete(1.0, tk.END)

    def clear_tx_output(self):
        """Clear only the TX UART Output text frame."""
        self.tx_text.delete(1.0, tk.END)

    def clear_status(self):
        """Clear only the Status text frame."""
        self.status_text.delete(1.0, tk.END)

    def clear_all_outputs(self):
        """Clear RX, TX, status and the frame inspector in one action.

        The on-disk log file is never touched; only the on-screen frames
        (and the in-memory log buffer) are reset.
        """
        self.clear_log()
        self.clear_status()
        self.clear_framing_inspector()

    def clear_log(self):
        """Clear log (delegates to LogHandler). Clears the dialog widgets and
        the in-memory buffer only — the log file on disk is never touched."""
        self.log_handler.clear_log()

    def on_send_tx(self, event=None):
        """Send TX (delegates to LogHandler)."""
        self.tx_history, self.tx_history_index = self.log_handler.send_and_log_tx(
            self.tx_input, self.send_queue, self.tx_history, self.tx_history_index,
            save_tx_history, self.get_tx_parser(), format_tx_bytes,
            tx_format_var=self.tx_format,
            tx_split_var=self.tx_split,
            lsb_first_var=self.lsb_first
        )
        return "break"

    def on_clear_tx(self):
        """Clear TX input (delegates to LogHandler)."""
        self.log_handler.clear_tx_input(self.tx_input)

    # ---------------------------------------------------------------
    # Cyclic TX: periodically send the last N sent values (depth stack)
    # ---------------------------------------------------------------

    def _get_cyclic_interval(self):
        """Return the cyclic interval in ms (clamped to >= 50), or None if invalid."""
        try:
            interval = int(self.cyclic_interval_ms.get().strip())
        except ValueError:
            return None
        return max(interval, 50)

    def _get_cyclic_depth(self):
        """Return the requested stack depth clamped to 1..10, or None if invalid."""
        try:
            depth = int(self.cyclic_depth.get().strip())
        except ValueError:
            return None
        return max(1, min(depth, 10))

    def _send_tx_text(self, text):
        """Send one TX string through the same pipeline as the Send button."""
        self.log_handler.send_cyclic_tx(
            text, self.send_queue,
            self.get_tx_parser(), format_tx_bytes,
            tx_format_var=self.tx_format,
            tx_split_var=self.tx_split,
            lsb_first_var=self.lsb_first
        )

    def on_resend_tx(self, event=None):
        """Re-Send TX: send the last sent value again."""
        last = self.tx_history[-1] if self.tx_history else \
            self.tx_input.get(1.0, tk.END).strip()
        if not last:
            messagebox.showinfo(tr("dlg.resend_title"), tr("dlg.no_prev"))
            return "break"
        self._send_tx_text(last)
        return "break"

    def on_cyclic_start_tx(self, event=None):
        """Start cyclic TX: rotate through the last N sent values one by one.

        The stack is built from the last sent values (item 1 = oldest of the
        window ... item N = newest sent value) and each tick sends the next
        item, wrapping back to item 1 after item N. The depth is taken from
        the Depth spinbox (1..10); if it exceeds the number of available
        sent values, the actual stack size is used. With no TX history at
        all, the current TX input content forms a single-item stack.
        """
        if self.cyclic_tx_active:
            return "break"
        if self._get_cyclic_interval() is None:
            messagebox.showerror(tr("dlg.cyclic_title"), tr("dlg.invalid_interval"))
            return "break"
        depth = self._get_cyclic_depth()
        if depth is None:
            messagebox.showerror(tr("dlg.cyclic_title"), tr("dlg.invalid_depth"))
            return "break"

        # Build the stack from the last sent values (tx_history, newest last)
        stack = self.tx_history[-depth:] if self.tx_history else []
        if not stack:
            text = self.tx_input.get(1.0, tk.END).strip()
            stack = [text] if text else []
        if not stack:
            messagebox.showinfo(tr("dlg.cyclic_title"), tr("dlg.no_sent"))
            return "break"

        # Depth larger than the stack: the stack size is used
        self.cyclic_stack = stack
        self.cyclic_stack_index = 0

        self.cyclic_tx_active = True
        self.cyclic_start_btn.config(state=tk.DISABLED)
        self.cyclic_stop_btn.config(state=tk.NORMAL)
        self.cyclic_interval_entry.config(state=tk.DISABLED)
        self.cyclic_depth_spin.config(state=tk.DISABLED)
        self._update_cyclic_status()

        # Send immediately, then keep repeating on the given interval
        self._cyclic_tx_tick()
        return "break"

    def on_cyclic_stop_tx(self, event=None):
        """Stop cyclic TX."""
        self.cyclic_tx_active = False
        if self.cyclic_tx_after_id is not None:
            self.root.after_cancel(self.cyclic_tx_after_id)
            self.cyclic_tx_after_id = None
        self.cyclic_start_btn.config(state=tk.NORMAL)
        self.cyclic_stop_btn.config(state=tk.DISABLED)
        self.cyclic_interval_entry.config(state=tk.NORMAL)
        self.cyclic_depth_spin.config(state=tk.NORMAL)
        self._update_cyclic_status()
        return "break"

    def stop_cyclic_tx(self):
        """Cancel any pending cyclic TX tick (safe to call at shutdown)."""
        self.cyclic_tx_active = False
        if self.cyclic_tx_after_id is not None:
            try:
                self.root.after_cancel(self.cyclic_tx_after_id)
            except Exception:
                pass
            self.cyclic_tx_after_id = None

    def _cyclic_tx_tick(self):
        """One cyclic TX tick: send the next stack value and reschedule."""
        if not self.cyclic_tx_active or not self.cyclic_stack:
            return
        interval = self._get_cyclic_interval()
        if interval is None:
            self.on_cyclic_stop_tx()
            return

        self._send_tx_text(self.cyclic_stack[self.cyclic_stack_index])

        # Rotate: wrap back to item 1 after the last stack item
        self.cyclic_stack_index = (self.cyclic_stack_index + 1) % len(self.cyclic_stack)

        self._update_cyclic_status()
        self.cyclic_tx_after_id = self.root.after(interval, self._cyclic_tx_tick)

    def _update_cyclic_status(self):
        """Refresh the cyclic TX status label (shows the stack position)."""
        if self.cyclic_tx_active and self.cyclic_stack:
            self.cyclic_status_lbl.config(
                text=tr("cyclic.on_item",
                        ms=self._get_cyclic_interval() or "?",
                        i=self.cyclic_stack_index + 1,
                        n=len(self.cyclic_stack)))
        elif self.cyclic_tx_active:
            self.cyclic_status_lbl.config(
                text=tr("cyclic.on", ms=self._get_cyclic_interval() or "?"))
        else:
            self.cyclic_status_lbl.config(text=tr("cyclic.off"))

    def _load_tx_history(self):
        """Load TX history (delegates to core)."""
        self.tx_history, self.tx_history_index = load_tx_history()

    def on_history_up(self, event=None):
        """Navigate TX history up (delegates to app)."""
        from serial_plotter_modular_app import on_history_up as _h
        return _h(self)

    def on_history_down(self, event=None):
        """Navigate TX history down (delegates to app)."""
        from serial_plotter_modular_app import on_history_down as _hd
        return _hd(self)

    def on_closing(self):
        """Handle window closing without freezing (delegates to app)."""
        from serial_plotter_modular_app import on_closing as _oc
        _oc(self)

    def copy_text(self, event=None):
        """Copy selected text to clipboard (delegates to app)."""
        from serial_plotter_modular_app import copy_text as _ct
        return _ct(self, event)

    def show_context_menu(self, event):
        """Show right-click context menu with copy option (delegates to app)."""
        from serial_plotter_modular_app import show_context_menu as _scm
        _scm(self, event)
