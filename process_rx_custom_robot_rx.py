# process_rx_custom_robot_rx.py
# RX plugin for the ROBOT_SERVO_PWM_UART_I2C_MUX_I firmware:
# fixed 26-byte CRC8-protected binary packets (UART 9600 8N1).
#
# This plugin decodes the controller TX side (MCU -> host): DATA telemetry,
# ACK responses to host commands and BAD (rejected-frame) responses.
#
# Source of truth (MCU side):
#   include/binary_rx_tx.h           — packet layout, command IDs, control byte
#   include/board_constants.h        — sizes, PWM_SPEED_MAX, TX period
#   src/main_cycle_data_dispatcher.c — DATA telemetry packet
#   src/bin_tx_cmdexec.c             — ACK / BAD response packets
#   src/bin_rx_interpreter.c         — RX length + CRC8 gates
#   src/main_cycle.c                 — periodic telemetry trigger (200 ms)
#   src/adc_io.c                     — ADC channel scan (raw 12-bit codes)
#   src/i2c_main_cycle.c             — MT6701 encoder reads (raw 14-bit angle)
#
# Wire format — EVERY packet (DATA, ACK, BAD) is exactly 26 bytes:
#   [0]      counter  — DATA: low byte of g_i2c_session_id (advanced on
#                       every completed mux-channel read);
#                       ACK: echo of the received command counter;
#                       BAD: byte 0 of the malformed frame
#   [1]      length   — ACTUAL packet size, always 0x1A (26)
#   [2]      control  — bit7 is_write (0=read, 1=write)
#                       bit6 is_ack   (0=data/command, 1=response)
#                       bits5:0 cmd_id
#   [3..10]  ref[4]   — Ref_0..Ref_3 (uint16 LE):
#                       DATA/ACK: raw 14-bit MT6701 angle, mux ch 0..3
#                                 (0xFFFF = sensor never answered since boot)
#                       ECHO ACK: host payload echoed verbatim
#   [11..22] val[6]   — Val_0..Val_5 (uint16 LE):
#                       DATA/ACK: raw 12-bit ADC codes, channels 0..5
#                       ECHO ACK: host payload echoed verbatim
#   [23..24] diag_cnt — lo = CounterA, hi = CounterB
#                       CounterA: 0 in DATA/ACK, echoed RX frame length
#                                 in BAD packets
#                       CounterB: 0, reserved
#   [25]     CRC8     — poly 0x07, init 0x00, over bytes [0..24]
#
# Packet types:
#   DATA — is_write=0, is_ack=0, cmd_id=TELEMETRY_TICK(0x01),
#          payload = live telemetry snapshot (200 ms pacing, gated by a
#          fresh I2C+ADC snapshot).
#   ACK  — is_ack=1, is_write/cmd_id echoed, payload = FRESH telemetry
#          snapshot, EXCEPT cmd_id=ECHO(0x04) which returns the host
#          ref[]/val[] verbatim (not telemetry — not plotted).
#   BAD  — is_ack=1, cmd_id=UNKNOWN(0x3F), payload all zeros,
#          CounterA = echoed length of the malformed RX frame.
#
# Command IDs (bits 5:0 of the control byte):
#   0x00 NONE | 0x01 TELEMETRY_TICK | 0x02 PWM_SET (RESERVED/removed)
#   0x03 STATUS | 0x04 ECHO | 0x05 PWM_MID_SET | 0x06 PWM_SPEED_SET
#   0x07 PWM_ENABLE | 0x3F UNKNOWN
#
# Host conversion (raw values are plotted by default; see the
# PLOT_ENCODER_DEGREES / PLOT_ADC_VOLTS switches below):
#   angle_deg = enc_raw * 360 / 16384     (MT6701, 14-bit, 16384 steps/rev)
#   voltage   = adc_raw * UREF / 4096     (12-bit, full scale = UREF;
#                                          UREF ~= 1.218 V internal bandgap,
#                                          NOT 3.3 V — see adc_io.c)
#
# Plot data (dual-axis message):
#   LEFT  vector : ref[0..3] encoder values (raw codes by default)
#   RIGHT vector : val[0..5] ADC values     (raw codes by default)
#   Pushed to data_queue as {"left": [...], "right": [...]}.
#   The FULL packet still goes to the text display via log_queue.
#
# Non-packet bursts (the startup banner "Startup" sent once at boot) fall
# back to the default numeric text parsing.

import re
import struct
import time

from serial_plotter_data_parser import MAX_CHANNELS
from serial_plotter_status import post_status

