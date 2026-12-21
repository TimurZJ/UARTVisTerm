#!/usr/bin/env python3
# parse_uart_capture.py
# Standalone parser for captured UART logs of the ROBOT_SERVO_PWM_UART_I2C_MUX_*
# firmware: fixed 26-byte, CRC8-protected binary frames.
#
# Framing strategy: LENGTH + CRC8 resynchronisation (the recommendation in
# UART_TELEMETRY_CAPTURE_ANALYSIS.md §6). Log line boundaries are ignored:
# all hex bytes are concatenated into one stream and frames are located by
#     buf[i+1] == 0x1A  and  crc8(buf[i : i+25]) == buf[i+25]
# so split log lines, duplicated fragments, an orphan head at the start and a
# truncated frame at the end are all handled without losing sync.
#
# Wire format (see include/binary_rx_tx.h):
#   [0]      counter   g_i2c_session_id & 0xFF (DATA) / echo (ACK, BAD)
#   [1]      length    0x1A = 26
#   [2]      ctrl      bit7 is_write | bit6 is_ack | bits5:0 cmd_id
#   [3..10]  ref[4]    uint16 LE — raw 14-bit MT6701 angle (0xFFFF = absent)
#   [11..22] val[6]    uint16 LE — raw 12-bit ADC codes
#   [23..24] diag_cnt  uint16 LE — lo CounterA, hi CounterB
#   [25]     crc8      poly 0x07, init 0x00, over bytes [0..24]
#
# Usage:
#   python3 parse_uart_capture.py                 # reads data.txt
#   python3 parse_uart_capture.py capture.txt     # custom input
#   python3 parse_uart_capture.py data.txt --csv out.csv --report out.txt
#
# Outputs: a human-readable report (stdout + --report) and one CSV row per
# CRC-valid frame (--csv).

import argparse
import csv
import re
import struct
import sys

# ---------------------------------------------------------------------------
# Protocol constants
# ---------------------------------------------------------------------------

PACKET_SIZE = 26
BODY_LEN = 25                 # bytes covered by CRC8
LENGTH_BYTE = 0x1A            # 26, ACTUAL wire size in every packet
N_REF = 4
N_VAL = 6
N_WORDS = N_REF + N_VAL
ENC_ABSENT = 0xFFFF

CRC_POLY = 0x07
CRC_INIT = 0x00

UREF_V = 1.218                # internal ADC reference
ADC_FULL_SCALE = 4096
ENC_STEPS = 16384             # 14-bit MT6701

CMD_NAMES = {
    0x00: "NONE",
    0x01: "TELEMETRY_TICK",
    0x02: "PWM_SET",
    0x03: "STATUS",
    0x04: "ECHO",
    0x05: "PWM_MID_SET",
    0x06: "PWM_SPEED_SET",
    0x3F: "UNKNOWN",
}

TS_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2}\.\d{3})\]\s*(.*)$")
BRACKET_RE = re.compile(r"\[[^\]]*\]")
# Exactly two hex digits, not glued to other alphanumerics ("data.txt" is safe).
HEX_RE = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{2}(?![0-9A-Za-z])")


# ---------------------------------------------------------------------------
# CRC8 (poly 0x07, init 0x00, MSB-first, no reflection)
# ---------------------------------------------------------------------------

def crc8(data, poly=CRC_POLY, init=CRC_INIT):
    crc = init & 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ poly) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# ---------------------------------------------------------------------------
# Capture loading
# ---------------------------------------------------------------------------

def load_capture(path):
    """Read a log file and return (bytes, ts_per_byte, n_lines).

    Timestamps ("[hh:mm:ss.mmm]") are attached to every byte that follows
    them on the same logical line; continuation lines inherit the timestamp
    of the preceding timestamped line.
    """
    buf = bytearray()
    ts_per_byte = []
    n_lines = 0
    current_ts = None

    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            n_lines += 1
            line = line.rstrip("\r\n")

            match = TS_RE.match(line)
            if match:
                current_ts = match.group(1)
                rest = match.group(2)
            else:
                rest = line

            # Drop any bracket noise (timestamps, annotations) before scanning.
            rest = BRACKET_RE.sub(" ", rest)

            for token in HEX_RE.findall(rest):
                buf.append(int(token, 16))
                ts_per_byte.append(current_ts)

    return bytes(buf), ts_per_byte, n_lines


