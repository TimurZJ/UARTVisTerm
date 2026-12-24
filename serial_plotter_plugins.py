# serial_plotter_plugins.py
# Plugin system for RX packet processing.
#
# A plugin is any file named  process_rx_custom_<name>.py  located in the
# application directory. It must define:
#
#     process_rx_packet(rx_packet, data_queue, log_queue)
#
# with the same contract as serial_plotter_data_parser.process_packet():
#   - parse the packet (binary or text)
#   - push SELECTED values to data_queue      (plotting)
#   - push the FULL packet info to log_queue  (text display / logging)
#
# Discovery is done by filename glob at runtime; loading uses importlib
# with a small cache so the serial thread never reloads per packet.

import os
import sys
import importlib

PLUGIN_PREFIX = "process_rx_custom_"

# Cache: plugin name -> processor function
_plugin_cache = {}


def discover_plugins(directory=None):
    """Scan a directory for plugin modules.

    Args:
        directory: Directory to scan (defaults to this module's directory).

    Returns:
        Sorted list of plugin names (filename part after the prefix,
        without the .py extension).
    """
    directory = directory or os.path.dirname(os.path.abspath(__file__))
    names = []
    try:
        for filename in sorted(os.listdir(directory)):
            if not filename.startswith(PLUGIN_PREFIX):
                continue
            if not filename.endswith(".py"):
                continue
            name = filename[len(PLUGIN_PREFIX):-3]
            if name and not name.startswith("_"):
                names.append(name)
    except OSError as e:
        print(f"[PLUGINS] Discovery failed: {e}")
    return names


def load_plugin(name):
    """Return the processor function of a plugin (cached).

    Safe to call at packet rate: after the first successful import the
    cached function is returned without any filesystem/import work.

    Args:
        name: Plugin name (e.g. "encoders" for process_rx_custom_encoders.py)

    Returns:
        Callable (rx_packet, data_queue, log_queue)

    Raises:
        ImportError / AttributeError if the plugin cannot be loaded
        or does not define a processor function.
    """
    func = _plugin_cache.get(name)
    if func is not None:
        return func
    module = importlib.import_module(PLUGIN_PREFIX + name)
    func = _extract_processor(module, name)
    _plugin_cache[name] = func
    return func


def reload_plugin(name):
    """Force (re)import a plugin and refresh the cache.

    Used by the GUI when the plugin is (re)selected so that edits to the
    plugin file take effect without restarting the application.

    Args:
        name: Plugin name

    Returns:
        Callable (rx_packet, data_queue, log_queue)
    """
    module_name = PLUGIN_PREFIX + name
    if module_name in sys.modules:
        module = importlib.reload(sys.modules[module_name])
    else:
        module = importlib.import_module(module_name)
    func = _extract_processor(module, name)
    _plugin_cache[name] = func
    return func


def load_tx_plugin(name):
    """Return a plugin's OPTIONAL TX input parser, or None.

    A plugin MAY define::

        process_tx_input(text, tx_format="ascii", lsb_first=True,
                         packet_split="8")

    which converts the TX input text into the bytes to transmit.  It may
    return either a ``bytes`` object, or a ``(bytes, display_text)`` tuple
    whose second element overrides the TX-window display (so a plugin can
    show the complete wire packet instead of the raw user input).

    Plugins without this hook (and unknown/unloadable plugins) fall back to
    the built-in parser, so this is safe to call for any selection.

    Args:
        name: Plugin name (e.g. "robot_rxtx")

    Returns:
        Callable or None.
    """
    module = sys.modules.get(PLUGIN_PREFIX + name)
    if module is None:
        try:
            module = importlib.import_module(PLUGIN_PREFIX + name)
        except Exception:
            return None
    func = getattr(module, "process_tx_input", None)
    return func if callable(func) else None


def _extract_processor(module, name):
    """Find the packet-processing function in a plugin module."""
    func = getattr(module, "process_rx_packet", None)
    if func is None:
        # Allow the generic name as an alternative
        func = getattr(module, "process_packet", None)
    if func is None or not callable(func):
        raise AttributeError(
            f"Plugin '{PLUGIN_PREFIX}{name}' must define "
            f"process_rx_packet(rx_packet, data_queue, log_queue)"
        )
    return func
