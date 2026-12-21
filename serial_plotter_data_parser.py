# serial_plotter_data_parser.py
# Data parsing and serialization module for the Serial Plotter.
# Contains: packet processing, value parsing (decimal/binary/hex),
# byte serialization with LSB-first support, and RX/TX formatting.

import re
import time
import queue

# Maximum number of channels (values per line) to prevent huge resets
MAX_CHANNELS = 32


# ====================================
# 🔹 Value Parsing
# ====================================

# Range limits per split mode: (min_signed, max_unsigned)
SPLIT_RANGES = {
    "8":  (-128, 255),
    "16": (-32768, 65535),
    "32": (-2147483648, 4294967295),
}

SPLIT_BYTES = {
    "8":  1,
    "16": 2,
    "32": 4,
}


def parse_value(value_str, packet_split="8"):
    """Parse a single value string into (clamped_int, num_bytes).
    
    Supports:
      - Decimal: "0", "-1", "5", "2" → clamped to split range
      - Binary: "0b010110" → clamped to split range
      - Hex: "0xabcd" → clamped to split range
    
    Args:
        value_str: String representation of a single numeric value
        packet_split: "8", "16", or "32" bit — determines byte size and range
    
    Returns:
        Tuple of (clamped_int, num_bytes) where num_bytes is determined by packet_split
    """
    value_str = value_str.strip()
    if not value_str:
        return (0, SPLIT_BYTES[packet_split])

    # Determine range from split
    min_val, max_val = SPLIT_RANGES[packet_split]
    num_bytes = SPLIT_BYTES[packet_split]

    # Binary: 0b...
    if value_str.lower().startswith('0b'):
        bin_part = value_str[2:]
        if not bin_part:
            return (0, num_bytes)
        int_val = int(bin_part, 2)
        # Clamp
        int_val = max(min_val, min(int_val, max_val))
        return (int_val, num_bytes)

    # Hex: 0x...
    if value_str.lower().startswith('0x'):
        hex_part = value_str[2:]
        if not hex_part:
            return (0, num_bytes)
        int_val = int(hex_part, 16)
        # Clamp
        int_val = max(min_val, min(int_val, max_val))
        return (int_val, num_bytes)

    # Decimal (including negative)
    try:
        int_val = int(value_str)
        # Clamp to range
        int_val = max(min_val, min(int_val, max_val))
        return (int_val, num_bytes)
    except ValueError:
        return (0, num_bytes)


def parse_tx_input(text, tx_format="ascii", lsb_first=True, packet_split="8"):
    """Parse TX input text into a bytes array for serial transmission.
    
    Args:
        text: Input text to parse
        tx_format: "ascii" → encode as UTF-8 string; "hex" → parse comma-separated decimal/hex/binary values
        lsb_first: If True, reverse byte order for multi-byte values (16/32 bit only)
        packet_split: "8", "16", or "32" bit — determines byte size and range
    
    Returns:
        bytes object ready for serial transmission
    
    Examples:
        # ASCII mode (plain text)
        >>> parse_tx_input("Hello", tx_format="ascii")
        b'Hello'
        
        # Hex mode: comma-separated decimal values
        >>> parse_tx_input("1,2,3", tx_format="hex", packet_split="8")
        b'\\x01\\x02\\x03'
        
        # Hex mode: 16-bit split
        >>> parse_tx_input("3,0x54,2", tx_format="hex", packet_split="16", lsb_first=True)
        b'\\x03\\x00\\x54\\x00\\x02\\x00'
    """
    if tx_format == "ascii":
        return _parse_ascii_mode(text)
    else:
        return _parse_decimal_mode(text, lsb_first, packet_split)


def _parse_ascii_mode(text):
    """Parse ASCII mode: encode text directly as UTF-8 bytes."""
    text = text.strip()
    if not text:
        return b''
    return text.encode('utf-8')


def _parse_hex_mode(text):
    """Parse hex mode: space-separated hex byte values."""
    text = text.strip()
    if not text:
        return b''
    
    # Split by spaces, commas, or other whitespace
    parts = re.split(r'[\s,]+', text)
    byte_values = []
    
    for part in parts:
        part = part.strip()
        if not part:
            continue
        # Support 0x prefix or plain hex
        if part.lower().startswith('0x'):
            try:
                byte_values.append(int(part, 16))
            except ValueError:
                pass
        else:
            try:
                byte_values.append(int(part, 16))
            except ValueError:
                pass
    
    return bytes(byte_values)