# ---------------------------------------------------------------------------
# Frame scanning (LENGTH + CRC8 resync)
# ---------------------------------------------------------------------------

def scan_frames(buf):
    """Locate CRC-valid frames.

    Returns (good, bad):
      good: list of (offset, frame) for every CRC-valid 26-byte frame
      bad:  list of (offset, frame) candidates with length byte 0x1A but a
            bad CRC (may overlap heavily around a single corrupted frame)
    """
    good = []
    bad = []
    i = 0
    n = len(buf)
    while i + PACKET_SIZE <= n:
        if buf[i + 1] == LENGTH_BYTE:
            frame = buf[i:i + PACKET_SIZE]
            if crc8(frame[:BODY_LEN]) == frame[BODY_LEN]:
                good.append((i, frame))
                i += PACKET_SIZE
                continue
            bad.append((i, frame))
        i += 1
    return good, bad


def coverage_mask(n, good):
    mask = bytearray(n)
    for offset, frame in good:
        mask[offset:offset + len(frame)] = b"\x01" * len(frame)
    return mask


def uncovered_runs(buf, mask):
    """Contiguous byte ranges not covered by any valid frame."""
    runs = []
    i = 0
    n = len(buf)
    while i < n:
        if mask[i]:
            i += 1
            continue
        j = i
        while j < n and not mask[j]:
            j += 1
        runs.append((i, buf[i:j]))
        i = j
    return runs


def corrupt_regions(bad, mask):
    """Merge overlapping bad candidates that are not inside a valid frame."""
    real = sorted((o, f) for o, f in bad if not mask[o])
    regions = []
    for offset, frame in real:
        end = offset + PACKET_SIZE
        if regions and offset < regions[-1][1]:
            regions[-1][1] = max(regions[-1][1], end)
            regions[-1][2] += 1
        else:
            regions.append([offset, end, 1])
    return regions


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------

def decode(frame):
    """Decode one CRC-valid frame into a dict."""
    body = frame[:BODY_LEN]
    crc = frame[BODY_LEN]

    counter, length, ctrl = body[0], body[1], body[2]
    cmd_id = ctrl & 0x3F
    is_ack = bool((ctrl >> 6) & 1)
    is_write = bool((ctrl >> 7) & 1)

    diag = struct.unpack_from("<H", body, 23)[0]
    cnt_a, cnt_b = diag & 0xFF, diag >> 8

    words = struct.unpack_from(f"<{N_WORDS}H", body, 3)
    ref_raw = list(words[:N_REF])
    val_raw = list(words[N_REF:N_REF + N_VAL])

    if is_ack and cmd_id == 0x3F:
        kind = "BAD"
    elif is_ack and cmd_id == 0x04:
        kind = "ECHO"
    elif is_ack:
        kind = "ACK"
    else:
        kind = "DATA"

    return {
        "counter": counter,
        "length": length,
        "ctrl": ctrl,
        "cmd_id": cmd_id,
        "cmd_name": CMD_NAMES.get(cmd_id, f"0x{cmd_id:02X}"),
        "is_ack": is_ack,
        "is_write": is_write,
        "ref": ref_raw,
        "val": val_raw,
        "diag": diag,
        "cnt_a": cnt_a,
        "cnt_b": cnt_b,
        "crc": crc,
        "kind": kind,
    }


def raw_to_deg(raw):
    return raw * 360.0 / ENC_STEPS


def raw_to_volt(raw):
    return raw * UREF_V / ADC_FULL_SCALE


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def fmt_ref(ref):
    return " ".join("--" if w == ENC_ABSENT else str(w) for w in ref)


def fmt_val(val):
    return " ".join(str(w) for w in val)


def ts_to_seconds(ts):
    if not ts:
        return None
    h, m, s = ts.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def hex_bytes(data, limit=24):
    text = " ".join(f"{b:02X}" for b in data)
    if len(data) > limit:
        text += f" … ({len(data)} bytes)"
    return text


