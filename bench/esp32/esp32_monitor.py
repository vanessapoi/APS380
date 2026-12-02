"""Listen-only monitor for the teammate ESP32 battery-monitor firmware.

Reads the USB serial line protocol documented in
firmware/esp32/teammate_original/SERIAL_PROTOCOL.md
(INFO / HDR / DATA / EVENT lines, 115200 8N1) and records what the PC
actually receives. It is a standalone diagnostic tool:

- It imports nothing from the SOC/SOP, Battery Bias, TORCS or BK8500 code.
- Received values are MEASURED-BY-ESP32 diagnostics only; nothing here feeds
  control, SOC/SOP or propulsion feedback.
- By default it transmits zero bytes. Optional commands are restricted to an
  allow-list; commands that change firmware state (SIM, RESET) additionally
  require --allow-state-commands.
- The port must be named explicitly and COM10 (BK8500 IT-E132) is refused.
"""
import argparse
import csv
import datetime as dt
import json
import math
import re
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BAUD = 115200
EXPECTED_PERIOD_S = 0.1  # SAMPLE_PERIOD_MS in firmware/esp32/APS380FW.ino (teammate original: 0.5)
GAP_FACTOR = 1.5         # a DATA interval above 1.5 x period counts as a gap
MAX_DURATION_S = 3600.0

# Column layouts of known firmware revisions (printHeader() in APS380FW.ino).
# Columns are mapped by HDR name; before an HDR line arrives, the layout is
# inferred from the DATA field count.
BASE_COLUMNS = ('t_ms', 'state', 'temp_C', 'rtd_ohm', 'rtd_fault',
                'i1_A', 'i2_A', 'i3_A', 'vbus1_V', 'vbus2_V', 'vbus3_V',
                'vest1_V', 'vest2_V', 'vest3_V', 'ina_mask', 'src')   # original revision
AH_COLUMNS = BASE_COLUMNS + ('cell_chg_Ah', 'cell_dis_Ah')           # revision with Ah counters
DEFAULT_COLUMNS = AH_COLUMNS                                          # firmware/esp32/APS380FW.ino
KNOWN_LAYOUTS = {len(BASE_COLUMNS): BASE_COLUMNS, len(AH_COLUMNS): AH_COLUMNS}
FLOAT_COLUMNS = ('temp_C', 'rtd_ohm', 'i1_A', 'i2_A', 'i3_A', 'vbus1_V', 'vbus2_V',
                 'vbus3_V', 'vest1_V', 'vest2_V', 'vest3_V', 'cell_chg_Ah', 'cell_dis_Ah')
INT_COLUMNS = ('t_ms', 'rtd_fault', 'ina_mask')
STATES = ('OK', 'WARN', 'CRIT')
SOURCES = ('HW', 'SIM')
EVENT_LEVELS = ('WARN', 'CRIT', 'INFO')
EVENT_ACTIONS = ('SET', 'CLEAR', 'RESET', 'STILL_ACTIVE')

# PROFILE (report) and PROFILE 5A / 6A / 10A (switch the alarm-limit profile) exist only in the APS380 bench build
# with selectable profiles (6A: bench build v2); older firmware answers 'Unknown command' / 'PROFILE: unknown'. The
# battery bench sends PROFILE 6A / 10A only for those profiles and verifies the reply (bench/battery/firmware_profile.py).
INFO_COMMANDS = ('HDR', 'STATUS', 'PROFILE')
STATE_COMMANDS = ('SIM ON', 'SIM OFF', 'SIM AUTO', 'RESET', 'PROFILE 5A', 'PROFILE 6A', 'PROFILE 10A')
REFUSED_PORTS = ('COM10',)


class ParseError(ValueError):
    pass


def normalize_command(text):
    return ' '.join(str(text).split()).upper()


def check_command(text, allow_state_commands):
    """Return the normalized command or raise ValueError."""
    command = normalize_command(text)
    if command in INFO_COMMANDS:
        return command
    if command in STATE_COMMANDS:
        if not allow_state_commands:
            raise ValueError(f"'{command}' changes firmware state; add --allow-state-commands")
        return command
    raise ValueError(f"'{command}' is not an allowed command "
                     f"(allowed: {', '.join(INFO_COMMANDS + STATE_COMMANDS)})")


def check_port(port):
    if not port or not str(port).strip():
        raise ValueError('An explicit --port is required; ports are never auto-selected')
    name = re.sub(r'^\\\\\.\\', '', str(port).strip()).upper()
    if name in REFUSED_PORTS:
        raise ValueError(f'{name} is reserved for the BK8500 and is refused by this monitor')
    return str(port).strip()


