import serial
import multiprocessing
import sys
import time

# Serial configuration – change port as needed (e.g., /dev/ttyUSB0, /dev/ttyACM0)
SERIAL_PORT = '/dev/ttyUSB0'  # <<=== CHANGE THIS TO YOUR PORT
SERIAL_BAUDRATE = 9600
SERIAL_TIMEOUT = 1


def read_from_serial(queue_tx, stop_event):
    """Read data from serial and print to console."""
    try:
        ser = serial.Serial(SERIAL_PORT, SERIAL_BAUDRATE, timeout=SERIAL_TIMEOUT)
        print(f"[READ] Listening on {SERIAL_PORT}...")

        while not stop_event.is_set():
            if ser.in_waiting > 0:
                line = ser.readline().decode('utf-8', errors='replace').strip()
                if line:
                    print(f"\n[RECV] {line}")
                    print("Enter message: ", end="", flush=True)  # Re-prompt
            time.sleep(0.01)  # Small delay to prevent CPU burn
        ser.close()
    except serial.SerialException as e:
        print(f"\n[ERROR] Serial read failed: {e}")
        stop_event.set()
    except Exception as e:
        print(f"\n[ERROR] Unexpected error in reader: {e}")
        stop_event.set()


def write_to_serial(queue_rx, stop_event):
    """Read from keyboard and send via serial."""
    print("[SEND] Ready to send messages. Type and press Enter.")
    print("Enter message: ", end="", flush=True)

    while not stop_event.is_set():
        try:
            # We cannot use input() directly in multiprocessing easily, so simulate with stdin
            message = sys.stdin.readline().strip()
            if message:
                if message.lower() in ['quit', 'exit']:
                    print("[SEND] Exit requested.")
                    stop_event.set()
                    break
                queue_rx.put(message)
                print("Enter message: ", end="", flush=True)
            time.sleep(0.01)
        except Exception as e:
            print(f"\n[ERROR] In writer: {e}")
            stop_event.set()


def send_worker(queue_rx, stop_event):
    """Background worker that gets messages from queue and sends via serial."""
    try:
        ser = serial.Serial(SERIAL_PORT, SERIAL_BAUDRATE, timeout=SERIAL_TIMEOUT)
        while not stop_event.is_set():
            try:
                # Try to get message from queue without blocking too long
                if not queue_rx.empty():
                    message = queue_rx.get(timeout=0.1)
                    ser.write((message + '\n').encode('utf-8'))
                    print(f"[SENT] {message}")
                time.sleep(0.01)
            except Exception:
                pass  # Just keep looping
        ser.close()
    except serial.SerialException as e:
        print(f"\n[ERROR] Serial write failed: {e}")
        stop_event.set()


if __name__ == '__main__':
    multiprocessing.set_start_method('spawn')  # Safer for serial and cross-platform

    # Queue: keyboard input → serial output
    queue_rx = multiprocessing.Queue()

    # Event to signal shutdown
    stop_event = multiprocessing.Event()

    # Start reader (serial → console)
    reader_proc = multiprocessing.Process(target=read_from_serial, args=(queue_rx, stop_event))

    # Start writer (keyboard → queue)
    writer_proc = multiprocessing.Process(target=write_to_serial, args=(queue_rx, stop_event))

    # Start sender (queue → serial)
    sender_proc = multiprocessing.Process(target=send_worker, args=(queue_rx, stop_event))

    # Launch processes
    reader_proc.start()
    writer_proc.start()
    sender_proc.start()

    try:
        # Wait for processes, but allow interruption
        reader_proc.join()
        writer_proc.join()
        sender_proc.join()
    except KeyboardInterrupt:
        print("\n[MAIN] Interrupted. Shutting down...")
        stop_event.set()

    # Final join with timeout
    reader_proc.join(1)
    writer_proc.join(1)
    sender_proc.join(1)

    print("[MAIN] Serial app stopped.")