PLUGIN_NAME = "robot_servo"
PLUGIN_DESCRIPTION = ("26-byte CRC8 packets (robot servo firmware): "
                      "left axis = enc_raw ref[0..3], right axis = ADC val[0..5]; "
                      "ACK/BAD/ECHO decoded in the Status window")

# ---------------------------------------------------------------------------
# Wire format constants
# ---------------------------------------------------------------------------

PACKET_SIZE = 26                  # bytes on the wire (DATA / ACK / BAD)
BODY_LEN = 25                     # bytes covered by CRC8 (0..24)
N_REF = 4                         # ref[0..3]  — encoder / host reference
N_VAL = 6                         # val[0..5]  — ADC codes / host values
N_WORDS = N_REF + N_VAL
ENC_ABSENT = 0xFFFF               # marker: sensor never answered since boot
CRC_POLY = 0x07
CRC_INIT = 0x00

# Packet sizes / markers from binary_rx_tx.h
PACKET_LENGTH_BYTE = PACKET_SIZE  # 0x1A — ACTUAL size in EVERY packet

# ---------------------------------------------------------------------------
# Command IDs (pkt_cmd_id_t in binary_rx_tx.h)
# ---------------------------------------------------------------------------

PKT_CMD_NONE = 0x00
PKT_CMD_TELEMETRY_TICK = 0x01
PKT_CMD_PWM_SET = 0x02            # RESERVED — immediate-snap mode removed
PKT_CMD_STATUS = 0x03
PKT_CMD_ECHO = 0x04
PKT_CMD_PWM_MID_SET = 0x05
PKT_CMD_PWM_SPEED_SET = 0x06
PKT_CMD_PWM_ENABLE = 0x07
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

# Ramp limits (board_constants.h). A |speed| above this is clamped and the
# reference flows straight to PWMChN with no ramping (DIRECT mode).
PWM_SPEED_MAX = 50

# Host-side meaning of the ref[] words for write commands (documentation —
# the ACK carries a fresh telemetry snapshot, not these values):
#   PWM_SET        REMOVED — no dispatcher case; the ramp (velocity) mode is
#                  always active. A direct (no-ramp) write is requested via
#                  PWM_SPEED_SET with |speed| > PWM_SPEED_MAX.
#   PWM_MID_SET    ref[0..3] = signed int16 delta from the PWM middle point
#                  (Avg) — the count reference for PWMCh0..3
#   PWM_SPEED_SET  ref[0..3] = signed ramp speed, ch 0..3. |value| is the
#                  ACTUAL speed (ticks per 50 Hz tick), used for BOTH a
#                  positive and a negative reference; the direction comes
#                  from the reference. |value| > PWM_SPEED_MAX (50) clamps
#                  the speed and flows the reference to PWM directly.
#   PWM_ENABLE     ref[0] = output-enable flag for ALL PWM channels:
#                  0 = OFF (safe after reset), non-zero = ON

# ---------------------------------------------------------------------------
# Physical conversion
# ---------------------------------------------------------------------------

UREF_V = 1.218            # internal ADC reference (VCOEF=0b1000), see main.c
ADC_FULL_SCALE = 4096     # Vin = code * UREF / 4096 (adc_io.c)
ENC_STEPS = 16384         # 14-bit MT6701 angle: 2^14 steps per revolution
ENC_DEG_SCALE = 360.0 / ENC_STEPS

# Plot raw codes (as on the wire). Set to True to plot engineering units.
PLOT_ENCODER_DEGREES = False
PLOT_ADC_VOLTS = False


def _raw_to_deg(raw):
    """Convert a raw 14-bit MT6701 angle to degrees."""
    return raw * ENC_DEG_SCALE


def _raw_to_volt(raw):
    """Convert a raw 12-bit ADC code to volts (relative to UREF)."""
    return raw * UREF_V / ADC_FULL_SCALE


def _enc_plot_value(raw):
    """Value pushed to the left axis (0.0 for an absent sensor)."""
    if raw == ENC_ABSENT:
        return 0.0
    return _raw_to_deg(raw) if PLOT_ENCODER_DEGREES else float(raw)


def _adc_plot_value(raw):
    """Value pushed to the right axis."""
    return _raw_to_volt(raw) if PLOT_ADC_VOLTS else float(raw)


# ---------------------------------------------------------------------------
# Plugin entry point
# ---------------------------------------------------------------------------