def _float(name, text):
    if text.strip().lower() == 'nan':
        return math.nan  # firmware convention for a missing value
    try:
        value = float(text)
    except ValueError:
        raise ParseError(f'{name}: not a number: {text!r}')
    if not math.isfinite(value):
        raise ParseError(f'{name}: non-finite value: {text!r}')
    return value


def _int(name, text):
    try:
        value = int(text)
    except ValueError:
        raise ParseError(f'{name}: not an integer: {text!r}')
    if value < 0:
        raise ParseError(f'{name}: negative value: {text!r}')
    return value


def parse_data(fields, columns=None):
    if columns is None:  # no HDR received yet: infer a known firmware layout
        columns = KNOWN_LAYOUTS.get(len(fields))
        if columns is None:
            raise ParseError(f'DATA has {len(fields)} fields and no HDR has been received '
                             f'(known layouts: {sorted(KNOWN_LAYOUTS)} fields)')
    if len(fields) != len(columns):
        raise ParseError(f'DATA has {len(fields)} fields, header has {len(columns)}')
    raw = dict(zip(columns, fields))
    missing = [c for c in BASE_COLUMNS if c not in raw]
    if missing:
        raise ParseError('Header lacks required columns: ' + ', '.join(missing))
    row = {}
    for name, text in raw.items():
        if name in INT_COLUMNS:
            row[name] = _int(name, text)
        elif name in FLOAT_COLUMNS:
            row[name] = _float(name, text)
        else:
            row[name] = text
    if row['state'] not in STATES:
        raise ParseError(f"state: unexpected value {row['state']!r}")
    if row['src'] not in SOURCES:
        raise ParseError(f"src: unexpected value {row['src']!r}")
    return row


def parse_event(fields):
    if len(fields) != 5:
        raise ParseError(f'EVENT has {len(fields)} fields, expected 5')
    t_text, level, code, action, value_text = fields
    if level not in EVENT_LEVELS:
        raise ParseError(f'EVENT level: unexpected value {level!r}')
    if not code or not re.fullmatch(r'[A-Z0-9_]+', code):
        raise ParseError(f'EVENT code: unexpected value {code!r}')
    if action not in EVENT_ACTIONS:
        raise ParseError(f'EVENT action: unexpected value {action!r}')
    return {'t_ms': _int('t_ms', t_text), 'level': level, 'code': code,
            'action': action, 'value': _float('value', value_text)}


def parse_line(line, columns=None):
    """Classify one received line. Returns (kind, payload).

    kind is 'INFO', 'HDR', 'DATA', 'EVENT', 'EMPTY' or 'OTHER' (boot text and
    anything else the protocol says to ignore). Malformed protocol lines raise
    ParseError.
    """
    text = line.strip('\r\n').strip()
    if not text:
        return 'EMPTY', None
    kind, _, rest = text.partition(',')
    if kind == 'INFO':
        t_text, _, message = rest.partition(',')
        return 'INFO', {'t_ms': _int('t_ms', t_text), 'message': message}
    if kind == 'HDR':
        names = tuple(rest.split(','))
        if len(names) != len(set(names)) or not all(names):
            raise ParseError('HDR has empty or duplicate column names')
        return 'HDR', names
    if kind == 'DATA':
        return 'DATA', parse_data(rest.split(','), columns)
    if kind == 'EVENT':
        return 'EVENT', parse_event(rest.split(','))
    return 'OTHER', text


