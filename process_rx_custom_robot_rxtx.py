# process_rx_custom_robot_rxtx.py
# Combined RX + TX plugin for the ROBOT_SERVO_PWM_UART_I2C_MUX_I firmware.
#
# RX (MCU -> host): the same fixed 26-byte CRC8 packet stream decoded by
#   process_rx_custom_robot_rx.py.  The decoder is reused from that module
#   when it is present, so both plugins stay in sync.
#
# TX (host -> MCU): the TX input window accepts a CSV of FOUR signed
#   integers:
#
#       a,b,c,d
#
#   They are the per-channel PWM reference values Ref_0..Ref_3 (signed
#   int16).  Each send builds a 26-byte PKT_CMD_PWM_MID_SET (0x05) command
#   packet — the MCU applies ref[i] as the count reference of PWMCh i (see
#   bin_tx_cmdexec.c / pwm_speed.c).
#
#   The TX view window shows the COMPLETE 26-byte wire packet (uppercase
#   hex), i.e. exactly the bytes handed to the serial port — NOT the CSV
#   text the user typed.
#
# Wire packet (host -> MCU), see include/binary_rx_tx.h:
#   [0]      counter  — host free-running counter (wraps at 255)
#   [1]      length   — 0x1A (26), the ACTUAL packet size
#   [2]      control  — is_write=1, is_ack=0, cmd_id=0x05 (PWM_MID_SET)
#   [3..10]  ref[4]   — a,b,c,d as signed int16 little-endian
#   [11..22] val[6]   — 0
#   [23..24] diag_cnt — 0
#   [25]     CRC8     — poly 0x07, init 0x00, over bytes [0..24]
#
# Example: input "3000,1500,2000,1000" ->
#   42 1A 85 B8 0B DC 05 D0 07 E8 03 00 00 00 00 00 00 00 00 00 00 00 00 00 00 6C
#   (counter varies; control 0x85 = write + PWM_MID_SET; CRC over [0..24])

import struct

from serial_plotter_status import post_status

# ---------------------------------------------------------------------------
# Protocol constants (mirrors binary_rx_tx.h / board_constants.h)
# ---------------------------------------------------------------------------

PACKET_SIZE = 26          # bytes on the wire (DATA / ACK / BAD / command)
BODY_LEN = 25             # bytes covered by CRC8 (0..24)
N_REF = 4                 # ref[0..3]
CRC_POLY = 0x07
CRC_INIT = 0x00

PKT_CMD_NONE = 0x00
PKT_CMD_TELEMETRY_TICK = 0x01
PKT_CMD_PWM_SET = 0x02
PKT_CMD_STATUS = 0x03
PKT_CMD_ECHO = 0x04
PKT_CMD_PWM_MID_SET = 0x05     # ref[0..3] = signed int16 PWM reference
PKT_CMD_PWM_SPEED_SET = 0x06   # ref[0..3] = signed int16 ramp speed
PKT_CMD_PWM_ENABLE = 0x07      # ref[0] = output-enable flag (all channels)
PKT_CMD_UNKNOWN = 0x3F

CMD_NAMES = {
    PKT_CMD_NONE: "NONE",
    PKT_CMD_TELEMETRY_TICK: "TELEMETRY_TICK",
    PKT_CMD_PWM_SET: "PWM_SET",
    PKT_CMD_STATUS: "STATUS",
    PKT_CMD_ECHO: "ECHO",
    PKT_CMD_PWM_MID_SET: "PWM_MID_SET",
    PKT_CMD_PWM_SPEED_SET: "PWM_SPEED_SET",
    PKT_CMD_PWM_ENABLE: "PWM_ENABLE",
    PKT_CMD_UNKNOWN: "UNKNOWN",
}

# Command used for the CSV reference input (a,b,c,d -> ref[0..3]).
TX_CMD_ID = PKT_CMD_PWM_MID_SET

INT16_MIN = -32768
INT16_MAX = 32767

PLUGIN_NAME = "robot_rxtx"
PLUGIN_DESCRIPTION = ("26-byte CRC8 robot packets, RX + TX: RX decodes "
                      "encoders/ADC telemetry; TX accepts a CSV 'a,b,c,d' of "
                      "signed int16 PWM references and sends a PWM_MID_SET "
                      "packet (TX window shows the full wire packet)")

# ---------------------------------------------------------------------------
# RX side — reuse the robot frame decoder from the RX-only plugin
# ---------------------------------------------------------------------------

try:
    from process_rx_custom_robot_rx import (
        process_rx_packet as _rx_process_packet,
        process_frames as _rx_process_frames,
    )
    _HAVE_RX = True
except Exception:  # pragma: no cover - defensive: keep TX usable standalone
    _rx_process_packet = None
    _rx_process_frames = None
    _HAVE_RX = False


