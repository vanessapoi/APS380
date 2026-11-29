#!/usr/bin/env python3
"""
pc_logger.py - saves the ESP32 battery monitor's serial output to CSV files.

Setup (once):
    pip install pyserial

Run:
    python pc_logger.py                 # picks the ESP32's port automatically
    python pc_logger.py --port COM5     # Windows, if auto-pick fails
    python pc_logger.py --port /dev/cu.usbserial-0001   # Mac

Close the Arduino IDE Serial Monitor first - only one program can use the port.

While it runs:
    - every DATA line goes into logs/data_<date>_<time>.csv
    - every EVENT line goes into logs/events_<date>_<time>.csv and is printed
    - a one-line summary is printed every second
    - type RESET, STATUS, HDR, AH RESET or any SIM command (e.g. SIM ON) and press Enter
      to send it to the ESP32
    - Ctrl+C to stop
"""

import argparse
import csv
import datetime as dt
import os
import sys
import threading
import time

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial is not installed. Run:  pip install pyserial")

# Must match printHeader() in battery_monitor.ino (used until the ESP32 sends HDR)
DEFAULT_COLUMNS = ["t_ms", "state", "temp_C", "rtd_ohm", "rtd_fault",
                   "i1_A", "i2_A", "i3_A", "vbus1_V", "vbus2_V", "vbus3_V",
                   "vest1_V", "vest2_V", "vest3_V", "ina_mask", "src",
                   "cell_chg_Ah", "cell_dis_Ah"]
EVENT_COLUMNS = ["t_ms", "level", "code", "action", "value"]

# USB-serial chips found on ESP32 boards
KNOWN_VIDS = {0x10C4: "CP210x", 0x1A86: "CH340", 0x303A: "Espressif", 0x0403: "FTDI"}


def pick_port():
    ports = list(list_ports.comports())
    esp = [p for p in ports if p.vid in KNOWN_VIDS]
    if len(esp) == 1:
        return esp[0].device
    print("Couldn't pick the ESP32 port automatically. Ports found:")
    for p in ports:
        print(f"  {p.device:25s} {p.description}")
    sys.exit("Run again with --port <one of the above>")


def now_iso():
    return dt.datetime.now().isoformat(timespec="milliseconds")


def fmt(row, key, spec):
    try:
        return format(float(row[key]), spec)
    except (KeyError, ValueError):
        return "?"


def main():
    ap = argparse.ArgumentParser(description="Log ESP32 battery monitor output to CSV")
    ap.add_argument("--port", help="serial port (default: auto-detect)")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--out", default="logs", help="folder for CSV files")
    args = ap.parse_args()

    port = args.port or pick_port()
    os.makedirs(args.out, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    data_path = os.path.join(args.out, f"data_{stamp}.csv")
    event_path = os.path.join(args.out, f"events_{stamp}.csv")

    ser = serial.Serial()
    ser.port = port
    ser.baudrate = args.baud
    ser.timeout = 0.2
    ser.dtr = False   # don't reset / hold the ESP32 in reset when opening
    ser.rts = False
    ser.open()
    print(f"Connected to {port} at {args.baud} baud")
    print(f"Data   -> {data_path}")
    print(f"Events -> {event_path}")
    print("Type RESET / STATUS / HDR / AH RESET / SIM ON / SIM OFF + Enter to send. Ctrl+C to stop.\n")

    data_f = open(data_path, "w", newline="")
    event_f = open(event_path, "w", newline="")
    data_w = csv.writer(data_f)
    event_w = csv.writer(event_f)
    event_w.writerow(["pc_time"] + EVENT_COLUMNS)

    columns = list(DEFAULT_COLUMNS)
    header_written = False
    stop = threading.Event()

    def keyboard():
        while not stop.is_set():
            line = sys.stdin.readline()
            if not line:
                return
            cmd = line.strip()
            if cmd:
                ser.write((cmd + "\n").encode())

    threading.Thread(target=keyboard, daemon=True).start()
    time.sleep(0.5)
    ser.write(b"HDR\n")   # ask for the header in case the ESP32 was already running

    last_summary = 0.0
    try:
        while True:
            raw = ser.readline()
            if not raw:
                continue
            line = raw.decode(errors="replace").strip()
            kind, _, rest = line.partition(",")

            if kind == "HDR":
                new_cols = rest.split(",")
                if not header_written:
                    columns = new_cols
                    data_w.writerow(["pc_time"] + columns)
                    header_written = True
                elif new_cols != columns:
                    print("[note] header changed (new firmware?) - start a new log to keep columns aligned")

            elif kind == "DATA":
                if not header_written:
                    data_w.writerow(["pc_time"] + columns)
                    header_written = True
                values = rest.split(",")
                data_w.writerow([now_iso()] + values)
                data_f.flush()
                row = dict(zip(columns, values))
                if time.time() - last_summary >= 1.0:
                    last_summary = time.time()
                    print(f"[{row.get('src', 'HW'):3s}] {row.get('state', '?'):4s}  "
                          f"T={fmt(row, 'temp_C', '6.1f')}C  "
                          f"I: ELoad={fmt(row, 'i1_A', '7.3f')} PSU={fmt(row, 'i2_A', '7.3f')} "
                          f"Cell={fmt(row, 'i3_A', '7.3f')} A  "
                          f"V=[{fmt(row, 'vbus1_V', '.2f')}, {fmt(row, 'vbus2_V', '.2f')}, {fmt(row, 'vbus3_V', '.2f')}]  "
                          f"Ah +{fmt(row, 'cell_chg_Ah', '.4f')}/-{fmt(row, 'cell_dis_Ah', '.4f')}")

            elif kind == "EVENT":
                values = rest.split(",")
                event_w.writerow([now_iso()] + values)
                event_f.flush()
                ev = dict(zip(EVENT_COLUMNS, values))
                print(f">>> [{ev.get('level')}] {ev.get('code')} {ev.get('action')} "
                      f"(value {ev.get('value')})")

            elif kind == "INFO":
                print("    " + rest.partition(",")[2])
            # anything else (ESP32 boot messages etc.) is ignored
    except KeyboardInterrupt:
        print("\nStopped.")
    except serial.SerialException as e:
        print(f"\nSerial port error: {e} (was the board unplugged?)")
    finally:
        stop.set()
        ser.close()
        data_f.close()
        event_f.close()
        print(f"Saved {data_path} and {event_path}")


if __name__ == "__main__":
    main()