class MonitorState:
    """Pure bookkeeping for received lines; performs no I/O."""

    def __init__(self, period_s=EXPECTED_PERIOD_S):
        self.period_s = period_s
        self.columns = None  # set by the first HDR line; inferred per DATA row until then
        self.header_seen = False
        self.header_changes = 0
        self.counts = {k: 0 for k in ('INFO', 'HDR', 'DATA', 'EVENT', 'OTHER', 'EMPTY', 'MALFORMED')}
        self.errors = []
        self.info_messages = []
        self.rows = []
        self.events = []
        self.missing_counts = {c: 0 for c in FLOAT_COLUMNS}
        self.state_counts = {s: 0 for s in STATES}
        self.source_counts = {s: 0 for s in SOURCES}
        self.reboots = 0
        self.t_ms_gaps = []
        self.t_ms_intervals = []
        self.host_intervals = []
        self.last_t_ms = None
        self.last_host_s = None
        self.alarms = {}

    def feed(self, line, host_s, wall_iso=''):
        try:
            kind, payload = parse_line(line, self.columns)
        except ParseError as exc:
            self.counts['MALFORMED'] += 1
            if len(self.errors) < 200:
                self.errors.append({'host_s': host_s, 'error': str(exc), 'line': line.strip()[:200]})
            return 'MALFORMED', None
        self.counts[kind] += 1
        if kind == 'HDR':
            if self.header_seen and payload != self.columns:
                self.header_changes += 1
            self.columns, self.header_seen = payload, True
        elif kind == 'INFO':
            if len(self.info_messages) < 500:
                self.info_messages.append({'host_s': host_s, **payload})
        elif kind == 'DATA':
            self._data(payload, host_s, wall_iso)
        elif kind == 'EVENT':
            self._event(payload, host_s, wall_iso)
        return kind, payload

    def _data(self, row, host_s, wall_iso):
        t = row['t_ms']
        if self.last_t_ms is not None:
            if t < self.last_t_ms:
                self.reboots += 1  # millis() restarted: ESP32 reset or power cycle
            else:
                interval = (t - self.last_t_ms) / 1000
                self.t_ms_intervals.append(interval)
                if interval > GAP_FACTOR * self.period_s:
                    self.t_ms_gaps.append({'after_t_ms': self.last_t_ms, 't_ms': t,
                                           'interval_s': round(interval, 3)})
        if self.last_host_s is not None:
            self.host_intervals.append(host_s - self.last_host_s)
        self.last_t_ms, self.last_host_s = t, host_s
        for name in FLOAT_COLUMNS:
            if name in row and math.isnan(row[name]):
                self.missing_counts[name] += 1
        self.state_counts[row['state']] += 1
        self.source_counts[row['src']] += 1
        self.rows.append({'host_s': host_s, 'wall': wall_iso, **row})

    def _event(self, event, host_s, wall_iso):
        self.events.append({'host_s': host_s, 'wall': wall_iso, **event})
        code = event['code']
        if event['action'] in ('SET', 'STILL_ACTIVE'):
            self.alarms[code] = event['level']
        elif event['action'] in ('CLEAR', 'RESET'):
            self.alarms.pop(code, None)

    def latest(self):
        return self.rows[-1] if self.rows else None

    def summary(self):
        def stats(values):
            if not values:
                return None
            ordered = sorted(values)
            p95 = ordered[min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1)]
            return {'n': len(values), 'min_s': round(ordered[0], 4),
                    'mean_s': round(sum(values) / len(values), 4),
                    'p95_s': round(p95, 4), 'max_s': round(ordered[-1], 4)}
        data_n = self.counts['DATA']
        return {
            'line_counts': dict(self.counts),
            'header_seen': self.header_seen,
            'columns': list(self.columns) if self.columns else 'no HDR received; layout inferred from field count',
            'header_changes': self.header_changes,
            'expected_period_s': self.period_s,
            'esp32_t_ms_interval': stats(self.t_ms_intervals),
            'host_receipt_interval': stats(self.host_intervals),
            't_ms_gaps': self.t_ms_gaps[:100],
            't_ms_gap_count': len(self.t_ms_gaps),
            'reboots_detected': self.reboots,
            'missing_value_counts': {k: v for k, v in self.missing_counts.items() if v},
            'all_missing_columns': [k for k, v in self.missing_counts.items() if data_n and v == data_n],
            'state_counts': self.state_counts,
            'source_counts': self.source_counts,
            'active_alarms_at_end': dict(sorted(self.alarms.items())),
            'event_codes_seen': sorted({e['code'] for e in self.events}),
            'parse_errors': self.errors[:50],
            'notes': [
                'Values are ESP32 diagnostics only; not qualified for SOC/SOP or control.',
                'vbus*_V reads about 0 V on a low-side wired rig; vest*_V are test-rig estimates.',
                't_ms is ESP32 time since boot; host_s/wall are PC receipt times.',
            ],
        }