def process_rx_packet(rx_packet, data_queue, log_queue):
    """RX entry point (MCU -> host).

    Delegates to process_rx_custom_robot_rx.process_rx_packet, which scans
    the burst for CRC8-valid 26-byte frames, plots DATA/ACK telemetry and
    reports ACK/ECHO/BAD packets in the Status window.
    """
    if _rx_process_packet is not None:
        return _rx_process_packet(rx_packet, data_queue, log_queue)
    post_status(PLUGIN_NAME,
                "RX decoder unavailable (process_rx_custom_robot_rx missing)",
                level="error")


# Public helper for other plugins (same contract as the RX-only plugin).
process_frames = _rx_process_frames


# ---------------------------------------------------------------------------
# TX side — CSV 'a,b,c,d' -> PWM reference command packet
# ---------------------------------------------------------------------------

def _crc8(data):
    """CRC-8 (poly 0x07, init 0x00) over the given bytes."""
    crc = CRC_INIT
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ CRC_POLY) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


_tx_counter = 0


def _next_tx_counter():
    """Host free-running counter (0..255) for the packet counter byte."""
    global _tx_counter
    value = _tx_counter & 0xFF
    _tx_counter = (_tx_counter + 1) & 0xFF
    return value


def build_reference_packet(values, cmd_id=TX_CMD_ID, counter=None):
    """Build a complete 26-byte host command packet.

    Args:
        values: four signed integers -> ref[0..3] (int16 little-endian)
        cmd_id: command identifier (default PWM_MID_SET = 0x05)
        counter: explicit counter byte; None -> internal free-running counter

    Returns:
        bytes — the complete wire packet (25-byte body + trailing CRC8).
    """
    if counter is None:
        counter = _next_tx_counter()

    body = bytearray(BODY_LEN)                     # 25 bytes, zero-filled
    body[0] = counter & 0xFF                       # counter
    body[1] = PACKET_SIZE                          # length = 0x1A (26)
    body[2] = 0x80 | (cmd_id & 0x3F)               # is_write=1, is_ack=0
    struct.pack_into("<4h", body, 3, *(int(v) for v in values[:N_REF]))
    # val[0..5] (bytes 11..22) and diag_cnt (bytes 23..24) stay zero
    body.append(_crc8(body))
    return bytes(body)


def _parse_reference_csv(text):
    """Parse 'a,b,c,d' into four signed integers.

    Returns:
        (values, error, clamped)
          values  — list[int] (int16-clamped) or None on error
          error   — error string or None
          clamped — True when at least one value was out of int16 range
    """
    text = (text or "").strip()
    if not text:
        return None, "empty TX input", False

    parts = [p.strip() for p in text.replace(";", ",").split(",")]
    parts = [p for p in parts if p != ""]
    if len(parts) != N_REF:
        return (None,
                f"expected {N_REF} comma-separated integers 'a,b,c,d', "
                f"got {len(parts)}", False)

    raw = []
    for token in parts:
        try:
            value = int(token, 0)          # decimal / 0x / 0b
        except ValueError:
            try:
                value = int(token, 10)     # leading-zero decimal (e.g. "08")
            except ValueError:
                return None, f"not an integer: '{token}'", False
        raw.append(value)

    clamped = any(v < INT16_MIN or v > INT16_MAX for v in raw)
    values = [max(INT16_MIN, min(INT16_MAX, v)) for v in raw]
    return values, None, clamped


def process_tx_input(text, tx_format="ascii", lsb_first=True, packet_split="8"):
    """TX hook: convert the CSV input into a PWM reference command packet.

    The tx_format / lsb_first / packet_split controls are ignored — the robot
    protocol is a fixed binary packet, not a text/hex stream.

    Args:
        text: TX input text, e.g. "3000,1500,2000,1000"

    Returns:
        tuple(bytes, str):
          - the complete 26-byte packet to transmit (empty on invalid input)
          - the display text for the TX window: the full packet in hex, or an
            error note when the input was rejected (nothing is then sent)
    """
    values, error, clamped = _parse_reference_csv(text)

    if error is not None:
        post_status(PLUGIN_NAME, f"TX input rejected: {error}", level="error")
        return b"", f"TX ERROR: {error}"

    packet = build_reference_packet(values)
    hex_str = " ".join(f"{b:02X}" for b in packet)
    cmd_name = CMD_NAMES.get(TX_CMD_ID, f"0x{TX_CMD_ID:02X}")

    note = " (clamped to int16)" if clamped else ""
    post_status(
        PLUGIN_NAME,
        f"TX {cmd_name} counter=0x{packet[0]:02X} "
        f"ref=[{', '.join(str(v) for v in values)}]{note} | {hex_str}",
        level="info")

    return packet, hex_str
