# Modular Serial Plotter (Thread-Safe)

> 🌐 Русская версия: [README.ru.md](README.ru.md)

![Modular Serial Plotter — example window](screenshot.png)

A modular, thread-safe serial-port terminal and real-time plotter built with
**Tkinter** and **Matplotlib**. It connects to a serial device, displays RX/TX
traffic in ASCII or HEX, frames packets with one of three framing engines, plots
selected channels live on one or two axes, and decodes custom binary protocols
through drop-in plugins.

- **Author:** Zhoraev Timur Yuldashevich
- **License:** GNU General Public License v3.0 (GPLv3) — see [LICENSE](LICENSE)

---

## Table of contents

- [Overview](#overview)
- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Installation](#installation)
- [Running the application](#running-the-application)
- [Launcher script: `generate_requirements.sh`](#launcher-script-generate_requirementssh)
- [Packet framing modes](#packet-framing-modes)
- [Plugins](#plugins)
- [Serial backends](#serial-backends)
- [Settings, logging and data files](#settings-logging-and-data-files)
- [Internationalization](#internationalization)
- [License](#license)

---

## Overview

`serial_plotter_modular.py` is the entry point. It imports and runs `main()`
from `serial_plotter_modular_app.py`, which builds the Tkinter root window,
wires up the shared coordination objects (exit signal, status queue, shutdown
manager) and the cross-thread queues, then starts the GUI.

The application is deliberately split into small modules so that the GUI, the
plotting code, the serial backends, the framing engines, the parsers and the
logging can each be changed in isolation.

---

## Features

**Connection**
- Port discovery with a **Ports** menu and *Refresh Ports*.
- Baud rate selection: 9600, 19200, 38400, 57600, 115200.
- Connect / Disconnect toggle.
- Selectable serial backend: **Standard (pySerial)** or **Fast (C)**.

**Display**
- RX view in **ASCII** or **HEX**, with a configurable byte grouping (split).
- TX view in **ASCII** or **HEX**, with LSB-first byte order.
- Coloured **frame inspector** panel showing IDLE / HEADER / LENGTH / PAYLOAD /
  CRC fields for every framing mode, with *Stop* / *Start* controls.
- Status panel with the latest events and messages.

**Plotting**
- Real-time plot embedded in the window (Matplotlib on a Tk canvas).
- Left and right Y axes; a plugin can drive both via `{"left": [...], "right": [...]}`.
- Interactive navigation: wheel zoom, drag pan, double-click reset.

**Transmit**
- Multi-line TX input with a configurable format (ASCII / HEX).
- Send / Resend / Clear.
- TX history navigation with **Up** / **Down** arrows.
- **Cyclic TX** with a configurable interval (ms) and depth.
- `Enter` sends, `Shift+Enter` sends and clears.

**Framing**
- Three mutually exclusive framing engines (see [Packet framing modes](#packet-framing-modes)).

**Logging**
- In-memory log of RX/TX/status lines.
- Optional **log to file** with scope **rx / tx / rxtx**.
- Optional **pure data** export (RX/TX payloads without decoration).
- Save the log to a file.

**Plugins**
- Drop-in RX and RX+TX protocol decoders (`process_rx_custom_<name>.py`).
- Plugin selector and *Refresh Plugins*.

**Misc**
- Live **Russian / English** language switch.
- Save / Load settings to `gui_settings.json`.
- **Copy** and **Clear** menus for RX, TX, Status, Frame inspector, TX input, All.
- **About** dialog with author and license.

---

## Architecture

| File | Responsibility |
| --- | --- |
| [`serial_plotter_modular.py`](serial_plotter_modular.py:1) | Entry point; imports and calls `main()`. |
| [`serial_plotter_modular_app.py`](serial_plotter_modular_app.py:22) | `main()`, signal handling and shutdown finalization. |
| [`serial_plotter_modular_gui.py`](serial_plotter_modular_gui.py:82) | `SerialPlotter` class — all GUI construction and widget logic. |
| [`serial_plotter_modular_plotting.py`](serial_plotter_modular_plotting.py:1) | Real-time plotting and plot interactions. |
| [`serial_plotter_core.py`](serial_plotter_core.py:1) | Configuration constants and infrastructure (`ExitSignal`, `ProcessStatusQueue`, `ShutdownManager`, `SerialPort`, `DataLogger`) plus shared GUI utilities. |
| [`serial_plotter_data_parser.py`](serial_plotter_data_parser.py:1) | Packet parsing and TX input parsing/formatting. |
| [`serial_plotter_framing.py`](serial_plotter_framing.py:1) | Framing engines (`FramingConfig`, framer factory). |
| [`serial_plotter_logger.py`](serial_plotter_logger.py:1) | `DataLogger` (memory + file) and `LogHandler` (GUI log view). |
| [`serial_plotter_plugins.py`](serial_plotter_plugins.py:1) | Plugin discovery, loading and caching. |
| [`serial_plotter_status.py`](serial_plotter_status.py:1) | Status queue helpers. |
| [`serial_plotter_i18n.py`](serial_plotter_i18n.py:1) | Translation engine (`tr`, `translator`) backed by `lang.json`. |
| [`serial_plotter_backend.py`](serial_plotter_backend.py:1) | Serial backend selection (standard vs fast C) and helpers. |
| [`tk_font_compat.py`](tk_font_compat.py:1) | Tk font / Xft / DPI compatibility (Anaconda fallback). |
| [`lang.json`](lang.json:1) | Russian and English UI strings. |
| [`gui_settings.json`](gui_settings.json:1) | Persisted GUI settings (format, framing, geometry, …). |
| [`fast_serial.c`](fast_serial.c:1) | Native C fast serial engine. |
| [`python_c_serial.py`](python_c_serial.py:1) | Python binding/factory for the fast C engine. |
| [`Makefile`](Makefile:1) | Builds the fast C shared library into `build/`. |
| [`generate_requirements.sh`](generate_requirements.sh:1) | Venv manager and framework dispatcher (see below). |
| [`requirements.ini`](requirements.ini:1) | Python-environment configuration for the launcher script. |
| [`requirements.txt`](requirements.txt:1) | Python dependencies. |
| [`process_rx_custom_robot_rx.py`](process_rx_custom_robot_rx.py:1) | Example RX plugin (26-byte CRC8 telemetry). |
| [`process_rx_custom_robot_rxtx.py`](process_rx_custom_robot_rxtx.py:1) | Example combined RX+TX plugin (PWM command TX). |

Auxiliary tools in the tree: `parse_uart_capture.py`, `serial_app.py`,
`check_tk_fonts.py`, `smoke_tk_fonts.py`.

---

## Requirements

- **Python 3.9+**
- **Tkinter** (usually bundled with Python; on Linux install `python3-tk`)
- Python packages (see [`requirements.txt`](requirements.txt:1)):
  - `pyserial`
  - `matplotlib`
  - `numpy`
  - plus their transitive dependencies (contourpy, cycler, fonttools, kiwisolver,
    packaging, pillow, pyparsing, python-dateutil, six)
- **A C compiler** (only if you want the optional fast C backend)

On Debian/Ubuntu, for example:

```bash
sudo apt-get install python3-tk
```

---

## Installation

1. Clone or copy the project directory.

2. Create and activate a virtual environment, then install the dependencies:

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```

   Or let the launcher script manage the virtual environment for you (see below).

3. (Optional) Build the fast C serial backend:

   ```bash
   make          # produces build/libfast_serial.so (or .dylib / .dll)
   ```

   Without it the application simply uses the standard pySerial backend.

---

## Running the application

Run the entry point directly with the interpreter of your environment:

```bash
python3 serial_plotter_modular.py
```

If you use the project virtual environment managed by the launcher script:

```bash
# Using the requirements.ini run_script (serial_plotter_modular.py):
./generate_requirements.sh
```

The window opens with the plot, the RX/TX panels, the framing controls, the
frame inspector and the logging controls. Use the **Ports** menu to pick a
device, choose a baud rate, then click **Connect**.

---

## Launcher script: `generate_requirements.sh`

[`generate_requirements.sh`](generate_requirements.sh:1) is a single project
entry point that combines a **Python virtual-environment manager** with a
**framework dispatcher**. It selects its venv scheme from `config.ini`
(`SETUP = remote|local`) when present, and otherwise falls back to the legacy
[`requirements.ini`](requirements.ini:1) scheme.

The current project ships a `requirements.ini` (legacy `local` scheme):

```ini
venv_dir   = ~/VSCodeProj/.venv
use_mounted = no
run_script  = serial_plotter_modular.py
```

so running the script with no arguments creates/updates the venv and then runs
`serial_plotter_modular.py`.

### Usage

```bash
./generate_requirements.sh [setup [--remote]] | [venv [--remote]] | [OPTIONS] | [mode [args...]]
```

### Options

| Option / mode | Description |
| --- | --- |
| *(no arguments)* | Update the project venv and run the configured `run_script`. |
| `setup [--remote]` | Ensure the venv exists and install `requirements.txt` + `debugpy`. `--remote` skips the local mount. |
| `venv [--remote]` | Update the project venv (mount + update in the remote scheme). |
| `--g` | Freeze the current venv to `requirements-<timestamp>.txt`. |
| `--update` | Force a clean reinstall of the venv (ignores the cache). |
| `--self-update` | Replace this script's **copy** with the framework's `rootscript/generate_requirements.sh` (no-op for a symlink or the framework's own script). |
| `--mount` | Mount the shared venv onto the local `./.venv` mirror. |
| `--unmount` | Detach the venv mirror. |
| `--where`, `--info` | Print the resolved side / framework / venv paths and exit. |
| `--help`, `-h` | Show help. |
| `symlink [dir]` | Create a symlink named `generate_requirements.sh` in `<dir>` (default: current directory) pointing back to this script. |
| `*.py [args...]` | Run a Python script inside the venv. |
| `pipeline`, `debug`, `manager`, `server`, `delete-logs`, `mount`, `tester`, `gen`/`generate`, `sync-fw`/`sync`, `push`, `sync-project` | Framework modes delegated to `<framework>/dispatcher.py`. |
| `help` | Framework help (delegated). |

Examples:

```bash
./generate_requirements.sh                 # update venv + run the app
./generate_requirements.sh setup           # ensure the venv and dependencies
./generate_requirements.sh venv            # update the venv
./generate_requirements.sh --g             # freeze requirements-<ts>.txt
./generate_requirements.sh --where         # show resolved paths
./generate_requirements.sh --help          # full help
./generate_requirements.sh debug serial_plotter_modular.py
```

> The framework-dependent modes (`debug`, `manager`, `push`, …) require the
> RemotePy framework (`dispatcher.py`) to be discoverable; venv management via
> `requirements.ini` / `config.ini` works without it.

---

## Packet framing modes

The **Framing** panel selects how the incoming byte stream is cut into packets.
The three modes are mutually exclusive:

1. **Idle time + merge** — merge consecutive chunks that arrive within a
   configurable gap (ms). `0` disables merging and treats every driver chunk as
   a complete packet. Useful for text/fragmented devices
   (`ADC+UART DMA st` + `arted`).
2. **Binary length + CRC-8** — parse `[header][length][payload][crc8]`. Options:
   header length (bytes), length field width (8/16/24/32 bits), little/big
   endian, maximum frame size, CRC enable, and whether the CRC covers the length
   field. Used by the example robot plugins (26-byte CRC8 packets).
3. **Newline + timeout** — split on a newline terminator, with a fallback
   timeout (ms) when no newline arrives; `0` waits for `\n` indefinitely.

The **frame inspector** renders each mode's fields with colour coding so the
framing can be verified visually.

---

## Plugins

A plugin is any file named `process_rx_custom_<name>.py` in the application
directory. It must define:

```python
def process_rx_packet(rx_packet, data_queue, log_queue):
    ...
```

with the same contract as the default parser: parse the packet, push **selected
values** to `data_queue` (plotting) and the **full packet info** to `log_queue`
(text display / logging). Plugins may also implement a TX hook that converts the
TX input text into wire bytes and a display string.

Discovery is a filename glob at runtime; loading uses `importlib` with a small
cache so the serial thread never re-imports per packet. Use **Refresh Plugins**
and the **Plugins** menu to switch the active decoder.

Two example plugins are included:

- [`process_rx_custom_robot_rx.py`](process_rx_custom_robot_rx.py:1) — decodes
  fixed 26-byte CRC8 telemetry/ACK/BAD packets.
- [`process_rx_custom_robot_rxtx.py`](process_rx_custom_robot_rxtx.py:1) — the
  same RX decoder plus a TX path that builds a 26-byte `PWM_MID_SET` command
  from a CSV of four signed integers (`a,b,c,d`).

---

## Serial backends

- **Standard (pySerial)** — the default, pure-Python backend.
- **Fast (C)** — a native engine in [`fast_serial.c`](fast_serial.c:1), loaded
  through [`python_c_serial.py`](python_c_serial.py:1). Build it with `make`.
  If the library is missing, the fast backend transparently falls back to the
  standard backend, so the application never fails to start.

Select the backend in the **Serial backend** menu.

---

## Settings, logging and data files

- **Settings** are persisted to [`gui_settings.json`](gui_settings.json:1)
  (RX/TX format, framing parameters, backend, language, cyclic TX, window
  geometry and pane positions) and restored on the next start.
- **TX history** is stored at `~/.serial_plotter_tx_history.json`.
- **Logging**: enable *Log to file* with scope `rx`, `tx` or `rxtx`; optionally
  export only the pure payload data.

---

## Internationalization

The UI ships with **Russian** and **English** strings in [`lang.json`](lang.json:1).
Switch languages live from the **Language** menu; the interface retranslates
without a restart.

---

## License

This project is released under the **GNU General Public License v3.0**. See the
[`LICENSE`](LICENSE) file for the full text.

```
Copyright (C) 2026  Zhoraev Timur Yuldashevich

This program is free software: you can redistribute it and/or modify it under
the terms of the GNU General Public License as published by the Free Software
Foundation, either version 3 of the License, or (at your option) any later
version.

This program is distributed in the hope that it will be useful, but WITHOUT ANY
WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A
PARTICULAR PURPOSE.  See the GNU General Public License for more details.
```
