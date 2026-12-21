# serial_plotter_framing.py
# RX packet framing strategies for the Serial Plotter.
#
# Three mutually exclusive framing modes:
#
#   1. idle    — idle-time gap + optional merging (historical behaviour).
#                Consecutive driver chunks are merged while their gap is
#                below the configured merge gap; 0 = each chunk is an
#                as-is packet.
#
#   2. length  — binary framing: [header][length][payload][crc8].
#                ``header_bytes`` skips any leading fields (e.g. a packet
#                counter) before the length. The length field is 8, 16 or
#                32 bits wide (endianness is configurable) and holds the
#                TOTAL frame size in bytes, i.e. header + length field +
#                payload + the trailing CRC byte.
#                A single driver chunk may contain several concatenated
#                frames; each one is validated and emitted separately.
#                A frame is rejected when its length is below the minimum
#                or above ``max_frame_bytes``, or when its CRC is bad.
#                After a rejection the scanner resynchronises on the next
#                CRC-valid frame (or drops the corrupt candidate when no
#                valid frame is present).
#
#   3. newline — accumulate bytes until the delimiter (default b"\n").
#                An optional idle timeout flushes a partial line when the
#                device does not terminate every message with a newline.
#                Timeout 0 = wait for the delimiter forever.
#
# The SerialPort reader only needs:
#     packets = framer.feed(chunk, now)   # chunk may be b"" (poll timeouts)
#     packets += framer.flush()           # shutdown / live config change
# and forwards every returned bytes object to the active RX processor.

import time
from dataclasses import dataclass, replace


DEFAULT_IDLE_GAP_MS = 100
DEFAULT_NEWLINE_TIMEOUT_MS = 100
DEFAULT_CRC8_POLY = 0x07

# Default safety cap for a single binary frame (protects against a corrupt
# length). Configurable per connection; must cover the largest real frame.
DEFAULT_MAX_FRAME_BYTES = 4096

FRAMING_MODES = ("idle", "length", "newline")