def stats(values):
    if not values:
        return None
    return min(values), max(values), sum(values) / len(values)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Parse a captured UART log of 26-byte CRC8 frames.")
    parser.add_argument("file", nargs="?", default="data.txt",
                        help="capture log (default: data.txt)")
    parser.add_argument("--report", default="data_parsed.txt",
                        help="write the text report here ('' to disable)")
    parser.add_argument("--csv", default="data_frames.csv",
                        help="write one row per frame here ('' to disable)")
    args = parser.parse_args(argv)

    buf, ts_per_byte, n_lines = load_capture(args.file)
    if not buf:
        print(f"No hex bytes found in '{args.file}'", file=sys.stderr)
        return 1

    good, bad = scan_frames(buf)
    mask = coverage_mask(len(buf), good)
    runs = uncovered_runs(buf, mask)
    regions = corrupt_regions(bad, mask)

    out = []

    def emit(line=""):
        out.append(line)
        print(line)

    emit("=" * 118)
    emit("UART CAPTURE PARSE — 26-byte CRC8 frames (length + CRC8 resync)")
    emit("=" * 118)
    emit(f"input          : {args.file}")
    emit(f"log lines      : {n_lines}")
    emit(f"bytes in stream: {len(buf)}")
    emit(f"valid frames   : {len(good)}")
    emit(f"skipped bytes  : {len(buf) - PACKET_SIZE * len(good)}"
         f" in {len(runs)} run(s)")
    emit("")

    # ---- frame table -----------------------------------------------------
    emit("-" * 118)
    emit(f"{'#':>3}  {'time':<12} {'ctr':>4}  {'type':<4} {'cmd':<14} "
         f"{'ref[0..3]':<24} {'val[0..5]':<36} {'diag':>5}  crc")
    emit("-" * 118)

    decoded = []
    for idx, (offset, frame) in enumerate(good, start=1):
        info = decode(frame)
        info["offset"] = offset
        info["ts"] = ts_per_byte[offset] if offset < len(ts_per_byte) else None
        decoded.append(info)

        emit(f"{idx:>3}  {info['ts'] or '-':<12} {info['counter']:>4}  "
             f"{info['kind']:<4} {info['cmd_name']:<14} "
             f"{fmt_ref(info['ref']):<24} {fmt_val(info['val']):<36} "
             f"{info['diag']:>5}  0x{info['crc']:02X}")

    emit("")

    # ---- per-frame detail for non-DATA packets ---------------------------
    odd = [i for i in decoded if i["kind"] != "DATA"]
    if odd:
        emit("-" * 118)
        emit("non-DATA packets (not plotted as telemetry)")
        emit("-" * 118)
        for info in odd:
            emit(f"  {info['ts'] or '-':<12} {info['kind']:<4} "
                 f"cmd={info['cmd_name']}(0x{info['cmd_id']:02X}) "
                 f"rw={'write' if info['is_write'] else 'read'} "
                 f"ack={'yes' if info['is_ack'] else 'no'} "
                 f"diag A={info['cnt_a']} B={info['cnt_b']}")
        emit("")

    # ---- skipped bytes ---------------------------------------------------
    if runs:
        emit("-" * 118)
        emit("skipped bytes (orphan head, duplicated fragments, truncated tail)")
        emit("-" * 118)
        for offset, run in runs:
            ts = ts_per_byte[offset] if offset < len(ts_per_byte) else None
            emit(f"  @byte {offset:<6} {ts or '-':<12} {len(run):>3} B  "
                 f"{hex_bytes(run)}")
        emit("")

    # ---- corrupted candidates -------------------------------------------
    if regions:
        emit("-" * 118)
        emit("corrupted candidates (length byte 0x1A, CRC mismatch) — discarded")
        emit("-" * 118)
        for start, end, count in regions:
            ts = ts_per_byte[start] if start < len(ts_per_byte) else None
            emit(f"  @byte {start:<6} {ts or '-':<12} "
                 f"{end - start:>3} B region, {count} overlapping candidate(s)")
        emit("")

    # ---- statistics (DATA frames only) ----------------------------------
    data_frames = [i for i in decoded if i["kind"] in ("DATA", "ACK")]
    if data_frames:
        emit("-" * 118)
        emit(f"statistics over {len(data_frames)} telemetry frame(s)")
        emit("-" * 118)

        emit("encoders ref[0..3]  (raw 14-bit; 0xFFFF excluded)")
        for ch in range(N_REF):
            vals = [f["ref"][ch] for f in data_frames if f["ref"][ch] != ENC_ABSENT]
            absent = sum(1 for f in data_frames if f["ref"][ch] == ENC_ABSENT)
            st = stats(vals)
            if st is None:
                emit(f"  ch{ch}: all absent (0xFFFF) x{absent}")
                continue
            lo, hi, mean = st
            emit(f"  ch{ch}: min={lo:<5} max={hi:<5} mean={mean:8.1f} "
                 f"span={hi - lo:<5} {raw_to_deg(lo):7.2f}..{raw_to_deg(hi):7.2f} deg"
                 + (f"  (absent x{absent})" if absent else ""))

        emit("")
        emit("ADC val[0..5]  (raw 12-bit codes, full scale = UREF 1.218 V)")
        for ch in range(N_VAL):
            vals = [f["val"][ch] for f in data_frames]
            lo, hi, mean = stats(vals)
            emit(f"  ch{ch}: min={lo:<5} max={hi:<5} mean={mean:8.1f} "
                 f"span={hi - lo:<4} {raw_to_volt(mean):.3f} V (mean)")

        emit("")

        # ---- timing ------------------------------------------------------
        emit("-" * 118)
        emit("timing")
        emit("-" * 118)

        # Log timestamps are FLUSH times, not arrival times: a buffered flush
        # can print several frames under one timestamp. The 8-bit session
        # counter is the reliable clock (~22-24 steps per 200 ms frame).
        data_only = [f for f in decoded if f["kind"] == "DATA"]
        deltas = [((b["counter"] - a["counter"]) & 0xFF, b["ts"])
                  for a, b in zip(data_only, data_only[1:])]

        steps = [d for d, _ in deltas if d]
        if steps:
            lo, hi, mean = stats(steps)
            emit(f"counter step  : min={lo} max={hi} mean={mean:.1f} "
                 f"(8-bit wrap handled)")
            nominal_step = mean if mean > 0 else 22.0
            losses = [(d, ts) for d, ts in deltas if d > nominal_step * 2]
            emit(f"losses        : {len(losses)} interval(s) with a counter "
                 f"jump > 2x nominal")
            for d, ts in losses:
                missing = max(0, round(d / nominal_step) - 1)
                emit(f"  {ts or '-':<12} step={d:<4} ~{missing} frame(s) missing")
            emit("")

        # Distinct-timestamp gaps only (equal timestamps = one buffered flush)
        times = []
        for f in decoded:
            sec = ts_to_seconds(f["ts"])
            if sec is not None and (not times or times[-1][1] != sec):
                times.append((f["ts"], sec))
        gaps = []
        for (_, a), (ts_b, b) in zip(times, times[1:]):
            gap = b - a
            if gap < 0:          # midnight wrap
                gap += 86400.0
            gaps.append((gap, ts_b))
        if gaps:
            gaps.sort(reverse=True)
            emit("largest gaps between DISTINCT log timestamps (flush times)")
            for gap, ts in gaps[:5]:
                emit(f"  {gap * 1000:8.1f} ms  before {ts}")
            nominal = [g for g, _ in gaps if g < 1.0]
            if nominal:
                avg = sum(nominal) / len(nominal)
                emit(f"  typical: {avg * 1000:.1f} ms over "
                     f"{len(nominal)} interval(s)")
            emit("")

    # ---- CSV -------------------------------------------------------------
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                ["index", "time", "offset", "counter", "length", "kind",
                 "cmd_id", "cmd_name", "is_write", "is_ack"]
                + [f"ref{ch}" for ch in range(N_REF)]
                + [f"val{ch}" for ch in range(N_VAL)]
                + ["diag", "cnt_a", "cnt_b", "crc"])
            for idx, info in enumerate(decoded, start=1):
                writer.writerow(
                    [idx, info["ts"] or "", info["offset"], info["counter"],
                     info["length"], info["kind"], f"0x{info['cmd_id']:02X}",
                     info["cmd_name"], int(info["is_write"]), int(info["is_ack"])]
                    + info["ref"] + info["val"]
                    + [info["diag"], info["cnt_a"], info["cnt_b"],
                       f"0x{info['crc']:02X}"])
        emit(f"CSV written    : {args.csv}")

    # ---- report ----------------------------------------------------------
    if args.report:
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write("\n".join(out) + "\n")
        print(f"report written : {args.report}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
