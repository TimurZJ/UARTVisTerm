# process_rx_custom_encoders.py
# RX plugin — DUAL FORMAT support:
#
# Format A (legacy, 22-byte binary packet: 11 x uint16_t, little-endian):
#   word 0    : id (lo byte) + cmd (hi byte)
#   words 1-4 : enc_raw[4]  — raw 14-bit angle for mux channels 0..3
#               (0xFFFF = sensor not present on that channel)
#   words 5-10: dbg_raw[6]  — I2C/FSM debug payload (ignored for plotting)
#   -> plot: enc_raw[0..3] on the LEFT axis (plain list)
#
# Format B (ROBOT_SERVO_PWM_UART_I2C_MUX_E firmware, 26-byte CRC8 packets):
#   decoded by process_rx_custom_robot_servo.py (shared decoder) —
#   DATA/ACK telemetry is plotted (encoders left, ADC right), while
#   ECHO ACKs and BAD packets are decoded in the Status window only.
#   See that module for the full wire format and command table.
#
# The FULL packet (bytes/hex/text) always goes to the text display via
# log_queue. Non-binary packets fall back to default numeric parsing.
#
# Host conversion reference (NOT applied here — raw values are plotted):
#   deg = enc_raw * 360 / 16384

import re
import struct
import time

from serial_plotter_data_parser import MAX_CHANNELS

# Shared 26-byte robot-packet decoder (sibling plugin module). Imported
# lazily-safe: if the file is missing the legacy format still works.
try:
    import process_rx_custom_robot_servo as robot_packets
except Exception:  # pragma: no cover - defensive
    robot_packets = None

PLUGIN_NAME = "encoders"
PLUGIN_DESCRIPTION = ("22-byte legacy packet (enc only) OR 26-byte CRC8 "
                      "robot packet (enc left + ADC right)")

LEGACY_PACKET_SIZE = 22         # bytes, 11 x uint16_t
LEGACY_N_WORDS = 11
N_ENCODERS = 4
ENC_ABSENT = 0xFFFF             # marker: sensor not present on channel


def process_rx_packet(rx_packet, data_queue, log_queue):
    """Process a complete RX packet (plugin entry point).

    1. Pushes the FULL packet info to log_queue (text display).
    2. Tries the shared 26-byte CRC8 robot decoder (Format B).
    3. Falls back to 22-byte legacy frames (Format A).
    4. Otherwise uses text numeric parsing.

    Args:
        rx_packet: Raw bytes packet received from serial port
        data_queue: Queue for parsed plot data
        log_queue: Queue for text display / logging
    """
    try:
        decoded_text = rx_packet.decode("utf-8", errors="replace")

        # Full packet to text display — same keys as the default parser
        log_queue.put({
            "rx_bytes": rx_packet,
            "rx_hex": rx_packet.hex(" "),
            "rx_text": decoded_text,
            "ts": time.time(),
        })

        # Format B: robot servo firmware (26-byte CRC8 frames)
        if robot_packets is not None and \
                robot_packets.process_frames(rx_packet, data_queue):
            return

        # Format A: legacy 22-byte packets
        if _is_legacy_packet(rx_packet):
            _push_legacy(rx_packet, data_queue)
            return

        # Text bursts (e.g. the "Startup" banner)
        _push_text_fallback(decoded_text, data_queue)

    except Exception:
        pass


# ------------------------------------------------------------------
# Legacy firmware: 22-byte packets
# ------------------------------------------------------------------

def _is_legacy_packet(rx_packet):
    """Heuristic: legacy frame if length is a multiple of 22 and the data
    contains bytes impossible in plain text (NUL or > 0x7E)."""
    if not rx_packet or len(rx_packet) % LEGACY_PACKET_SIZE != 0:
        return False
    return any(b == 0x00 or b > 0x7E for b in rx_packet)


def _push_legacy(rx_packet, data_queue):
    """Parse 22-byte frames and push encoder raw values to the plot queue."""
    n_frames = len(rx_packet) // LEGACY_PACKET_SIZE
    for i in range(n_frames):
        frame = rx_packet[i * LEGACY_PACKET_SIZE:
                          (i + 1) * LEGACY_PACKET_SIZE]
        words = struct.unpack(f"<{LEGACY_N_WORDS}H", frame)

        # Selected values only: enc_raw[0..3] (words 1..4)
        enc_raw = words[1:1 + N_ENCODERS]
        values = [0.0 if w == ENC_ABSENT else float(w) for w in enc_raw]

        data_queue.put(values)


# ------------------------------------------------------------------
# Text fallback
# ------------------------------------------------------------------

def _push_text_fallback(decoded_text, data_queue):
    """Text packets: extract numeric values per line (default behaviour)."""
    for line in decoded_text.split("\n"):
        line = line.strip()
        if not line:
            continue
        # Skip binary garbage (decoded replacement chars) — prevents bogus
        # numeric channels from non-matching binary frames
        if "\ufffd" in line:
            continue
        values = re.findall(r"[-+]?\d*\.\d+|\d+", line)
        if values and len(values) <= MAX_CHANNELS:
            data_queue.put([float(v) for v in values])
