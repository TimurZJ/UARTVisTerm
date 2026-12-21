# serial_plotter_modular_plotting.py
# Plotting-related methods for SerialPlotter.
# Contains: update_plot, process_data_queue, handle_new_data
#
# data_queue message contract:
#   [float, ...]                     — single vector -> LEFT axis (default,
#                                      used by the built-in parser and legacy
#                                      plugins; behaviour unchanged)
#   {"left": [...], "right": [...]}  — dual vector  -> LEFT + RIGHT axes
#                                      (used by e.g. process_rx_custom_robot_servo)
# If a plugin provides no "right" vector (or sends a plain list), only the
# default LEFT axis is used — no right axis is ever created for such data.

from serial_plotter_core import MAX_POINTS, UPDATE_DELAY_MS
from serial_plotter_data_parser import MAX_CHANNELS


def update_plot(self):
    """Main plot update loop — called periodically by Tkinter."""
    if not self.root.winfo_exists():
        self.update_id = None
        return

    # Check exit signal
    if self.exit_signal.is_set():
        self.status_queue.put_status("gui", "exiting", "Exit signal received")
        self.on_closing()
        return

    # Handle incoming data
    self.process_data_queue()
    self.process_log_queue()
    self.process_status_queue()
    # Binary framing diagnostics (length + CRC-8) -> coloured inspector.
    self.process_framing_queue()

    # Update plot
    if hasattr(self, 'lines') and self.channels:
        for i, line in enumerate(self.lines):
            line.set_data(self.sample_numbers, self.channels[i])
        if self.ax_right is not None and self.lines_right:
            for i, line in enumerate(self.lines_right):
                line.set_data(self.sample_numbers, self.channels_right[i])
        # Auto-scale is suspended while the user has manually zoomed/panned
        # (mouse wheel / drag); double-click restores it.
        if not getattr(self, 'plot_user_scaled', False):
            self.ax.relim()
            self.ax.autoscale_view(True, True, True)
            if self.ax_right is not None and self.lines_right:
                self.ax_right.relim()
                self.ax_right.autoscale_view(True, True, True)
        self.canvas.draw()

    self.update_id = self.root.after(UPDATE_DELAY_MS, self.update_plot)


def process_data_queue(self):
    """Drain the data queue and pass each item to handle_new_data.

    Items may be plain lists (left axis only) or dicts with "left"/"right"
    vectors (dual-axis plotting) — see handle_new_data.
    """
    try:
        while True:
            values = self.data_queue.get_nowait()
            self.handle_new_data(values)
    except Exception:
        pass


def _split_left_right(values):
    """Split a data-queue message into (left_vector, right_vector).

    Args:
        values: plain list of floats (left axis only) or dict
                {"left": [...], "right": [...]}.

    Returns:
        tuple: (left_list, right_list); right_list is empty when the
        message carries no second vector (default left-axis behaviour).
    """
    if isinstance(values, dict):
        left = list(values.get("left") or [])
        right = list(values.get("right") or [])
        if len(left) > MAX_CHANNELS:
            left = left[:MAX_CHANNELS]
        if len(right) > MAX_CHANNELS:
            right = right[:MAX_CHANNELS]
        return left, right
    # Default: single vector of floats -> left axis
    if len(values) > MAX_CHANNELS:
        print(f"[PLOT] Received {len(values)} values (max {MAX_CHANNELS}), capping to {MAX_CHANNELS}")
        values = values[:MAX_CHANNELS]
    return values, []


def handle_new_data(self, values):
    """Process incoming plot data and update channel arrays.

    Accepts a plain list (all channels on the LEFT axis — default behaviour)
    or a dict {"left": [...], "right": [...]}: the left vector is plotted
    against the left axis, the right vector against a twin (right) axis.
    """
    left, right = _split_left_right(values)

    # Initialize channels on first data arrival
    if len(self.channels) == 0 and len(self.channels_right) == 0:
        self._init_plot_channels(len(left), len(right))
    # If the vector sizes change, reinitialize channels
    elif len(left) != len(self.channels) or len(right) != len(self.channels_right):
        print(f"[PLOT] Channel count changed: "
              f"{len(self.channels)}L/{len(self.channels_right)}R -> "
              f"{len(left)}L/{len(right)}R. Resetting.")
        self._init_plot_channels(len(left), len(right))

    self.sample_numbers.append(self.counter)
    for i in range(len(self.channels)):
        self.channels[i].append(left[i] if i < len(left) else 0)
    for i in range(len(self.channels_right)):
        self.channels_right[i].append(right[i] if i < len(right) else 0)
    self.counter += 1

    # Trim to MAX_POINTS
    if len(self.sample_numbers) > MAX_POINTS:
        self.sample_numbers = self.sample_numbers[-MAX_POINTS:]
        for ch in self.channels:
            ch[:] = ch[-MAX_POINTS:]
        for ch in self.channels_right:
            ch[:] = ch[-MAX_POINTS:]


