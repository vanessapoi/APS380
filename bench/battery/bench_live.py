"""Live data layer for a battery-bench dashboard: follows the bench's logs, read only.

A separate process (the future GUI, or this module's console view) builds one consistent state
from the three files the bench already writes and flushes line by line:

    esp32/raw.log             '<host s>\\t<wall>\\t<protocol line>'   ESP32 at 10 Hz (hardware runs only)
    control.jsonl             bench cycles (10 Hz), e-load commands (20 Hz) and events
    telemetry/received.jsonl  TORCS samples (50 Hz) incl. SOC, SOP and propulsion limiter fields

It never opens a serial port, an instrument or a UDP socket, and never writes to the run folder.
Each poll opens a file, reads at most a bounded number of new bytes and closes it again, so a slow
reader cannot block or slow the bench (the bench never waits for readers).

Robustness:
  - partial last lines are kept until their newline arrives (a JSON line is parsed only when complete)
  - a truncated or replaced file is detected (size and head fingerprint) and read again from the start
  - files that do not exist yet are retried; a newer run folder can be followed automatically
  - every buffer is bounded (deque maxlen); the first attach to a long run skips old history

Every value in a snapshot is a "reading": value, unit, kind, source, timestamp, age and stale flag.
    kind: measured (ESP32, hardware) | mock (MockBench stand-in for the ESP32) | commanded (bench
          requests and setpoints) | simulated (TORCS vehicle model) | computed (arithmetic on the
          above) | estimate (SOC, SOP, propulsion fraction) | not_available
Values that are not recorded (temperature while the RTD is disabled, PSU readback, gear, and the BK8500
readback unless the run enabled --eload-readback-hz) stay NOT AVAILABLE; nothing is filled in, and a
commanded setpoint is never shown in place of a reading. Run energy totals (EnergyTotals) and the vehicle drive
state (classify_drive; direction only INFERRED) are derived from records that are already logged. Timestamps are the bench PC's perf_counter, so ages are
only meaningful when this process runs on the same PC as the bench.
"""
import argparse
import collections
import json
import math
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for extra in (HERE, HERE.parent / 'esp32'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from analyze_bench_run import SETTINGS as ANALYSIS_SETTINGS, as_of  # noqa: E402  P0-3 alignment rules
import eload_readback                                               # noqa: E402  BK8500 vs CH1 pairing rules
from esp32_monitor import ParseError, parse_line                    # noqa: E402  ESP32 protocol parser
import soc_continuity                                               # noqa: E402  run start times

NOT_AVAILABLE = 'NOT AVAILABLE'
CLOCK_TOLERANCE_S = 1.0   # a timestamp further in the future than this comes from another clock (reboot, other PC)
KINDS = ('measured', 'mock', 'commanded', 'simulated', 'computed', 'estimate', 'not_available')
DEFAULT_ROOT = HERE.parents[1] / '.local' / 'battery-bench'
CONNECTED_STATES = ('STARTING', 'RUNNING', 'SAFE_HOLD')


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def reading(value, unit, kind, source, host_s=None, now=None, stale_after=None, note=None):
    """One displayable value with its provenance. Missing or non-finite numbers become NOT AVAILABLE."""
    age = (now - host_s) if (host_s is not None and now is not None) else None
    # A negative age beyond the tolerance means the log was written on another clock (e.g. before a reboot):
    # such a value is never shown as fresh.
    stale = bool(age is not None and stale_after is not None and (age > stale_after or age < -CLOCK_TOLERANCE_S))
    available = isinstance(value, str) or isinstance(value, bool) or _finite(value)
    if value is None or not available:
        return {'value': None, 'display': NOT_AVAILABLE, 'unit': unit, 'kind': 'not_available', 'source': source,
                'host_s': host_s, 'age_s': age, 'stale': stale, 'note': note}
    return {'value': value, 'display': value if isinstance(value, str) else None, 'unit': unit, 'kind': kind,
            'source': source, 'host_s': host_s, 'age_s': age, 'stale': stale, 'note': note}


def unavailable(unit, note, source='none'):
    return reading(None, unit, 'not_available', source, note=note)


# ------------------------------------------------------------------------------------------- file tail

class LineTail:
    """Incremental, read-only line reader for a file another process appends to.

    Returns only complete lines. Detects truncation (size below the read offset) and replacement
    (the first bytes changed) and then starts again from the top; the caller is told via `reset`.
    """

    FINGERPRINT = 256

    def __init__(self, path, max_read_bytes=2_000_000, max_line_bytes=1_000_000, backfill_bytes=None):
        self.path = Path(path)
        self.max_read_bytes, self.max_line_bytes, self.backfill_bytes = max_read_bytes, max_line_bytes, backfill_bytes
        self.offset = 0
        self.pending = b''
        self.fingerprint = None
        self.skip_partial = False
        self.stats = {'bytes_read': 0, 'lines': 0, 'restarts': 0, 'oversized_lines': 0, 'skipped_bytes': 0,
                      'behind_bytes': 0,
                      'present': False}

    def _restart(self):
        self.offset, self.pending, self.fingerprint, self.skip_partial = 0, b'', None, False
        self.stats['skipped_bytes'] = 0      # the whole new file is read from its first byte
        self.stats['restarts'] += 1

    def read_lines(self):
        """(lines, reset): new complete lines, and whether the file was restarted since the last call."""
        try:
            size = self.path.stat().st_size
            fh = open(self.path, 'rb')
        except OSError:                  # not created yet, or deleted / being replaced: try again later
            self.stats['present'] = False
            return [], False
        reset = False
        with fh:
            self.stats['present'] = True
            head = fh.read(self.FINGERPRINT)
            if self.fingerprint is not None and (size < self.offset or not head.startswith(self.fingerprint)):
                self._restart()
                reset = True
            if self.fingerprint is None or len(head) > len(self.fingerprint):
                self.fingerprint = head
            if self.offset == 0 and not reset and self.backfill_bytes and size > self.backfill_bytes \
                    and self.stats['bytes_read'] == 0:
                self.offset = size - self.backfill_bytes           # first attach to a long run: recent part only
                self.stats['skipped_bytes'] = self.offset
                self.skip_partial = True
            fh.seek(self.offset)
            data = fh.read(self.max_read_bytes)
        self.offset += len(data)
        self.stats['behind_bytes'] = max(0, size - self.offset)   # > 0 while catching up with a long log
        self.stats['bytes_read'] += len(data)
        pieces = (self.pending + data).split(b'\n')
        self.pending = pieces.pop()
        if self.skip_partial and pieces:
            pieces.pop(0)                 # the line cut by the backfill start, or an oversized line's tail
            self.skip_partial = False
        if len(self.pending) > self.max_line_bytes:
            self.pending, self.skip_partial = b'', True
            self.stats['oversized_lines'] += 1
        lines = [p.decode('utf-8', errors='replace').rstrip('\r') for p in pieces]
        self.stats['lines'] += len(lines)
        return lines, reset


# -------------------------------------------------------------------------------------------- the state

TELEMETRY_FIELDS = ('received_qpc_s', 'time_s', 'speed_mps', 'longitudinal_mps', 'throttle', 'brake', 'motor_power_W',
                    'motor_torque_Nm', 'motor_radps', 'pack_power_W', 'pack_voltage_V', 'pack_current_A', 'soc',
                    'charge_Wh', 'discharge_Wh',
                    'cell_current_unclamped_A', 'cell_current_command_A', 'measured_soc', 'measured_soc_age_s',
                    'sop_max_discharge_W', 'sop_max_discharge_A', 'sop_voltage_constraint_A',
                    'sop_soc_budget_constraint_A', 'sop_ocv_candidate_V', 'sop_model_valid', 'sop_reason',
                    'vehicle_limit_requested_fraction', 'vehicle_limit_applied_fraction', 'vehicle_limit_state',
                    'vehicle_limit_error', 'demand_gain', 'bench_state', 'session_id', 'sequence', 'continuity_break',
                    # unified battery SOC (--unified-soc): what the simulator reports it used, and the source
                    'vehicle_limit_battery_soc', 'vehicle_limit_cell_soc_mode', 'vehicle_limit_soc_sent',
                    'battery_state_source',
                    # literature-based temperature SOP candidate (mock/simulation only; absent otherwise)
                    'sop_temperature_model', 'sop_temperature_label', 'sop_temperature_input_C',
                    'sop_temperature_status', 'sop_temperature_k', 'sop_r_cell_ohm', 'sop_r_fixed_ohm',
                    'sop_r_effective_ohm', 'sop_temperature_range_C', 'sop_binding',
                    # measured-voltage guard, SOP current basis and charge-side SOP (6A/10A or mock options)
                    'sop_measured_guard_A', 'sop_current_basis', 'charge_sop_max_charge_A', 'charge_sop_binding',
                    'vehicle_charge_requested_fraction', 'vehicle_charge_applied_fraction',
                    # temperature SOP source / mode, and the logged-only shadow evaluation (--temperature-sop-shadow)
                    'sop_temperature_source', 'sop_temperature_mode', 'sop_temperature_shadow_status',
                    'sop_temperature_shadow_input_C', 'sop_temperature_shadow_k',
                    'sop_temperature_shadow_r_effective_ohm', 'sop_temperature_shadow_max_discharge_A',
                    'sop_temperature_shadow_vehicle_fraction', 'sop_temperature_shadow_source',
                    # cold / hot current derating of the temperature SOP
                    'sop_temperature_derate', 'sop_temperature_cap_A', 'sop_temperature_k_held',
                    'sop_temperature_operating_range_C')


class EnergyTotals:
    """Run energy totals, integrated once per record in file order (the bounded buffers cannot give them).

    Simulated pack (TORCS): `charge_Wh` / `discharge_Wh` are the native cumulative counters of energy
    into / out of the simulated pack (pack power < 0 / > 0, auxiliary load included), integrated every
    2 ms physics step. They only grow within a TORCS session and start again at 0 in a new one, and
    energy is already counted before the first logged sample. A run total is therefore last - first
    observed value per session, summed over sessions; a decrease inside a session (counter reset)
    closes the segment and starts a new one. Lost telemetry packets lose no energy: the next counter
    includes it.

    Physical cell (bench log, ESP32 values at 10 Hz): the cell power V x I (charging positive) is
    integrated from one cycle to the next (sample and hold). A step is skipped, and counted as a gap,
    when the samples are more than CELL_MAX_GAP_S apart or a voltage or current is missing or outside
    CELL_V_RANGE. Currents below CELL_MIN_A count as zero (ESP32 offsets are 1-2 LSB of 8 mA).
    """

    CELL_MAX_GAP_S = 0.5
    CELL_V_RANGE = (2.5, 4.5)
    CELL_MIN_A = 0.02

    def __init__(self):
        self.reset_pack()
        self.reset_cell()

    def reset_pack(self):
        self.sessions = {}                 # session id -> [first charge, first discharge, last charge, last discharge]
        self.closed = [0.0, 0.0]           # regen / discharge of segments closed by a counter reset
        self.counter_resets = self.pack_samples = self.pack_invalid = 0

    def reset_cell(self):
        self.cell = [0.0, 0.0]             # charge / discharge Wh
        self.previous = None               # (host_s, power_W) of the last valid sample
        self.integrated_s = self.gap_s = 0.0
        self.gaps = self.cell_samples = self.cell_invalid = 0

    def on_telemetry(self, row):
        charge, discharge = row.get('charge_Wh'), row.get('discharge_Wh')
        if not (_finite(charge) and _finite(discharge)):
            self.pack_invalid += 1
            return
        self.pack_samples += 1
        seg = self.sessions.get(row.get('session_id'))
        if seg is None:
            self.sessions[row.get('session_id')] = [charge, discharge, charge, discharge]
            return
        if charge < seg[2] - 1e-9 or discharge < seg[3] - 1e-9:
            self.closed[0] += seg[2] - seg[0]
            self.closed[1] += seg[3] - seg[1]
            seg[:] = [charge, discharge, charge, discharge]
            self.counter_resets += 1
            return
        seg[2], seg[3] = charge, discharge

    def on_cycle(self, record):
        host, v, i = record.get('host_s'), record.get('v_cell'), record.get('i_cell')
        valid = _finite(v) and _finite(i) and self.CELL_V_RANGE[0] <= v <= self.CELL_V_RANGE[1]
        if not valid:
            self.cell_invalid += 1
        if self.previous is not None and valid:
            dt = host - self.previous[0]
            if 0 < dt <= self.CELL_MAX_GAP_S:
                p = self.previous[1]
                self.cell[0 if p > 0 else 1] += abs(p) * dt / 3600.0
                self.integrated_s += dt
            elif dt > self.CELL_MAX_GAP_S:
                self.gap_s += dt
                self.gaps += 1
        elif self.previous is not None and not valid:
            self.gaps += 1
        if valid:
            self.cell_samples += 1
            self.previous = (host, v * i if abs(i) >= self.CELL_MIN_A else 0.0)
        else:
            self.previous = None

    def pack_totals(self):
        if not self.sessions:
            return None, None
        regen = self.closed[0] + sum(s[2] - s[0] for s in self.sessions.values())
        discharge = self.closed[1] + sum(s[3] - s[1] for s in self.sessions.values())
        return regen, discharge

    def cell_totals(self):
        return (None, None) if self.cell_samples == 0 else tuple(self.cell)


DRIVE_POWER_W = 50.0         # |motor power| below this is COAST (same threshold as the in-game HUD)
DIRECTION_MIN_MPS = 0.3      # below this the direction of travel is not inferred


def infer_direction(row):
    """'D' or 'R' from the motion, or None. There is no gear telemetry: in reverse the gearbox ratio is
    negative, so motor speed and longitudinal speed have opposite signs (rolling back in D: both negative)."""
    v, w = (row or {}).get('longitudinal_mps'), (row or {}).get('motor_radps')
    if not (_finite(v) and _finite(w)) or abs(v) < DIRECTION_MIN_MPS or abs(w) < 1.0:
        return None
    return 'D' if (v > 0) == (w > 0) else 'R'


def classify_drive(row, unvalidated=None):
    """(state, regen_source, detail) from one TORCS sample; state is DRIVE, REGEN or COAST, or None.

    REGEN is split using the motor torque and the vehicle profile, never the brake pedal alone:
      LIFT-OFF                  brake not pressed, or the profile has no brake regeneration, or reverse
      BRAKE-BLENDED             brake pressed with the accelerator at/above the neutral point (no lift-off
                                is possible), in a profile with brake regeneration
      LIFT-OFF + BRAKE-BLENDED  brake pressed and the regenerative torque exceeds what lift-off alone gives
      UNKNOWN                   the profile or a needed field is missing
    """
    p = (row or {}).get('motor_power_W')
    if not _finite(p):
        return None, None, 'no motor power in the TORCS sample'
    if p > DRIVE_POWER_W:
        return 'DRIVE', None, 'motor delivers power (TORCS model)'
    if p >= -DRIVE_POWER_W:
        return 'COAST', None, f'|motor power| below {DRIVE_POWER_W:g} W'
    brake, throttle = row.get('brake'), row.get('throttle')
    torque, omega, v = row.get('motor_torque_Nm'), row.get('motor_radps'), row.get('longitudinal_mps')
    u = unvalidated or {}
    needed = (u.get('neutral_pedal', .05), u.get('lift_off_torque_Nm'), u.get('max_regen_shaft_power_W'))
    if not all(_finite(x) for x in (brake, throttle, torque, omega, v) + needed):
        return 'REGEN', 'UNKNOWN', 'vehicle profile or sample fields missing'
    neutral, lift_torque, regen_power = needed
    if brake <= 0.05:
        return 'REGEN', 'LIFT-OFF', 'accelerator released, no brake'
    if not (_finite(u.get('brake_regen_max_torque_Nm')) and u['brake_regen_max_torque_Nm'] > 0):
        return 'REGEN', 'LIFT-OFF', 'this vehicle profile has no brake-pedal regeneration'
    if infer_direction(row) == 'R':
        return 'REGEN', 'LIFT-OFF', 'reverse (inferred): the brake pedal is friction only'
    lift = 0.0
    if throttle <= neutral:
        lift = (min(lift_torque, regen_power / max(abs(omega), 1.0)) * min(abs(v) / 2.0, 1.0)
                * max(0.0, 1.0 - throttle / neutral))
    if lift <= 1e-6:
        return 'REGEN', 'BRAKE-BLENDED', 'brake pressed, no lift-off possible: regeneration replaces rear friction'
    if abs(torque) > lift + max(1.0, 0.02 * lift):
        return 'REGEN', 'LIFT-OFF + BRAKE-BLENDED', f'motor torque above the {lift:.0f} Nm lift-off share'
    return 'REGEN', 'LIFT-OFF', 'brake pressed but no extra regeneration (lift-off at its limit or no room)'


class Buffers:
    """Bounded history of one run. Sizes are per stream; old entries drop off the left."""

    def __init__(self, esp32=6000, cycles=6000, commands=12000, telemetry=6000, events=500, readbacks=6000):
        self.esp32 = collections.deque(maxlen=esp32)          # 10 Hz -> 10 min
        self.cycles = collections.deque(maxlen=cycles)        # 10 Hz -> 10 min
        self.commands = collections.deque(maxlen=commands)    # 20 Hz -> 10 min
        self.telemetry = collections.deque(maxlen=telemetry)  # 50 Hz -> 2 min (only selected fields are kept)
        self.events = collections.deque(maxlen=events)        # bench events, ESP32 events, layer notices
        self.readbacks = collections.deque(maxlen=readbacks)  # optional BK8500 readback (<= 10 Hz) -> >= 10 min

    def sizes(self):
        return {k: len(getattr(self, k)) for k in ('esp32', 'cycles', 'commands', 'telemetry', 'events', 'readbacks')}


class BenchLive:
    """Follow one bench run folder, or the newest run under a root folder, and expose its live state."""

    def __init__(self, run_dir=None, root=None, clock=time.perf_counter, backfill_bytes=4_000_000,
                 max_read_bytes=2_000_000, buffer_sizes=None):
        if (run_dir is None) == (root is None):
            raise ValueError('give exactly one of run_dir or root')
        self.root = Path(root) if root is not None else None
        self.clock = clock
        self.backfill_bytes, self.max_read_bytes = backfill_bytes, max_read_bytes
        self.buffer_sizes = buffer_sizes or {}
        self.run_changes = 0
        self.run_dir = None
        self.listeners = []          # objects with on_control / on_telemetry / on_reset (e.g. Page 2 metrics)
        self._open(Path(run_dir) if run_dir is not None else self._newest_run())

    def add_listener(self, listener):
        """Register an object that receives every control record and TORCS sample once, in file order.

        It must provide on_control(record), on_telemetry(row) and on_reset(reason), where reason is 'run',
        'esp32', 'control' or 'telemetry'. Register it before the first poll(). Listeners run on the
        polling thread; they must not block.
        """
        self.listeners.append(listener)
        listener.on_reset('run')

    # ---- run selection
    def _newest_run(self):
        if self.root is None or not self.root.is_dir():
            return None
        runs = [p for p in self.root.iterdir() if p.is_dir() and ((p / 'config.json').exists()
                                                                   or (p / 'control.jsonl').exists())]
        if not runs:
            return None

        def started(p):
            wall, _basis = soc_continuity.run_start_wall(p)
            return (wall.timestamp() if wall is not None else p.stat().st_mtime, p.name)
        return max(runs, key=started)

    def _open(self, run_dir):
        if self.run_dir is not None:
            self.run_changes += 1
        self.run_dir = run_dir
        self.config = None
        self.vehicle_profile = None       # telemetry/vehicle_profile.json, written by the TORCS receiver
        self.energy = EnergyTotals()
        self.buf = Buffers(**self.buffer_sizes)
        tails = {} if run_dir is None else {
            'esp32': run_dir / 'esp32' / 'raw.log', 'control': run_dir / 'control.jsonl',
            'telemetry': run_dir / 'telemetry' / 'received.jsonl'}
        self.tails = {k: LineTail(p, self.max_read_bytes, backfill_bytes=self.backfill_bytes) for k, p in tails.items()}
        self.columns = None
        self.invalid = collections.Counter()
        self.esp32_alarms = {}            # active firmware EVENT codes (SET without CLEAR)
        self.receiver_state = None
        self.markers = {}                 # last ARMED/CELL_CONNECTED/RUNNING/SAFE_HOLD/OFF/... event
        self.readback_disabled = None     # ELOAD_READBACK_DISABLED record, if the bench stopped the readback
        self.soc_final = self.soc_final_unavailable = self.last_ocv_check = None
        for listener in self.listeners:
            listener.on_reset('run')
        if run_dir is not None:
            self.buf.events.append({'host_s': None, 'source': 'live_layer', 'event': 'RUN_OPENED',
                                    'detail': str(run_dir)})

    def _load_config(self):
        if self.config is None and self.run_dir is not None:
            try:
                self.config = json.loads((self.run_dir / 'config.json').read_text(encoding='utf-8'))
            except (OSError, ValueError):
                self.config = None        # not written yet, or being written: retry next poll
        if self.vehicle_profile is None and self.run_dir is not None:
            try:
                profile = json.loads((self.run_dir / 'telemetry' / 'vehicle_profile.json').read_text(encoding='utf-8'))
                self.vehicle_profile = profile if isinstance(profile, dict) else None
            except (OSError, ValueError):
                self.vehicle_profile = None

    # ---- polling
    def poll(self):
        """Read whatever is new in the three files. Cheap and bounded; call it from a timer or thread."""
        if self.root is not None:
            newest = self._newest_run()
            if newest is not None and newest != self.run_dir:
                self._open(newest)
                self.buf.events.append({'host_s': None, 'source': 'live_layer', 'event': 'RUN_CHANGED',
                                        'detail': newest.name})
        self._load_config()
        counts = {}
        for name, tail in self.tails.items():
            lines, reset = tail.read_lines()
            if reset:
                self._reset_stream(name)
            for line in lines:
                getattr(self, '_feed_' + name)(line)
            counts[name] = len(lines)
        return counts

    def _reset_stream(self, name):
        self.buf.events.append({'host_s': None, 'source': 'live_layer', 'event': 'FILE_RESTARTED', 'detail': name})
        for listener in self.listeners:
            listener.on_reset(name)
        if name == 'esp32':
            self.buf.esp32.clear()
            self.columns, self.esp32_alarms = None, {}
        elif name == 'control':
            self.buf.cycles.clear()
            self.buf.commands.clear()
            self.buf.readbacks.clear()
            self.readback_disabled = None
            self.energy.reset_cell()
            self.markers, self.soc_final, self.soc_final_unavailable, self.last_ocv_check = {}, None, None, None
        else:
            self.buf.telemetry.clear()
            self.energy.reset_pack()
            self.receiver_state = None

    def _feed_esp32(self, line):
        parts = line.split('\t', 2)
        if len(parts) != 3:
            if line.strip():
                self.invalid['esp32'] += 1
            return
        try:
            host_s = float(parts[0])
            kind, payload = parse_line(parts[2], self.columns)
        except (ValueError, ParseError):
            self.invalid['esp32'] += 1
            return
        if kind == 'HDR':
            self.columns = payload
        elif kind == 'DATA':
            row = dict(payload, host_s=host_s)
            self.buf.esp32.append(row)
            for listener in self.listeners:              # optional hook (whole-run trends); others skip it
                hook = getattr(listener, 'on_esp32', None)
                if hook is not None:
                    hook(row)
        elif kind == 'EVENT':
            event = dict(payload, host_s=host_s)
            if event['action'] in ('SET', 'STILL_ACTIVE'):
                self.esp32_alarms[event['code']] = event
            elif event['action'] in ('CLEAR', 'RESET'):
                self.esp32_alarms.pop(event['code'], None)
            self.buf.events.append({'host_s': host_s, 'source': 'esp32_firmware',
                                    'event': f"{event['level']}:{event['code']}:{event['action']}",
                                    'detail': event['value']})

    def _feed_control(self, line):
        try:
            record = json.loads(line)
        except ValueError:
            self.invalid['control'] += 1
            return
        if not isinstance(record, dict) or not _finite(record.get('host_s')):
            self.invalid['control'] += 1
            return
        for listener in self.listeners:
            listener.on_control(record)
        name = record.get('event')
        if name == 'cycle':
            if record.get('t_ms') is not None:
                self.buf.cycles.append(record)
                self.energy.on_cycle(record)
        elif name == 'cmd':
            self.buf.commands.append(record)
        elif name == 'eload_readback':
            if _finite(record.get('measured_A')):
                self.buf.readbacks.append(record)
            else:
                self.invalid['control'] += 1
        else:
            self.markers[name] = record
            if name == 'ELOAD_READBACK_DISABLED':
                self.readback_disabled = record
            if name == 'SOC_FINAL':
                self.soc_final = record
            elif name == 'SOC_FINAL_UNAVAILABLE':
                self.soc_final_unavailable = record
            elif name == 'OCV_CHECK':
                self.last_ocv_check = record
            detail = {k: v for k, v in record.items() if k not in ('host_s', 'event', 'traceback')}
            self.buf.events.append({'host_s': record['host_s'], 'source': 'bench', 'event': name, 'detail': detail})

    def _feed_telemetry(self, line):
        try:
            record = json.loads(line)
        except ValueError:
            self.invalid['telemetry'] += 1
            return
        if not isinstance(record, dict):
            self.invalid['telemetry'] += 1
            return
        kind = record.get('kind')
        if kind == 'sample' and isinstance(record.get('row'), dict) and _finite(record['row'].get('received_qpc_s')):
            row = record['row']
            kept = {k: row.get(k) for k in TELEMETRY_FIELDS}
            self.buf.telemetry.append(kept)
            self.energy.on_telemetry(kept)
            for listener in self.listeners:
                listener.on_telemetry(kept)
        elif kind in ('state', 'ended', 'receiver_error', 'expected_shutdown_reset'):
            self.receiver_state = record.get('state', kind.upper())
            self.buf.events.append({'host_s': record.get('host_qpc_s'), 'source': 'torcs_receiver', 'event': kind,
                                    'detail': record.get('state') or record.get('error')})
        else:
            self.invalid['telemetry'] += 1

    # ---- snapshot helpers
    def _limits(self):
        limits = (self.config or {}).get('limits') or {}
        esp32_stale = limits.get('esp32_stale_s') if _finite(limits.get('esp32_stale_s')) else 0.5
        return {'esp32_stale_s': esp32_stale, 'command_max_age_s': ANALYSIS_SETTINGS['command_max_age_s'],
                'telemetry_max_age_s': ANALYSIS_SETTINGS['telemetry_max_age_s'],
                'limited_fraction': ANALYSIS_SETTINGS['limited_fraction']}

    def _measurement_kind(self):
        return 'mock' if (self.config or {}).get('device') == 'mock' else 'measured'

    def _latest_sample(self, lim):
        """Latest ESP32 sample: raw.log on hardware; the bench cycle record otherwise (mock has no raw.log)."""
        raw = self.buf.esp32[-1] if self.buf.esp32 else None
        cycle = self.buf.cycles[-1] if self.buf.cycles else None
        if raw is not None and (cycle is None or raw['host_s'] >= cycle['host_s'] - lim['esp32_stale_s']):
            return {'host_s': raw['host_s'], 't_ms': raw['t_ms'], 'i_eload': raw.get('i1_A'), 'i_psu': raw.get('i2_A'),
                    'i_cell': raw.get('i3_A'), 'v_cell': raw.get('vbus3_V'),
                    'temp_C': raw.get('temp_C') if temperature_valid(raw) else None,
                    'state': raw.get('state'), 'source': 'esp32_raw_log'}
        if cycle is not None:
            return {'host_s': cycle['host_s'], 't_ms': cycle['t_ms'], 'i_eload': cycle.get('i_eload'),
                    'i_psu': cycle.get('i_psu'), 'i_cell': cycle.get('i_cell'), 'v_cell': cycle.get('v_cell'),
                    'temp_C': None, 'state': cycle.get('esp32_state'), 'source': 'bench_control_log'}
        return None

    @staticmethod
    def _command_as_of(commands, host_s, max_age_s):
        """Latest command at or before host_s (scanning from the newest), or None if older than max_age_s."""
        for cmd in reversed(commands):
            if cmd['host_s'] <= host_s:
                return cmd if host_s - cmd['host_s'] <= max_age_s else None
        return None

    @staticmethod
    def limit_cause(row, limited_fraction):
        """Why propulsion is below 1: 'SOP' (limiter ACTIVE, SOP asked < 1), 'LIMITER_STATE' (latch/waiting), 'NONE'."""
        applied = row.get('vehicle_limit_applied_fraction')
        if not _finite(applied):
            return None
        if row.get('vehicle_limit_state') == 'ACTIVE':
            requested = row.get('vehicle_limit_requested_fraction')
            return 'SOP' if _finite(requested) and requested < limited_fraction else 'NONE'
        return 'LIMITER_STATE' if applied < limited_fraction else 'NONE'

    # ---- snapshot
    def snapshot(self, now=None):
        """The current state as plain dicts of readings (see module docstring)."""
        now = self.clock() if now is None else now
        lim = self._limits()
        cfg = self.config or {}
        meas_kind = self._measurement_kind()
        s = self._latest_sample(lim)
        cycle = self.buf.cycles[-1] if self.buf.cycles else None
        tel = self.buf.telemetry[-1] if self.buf.telemetry else None
        tel_host = tel['received_qpc_s'] if tel else None
        stale_s = lim['esp32_stale_s']

        def m(key, unit):                 # ESP32 measurement
            if s is None:
                return unavailable(unit, 'no ESP32 sample yet', 'esp32')
            return reading(s.get(key), unit, meas_kind, s['source'], s['host_s'], now, stale_s)

        def t(key, unit, kind, scale=1.0, note=None):   # TORCS telemetry field
            if tel is None:
                return unavailable(unit, 'no TORCS telemetry (manual mode, not started, or not yet received)',
                                   'torcs_telemetry')
            value = tel.get(key)
            value = value * scale if _finite(value) else value
            return reading(value, unit, kind, 'torcs_telemetry', tel_host, now, lim['telemetry_max_age_s'], note)

        # Cell and channels.
        power = (s['v_cell'] * s['i_cell']) if s and _finite(s.get('v_cell')) and _finite(s.get('i_cell')) else None
        residual = (s['i_psu'] - s['i_eload'] - s['i_cell']) if s and all(
            _finite(s.get(k)) for k in ('i_psu', 'i_eload', 'i_cell')) else None
        temp = (reading(s['temp_C'], 'C', meas_kind, s['source'], s['host_s'], now, stale_s)
                if s and _finite(s.get('temp_C')) else
                unavailable('C', 'no valid sensor reading (RTD disabled, faulted or out of range)'))
        cell = {'voltage_V': m('v_cell', 'V'), 'current_A': m('i_cell', 'A'),
                'power_W': reading(power, 'W', 'computed',
                                   'derived: V x I (MOCK bench)' if meas_kind == 'mock' else 'derived: V x I (ESP32)',
                                   s and s['host_s'], now, stale_s, 'charging positive'),
                'temperature_C': temp}
        channels = {'eload_ch1_A': m('i_eload', 'A'), 'psu_ch2_A': m('i_psu', 'A'),
                    'esp32_state': m('state', '')}

        # Requested / applied / measured, aligned like P0-3 (latest command as of the latest cycle).
        currents = {'measured_A': cell['current_A']}
        tracking = unavailable('A', 'no RUNNING cycle with a fresh command')
        cmd = None if cycle is None else self._command_as_of(self.buf.commands, cycle['host_s'],
                                                             lim['command_max_age_s'])
        ok = cmd is not None and cycle.get('state') == 'RUNNING'
        if ok:
            host = cmd['host_s']
            currents.update(
                requested_A=reading(cmd.get('request_A'), 'A', 'commanded', 'bench_control_log', host,
                                    now, lim['command_max_age_s'], 'gain-applied demand after the stage clamp'),
                demand_raw_A=reading(cmd.get('demand_raw_A'), 'A', 'commanded', 'bench_control_log',
                                     host, now, lim['command_max_age_s'], 'gain-applied TORCS demand before the clamp'),
                eload_setpoint_A=reading(cmd.get('setpoint_A'), 'A', 'commanded', 'bench_control_log',
                                         host, now, lim['command_max_age_s']),
                applied_A=reading((cmd['psu_meas_A'] - cmd['setpoint_A']) if _finite(cmd.get('psu_meas_A'))
                                  and _finite(cmd.get('setpoint_A')) else None, 'A', 'computed', 'bench_control_log',
                                  host, now, lim['command_max_age_s'],
                                  'PSU current used for the command minus the e-load setpoint sent (not a readback)'))
            if _finite(cycle.get('i_cell')) and _finite(cmd.get('request_A')):
                tracking = reading(cycle['i_cell'] - cmd['request_A'], 'A', 'computed',
                                   'derived: measured - requested', cycle['host_s'], now, stale_s)
        else:
            why = ('no bench cycle yet' if cycle is None else
                   f"no command: bench {cycle.get('state')}" if cycle.get('state') != 'RUNNING'
                   else 'no command within 0.2 s of the latest sample')
            for key in ('requested_A', 'demand_raw_A', 'eload_setpoint_A', 'applied_A'):
                currents[key] = unavailable('A', why, 'bench_control_log')
        currents['pre_gain_torcs_A'] = t('cell_current_unclamped_A', 'A', 'simulated',
                                         note='TORCS cell current before the bench demand gain')

        # SOC / SOP / propulsion.
        soc_init = (cfg.get('feedback') or {}).get('soc_init') or {}
        soc = {'cc_soc': t('measured_soc', 'fraction', 'estimate', note='Coulomb count of ESP32 CH3 from the '
                           'initial SOC; live observer value from the feedback path'),
               'initial_soc': reading(soc_init.get('initial_soc'), 'fraction', 'estimate', 'config',
                                      note=f"method {soc_init.get('method')}, {soc_init.get('qualification')}"),
               'last_ocv_check': self.last_ocv_check, 'soc_final': self.soc_final,
               'soc_final_unavailable': self.soc_final_unavailable}
        sop = {'max_discharge_W': t('sop_max_discharge_W', 'W', 'estimate'),
               'max_discharge_A': t('sop_max_discharge_A', 'A', 'estimate'),
               'voltage_constraint_A': t('sop_voltage_constraint_A', 'A', 'estimate'),
               'soc_budget_constraint_A': t('sop_soc_budget_constraint_A', 'A', 'estimate'),
               'ocv_candidate_V': t('sop_ocv_candidate_V', 'V', 'estimate', note='model OCV, not a measurement'),
               'model_valid': t('sop_model_valid', '', 'estimate'), 'reason': t('sop_reason', '', 'estimate'),
               'temperature_candidate': self._temperature_candidate(tel, t),
               'temperature_shadow': self._temperature_shadow(tel, t),
               # Present only when the run uses them (6A/10A or the mock options); unavailable otherwise.
               'measured_guard_A': t('sop_measured_guard_A', 'A', 'estimate',
                                     note='measured-voltage guard: discharge current reaching V_min + margin'),
               'current_basis': t('sop_current_basis', '', 'computed'),
               'charge': {'max_charge_A': t('charge_sop_max_charge_A', 'A', 'estimate'),
                          'binding': t('charge_sop_binding', '', 'computed'),
                          'requested_fraction': t('vehicle_charge_requested_fraction', 'fraction', 'estimate'),
                          'applied_fraction': t('vehicle_charge_applied_fraction', 'fraction', 'commanded')}}
        cause = self.limit_cause(tel, lim['limited_fraction']) if tel else None
        propulsion = {'requested_fraction': t('vehicle_limit_requested_fraction', 'fraction', 'estimate'),
                      'applied_fraction': t('vehicle_limit_applied_fraction', 'fraction', 'commanded',
                                            note='acknowledged by the TORCS limiter'),
                      'limiter_state': t('vehicle_limit_state', '', 'commanded'),
                      'limiter_error': t('vehicle_limit_error', '', 'commanded'),
                      'limited_by': reading(cause, '', 'computed', 'derived', tel_host, now,
                                            lim['telemetry_max_age_s'],
                                            'SOP = limiter ACTIVE and SOP asked < 1; LIMITER_STATE = FAULT_STALE '
                                            'latch or WAITING (needs RESET POWER), not SOP')}

        vehicle = {'speed_kmh': t('speed_mps', 'km/h', 'simulated', 3.6),
                   'motor_power_kW': t('motor_power_W', 'kW', 'simulated', 1e-3),
                   'motor_torque_Nm': t('motor_torque_Nm', 'Nm', 'simulated'),
                   'motor_rpm': t('motor_radps', 'rpm', 'simulated', 60 / (2 * math.pi)),
                   'throttle': t('throttle', 'fraction', 'simulated'), 'brake': t('brake', 'fraction', 'simulated'),
                   'pack_power_kW': t('pack_power_W', 'kW', 'simulated', 1e-3,
                                      note='positive = the simulated pack discharges (TORCS sign)'),
                   'pack_voltage_V': t('pack_voltage_V', 'V', 'simulated',
                                       note='constant nominal voltage of the vehicle model, not a measurement'),
                   'pack_current_A': t('pack_current_A', 'A', 'simulated',
                                       note='pack power / nominal voltage; positive = discharge (TORCS sign)'),
                   'pack_soc_simulated': t('soc', 'fraction', 'simulated',
                                           note='TORCS vehicle battery SOC: the cell SOC in unified mode '
                                                '(battery_state_source cell), else the independent pack model'),
                   'battery_soc_torcs': t('vehicle_limit_battery_soc', 'fraction', 'estimate',
                                          note='measured cell SOC that TORCS reports it used (unified mode)'),
                   'battery_state_source': t('battery_state_source', '', 'computed'),
                   'gear': unavailable('', 'not in the TORCS telemetry')}
        state, regen_source, drive_note = classify_drive(tel, (self.vehicle_profile or {}).get('unvalidated'))
        direction = infer_direction(tel)
        vehicle['drive_state'] = (reading(state, '', 'computed', 'derived: TORCS motor power', tel_host, now,
                                          lim['telemetry_max_age_s'], drive_note) if tel is not None else
                                  unavailable('', 'no TORCS telemetry', 'torcs_telemetry'))
        vehicle['regen_source'] = reading(regen_source, '', 'computed', 'derived: TORCS torque, pedals and vehicle '
                                          'profile', tel_host, now, lim['telemetry_max_age_s'], drive_note)
        vehicle['direction_inferred'] = reading(
            direction, '', 'computed', 'derived: signs of motor and vehicle speed', tel_host, now,
            lim['telemetry_max_age_s'], 'INFERRED from motion; there is no gear telemetry' if direction else
            f'not inferred: below {DIRECTION_MIN_MPS:g} m/s or no telemetry (no gear telemetry)')

        # Run energy totals (EnergyTotals); stale with their stream.
        pack_regen, pack_discharge = self.energy.pack_totals()
        cell_charge, cell_discharge = self.energy.cell_totals()
        cell_source = f"derived: integral of V x I ({'MOCK bench' if meas_kind == 'mock' else 'ESP32'} via bench log)"
        pack_note = 'TORCS charge/discharge counters since the first sample read in this run'
        energy = {
            'pack_regen_Wh': reading(pack_regen, 'Wh', 'simulated', 'torcs_telemetry', tel_host, now,
                                     lim['telemetry_max_age_s'], pack_note + ' (energy into the simulated pack)'),
            'pack_discharge_Wh': reading(pack_discharge, 'Wh', 'simulated', 'torcs_telemetry', tel_host, now,
                                         lim['telemetry_max_age_s'], pack_note),
            'cell_charge_Wh': reading(cell_charge, 'Wh', 'computed', cell_source, cycle and cycle['host_s'], now,
                                      stale_s, 'cell power while charging (I > 0), integrated per bench cycle'),
            'cell_discharge_Wh': reading(cell_discharge, 'Wh', 'computed', cell_source, cycle and cycle['host_s'],
                                         now, stale_s),
            'meta': {'sessions': len(self.energy.sessions), 'counter_resets': self.energy.counter_resets,
                     'pack_samples': self.energy.pack_samples, 'cell_samples': self.energy.cell_samples,
                     'cell_integrated_s': self.energy.integrated_s, 'cell_gap_s': self.energy.gap_s,
                     'cell_gaps': self.energy.gaps, 'cell_invalid': self.energy.cell_invalid}}

        # States.
        safe_hold = self.markers.get('SAFE_HOLD')
        bench = {'state': reading(cycle.get('state') if cycle else None, '', 'commanded', 'bench_control_log',
                                  cycle and cycle['host_s'], now, stale_s),
                 'faults': reading('|'.join(cycle.get('faults') or []) if cycle else None, '', 'computed',
                                   'bench_control_log', cycle and cycle['host_s'], now, stale_s,
                                   'faults the bench found in the latest sample'),
                 'last_safe_hold': safe_hold, 'last_shutdown_error': self.markers.get('SHUTDOWN_ERROR'),
                 'esp32_active_alarms': dict(self.esp32_alarms),
                 'receiver_state': reading(self.receiver_state, '', 'commanded', 'torcs_receiver')}
        derived = {'kcl_residual_A': reading(residual, 'A', 'computed', 'derived: PSU - e-load - cell (ESP32)',
                                             s and s['host_s'], now, stale_s),
                   'tracking_error_A': tracking}
        readback = self._readback(cfg, meas_kind, now)
        return {'run': self._run_info(now), 'cell': cell, 'channels': channels, 'currents': currents,
                'soc': soc, 'sop': sop, 'propulsion': propulsion, 'vehicle': vehicle, 'bench': bench,
                'derived': derived, 'readback': readback, 'energy': energy, 'health': self._health(now, lim)}

    @staticmethod
    def _temperature_candidate(tel, t):
        """Literature-based temperature SOP candidate values, or None when the run does not use it."""
        if not tel or tel.get('sop_temperature_model') != 'literature_candidate':
            return None
        note = 'LITERATURE-BASED CANDIDATE, NOT VALIDATED ON EVE INR18650/35V'
        source = tel.get('sop_temperature_source') or ''
        measured = 'RTD' in source
        return {'label': tel.get('sop_temperature_label'), 'range_C': tel.get('sop_temperature_range_C'),
                'source': source, 'measured': measured,
                'operating_range_C': tel.get('sop_temperature_operating_range_C'),
                'derate': t('sop_temperature_derate', '', 'estimate', note='assumed cold/hot current derating'),
                'cap_A': t('sop_temperature_cap_A', 'A', 'estimate', note='maximum discharge x derating'),
                'k_held': t('sop_temperature_k_held', '', 'computed',
                            note='outside the 5-40 C literature data: k held at the nearest table value'),
                'input_C': (t('sop_temperature_input_C', 'C', 'measured', note='ESP32 RTD reading used by the SOP')
                            if measured else
                            t('sop_temperature_input_C', 'C', 'mock', note='injected mock temperature, not a measurement')),
                'status': t('sop_temperature_status', '', 'computed'),
                'k': t('sop_temperature_k', '', 'estimate', note=note),
                'r_cell_ohm': t('sop_r_cell_ohm', 'ohm', 'estimate', note='assumed 25 C cell share x k(T)'),
                'r_fixed_ohm': t('sop_r_fixed_ohm', 'ohm', 'estimate', note='temperature independent: wiring, shunt, contacts'),
                'r_effective_ohm': t('sop_r_effective_ohm', 'ohm', 'estimate', note=note),
                'binding': t('sop_binding', '', 'computed')}

    @staticmethod
    def _temperature_shadow(tel, t):
        """Logged-only temperature SOP evaluation (--temperature-sop-shadow), or None when the run does not use it."""
        if not tel or tel.get('sop_temperature_mode') != 'shadow':
            return None
        note = 'shadow only: not applied to propulsion; LITERATURE-BASED CANDIDATE, NOT VALIDATED ON EVE INR18650/35V'
        return {'source': tel.get('sop_temperature_shadow_source'),
                'status': t('sop_temperature_shadow_status', '', 'computed'),
                'input_C': t('sop_temperature_shadow_input_C', 'C', 'measured', note='temperature the shadow used'),
                'k': t('sop_temperature_shadow_k', '', 'estimate', note=note),
                'r_effective_ohm': t('sop_temperature_shadow_r_effective_ohm', 'ohm', 'estimate', note=note),
                'max_discharge_A': t('sop_temperature_shadow_max_discharge_A', 'A', 'estimate', note=note),
                'vehicle_fraction': t('sop_temperature_shadow_vehicle_fraction', 'fraction', 'estimate', note=note)}

    def readback_pairs(self, start=None):
        """BK8500 readbacks in the buffers paired with ESP32 CH1 (eload_readback.pair_readbacks rules)."""
        readbacks = [r for r in self.buf.readbacks if start is None or r['host_s'] >= start]
        if not readbacks:
            return []
        samples = [(c['host_s'], c.get('i_eload')) for c in self.buf.cycles]
        changes = sorted([(c['host_s'], c.get('setpoint_A')) for c in self.buf.commands] + samples_setpoints(
            self.buf.cycles), key=lambda x: x[0])
        return eload_readback.pair_readbacks(readbacks, samples, changes)

    def _readback(self, cfg, meas_kind, now):
        """BK8500 measured-current readback: reading, its difference to ESP32 CH1, and the readback status."""
        psu = unavailable('A', 'PSU readback is not recorded; ESP32 CH2 is the PSU-side measurement')
        rb_cfg = cfg.get('eload_readback') if isinstance(cfg.get('eload_readback'), dict) else None
        source = 'bk8500_readback (MOCK bench)' if meas_kind == 'mock' else 'bk8500_readback'
        if not (rb_cfg and rb_cfg.get('enabled')):
            why = ('BK8500 readback not enabled in this run (--eload-readback-hz 0)' if rb_cfg is not None
                   else 'BK8500 readback is not recorded by the bench in this run')
            na = unavailable('A', why, source)
            return {'bk8500_current_A': na, 'bk8500_voltage_V': unavailable('V', why, source),
                    'bk8500_minus_ch1_A': unavailable('A', why, source), 'status': 'NOT ENABLED',
                    'status_note': why, 'rate_hz': None, 'psu_current_A': psu}
        rate = rb_cfg.get('rate_hz') if _finite(rb_cfg.get('rate_hz')) else 1.0
        stale_after = max(3.0 / rate, 1.0)
        last = self.buf.readbacks[-1] if self.buf.readbacks else None
        if self.readback_disabled is not None:
            status, note = 'STOPPED', str(self.readback_disabled.get('reason'))
        elif 'ELOAD_READBACK_STATS' in self.markers:
            status, note = 'FINISHED', 'the bench closed the readback at the end of the run'
        elif last is None:
            status, note = 'WAITING', 'no readback recorded yet'
        else:
            status, note = 'ACTIVE', f'{rate:g} Hz poll, analysis only (not a safety input)'
        if last is None:
            na = unavailable('A', note, source)
            current, voltage, diff = na, unavailable('V', note, source), unavailable('A', note, source)
        else:
            current = reading(last['measured_A'], 'A', meas_kind, source, last['host_s'], now, stale_after,
                              'current the e-load reports it sinks (BK8500 0x5F)')
            voltage = reading(last.get('voltage_V'), 'V', meas_kind, source, last['host_s'], now, stale_after,
                              'e-load terminal voltage')
            pair = self.readback_pairs(start=last['host_s'] - 1e-9)
            pair = pair[-1] if pair else None
            if pair and pair['paired']:
                diff = reading(pair['diff_A'], 'A', 'computed', 'derived: BK8500 - ESP32 CH1', last['host_s'], now,
                               stale_after, f"nearest ESP32 sample {1000 * pair['dt_s']:+.0f} ms; "
                               + ('steady setpoint' if pair['steady'] else 'setpoint changing: includes timing'))
            else:
                diff = unavailable('A', f'no ESP32 sample within {1000 * eload_readback.PAIR_MAX_DT_S:.0f} ms of the '
                                        'latest readback', 'derived: BK8500 - ESP32 CH1')
        return {'bk8500_current_A': current, 'bk8500_voltage_V': voltage, 'bk8500_minus_ch1_A': diff,
                'status': status, 'status_note': note, 'rate_hz': rate, 'psu_current_A': psu}

    def _run_info(self, now):
        cfg = self.config or {}
        return {'folder': str(self.run_dir) if self.run_dir else None,
                'name': self.run_dir.name if self.run_dir else None, 'config_loaded': self.config is not None,
                'device': cfg.get('device'), 'demand': cfg.get('demand'), 'demand_gain': cfg.get('demand_gain'),
                'propulsion_feedback': cfg.get('propulsion_feedback'), 'started_wall_time': cfg.get('started_wall_time'),
                'limits': cfg.get('limits'), 'run_changes': self.run_changes, 'now_host_s': now,
                'power_ratio': cfg.get('power_ratio'), 'scaling': cfg.get('scaling'),
                'unified_soc': bool(cfg.get('unified_soc')),
                'clock': 'bench PC perf_counter; ages are valid only on the same PC'}

    def _health(self, now, lim):
        def age(host):
            return (now - host) if host is not None else None
        last = {'esp32': self.buf.esp32[-1]['host_s'] if self.buf.esp32 else None,
                'control_cycle': self.buf.cycles[-1]['host_s'] if self.buf.cycles else None,
                'command': self.buf.commands[-1]['host_s'] if self.buf.commands else None,
                'telemetry': self.buf.telemetry[-1]['received_qpc_s'] if self.buf.telemetry else None}
        limits = {'esp32': lim['esp32_stale_s'], 'control_cycle': lim['esp32_stale_s'],
                  'command': lim['command_max_age_s'], 'telemetry': lim['telemetry_max_age_s']}
        streams = {k: {'last_host_s': v, 'age_s': age(v), 'stale_after_s': limits[k],
                       'stale': v is None or age(v) > limits[k] or age(v) < -CLOCK_TOLERANCE_S}
                   for k, v in last.items()}
        clock_mismatch = any(v is not None and age(v) < -CLOCK_TOLERANCE_S for v in last.values())
        ended = self.soc_final is not None or self.soc_final_unavailable is not None or (
            self.run_dir is not None and (self.run_dir / 'esp32' / 'summary.json').exists())
        if self.run_dir is None or not self.buf.cycles:
            status = 'WAITING'
        elif ended:                       # SOC_FINAL is written after the last sample; nothing follows
            status = 'ENDED'
        else:
            status = 'STALE' if streams['control_cycle']['stale'] else 'LIVE'
        return {'status': status, 'streams': streams, 'clock_mismatch': clock_mismatch,
                'files': {k: dict(v.stats, path=str(v.path), invalid_lines=self.invalid[k]) for k, v in self.tails.items()},
                'buffers': self.buf.sizes()}

    # ---- history for plots
    def history(self, series, window_s=60.0, now=None):
        """[(host_s, value)] of one series inside the last window_s seconds (bounded by the buffers)."""
        now = self.clock() if now is None else now
        start = now - window_s
        if series in ('cell_voltage_V', 'cell_current_A', 'cell_power_W', 'cell_discharge_power_W', 'eload_ch1_A',
                      'psu_ch2_A', 'kcl_residual_A'):
            if self.buf.esp32:
                rows = [(r['host_s'], r.get('vbus3_V'), r.get('i3_A'), r.get('i1_A'), r.get('i2_A'))
                        for r in self.buf.esp32 if r['host_s'] >= start]
            else:
                rows = [(r['host_s'], r.get('v_cell'), r.get('i_cell'), r.get('i_eload'), r.get('i_psu'))
                        for r in self.buf.cycles if r['host_s'] >= start]
            pick = {'cell_voltage_V': lambda v, i, e, p: v, 'cell_current_A': lambda v, i, e, p: i,
                    'cell_power_W': lambda v, i, e, p: v * i if _finite(v) and _finite(i) else None,
                    # discharge positive, for comparison with the simulated pack power (TORCS sign)
                    'cell_discharge_power_W': lambda v, i, e, p: -v * i if _finite(v) and _finite(i) else None,
                    'eload_ch1_A': lambda v, i, e, p: e, 'psu_ch2_A': lambda v, i, e, p: p,
                    'kcl_residual_A': lambda v, i, e, p: (p - e - i) if all(_finite(x) for x in (p, e, i)) else None}
            return [(h, pick[series](v, i, e, p)) for h, v, i, e, p in rows]
        if series == 'temperature_C':      # valid sensor readings only; empty while the RTD is disabled
            return [(r['host_s'], r['temp_C']) for r in self.buf.esp32
                    if r['host_s'] >= start and temperature_valid(r)]
        if series == 'bk8500_A':
            return [(r['host_s'], r['measured_A']) for r in self.buf.readbacks if r['host_s'] >= start]
        if series in ('bk8500_minus_ch1_A', 'bk8500_minus_ch1_steady_A'):
            steady_only = series == 'bk8500_minus_ch1_steady_A'
            return [(r['host_s'], r['diff_A']) for r in self.readback_pairs(start)
                    if r['paired'] and (r['steady'] or not steady_only)]
        if series in ('requested_A', 'demand_raw_A', 'eload_setpoint_A', 'applied_A'):
            key = {'requested_A': 'request_A', 'demand_raw_A': 'demand_raw_A', 'eload_setpoint_A': 'setpoint_A'}
            out = []
            for c in self.buf.commands:
                if c['host_s'] < start:
                    continue
                value = (c['psu_meas_A'] - c['setpoint_A'] if _finite(c.get('psu_meas_A')) and _finite(
                    c.get('setpoint_A')) else None) if series == 'applied_A' else c.get(key[series])
                out.append((c['host_s'], value))
            return out
        if series == 'tracking_error_A':
            cycles = [c for c in self.buf.cycles if c['host_s'] >= start and c.get('state') == 'RUNNING']
            commands = list(self.buf.commands)
            times = [c['host_s'] for c in commands]
            out = []
            for c in cycles:
                j = as_of(times, c['host_s'])
                cmd = commands[j] if j is not None else None
                if cmd and c['host_s'] - cmd['host_s'] <= ANALYSIS_SETTINGS['command_max_age_s'] and _finite(
                        c.get('i_cell')) and _finite(cmd.get('request_A')):
                    out.append((c['host_s'], c['i_cell'] - cmd['request_A']))
            return out
        telemetry = {'measured_soc': ('measured_soc', 1.0), 'sop_max_discharge_W': ('sop_max_discharge_W', 1.0),
                     'requested_fraction': ('vehicle_limit_requested_fraction', 1.0),
                     'applied_fraction': ('vehicle_limit_applied_fraction', 1.0), 'speed_kmh': ('speed_mps', 3.6),
                     'motor_power_kW': ('motor_power_W', 1e-3), 'motor_torque_Nm': ('motor_torque_Nm', 1.0),
                     'pack_power_kW': ('pack_power_W', 1e-3),
                     'throttle': ('throttle', 1.0), 'brake': ('brake', 1.0),
                     'pre_gain_torcs_A': ('cell_current_unclamped_A', 1.0),
                     'sop_max_discharge_A': ('sop_max_discharge_A', 1.0),
                     'sop_voltage_constraint_A': ('sop_voltage_constraint_A', 1.0),
                     'sop_soc_budget_constraint_A': ('sop_soc_budget_constraint_A', 1.0)}
        if series in telemetry:
            key, scale = telemetry[series]
            return [(r['received_qpc_s'], r[key] * scale if _finite(r.get(key)) else None)
                    for r in self.buf.telemetry if r['received_qpc_s'] >= start]
        raise KeyError(f'unknown series {series!r}')

    SERIES = ('cell_voltage_V', 'cell_current_A', 'cell_power_W', 'cell_discharge_power_W', 'pack_power_kW',
              'eload_ch1_A', 'psu_ch2_A', 'kcl_residual_A',
              'requested_A', 'demand_raw_A', 'eload_setpoint_A', 'applied_A', 'tracking_error_A', 'measured_soc',
              'sop_max_discharge_W', 'requested_fraction', 'applied_fraction', 'speed_kmh', 'motor_power_kW',
              'motor_torque_Nm', 'throttle', 'brake', 'pre_gain_torcs_A', 'sop_max_discharge_A',
              'sop_voltage_constraint_A', 'sop_soc_budget_constraint_A', 'temperature_C', 'bk8500_A',
              'bk8500_minus_ch1_A', 'bk8500_minus_ch1_steady_A')


TEMPERATURE_RANGE_C = (-20.0, 80.0)   # outside this a reading is a sensor or wiring fault, not a cell temperature


def temperature_valid(row):
    """True for a usable ESP32 temperature: finite, no RTD fault flag, and physically plausible for the cell."""
    temp, fault = row.get('temp_C'), row.get('rtd_fault')
    return (_finite(temp) and TEMPERATURE_RANGE_C[0] <= temp <= TEMPERATURE_RANGE_C[1]
            and not (_finite(fault) and fault != 0))


def samples_setpoints(cycles):
    """(host_s, setpoint_A) of the bench cycle records (the setpoint in force at each ESP32 sample)."""
    return [(c['host_s'], c.get('setpoint_A')) for c in cycles]


# ---------------------------------------------------------------------------------------------- console

def _show(r, fmt='.3f'):
    if r is None or r.get('value') is None:
        return NOT_AVAILABLE
    value = r['value']
    text = value if isinstance(value, str) else format(value, fmt)
    return f"{text}{' ' + r['unit'] if r.get('unit') else ''}{' (stale)' if r.get('stale') else ''}"


def status_line(snap):
    """One console line of the most important values (the GUI replaces this)."""
    c, cur, p, v = snap['cell'], snap['currents'], snap['propulsion'], snap['vehicle']
    return (f"[{snap['health']['status']}] {snap['run']['name']} | bench {_show(snap['bench']['state'])} | "
            f"cell {_show(c['voltage_V'])} {_show(c['current_A'])} {_show(c['power_W'], '.2f')} | "
            f"req {_show(cur.get('requested_A'))} err {_show(snap['derived']['tracking_error_A'])} | "
            f"SOC {_show(snap['soc']['cc_soc'], '.4f')} | frac {_show(p['applied_fraction'])} "
            f"{_show(p['limiter_state'])} by {_show(p['limited_by'])} | {_show(v['speed_kmh'], '.1f')}")


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='Follow a battery-bench run read-only and print its live state.')
    group = ap.add_mutually_exclusive_group()
    group.add_argument('--run', type=Path, help='run folder to follow')
    group.add_argument('--root', type=Path, help=f'follow the newest run under this folder (default {DEFAULT_ROOT})')
    ap.add_argument('--interval', type=float, default=0.5, help='poll/print period in seconds')
    ap.add_argument('--once', action='store_true', help='read what is there, print the snapshot as JSON, exit')
    args = ap.parse_args(argv)
    if not 0.05 <= args.interval <= 10:
        ap.error('--interval must be in [0.05, 10] s')
    return args


def main(argv=None):
    args = parse_args(argv)
    live = BenchLive(run_dir=args.run) if args.run else BenchLive(root=args.root or DEFAULT_ROOT)
    if args.once:
        while any(live.poll().values()):
            pass
        print(json.dumps(live.snapshot(), indent=2, default=str))
        return 0
    try:
        while True:
            live.poll()
            print(status_line(live.snapshot()), flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    sys.exit(main())