def process_rx_packet(rx_packet, data_queue, log_queue):
    """Process a complete RX packet (plugin entry point).

    1. Pushes the FULL packet info to log_queue (text display / logging).
    2. Scans the buffer for CRC8-valid 26-byte frames (a burst may start
       with the "Startup" banner and/or contain several frames).
    3. Plots DATA/ACK telemetry (encoders left, ADC right); ECHO ACKs and
       BAD packets are decoded in the Status window and not plotted.
    4. Non-packet text (startup banner) uses the default numeric parsing.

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

        good, bad = _scan_frames(rx_packet)

        # Malformed candidates (length byte 26, CRC mismatch) — report a few
        for _offset, frame in bad[:3]:
            _report_bad_crc(frame)

        for _offset, frame in good:
            _handle_frame(frame, data_queue)

        # Text outside the valid frames (startup banner) — numeric fallback
        leftover = _leftover_bytes(rx_packet, good)
        if _is_printable_text(leftover):
            _push_text_fallback(leftover.decode("ascii"), data_queue)

    except Exception:
        pass


def process_frames(rx_packet, data_queue):
    """Scan a burst for 26-byte robot frames and process them.

    Public helper so other RX plugins (e.g. process_rx_custom_encoders)
    can reuse this decoder while keeping their own legacy formats.

    Args:
        rx_packet: Raw bytes received from the serial port
        data_queue: Queue for parsed plot data

    Returns:
        bool: True if at least one CRC-valid robot frame was found and
              processed (callers should then skip their own binary parsing).
    """
    good, bad = _scan_frames(rx_packet)
    if not good:
        return False
    for _offset, frame in bad[:3]:
        _report_bad_crc(frame)
    for _offset, frame in good:
        _handle_frame(frame, data_queue)
    return True


# ---------------------------------------------------------------------------
# Frame scanning / CRC8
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


def _scan_frames(buf):
    """Find 26-byte frames in a received burst.

    A frame is recognized by its length byte (0x1A) and a matching CRC8.
    Valid frames are skipped whole; bytes with a 0x1A length byte but a bad
    CRC are collected as malformed candidates (line noise / partial frame).

    Args:
        buf: Received bytes (may contain text prefix + several frames)

    Returns:
        tuple(list[(offset, frame)], list[(offset, frame)]) — (good, bad)
    """
    good = []
    bad = []
    i = 0
    n = len(buf)
    while i + PACKET_SIZE <= n:
        if buf[i + 1] == PACKET_LENGTH_BYTE:
            frame = buf[i:i + PACKET_SIZE]
            if _crc8(frame[:BODY_LEN]) == frame[BODY_LEN]:
                good.append((i, frame))
                i += PACKET_SIZE
                continue
            bad.append((i, frame))
        i += 1
    return good, bad


def _leftover_bytes(buf, good):
    """Return the bytes not covered by any CRC-valid frame."""
    if not good:
        return buf
    covered = bytearray(len(buf))
    for offset, frame in good:
        covered[offset:offset + len(frame)] = b"\x01" * len(frame)
    return bytes(b for b, c in zip(buf, covered) if not c)


def _is_printable_text(data):
    """True if data is non-empty plain ASCII text (e.g. the startup banner)."""
    if not data:
        return False
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return False
    return all(ch.isprintable() or ch in "\r\n\t" for ch in text)


# ---------------------------------------------------------------------------
# Frame decoding
# ---------------------------------------------------------------------------

def _report_bad_crc(frame):
    """Report a 26-byte candidate whose CRC8 does not match."""
    body, crc = frame[:BODY_LEN], frame[BODY_LEN]
    counter, length, ctrl = body[0], body[1], body[2]
    cmd_id = ctrl & 0x3F
    is_ack = (ctrl >> 6) & 1
    is_write = (ctrl >> 7) & 1
    post_status(
        PLUGIN_NAME,
        f"PKT CRC ERROR: #{counter} len={length} "
        f"cmd={CMD_NAMES.get(cmd_id, f'0x{cmd_id:02X}')}(0x{cmd_id:02X}) "
        f"rw={'write' if is_write else 'read'} "
        f"{'ACK' if is_ack else 'data'} | "
        f"rx_crc=0x{crc:02X} calc_crc=0x{_crc8(body):02X} — frame dropped",
        level="error")


def _handle_frame(frame, data_queue):
    """Decode one CRC-valid frame and either plot it or report it."""
    body, _crc = frame[:BODY_LEN], frame[BODY_LEN]
    counter, length, ctrl = body[0], body[1], body[2]
    cmd_id = ctrl & 0x3F
    is_ack = bool((ctrl >> 6) & 1)
    is_write = bool((ctrl >> 7) & 1)

    diag = struct.unpack_from("<H", body, 23)[0]
    cnt_a, cnt_b = diag & 0xFF, diag >> 8

    # ref[4] + val[6] as little-endian uint16 starting at byte 3
    words = struct.unpack_from(f"<{N_WORDS}H", body, 3)
    ref_raw = words[:N_REF]
    val_raw = words[N_REF:N_REF + N_VAL]

    # BAD packet: MCU rejected a malformed host frame (payload zeroed,
    # CounterA carries the echoed RX frame length)
    if is_ack and cmd_id == PKT_CMD_UNKNOWN:
        post_status(
            PLUGIN_NAME,
            f"PKT BAD (MCU rejected RX frame): #{counter} len={length} "
            f"cmd=UNKNOWN(0x3F) ack=yes | echoed RX length={cnt_a} "
            f"CounterB={cnt_b} — payload zeroed, not plotted",
            level="error")
        return

    # ECHO ACK: payload is the host ref[]/val[] echoed verbatim, NOT
    # telemetry — plotting it would corrupt the encoder/ADC traces.
    if is_ack and cmd_id == PKT_CMD_ECHO:
        post_status(
            PLUGIN_NAME,
            f"PKT ACK ECHO: #{counter} len={length} cmd=ECHO(0x04) "
            f"rw={'write' if is_write else 'read'} ack=yes | "
            f"ref=[{_fmt_words(ref_raw)}] val=[{_fmt_words(val_raw)}] "
            f"diag A={cnt_a} B={cnt_b} — host payload echoed, not plotted",
            level="info")
        return

    # DATA (is_ack=0) or ACK with a FRESH telemetry snapshot
    kind = "ACK" if is_ack else "DATA"
    post_status(
        PLUGIN_NAME,
        _format_telemetry(kind, counter, length, cmd_id, is_write, is_ack,
                          ref_raw, val_raw, cnt_a, cnt_b),
        level="ok")

    left = [_enc_plot_value(w) for w in ref_raw]
    right = [_adc_plot_value(w) for w in val_raw]

    # Dual-axis message: encoders on the left axis, ADC on the right axis
    data_queue.put({"left": left, "right": right})


def _fmt_words(words):
    """Format uint16 words as plain hex list (ECHO payload)."""
    return " ".join(f"{w}(0x{w:04X})" for w in words)


def _format_telemetry(kind, counter, length, cmd_id, is_write, is_ack,
                      ref_raw, val_raw, cnt_a, cnt_b):
    """Build the one-line Status description of a telemetry packet.

    Args:
        kind: "DATA" or "ACK"
        counter: byte 0 (session counter low byte for DATA, echo for ACK)
        length: byte 1 (always 26)
        cmd_id: command identifier from the control byte
        is_write: R/W flag
        is_ack: response flag
        ref_raw: encoder words ref[0..3]
        val_raw: ADC words val[0..5]
        cnt_a: diag CounterA
        cnt_b: diag CounterB (reserved, 0)
    """
    cmd_name = CMD_NAMES.get(cmd_id, f"0x{cmd_id:02X}")
    counter_tag = (f"session=#{counter}" if kind == "DATA" else f"#{counter}")

    enc_str = " ".join(
        "--" if w == ENC_ABSENT else f"{w}({_raw_to_deg(w):.2f}deg)"
        for w in ref_raw)
    adc_str = " ".join(f"{w}({_raw_to_volt(w):.3f}V)" for w in val_raw)

    return (f"PKT {kind}: {counter_tag} len={length} "
            f"cmd={cmd_name}(0x{cmd_id:02X}) "
            f"rw={'write' if is_write else 'read'} "
            f"{'ack=yes' if is_ack else 'ack=no'} | "
            f"enc[{enc_str}] adc[{adc_str}] "
            f"diag A={cnt_a} B={cnt_b}")


# ---------------------------------------------------------------------------
# Text fallback (startup banner "Startup" — no packet framing)
# ---------------------------------------------------------------------------

def _push_text_fallback(decoded_text, data_queue):
    """Text bursts: report them and extract numeric values per line
    (default behaviour, single vector -> left axis only)."""
    text = decoded_text.strip()
    if not text:
        return
    post_status(PLUGIN_NAME,
                f"TEXT burst ({len(decoded_text)} bytes): {text[:120]}",
                level="info")
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        values = re.findall(r"[-+]?\d*\.\d+|\d+", line)
        if values and len(values) <= MAX_CHANNELS:
            data_queue.put([float(v) for v in values])