def _init_plot_channels(self, n_left, n_right):
    """(Re)initialize channel arrays and plot lines for both axes.

    Args:
        n_left: number of left-axis channels
        n_right: number of right-axis channels (0 = no right axis)
    """
    # Tear down the right axis first (it belongs to the old figure state)
    for line in self.lines_right:
        line.remove()
    self.lines_right.clear()
    if self.ax_right is not None:
        try:
            self.ax_right.remove()
        except Exception:
            pass
        self.ax_right = None

    for line in self.lines:
        line.remove()
    self.lines.clear()

    self.channels = [[] for _ in range(n_left)]
    self.channels_right = [[] for _ in range(n_right)]

    self.ax.clear()
    self.ax.set_title("Real-Time Data")
    self.ax.set_xlabel("Sample #")
    self.ax.set_ylabel("Value (left)")
    self.ax.grid(True)

    for i in range(n_left):
        line, = self.ax.plot([], [], label=f"Ch{i}", linewidth=1.5)
        self.lines.append(line)

    # Right axis only when a plugin actually provides a second vector
    if n_right:
        self.ax_right = self.ax.twinx()
        self.ax_right.set_ylabel("Value (right)")
        for i in range(n_right):
            line, = self.ax_right.plot([], [], linestyle="--", linewidth=1.5,
                                       label=f"R{i}")
            self.lines_right.append(line)
        self.ax_right.grid(False)

    # Combined legend from both axes
    handles = list(self.lines) + list(self.lines_right)
    if handles:
        self.ax.legend(handles=handles, loc="upper left")

    self.sample_numbers.clear()


# -------------------------------------------------------------------
# Mouse scaling / panning of the Real-Time Data plot
#   wheel          -> zoom in/out around the cursor
#   left-drag      -> pan
#   double-click   -> resume auto-scaling
# While the user has manually scaled, the periodic auto-scale in
# update_plot() is suspended (plot_user_scaled flag).
# -------------------------------------------------------------------

ZOOM_STEP = 1.2   # zoom factor per wheel step (1/step = zoom in)


def plot_on_wheel(self, event):
    """Mouse wheel: zoom in/out around the cursor position."""
    self.plot_user_scaled = True
    # Linux: Button-4 = up, Button-5 = down; Windows/macOS: event.delta
    if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
        _plot_zoom_at(self, event, 1.0 / ZOOM_STEP)   # zoom in
    else:
        _plot_zoom_at(self, event, ZOOM_STEP)         # zoom out
    self.canvas.draw()


def plot_on_press(self, event):
    """Left button press: remember the drag start."""
    self._plot_drag_start = (event.x, event.y)
    self._plot_drag_xlim = self.ax.get_xlim()
    self._plot_drag_ylim = self.ax.get_ylim()
    if self.ax_right is not None:
        self._plot_drag_ylim_r = self.ax_right.get_ylim()


def plot_on_motion(self, event):
    """Left drag: pan both axes (x and y) with the mouse."""
    if getattr(self, "_plot_drag_start", None) is None:
        return
    self.plot_user_scaled = True
    w = max(event.widget.winfo_width(), 1)
    h = max(event.widget.winfo_height(), 1)
    dx_pix = event.x - self._plot_drag_start[0]
    dy_pix = event.y - self._plot_drag_start[1]

    x0, x1 = self._plot_drag_xlim
    y0, y1 = self._plot_drag_ylim
    dx = -dx_pix * (x1 - x0) / w       # drag right -> view moves left
    dy = dy_pix * (y1 - y0) / h        # drag down -> view moves up
    self.ax.set_xlim(x0 + dx, x1 + dx)
    self.ax.set_ylim(y0 + dy, y1 + dy)

    if self.ax_right is not None:
        r0, r1 = getattr(self, "_plot_drag_ylim_r", self.ax_right.get_ylim())
        self.ax_right.set_ylim(r0 + dy, r1 + dy)
    self.canvas.draw()


def plot_on_release(self, event):
    """Left button release: end panning."""
    self._plot_drag_start = None


def plot_on_double_click(self, event):
    """Double-click: discard manual scaling and resume auto-scaling."""
    self.plot_user_scaled = False
    self.ax.relim()
    self.ax.autoscale_view(True, True, True)
    if self.ax_right is not None and self.lines_right:
        self.ax_right.relim()
        self.ax_right.autoscale_view(True, True, True)
    self.canvas.draw()


def _plot_zoom_at(self, event, factor):
    """Scale x/y limits around the cursor position by factor
    (> 1 = zoom out). The right axis is scaled around its own
    cursor-mapped position."""
    ax = self.ax
    xdata, ydata = ax.transData.inverted().transform((event.x, event.y))
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    ax.set_xlim(xdata - (xdata - x0) * factor, xdata + (x1 - xdata) * factor)
    ax.set_ylim(ydata - (ydata - y0) * factor, ydata + (y1 - ydata) * factor)

    if self.ax_right is not None:
        yr = self.ax_right.transData.inverted().transform((event.x, event.y))[1]
        r0, r1 = self.ax_right.get_ylim()
        self.ax_right.set_ylim(yr - (yr - r0) * factor, yr + (r1 - yr) * factor)