def format_status(state, elapsed_s):
    row = state.latest()

    def f(key, spec):
        if not row or key not in row or not isinstance(row[key], float) or math.isnan(row[key]):
            return 'nan'
        return format(row[key], spec)
    if not row:
        return f'[{elapsed_s:6.1f}s] waiting for DATA (lines: {sum(state.counts.values())})'
    alarms = ','.join(sorted(state.alarms)) or '-'
    return (f"[{elapsed_s:6.1f}s] {row['src']} {row['state']:4s} t_ms={row['t_ms']} "
            f"T={f('temp_C', '.2f')}C I=[{f('i1_A', '.4f')},{f('i2_A', '.4f')},{f('i3_A', '.4f')}]A "
            f"V=[{f('vbus1_V', '.3f')},{f('vbus2_V', '.3f')},{f('vbus3_V', '.3f')}]V "
            f"DATA={state.counts['DATA']} EVENT={state.counts['EVENT']} BAD={state.counts['MALFORMED']} "
            f"alarms={alarms}")


def write_outputs(state, out_dir, meta):
    out_dir.mkdir(parents=True, exist_ok=True)
    names = list(state.columns or DEFAULT_COLUMNS)
    for row in state.rows:  # keep any extra columns seen in the data
        names += [k for k in row if k not in names and k not in ('host_s', 'wall')]
    columns = ['host_s', 'wall'] + names
    with open(out_dir / 'data.csv', 'w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(state.rows)
    with open(out_dir / 'events.csv', 'w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=['host_s', 'wall', 't_ms', 'level', 'code', 'action', 'value'])
        writer.writeheader()
        writer.writerows(state.events)
    summary = {'session': meta, **state.summary()}
    (out_dir / 'summary.json').write_text(json.dumps(summary, indent=2, default=str), encoding='utf-8')
    return summary


def add_common_args(parser):
    parser.add_argument('--port', required=True, help='ESP32 serial port, e.g. COM11 (COM10 is refused)')
    parser.add_argument('--duration', type=float, default=60.0, help='Seconds to listen (default 60)')
    parser.add_argument('--send', action='append', default=[],
                        help='Command to send once after opening (HDR, STATUS; SIM ON/OFF/AUTO and RESET '
                             'need --allow-state-commands). Repeatable. Default: send nothing.')
    parser.add_argument('--send-at-end', action='append', default=[],
                        help='Command to send just before closing, same allow-list. Repeatable.')
    parser.add_argument('--allow-state-commands', action='store_true',
                        help='Permit SIM ON/OFF/AUTO and RESET (firmware RAM state only)')
    parser.add_argument('--output-dir', type=Path,
                        help='Default: .local/esp32-sessions/<timestamp>/ under the repository root')
    parser.add_argument('--period-s', type=float, default=EXPECTED_PERIOD_S,
                        help='Expected DATA period for gap detection (0.1 = APS380 firmware, 0.5 = original)')
    return parser


def validate_args(parser, args):
    try:
        args.port = check_port(args.port)
        args.send = [check_command(c, args.allow_state_commands) for c in args.send]
        args.send_at_end = [check_command(c, args.allow_state_commands) for c in args.send_at_end]
    except ValueError as exc:
        parser.error(str(exc))
    if not 0 < args.duration <= MAX_DURATION_S or not math.isfinite(args.duration):
        parser.error(f'--duration must be in (0, {MAX_DURATION_S:.0f}] seconds')
    if not (math.isfinite(args.period_s) and 0.01 <= args.period_s <= 5):
        parser.error('--period-s must be in [0.01, 5] seconds')
    return args


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    add_common_args(parser)
    return validate_args(parser, parser.parse_args(argv))


def open_link(port):
    """Open the ESP32 port with DTR/RTS off so the board is not reset."""
    import serial  # pyserial; imported here so tests never need a port
    link = serial.Serial()
    link.port, link.baudrate, link.timeout = port, BAUD, 0.2
    link.dtr = False
    link.rts = False
    link.open()
    return link


def serial_errors():
    try:
        import serial
        return (serial.SerialException, OSError)
    except ImportError:
        return (OSError,)


class Session:
    """One recording session shared by the terminal monitor and the plot window.

    read_loop() may run in a worker thread; readers of `state` must hold `lock`.
    raw.log is written line by line so it survives an abnormal exit.

    until_stopped=True (the battery bench): args.duration is ignored and the session reads until
    stop_event is set by its owner or the serial link fails. The standalone monitor keeps its
    bounded --duration. clock is only used for the elapsed time (tests); sample timestamps
    (host_s) always use time.perf_counter, the clock of the battery bench.
    """

    def __init__(self, args, link_factory=open_link, log=print, until_stopped=False, clock=time.perf_counter):
        stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
        self.args = args
        self.until_stopped, self.clock = bool(until_stopped), clock
        self.out_dir = Path(args.output_dir) if args.output_dir else ROOT / '.local' / 'esp32-sessions' / stamp
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.link_factory, self.log = link_factory, log
        self.state = MonitorState(getattr(args, 'period_s', EXPECTED_PERIOD_S))
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.sent = []
        self.start = self.clock()
        self.meta = {'port': args.port, 'baud': BAUD,
                     'duration_s': None if self.until_stopped else args.duration,
                     'until_stopped': self.until_stopped,
                     'started': dt.datetime.now().isoformat(timespec='milliseconds'),
                     'listen_only': not (args.send or args.send_at_end),
                     'dtr': False, 'rts': False, 'sent_commands': self.sent, 'stop_reason': None}

    def elapsed(self):
        return self.clock() - self.start

    def _send(self, link, command):
        link.write((command + '\n').encode('ascii'))
        link.flush()
        self.sent.append({'host_s': round(time.perf_counter(), 6), 'command': command})
        self.log(f'>>> sent {command}')

    def read_loop(self, on_line=None, on_tick=None):
        link = None
        self.start = self.clock()
        with open(self.out_dir / 'raw.log', 'w', encoding='utf-8', newline='', buffering=1) as raw:
            try:
                link = self.link_factory(self.args.port)
                self.log(f'Opened {self.args.port} at {BAUD} baud (DTR/RTS off). Output: {self.out_dir}')
                self.log('Listen-only: no bytes will be sent.' if self.meta['listen_only'] else
                         'Commands to send: ' + ', '.join(self.args.send + self.args.send_at_end))
                for command in self.args.send:
                    self._send(link, command)
                while True:
                    if self.stop_event.is_set():
                        self.meta['stop_reason'] = self.meta['stop_reason'] or 'operator_stop'
                        break
                    if not self.until_stopped and self.elapsed() >= self.args.duration:
                        self.meta['stop_reason'] = 'duration_elapsed'
                        break
                    data = link.readline()
                    host_s = time.perf_counter()
                    if data:
                        text = data.decode('ascii', errors='replace')
                        wall = dt.datetime.now().isoformat(timespec='milliseconds')
                        raw.write(f'{host_s:.6f}\t{wall}\t{text.rstrip(chr(13) + chr(10))}\n')
                        with self.lock:
                            kind, payload = self.state.feed(text, round(host_s, 6), wall)
                        if on_line:
                            on_line(kind, payload, text)
                    if on_tick:
                        on_tick(host_s - self.start)
                for command in self.args.send_at_end:
                    self._send(link, command)
            except serial_errors() as exc:
                self.meta['stop_reason'] = f'serial_error: {exc}'
                self.log(f'Serial error: {exc}')
            finally:
                if link is not None and getattr(link, 'is_open', False):
                    link.close()

    def finish(self):
        self.meta['ended'] = dt.datetime.now().isoformat(timespec='milliseconds')
        self.meta['elapsed_s'] = round(self.elapsed(), 3)
        with self.lock:
            return write_outputs(self.state, self.out_dir, self.meta)

    def succeeded(self):
        return self.meta['stop_reason'] in ('duration_elapsed', 'operator_interrupt', 'operator_stop')


def run(args, link_factory=open_link):
    session = Session(args, link_factory)
    last_print = [0.0]

    def on_line(kind, payload, text):
        if kind == 'EVENT':
            print(f">>> EVENT {payload['level']} {payload['code']} {payload['action']} value={payload['value']}")
        elif kind == 'MALFORMED':
            print(f'!!! malformed line: {text.strip()[:120]}')

    def on_tick(elapsed_s):
        if elapsed_s - last_print[0] >= 1.0:
            last_print[0] = elapsed_s
            with session.lock:
                print(format_status(session.state, elapsed_s))

    try:
        session.read_loop(on_line, on_tick)
    except KeyboardInterrupt:
        session.meta['stop_reason'] = 'operator_interrupt'
    summary = session.finish()
    print(json.dumps({k: summary[k] for k in ('line_counts', 'esp32_t_ms_interval', 't_ms_gap_count',
                                              'reboots_detected', 'state_counts', 'source_counts',
                                              'active_alarms_at_end', 'all_missing_columns')}, indent=2))
    print(f'Saved raw.log, data.csv, events.csv and summary.json in {session.out_dir}')
    return 0 if session.succeeded() else 1


def main(argv=None):
    return run(parse_args(argv))


if __name__ == '__main__':
    sys.exit(main())