def _as_int(value, default):
    """Best-effort int conversion used by FramingConfig.normalized()."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def crc8(data, poly=DEFAULT_CRC8_POLY, init=0x00):
    """CRC-8 (MSB-first, no reflection) over *data*.

    Default polynomial 0x07 (CRC-8/ATM). Used by the binary framing mode;
    the caller decides which bytes are covered.
    """
    crc = init & 0xFF
    poly &= 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ poly) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


@dataclass(frozen=True)
class FramingConfig:
    """Immutable framing configuration shared with the serial reader."""

    mode: str = "idle"                     # "idle" | "length" | "newline"
    # Mode 1: idle-time merging
    merge_gap_ms: int = DEFAULT_IDLE_GAP_MS
    # Mode 2: binary [header][length][payload][crc8]
    header_bytes: int = 0                  # bytes before the length field
    length_bits: int = 8                   # 8 | 16 | 32
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES
    length_little_endian: bool = True
    validate_crc: bool = True
    crc_covers_length: bool = True         # CRC over length+payload (else payload only)
    crc_poly: int = DEFAULT_CRC8_POLY
    # Mode 3: newline framing
    newline_timeout_ms: int = DEFAULT_NEWLINE_TIMEOUT_MS
    newline: bytes = b"\n"

    def normalized(self):
        """Return a validated copy of this configuration."""
        mode = self.mode if self.mode in FRAMING_MODES else "idle"
        bits = _as_int(self.length_bits, 8)
        if bits not in (8, 16, 32):
            bits = 8
        newline = self.newline
        if isinstance(newline, str):
            newline = newline.encode("latin-1", "ignore")
        elif not isinstance(newline, (bytes, bytearray)):
            newline = b"\n"
        newline = bytes(newline) or b"\n"
        return replace(
            self,
            mode=mode,
            merge_gap_ms=max(0, _as_int(self.merge_gap_ms, DEFAULT_IDLE_GAP_MS)),
            header_bytes=max(0, _as_int(self.header_bytes, 0)),
            length_bits=bits,
            max_frame_bytes=max(
                1, _as_int(self.max_frame_bytes, DEFAULT_MAX_FRAME_BYTES)
            ),
            length_little_endian=bool(self.length_little_endian),
            validate_crc=bool(self.validate_crc),
            crc_covers_length=bool(self.crc_covers_length),
            crc_poly=_as_int(self.crc_poly, DEFAULT_CRC8_POLY) & 0xFF,
            newline_timeout_ms=max(
                0, _as_int(self.newline_timeout_ms, DEFAULT_NEWLINE_TIMEOUT_MS)
            ),
            newline=newline,
        )


class BaseFramer:
    """Common interface for all framing strategies.

    Every framer accepts an optional ``event_sink`` callable. When set, it
    receives one dict per emitted packet (and, for the binary length+CRC
    mode, per rejected candidate) so the GUI can render a coloured frame
    inspector for *every* framing mode.
    """

    event_sink = None

    def _emit(self, **fields):
        """Send one diagnostic event to the optional sink (never raises)."""
        sink = self.event_sink
        if sink is None:
            return
        try:
            sink(fields)
        except Exception:
            pass

    def feed(self, chunk, now):
        """Consume a driver chunk and return zero or more complete packets."""
        raise NotImplementedError

    def poll(self, now):
        """Return packets that became complete due to an idle timeout."""
        return []

    def flush(self):
        """Return any pending packet (shutdown / config change)."""
        return []


class IdleMergeFramer(BaseFramer):
    """Idle-time gap framing with the historical merge heuristics.

    ``merge_gap_ms > 0`` merges fragments that arrive close together.
    ``merge_gap_ms == 0`` disables buffering: every driver chunk is a
    complete, as-is packet.
    """

    def __init__(self, config, event_sink=None):
        self.gap = config.merge_gap_ms / 1000.0
        self.merging = self.gap > 0.0
        self.buffer = b""
        self.last_arrival = 0.0
        self.event_sink = event_sink

    def _emit_packets(self, packets, now):
        for packet in packets:
            self._emit(kind="frame", mode="idle", time=now,
                       raw=bytes(packet), payload=bytes(packet),
                       total=len(packet))

    def feed(self, chunk, now):
        if not chunk:
            return self.poll(now)

        out = []
        since_last = (now - self.last_arrival) if self.last_arrival else float("inf")
        should_merge = False

        if self.buffer and self.merging:
            # Condition 1: arrived within the time threshold
            if since_last < self.gap:
                should_merge = True
            # Condition 2: likely fragments of the same line
            if (not should_merge
                    and not self.buffer.endswith(b"\n")
                    and not chunk.startswith(b"\n")
                    and since_last < self.gap * 2):
                should_merge = True
            # Condition 3: a tiny tail fragment
            if (not should_merge
                    and len(chunk) < 4
                    and since_last < self.gap * 3):
                should_merge = True

        if should_merge:
            self.buffer += chunk
        else:
            if self.buffer:
                out.append(self.buffer)
                self.buffer = b""
            if self.merging:
                self.buffer = chunk
            else:
                # 0 = as-is: process the chunk immediately, no buffering.
                out.append(chunk)

        self.last_arrival = now
        self._emit_packets(out, now)
        return out

    def poll(self, now):
        if not self.buffer:
            return []
        if (not self.merging) or (now - self.last_arrival) > self.gap:
            packet = self.buffer
            self.buffer = b""
            self._emit_packets([packet], now)
            return [packet]
        return []

    def flush(self):
        if self.buffer:
            packet = self.buffer
            self.buffer = b""
            self._emit_packets([packet], time.time())
            return [packet]
        return []


class LengthCrcFramer(BaseFramer):
    """Binary framing: [header][length][payload][crc8].

    ``header_bytes`` leading bytes (e.g. a counter) precede the length
    field. The length field holds the TOTAL frame size in bytes (header +
    length field + payload + trailing CRC byte). ``length_bits`` selects an
    8/16/32-bit field; ``length_little_endian`` selects its byte order.

    ``event_sink`` is an optional callable that receives one dict per
    accepted frame or rejected candidate, so the GUI can render a coloured
    frame inspector. The dict always carries ``kind`` and ``time``:

        kind="frame"        header / length_field / payload / crc_byte /
                            crc_calc / crc_ok / crc_checked / total
        kind="crc_error"    same fields as "frame" plus crc_ok=False
        kind="length_error" raw / header / length_field / total /
                            min_total / max_total / reason
    """

    def __init__(self, config, event_sink=None):
        self.header_bytes = config.header_bytes
        self.length_bytes = config.length_bits // 8
        self.byteorder = "little" if config.length_little_endian else "big"
        self.validate_crc = config.validate_crc
        self.crc_covers_length = config.crc_covers_length
        self.crc_poly = config.crc_poly
        self.max_frame_bytes = max(
            config.max_frame_bytes,
            self.header_bytes + self.length_bytes + 1,
        )
        self.event_sink = event_sink
        self.buffer = bytearray()

    def feed(self, chunk, now):
        if chunk:
            self.buffer.extend(chunk)
        return self._drain(now)

    def poll(self, now):
        # Binary frames are delimited by their length, never by time.
        return []

    def flush(self):
        # An incomplete binary frame cannot be parsed safely — discard it.
        self.buffer.clear()
        return []

    def _drain(self, now):
        out = []
        n = self.length_bytes
        h = self.header_bytes
        min_total = h + n + 1
        # Resynchronisation can reject many overlapping candidates from a
        # single corrupt burst; cap diagnostics so the inspector stays
        # readable (the actual resync behaviour is unaffected).
        length_errors = 0
        crc_errors = 0

        while True:
            if len(self.buffer) < min_total:
                break

            total = int.from_bytes(self.buffer[h:h + n], self.byteorder)

            # total includes header + length field + payload + CRC byte
            if total < min_total or total > self.max_frame_bytes:
                reason = "below_min" if total < min_total else "above_max"
                # Cap the preview so a corrupt length cannot copy a huge slice.
                if length_errors < 2:
                    preview = bytes(self.buffer[:min(
                        len(self.buffer),
                        max(min_total, min(total, 64)))])
                    self._emit(
                        kind="length_error",
                        mode="length",
                        time=now,
                        raw=preview,
                        header=bytes(self.buffer[:h]),
                        length_field=bytes(self.buffer[h:h + n]),
                        total=total,
                        min_total=min_total,
                        max_total=self.max_frame_bytes,
                        reason=reason,
                    )
                length_errors += 1
                # Reject this candidate and resynchronise on the next
                # CRC-valid frame; otherwise drop one byte and retry.
                offset = self._find_valid_frame(start=1)
                if offset is not None:
                    del self.buffer[:offset]
                else:
                    del self.buffer[0]
                continue

            if len(self.buffer) < total:
                break

            frame = bytes(self.buffer[:total])

            crc_calc = None
            crc_ok = None
            if self.validate_crc:
                expected = frame[-1]
                crc_data = frame[:-1] if self.crc_covers_length else frame[h + n:-1]
                actual = crc8(crc_data, self.crc_poly)
                crc_calc = actual
                if expected != actual:
                    if crc_errors < 2:
                        self._emit(
                            kind="crc_error",
                            mode="length",
                            time=now,
                            raw=frame,
                            header=frame[:h],
                            length_field=frame[h:h + n],
                            total=total,
                            payload=frame[h + n:-1],
                            crc_byte=expected,
                            crc_calc=actual,
                            crc_ok=False,
                            crc_checked=True,
                            crc_covers_length=self.crc_covers_length,
                        )
                    crc_errors += 1
                    # Bad CRC. Try to resynchronise on a valid frame that
                    # may start later in the buffer (misalignment); if none
                    # is found, assume the length was right and the frame
                    # itself was corrupted, so drop the whole candidate.
                    offset = self._find_valid_frame(start=1)
                    if offset is not None:
                        del self.buffer[:offset]
                    else:
                        del self.buffer[:total]
                    continue
                crc_ok = True

            self._emit(
                kind="frame",
                mode="length",
                time=now,
                raw=frame,
                header=frame[:h],
                length_field=frame[h:h + n],
                total=total,
                payload=frame[h + n:-1],
                crc_byte=frame[-1],
                crc_calc=crc_calc,
                crc_ok=crc_ok,
                crc_checked=self.validate_crc,
                crc_covers_length=self.crc_covers_length,
            )

            out.append(frame)
            del self.buffer[:total]

        return out

    def _find_valid_frame(self, start=1):
        """Return the offset of the first CRC-valid frame, or None."""
        n = self.length_bytes
        h = self.header_bytes
        min_total = h + n + 1
        buf = self.buffer
        last_offset = len(buf) - min_total
        for offset in range(start, last_offset + 1):
            total = int.from_bytes(buf[offset + h:offset + h + n], self.byteorder)
            if total < min_total or total > self.max_frame_bytes:
                continue
            if offset + total > len(buf):
                continue
            frame = bytes(buf[offset:offset + total])
            expected = frame[-1]
            crc_data = frame[:-1] if self.crc_covers_length else frame[h + n:-1]
            if crc8(crc_data, self.crc_poly) == expected:
                return offset
        return None


class NewlineFramer(BaseFramer):
    """Accumulate bytes until the delimiter; optional idle timeout flush."""

    def __init__(self, config, event_sink=None):
        self.delimiter = config.newline or b"\n"
        self.timeout = config.newline_timeout_ms / 1000.0
        self.buffer = bytearray()
        self.last_data = 0.0
        self.event_sink = event_sink

    def _emit_packets(self, packets, now):
        for packet in packets:
            self._emit(kind="frame", mode="newline", time=now,
                       raw=bytes(packet), payload=bytes(packet),
                       total=len(packet),
                       delimiter=self.delimiter.hex(" ").upper())

    def feed(self, chunk, now):
        out = []

        if chunk:
            # A stale partial line is flushed before appending new data.
            if (self.buffer and self.timeout > 0.0
                    and (now - self.last_data) > self.timeout):
                out.extend(self._take_pending())
            self.buffer.extend(chunk)
            self.last_data = now
            out.extend(self._split_lines())
            self._emit_packets(out, now)
            return out

        return self.poll(now)

    def poll(self, now):
        if (self.buffer and self.timeout > 0.0
                and (now - self.last_data) > self.timeout):
            packets = self._take_pending()
            self._emit_packets(packets, now)
            return packets
        return []

    def flush(self):
        if self.buffer:
            packets = self._take_pending()
            self._emit_packets(packets, time.time())
            return packets
        return []

    def _split_lines(self):
        out = []
        while True:
            idx = self.buffer.find(self.delimiter)
            if idx < 0:
                break
            packet = bytes(self.buffer[:idx])
            del self.buffer[:idx + len(self.delimiter)]
            packet = self._strip_cr(packet)
            if packet:
                out.append(packet)
        return out

    def _take_pending(self):
        packet = bytes(self.buffer)
        self.buffer.clear()
        packet = self._strip_cr(packet)
        return [packet] if packet else []

    @staticmethod
    def _strip_cr(packet):
        return packet[:-1] if packet.endswith(b"\r") else packet


def create_framer(config=None, event_sink=None):
    """Build the framer matching *config* (defaults to idle 100 ms).

    ``event_sink`` is forwarded to every framing strategy, so the GUI
    inspector can show packets in all modes (idle / length+crc / newline).
    """
    cfg = (config or FramingConfig()).normalized()
    if cfg.mode == "length":
        return LengthCrcFramer(cfg, event_sink=event_sink)
    if cfg.mode == "newline":
        return NewlineFramer(cfg, event_sink=event_sink)
    return IdleMergeFramer(cfg, event_sink=event_sink)