def _parse_decimal_mode(text, lsb_first, packet_split):
    """Parse decimal mode: comma-separated values with split-based clamping."""
    text = text.strip()
    if not text:
        return b''
    
    # Split by commas
    parts = [p.strip() for p in text.split(',')]
    
    result_bytes = bytearray()
    
    for part in parts:
        if not part:
            continue
        
        int_val, num_bytes = parse_value(part, packet_split)
        
        # Convert to bytes (big-endian / MSB-first)
        value_bytes = _int_to_bytes(int_val, num_bytes)
        
        # Apply LSB-first only for multi-byte values (16/32 bit)
        if lsb_first and num_bytes > 1:
            value_bytes = value_bytes[::-1]
        
        result_bytes.extend(value_bytes)
    
    return bytes(result_bytes)


def _int_to_bytes(value, num_bytes):
    """Convert a signed integer to bytes (big-endian / MSB-first).
    
    Args:
        value: Signed integer value (already clamped)
        num_bytes: Number of bytes (1-4)
    
    Returns:
        bytes object in big-endian order
    """
    # Handle negative values with two's complement
    if value < 0:
        value = value % (256 ** num_bytes)
    
    result = bytearray()
    for i in range(num_bytes - 1, -1, -1):
        result.append((value >> (i * 8)) & 0xFF)
    
    return bytes(result)


# ====================================
# 🔹 TX Bytes to Display String
# ====================================

def format_tx_bytes(tx_bytes, hex_mode=False, packet_split="8", lsb_first=True):
    """Format transmitted bytes for display in TX UART output.
    
    Displays bytes in human-readable hex format grouped by packet_split.
    Bytes are displayed as-is (already reversed during parse_tx_input if lsb_first).
    
    Args:
        tx_bytes: Bytes object that was transmitted
        hex_mode: If True, display as hex; otherwise as ASCII text
        packet_split: "8", "16", or "32" bit grouping for hex display
        lsb_first: If True, bytes are already in LSB-first order from parsing
    
    Returns:
        Formatted string for display
    
    Examples (16-bit split):
        MSB-first input "3,0x54,2" → bytes 00 03 00 54 00 02 → "0003 0054 0002"
        LSB-first input "3,0x54,2" → bytes 03 00 54 00 02 00 → "0300 5400 0200"
    """
    if hex_mode:
        if packet_split == "8":
            return ' '.join(f'{b:02X}' for b in tx_bytes)
        elif packet_split == "16":
            hex_str = ''.join(f'{b:02X}' for b in tx_bytes)
            return ' '.join(hex_str[i:i+4] for i in range(0, len(hex_str), 4))
        elif packet_split == "32":
            hex_str = ''.join(f'{b:02X}' for b in tx_bytes)
            return ' '.join(hex_str[i:i+8] for i in range(0, len(hex_str), 8))
        else:
            return ' '.join(f'{b:02X}' for b in tx_bytes)
    else:
        # ASCII display - try to decode, replace non-printable
        try:
            decoded = tx_bytes.decode('utf-8', errors='replace')
            return decoded
        except Exception:
            return tx_bytes.hex(' ')


# ====================================
# 🔹 RX Packet Processing (moved from serial_plotter_core)
# ====================================

def process_packet(rx_packet, data_queue, log_queue):
    """Process a complete RX packet.
    
    Parses each line of the packet separately. For each non-empty line,
    extracts all numeric values (integers and floats, ignoring any non-numeric
    prefixes like 'V:', 'Q:', 'DL:') and pushes them as one data point.
    
    Examples:
      "608,1952,1549,1974,1967,1956"  → 1 data point with 6 channels
      "V:608,Q:1952.,DL:1549.3,"      → 1 data point with 3 channels (letters stripped)
      8 lines of 6 values each        → 8 data points, each with 6 channels
    
    Args:
        rx_packet: Raw bytes packet received from serial port
        data_queue: Queue for parsed data (plotting)
        log_queue: Queue for log lines (GUI display)
    """
    try:
        decoded_text = rx_packet.decode('utf-8', errors='ignore')
        log_queue.put({
            "rx_bytes": rx_packet,
            "rx_hex": rx_packet.hex(' '),
            "rx_text": decoded_text,
            "ts": time.time()
        })

        # Split packet into individual lines
        lines = decoded_text.strip().split('\n')
        
        for line in lines:
            line = line.strip()
            if not line:
                continue  # skip empty lines
            
            # Extract all numeric values from this line
            # The regex naturally ignores non-numeric prefixes like "V:", "Q:", "DL:"
            values = re.findall(r"[-+]?\d*\.\d+|\d+", line)
            if values:
                # Reject lines with too many values to prevent huge channel resets
                if len(values) > MAX_CHANNELS:
                    print(f"[PARSER] Line has {len(values)} values (max {MAX_CHANNELS}), skipping")
                    continue
                data_queue.put([float(v) for v in values])
                
    except Exception:
        pass
