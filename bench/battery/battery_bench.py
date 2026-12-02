"""Supervised single-cell battery bench: ESP32 sensing + BK8500 e-load + fixed PSU.

Topology (APS380 convention, positive cell current = charging):

    I_cell = I_PSU - I_eload        ->   I_eload,target = I_PSU,measured - I_cell,target

The PSU is set by hand to a fixed CC current (1 A) with its voltage limit at or
below 4.2 V. Only the e-load setpoint is commanded. Cell, PSU and e-load currents
and the cell voltage come from the ESP32 sensing board (bench/esp32).
Envelope: PSU 1 A, e-load 0-6 A, cell +1 A (charge) to -5 A (discharge).

Start sequence ("PSU first, cell last"):
  1. Cell DISCONNECTED. PSU output ON, voltage set to the cell voltage (<= 4.18 V), 1 A.
  2. ARM BATTERY: e-load ON slightly below the PSU current, so the PSU holds its
     voltage and no current can reach a cell.
  3. Operator connects the cell, then types CONNECTED: the e-load follows the
     measured PSU current until the cell current is ~0, then RUNNING.
Stop sequence: STOP (cell -> ~0 A) -> disconnect the cell -> DISCONNECTED
(e-load off) -> switch the PSU off. Switching the PSU off first also ends safely.

Safety model
- Hardware mode needs explicit ports, confirmation flags and the typed phrase
  "ARM BATTERY". Nothing arms automatically.
- Every ESP32 sample is checked: freshness, HW source, firmware CRIT, cell voltage
  window, charge/discharge limits, PSU current, and the KCL identity
  I_cell = I_PSU - I_eload (which also catches a wrong sign convention).
- Fault or STOP does NOT switch the e-load off: with the PSU still on, that would
  push the full PSU current into the cell. Instead the e-load follows the measured
  PSU current so the cell current goes to ~0 (SAFE_HOLD), and the operator is told
  to switch the PSU off. Once the PSU current is gone, the e-load input is turned off.
- This software is not a protection device. Keep a fuse in the cell path and a
  person ready to switch the PSU off. The ESP32 firmware only raises alarms.

Cell targets come from manual SET commands or, with --demand torcs, from live TORCS
cell demand (optionally with --propulsion-feedback). Status: EXPERIMENTAL; see
docs/esp32-battery-bench.md for tested scope and unresolved safety issues.
"""
import argparse
import dataclasses
import datetime as dt
import json
import math
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent / 'esp32'))
sys.path.insert(0, str(HERE.parent / 'bk8500'))

ARM_PHRASE = 'ARM BATTERY'

# Absolute ceilings agreed for the bench plan (the 5 A profile); CLI stage limits may only be tighter.
ABS_ELOAD_MAX_A = 6.0
ABS_CHARGE_MAX_A = 1.0
ABS_DISCHARGE_MAX_A = 5.0
ABS_V_MIN = 2.8
ABS_V_MAX = 4.2
ABS_PSU_MAX_A = 1.1

# Current profiles: absolute ceilings per profile (--current-profile). '5A' is the approved bench envelope.
# '10A' is a development profile: MOCK ONLY until the electrical team confirms the 10 A protection
# (fuse, wiring, connectors, PCB shunt/traces, BK8500 low-voltage CC, independent disconnect, firmware
# PROFILE 10A). It raises only the discharge path (cell 10 A, e-load 12 A = PSU 1 A + 10 A + margin); the
# PSU (1 A) and the charge ceiling (1 A) are unchanged, so regeneration current is not increased.
# 10A on the physical bench: the software path (operator confirmation, ESP32 PROFILE 10A handshake that must
# succeed before ARM, 10A SOP options) is implemented, but stays DISABLED until the lab session has verified
# the fuse rating, the firmware PROFILE 10A reply on the real board and the hardware checks. Enabling it is a
# deliberate one-line change after that verification.
TEN_AMP_HARDWARE_ENABLED = False
# 6A on the physical bench: allowed with --confirm-6A-hardware (operator: fuse, wiring, connectors and the PCB
# current path rated for 7.5 A) and only after the ESP32 confirms PROFILE 6A (bench firmware v2,
# APS380FW_bench_v2.ino) before ARM. PSU (1 A) and charge (1 A) ceilings are those of the 5A profile.
FIRMWARE_HANDSHAKE_PROFILES = ('6A', '10A')


def hardware_allowed(profile):
    return CURRENT_PROFILES[profile]['hardware'] or (profile == '10A' and TEN_AMP_HARDWARE_ENABLED)


CURRENT_PROFILES = {
    '5A': {'eload_max_A': ABS_ELOAD_MAX_A, 'charge_max_A': ABS_CHARGE_MAX_A,
           'discharge_max_A': ABS_DISCHARGE_MAX_A, 'psu_max_A': ABS_PSU_MAX_A, 'hardware': True},
    '10A': {'eload_max_A': 12.0, 'charge_max_A': ABS_CHARGE_MAX_A,
            'discharge_max_A': 10.0, 'psu_max_A': ABS_PSU_MAX_A, 'hardware': False},
    # 6A EV driving profile: full pedal ~6.0 A (power ratio 0.39), regeneration unchanged (0.27). Hardware only
    # with --confirm-6A-hardware and the ESP32 PROFILE 6A handshake (firmware v2).
    # With the default SOP (R 0.11 ohm, 3.0 V floor) full propulsion stays available down to ~42 % SOC and
    # then derates progressively. Ceilings: cell 6.5 A, e-load 7.5 A (PSU 1 A + 6.5 A); charge/PSU unchanged.
    '6A': {'eload_max_A': 7.5, 'charge_max_A': ABS_CHARGE_MAX_A,
           'discharge_max_A': 6.5, 'psu_max_A': ABS_PSU_MAX_A, 'hardware': True},
}
# Profiles whose propulsion SOP uses the nominal current basis, the measured-voltage guard and (with propulsion
# feedback) the charge-side SOP by default. The 5A profile keeps the original 11/30 behaviour.
EV_SOP_PROFILES = ('6A', '10A')
# Stage limits used when --eload-max-A / --charge-max-A / --discharge-max-A are not given (5A: the original CLI
# defaults, unchanged) and power ratios used with --demand torcs when --power-ratio / --charge-power-ratio are
# not given (6A and 10A only; 5A runs keep giving --power-ratio explicitly). Explicit values always win.
STAGE_DEFAULTS = {'5A': {'eload_max_A': 2.0, 'charge_max_A': 0.5, 'discharge_max_A': 0.5},
                  '10A': {'eload_max_A': 12.0, 'charge_max_A': 1.0, 'discharge_max_A': 10.0},
                  '6A': {'eload_max_A': 7.5, 'charge_max_A': 1.0, 'discharge_max_A': 6.5}}
RATIO_DEFAULTS = {'6A': (0.39, 0.27), '10A': (0.65, 0.27)}


@dataclasses.dataclass(frozen=True)
class BenchLimits:
    psu_nominal_A: float = 1.0       # PSU CC setting, set by hand
    psu_max_A: float = 1.1           # measured PSU above this -> fault
    psu_on_min_A: float = 0.8        # PSU counted as "on" above this
    psu_off_max_A: float = 0.05      # PSU counted as "off" below this
    eload_max_A: float = 2.0         # stage e-load ceiling (<= 6 A)
    charge_max_A: float = 0.5        # stage cell charge limit (<= 1 A)
    discharge_max_A: float = 0.5     # stage cell discharge limit, magnitude (<= 5 A)
    v_min: float = 3.0               # stage cell voltage window (within 2.8-4.2 V)
    v_max: float = 4.18
    current_tolerance_A: float = 0.05   # allowance above a limit before faulting (8 mA sensor LSB)
    kcl_tolerance_A: float = 0.10
    kcl_cycles: int = 5                 # consecutive samples (10 Hz ESP32: 0.5 s)
    esp32_stale_s: float = 0.5          # 5 missed samples at 10 Hz
    neutral_samples: int = 5            # samples at ~0 A before RUNNING
    psu_off_samples: int = 5            # samples with the PSU off before the e-load turns off
    disconnect_probe_samples: int = 5   # probe samples with no cell current to confirm a disconnect
    slew_A_per_s: float = 0.5
    startup_discharge_max_A: float = 1.1  # if the PSU sags while the cell is connected in STARTING
    startup_timeout_s: float = 180.0      # time allowed to connect the cell after ARM
    neutral_band_A: float = 0.05
    pre_connect_fraction: float = 0.95    # e-load = fraction x PSU before the cell is connected
    profile: str = '5A'                   # current profile (CURRENT_PROFILES): sets the absolute ceilings

    def validate(self):
        if self.profile not in CURRENT_PROFILES:
            raise ValueError(f'unknown current profile {self.profile!r}')
        ceiling = CURRENT_PROFILES[self.profile]
        for f in dataclasses.fields(self):
            if f.name == 'profile':
                continue
            v = getattr(self, f.name)
            if not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
                raise ValueError(f'{f.name} must be a finite nonnegative number')
        abs_eload, abs_charge = ceiling['eload_max_A'], ceiling['charge_max_A']
        abs_discharge, abs_psu = ceiling['discharge_max_A'], ceiling['psu_max_A']
        checks = [
            (self.eload_max_A <= abs_eload, f'eload_max_A must be <= {abs_eload} ({self.profile} profile)'),
            (self.charge_max_A <= abs_charge, f'charge_max_A must be <= {abs_charge} ({self.profile} profile)'),
            (self.discharge_max_A <= abs_discharge,
             f'discharge_max_A must be <= {abs_discharge} ({self.profile} profile)'),
            (ABS_V_MIN <= self.v_min < self.v_max <= ABS_V_MAX, f'voltage window must lie within {ABS_V_MIN}-{ABS_V_MAX} V'),
            (self.psu_max_A <= abs_psu, f'psu_max_A must be <= {abs_psu}'),
            (self.psu_off_max_A < self.psu_on_min_A <= self.psu_nominal_A <= self.psu_max_A,
             'need psu_off_max < psu_on_min <= psu_nominal <= psu_max'),
            (self.psu_nominal_A <= self.eload_max_A, 'eload_max_A must cover the PSU current (neutral point)'),
            (self.slew_A_per_s > 0 and self.esp32_stale_s > 0 and min(self.kcl_cycles, self.neutral_samples, self.psu_off_samples,
                 self.disconnect_probe_samples) >= 1, 'timing values must be positive'),
            (self.startup_discharge_max_A <= abs_discharge, 'startup discharge exceeds absolute limit'),
            (0.5 <= self.pre_connect_fraction < 1.0, 'pre_connect_fraction must be in [0.5, 1)'),
        ]
        for ok, message in checks:
            if not ok:
                raise ValueError(message)
        return self


@dataclasses.dataclass(frozen=True)
class Sample:
    host_s: float
    t_ms: int
    i_eload: float
    i_psu: float
    i_cell: float     # charging-positive
    v_cell: float
    state: str
    src: str
    temp_C: float = math.nan   # ESP32 RTD temperature; NaN while the RTD is disabled (not used by control)
    rtd_fault: object = None   # ESP32 RTD fault flag (int) when reported (not used by control)

    @classmethod
    def from_row(cls, row, cell_positive='charging'):
        i3 = row.get('i3_A', math.nan)
        temp = row.get('temp_C', math.nan)
        return cls(host_s=row['host_s'], t_ms=row['t_ms'], i_eload=row.get('i1_A', math.nan),
                   i_psu=row.get('i2_A', math.nan),
                   i_cell=i3 if cell_positive == 'charging' else -i3,
                   v_cell=row.get('vbus3_V', math.nan), state=row['state'], src=row['src'],
                   temp_C=temp if isinstance(temp, (int, float)) else math.nan, rtd_fault=row.get('rtd_fault'))


def check_sample(sample, now_s, limits, phase):
    """Return a list of fault codes for one ESP32 sample (empty list = OK)."""
    faults = []
    if now_s - sample.host_s > limits.esp32_stale_s:
        faults.append('ESP32_STALE')
    if sample.src != 'HW':
        faults.append('ESP32_NOT_HW')
    if sample.state == 'CRIT':
        faults.append('ESP32_CRIT')
    values = (sample.i_eload, sample.i_psu, sample.i_cell, sample.v_cell)
    if any(not isinstance(v, (int, float)) or math.isnan(v) for v in values):
        faults.append('ESP32_MISSING_VALUE')
        return faults
    if sample.v_cell < limits.v_min:
        faults.append('CELL_UNDERVOLTAGE')
    if sample.v_cell > limits.v_max:
        faults.append('CELL_OVERVOLTAGE')
    discharge_limit = limits.startup_discharge_max_A if phase == 'STARTING' else limits.discharge_max_A
    if sample.i_cell > limits.charge_max_A + limits.current_tolerance_A:
        faults.append('CELL_CHARGE_OVERCURRENT')
    if sample.i_cell < -(discharge_limit + limits.current_tolerance_A):
        faults.append('CELL_DISCHARGE_OVERCURRENT')
    if sample.i_psu > limits.psu_max_A:
        faults.append('PSU_OVERCURRENT')
    if sample.i_eload < -limits.current_tolerance_A:
        faults.append('ELOAD_NEGATIVE_CURRENT')
    return faults


def kcl_error(sample):
    return sample.i_cell - (sample.i_psu - sample.i_eload)


def eload_target(i_psu, cell_target, limits):
    """E-load setpoint for a cell target; returns (setpoint, achievable cell target, saturated)."""
    raw = i_psu - cell_target
    setpoint = min(limits.eload_max_A, max(0.0, raw))
    return setpoint, i_psu - setpoint, setpoint != raw


def slew(previous, target, dt_s, rate):
    step = rate * max(0.0, dt_s)
    return previous + max(-step, min(step, target - previous))


class BenchController:
    """State machine: DISARMED -> STARTING -> RUNNING -> SAFE_HOLD -> OFF.

    step() is called once per new ESP32 sample. All e-load I/O goes through `load`
    (set_current / input). The controller never turns the e-load input off while
    the PSU is measured on.
    """

    def __init__(self, load, limits, clock=time.perf_counter, log=print):
        self.load, self.limits, self.clock, self.log = load, limits.validate(), clock, log
        self.state = 'DISARMED'
        self.fault = None
        self.stop_reason = None
        self.request_A = 0.0
        self.setpoint_A = 0.0
        self.last_step_s = None
        self.started_s = None
        self.kcl_bad = 0
        self.neutral_ok = 0
        self.psu_off_count = 0
        self.last_sample = None
        self.cell_connected = False
        self.disconnect_probe = 0   # >0 while verifying an operator DISCONNECTED claim
        self.events = []
        self.event_sink = None      # optional callable(event): live log writer (JsonlEventSink)
        # Fast command path (decoupled from the 2 Hz ESP32 safety path)
        self.demand_fn = None       # callable -> requested cell A (charging-positive) or None
        self.demand_hold = False    # operator NEUTRAL in TORCS mode
        self.psu_meas = None        # latest measured PSU current, used for the e-load target
        self.last_cmd_s = None
        self.last_command = {}
        # Optional extra ARM precondition: callable -> None (ok) or a reason string (ARM rejected). None for the
        # 5A profile; the 6A / 10A hardware profiles use the ESP32 firmware PROFILE handshake (firmware_profile.py).
        self.arm_guard = None

    # ---- operator requests ----
    def arm(self):
        if self.state != 'DISARMED':
            return f'ARM ignored in {self.state}'
        s = self.last_sample
        if s is None or self.clock() - s.host_s > self.limits.esp32_stale_s:
            return 'Rejected: no fresh ESP32 sample yet.'
        if self.arm_guard is not None:
            problem = self.arm_guard()
            if problem:
                self._event('ARM_REJECTED', reason=problem)
                return 'Rejected: ' + problem
        if not (isinstance(s.v_cell, float) and self.limits.v_min <= s.v_cell <= self.limits.v_max):
            return (f'Rejected: node voltage {s.v_cell} V is outside {self.limits.v_min}-{self.limits.v_max} V. '
                    'Switch the PSU output ON (voltage set to the cell voltage, cell disconnected) first.')
        self.setpoint_A = round(self.limits.pre_connect_fraction * self.limits.psu_nominal_A, 4)
        if not (self._command(self.setpoint_A) and self._io(lambda: self.load.input(True), 'input ON')):
            self._io(lambda: self.load.input(False), 'input OFF')
            self.setpoint_A = 0.0
            return 'Rejected: the e-load did not respond. Check COM10/the BK8500 and try ARM BATTERY again.'
        self.state, self.started_s = 'STARTING', self.clock()
        self.cell_connected, self.neutral_ok = False, 0
        self._event('ARMED', setpoint_A=self.setpoint_A)
        return (f'E-load ON at {self.setpoint_A:.3f} A, just below the {self.limits.psu_nominal_A} A PSU. '
                'Now connect the cell, then type CONNECTED.')

    def connected(self):
        if self.state != 'STARTING':
            return f'CONNECTED ignored in {self.state}'
        self.cell_connected, self.neutral_ok = True, 0
        self._event('CELL_CONNECTED')
        return 'Balancing to cell ~0 A (e-load follows the measured PSU current) ...'

    def disconnected(self):
        if self.state != 'SAFE_HOLD':
            return f'DISCONNECTED is accepted after STOP (now {self.state}).'
        s = self.last_sample
        if s is None or s.i_psu <= self.limits.psu_off_max_A:
            return 'PSU looks off already; the e-load turns off by itself.'
        # Probe: lower the e-load a little. A still-connected cell would start charging.
        self.disconnect_probe = 1
        self.setpoint_A = round(max(0.0, s.i_psu - 2 * self.limits.neutral_band_A - 0.05), 4)
        self._command(self.setpoint_A)
        self._event('DISCONNECT_PROBE', setpoint_A=self.setpoint_A)
        return 'Checking that the cell is really disconnected (e-load lowered slightly) ...'

    def set_cell(self, amps):
        if not math.isfinite(amps):
            return 'Rejected: not a number'
        if self.state != 'RUNNING':
            return f'Rejected: SET is only accepted in RUNNING (now {self.state})'
        if self.demand_fn is not None:
            return 'Rejected: TORCS sets the cell target in this mode (NEUTRAL toggles a 0 A hold).'
        if amps > self.limits.charge_max_A or amps < -self.limits.discharge_max_A:
            return (f'Rejected: {amps:+.3f} A is outside the stage limits '
                    f'[-{self.limits.discharge_max_A}, +{self.limits.charge_max_A}] A')
        self.request_A = amps
        self._event('REQUEST', cell_A=amps)
        return f'Cell target {amps:+.3f} A (+ = charging)'

    def stop(self, reason='operator_stop'):
        if self.state in ('STARTING', 'RUNNING'):
            self._enter_safe_hold(None, reason)
            return ('Going to cell ~0 A (e-load follows the PSU). Then disconnect the cell and type '
                    'DISCONNECTED, or switch the PSU output OFF.')
        if self.state == 'DISARMED':
            return 'Already disarmed (e-load input off).'
        return f'Already {self.state}.'

    # ---- control step ----
    def step(self, sample):
        now = self.clock()
        dt_s = 0.0 if self.last_step_s is None else now - self.last_step_s
        self.last_step_s, self.last_sample = now, sample
        faults = check_sample(sample, now, self.limits, self.state)
        valid = 'ESP32_MISSING_VALUE' not in faults and 'ESP32_STALE' not in faults
        if valid:
            self.kcl_bad = self.kcl_bad + 1 if abs(kcl_error(sample)) > self.limits.kcl_tolerance_A else 0
            if self.kcl_bad >= self.limits.kcl_cycles:
                faults.append('KCL_MISMATCH')

        if self.state in ('STARTING', 'RUNNING') and faults:
            self._enter_safe_hold(faults, 'fault')
        elif self.state == 'STARTING':
            self._starting(sample, now)
        elif self.state == 'RUNNING':
            # Safety path only; e-load commands come from command_tick() at command_hz.
            self.psu_meas = sample.i_psu
            self._record(sample, faults, **self.last_command)
            return
        if self.state == 'SAFE_HOLD':
            self._safe_hold(sample, valid, dt_s)
        self._record(sample, faults)

    def current_request(self):
        """Cell target for the next command: manual SET, or TORCS demand clamped to the stage limits."""
        if self.demand_fn is None:
            return self.request_A, None
        raw = None if self.demand_hold else self.demand_fn()
        if raw is None or not math.isfinite(raw):
            self.request_A = 0.0  # no fresh TORCS demand (or hold): keep the cell at ~0 A
            return 0.0, raw
        self.request_A = max(-self.limits.discharge_max_A, min(self.limits.charge_max_A, raw))
        return self.request_A, raw

    def command_tick(self):
        """Fast path: send the e-load setpoint for the latest cell target (RUNNING only)."""
        if self.state != 'RUNNING' or self.psu_meas is None:
            return
        now = self.clock()
        dt_s = 0.0 if self.last_cmd_s is None else now - self.last_cmd_s
        self.last_cmd_s = now
        request, raw = self.current_request()
        target, achievable, saturated = eload_target(self.psu_meas, request, self.limits)
        new = slew(self.setpoint_A, target, dt_s, self.limits.slew_A_per_s)
        if abs(new - self.setpoint_A) >= 0.0001 or not self.last_command:
            self.setpoint_A = new
            self._command(new)
        self.last_command = dict(target=round(target, 4), achievable_cell_A=round(achievable, 4),
                                 saturated=saturated, demand_raw_A=None if raw is None else round(raw, 4))
        self._append({'host_s': round(now, 4), 'event': 'cmd', 'request_A': round(request, 4),
                            'demand_raw_A': self.last_command['demand_raw_A'],
                            'setpoint_A': round(self.setpoint_A, 4), 'psu_meas_A': self.psu_meas})

    def _starting(self, sample, now):
        if now - self.started_s > self.limits.startup_timeout_s:
            self._enter_safe_hold(['STARTUP_TIMEOUT'], 'fault')
            return
        if not self.cell_connected:
            return  # hold the pre-connect setpoint; the PSU supplies only the e-load
        psu_on = sample.i_psu >= self.limits.psu_on_min_A
        if psu_on:
            # Track the measured PSU current so the cell stays at ~0 A before RUNNING.
            self.setpoint_A = min(self.limits.eload_max_A, max(0.0, sample.i_psu))
            self._command(self.setpoint_A)
        self.neutral_ok = self.neutral_ok + 1 if psu_on and abs(sample.i_cell) <= self.limits.neutral_band_A else 0
        if self.neutral_ok >= self.limits.neutral_samples:
            self.state = 'RUNNING'
            self.request_A = 0.0
            self.psu_meas, self.last_cmd_s, self.last_command = sample.i_psu, now, {}
            self._event('RUNNING', psu_A=sample.i_psu)
            self.log(f'RUNNING: PSU {sample.i_psu:.3f} A, cell {sample.i_cell:+.3f} A. ' +
                     ('Following TORCS demand.' if self.demand_fn else 'Use SET <A> to change the cell current.'))

    def toggle_hold(self):
        if self.demand_fn is None:
            return self.set_cell(0.0)
        self.demand_hold = not self.demand_hold
        return 'NEUTRAL hold ON: cell target 0 A, TORCS ignored.' if self.demand_hold else 'Following TORCS again.'

    def _enter_safe_hold(self, faults, reason):
        self.state = 'SAFE_HOLD'
        if faults:
            self.fault = faults
        self.stop_reason = reason
        self.request_A = 0.0
        self.psu_off_count = 0
        self._event('SAFE_HOLD', reason=reason, faults=faults)
        self.log(('FAULT ' + ','.join(faults) + ': ' if faults else 'STOP: ') +
                 'e-load now follows the PSU so the cell goes to ~0 A. '
                 '>>> DISCONNECT THE CELL and type DISCONNECTED, or SWITCH THE PSU OUTPUT OFF <<<')

    def _turn_off(self, why):
        if not (self._command(0.0) and self._io(lambda: self.load.input(False), 'input OFF')):
            self.log('E-load did not confirm input OFF; retrying. If this repeats, switch the e-load input OFF '
                     'by hand (press Local first).')
            return  # stay in SAFE_HOLD; the next sample retries
        self.setpoint_A = 0.0
        self.state = 'OFF'
        self.disconnect_probe = 0
        self._event('OFF', why=why)
        self.log(f'{why}; e-load input OFF. Bench is safe' +
                 ('' if why.startswith('PSU') else ' - switch the PSU output off now') + '. Type QUIT to exit.')

    def _safe_hold(self, sample, valid, dt_s):
        if not valid:
            return  # keep the last setpoint; no fresh PSU reading to follow
        if self.disconnect_probe:
            if sample.i_cell > self.limits.neutral_band_A:
                self.disconnect_probe = 0
                self._event('DISCONNECT_REJECTED', i_cell=sample.i_cell)
                self.log(f'Cell still connected (it started charging at {sample.i_cell:+.3f} A). '
                         'Back to neutral; disconnect the cell and try DISCONNECTED again.')
            else:
                self.disconnect_probe += 1
                if self.disconnect_probe > self.limits.disconnect_probe_samples:
                    self._turn_off('Cell disconnect confirmed')
                return
        if sample.i_psu <= self.limits.psu_off_max_A:
            self.psu_off_count += 1
        else:
            self.psu_off_count = 0
            self.setpoint_A = min(self.limits.eload_max_A, max(0.0, sample.i_psu))
            self._command(self.setpoint_A)
        if self.psu_off_count >= self.limits.psu_off_samples:
            self._turn_off('PSU is off')

    def check_stale(self):
        """Called between samples: fault if the ESP32 stream has stopped."""
        if self.state in ('STARTING', 'RUNNING') and self.last_sample is not None:
            if self.clock() - self.last_sample.host_s > self.limits.esp32_stale_s:
                self._enter_safe_hold(['ESP32_STALE'], 'fault')

    def _command(self, amps):
        return self._io(lambda: self.load.set_current(round(amps, 4)), f'set {amps:.4f} A')

    def _io(self, fn, what):
        """Run one e-load operation. A failure (after the adapter's retries) never crashes the
        bench: in STARTING/RUNNING it enters SAFE_HOLD, otherwise it is reported and retried later."""
        try:
            fn()
            self.io_failures = 0
            return True
        except Exception as exc:  # serial/protocol errors from the BK8500 driver
            self.io_failures = getattr(self, 'io_failures', 0) + 1
            self.io_failures_total = getattr(self, 'io_failures_total', 0) + 1
            self._event('ELOAD_IO_ERROR', what=what, error=repr(exc))
            if self.io_failures == 1 or self.io_failures % 20 == 0:
                self.log(f'E-LOAD NOT RESPONDING ({what}): {exc!r}. '
                         '>>> If this persists: SWITCH THE PSU OFF, then the e-load input OFF by hand <<<')
            if self.state in ('STARTING', 'RUNNING'):
                self._enter_safe_hold(['ELOAD_COMM_ERROR'], 'fault')
            return False

    def _append(self, event):
        """Keep every event in memory and hand it to the live log writer, if one is attached."""
        self.events.append(event)
        if self.event_sink is not None:
            self.event_sink(event)

    def _event(self, name, **fields):
        self._append({'host_s': round(self.clock(), 4), 'event': name, **fields})

    def _record(self, sample, faults, **extra):
        self._append({'host_s': round(self.clock(), 4), 'event': 'cycle', 'state': self.state,
                            't_ms': sample.t_ms, 'i_eload': sample.i_eload, 'i_psu': sample.i_psu,
                            'i_cell': sample.i_cell, 'v_cell': sample.v_cell, 'esp32_state': sample.state,
                            'request_A': self.request_A, 'setpoint_A': round(self.setpoint_A, 4),
                            'kcl_error_A': round(kcl_error(sample), 4) if not any(
                                isinstance(v, float) and math.isnan(v) for v in
                                (sample.i_cell, sample.i_psu, sample.i_eload)) else None,
                            'faults': faults, **extra})

    def status(self):
        s = self.last_sample
        base = f'{self.state}' + (f' FAULT={",".join(self.fault)}' if self.fault else '')
        if not s:
            return base + ' (no ESP32 sample yet)'
        return (f'{base} | cell {s.i_cell:+.3f} A (target {self.request_A:+.3f}) V {s.v_cell:.3f} | '
                f'PSU {s.i_psu:.3f} A | e-load meas {s.i_eload:.3f} A set {self.setpoint_A:.3f} A | ESP32 {s.state}')


class JsonlEventSink:
    """Writes controller events to control.jsonl as they happen (one JSON line, flushed each time).

    The file can be followed during a run (for example by a live dashboard). A write error never
    reaches the control loop: it is reported once, live writing stops, and finish() rewrites the
    complete log from the controller's in-memory event list at exit.
    """

    def __init__(self, path, log=print):
        self.path, self.log = Path(path), log
        self.written = 0
        self.error = None
        self.fh = open(self.path, 'w', encoding='utf-8')

    def __call__(self, event):
        if self.fh is None:
            return
        try:
            self.fh.write(json.dumps(event) + '\n')
            self.fh.flush()
            self.written += 1
        except Exception as exc:  # disk full, file locked, unserializable value, ...
            self.error = repr(exc)
            self.log(f'WARNING: live control.jsonl write failed ({exc!r}). Events are kept in memory '
                     'and the complete file is written at exit.')
            self._close()

    def _close(self):
        if self.fh is not None:
            try:
                self.fh.close()
            except Exception:
                pass
            self.fh = None

    def finish(self, events):
        """Close the live file. Returns 'live', or 'rewritten' if live writing had failed."""
        if self.error is None and self.fh is not None:
            self._close()
            return 'live'
        self._close()
        with open(self.path, 'w', encoding='utf-8') as fh:
            for event in events:
                fh.write(json.dumps(event) + '\n')
        return 'rewritten'


class OcvReferenceError(RuntimeError):
    """The candidate OCV curve is needed by a requested feature but is missing or invalid."""


def load_ocv_reference():
    """Load the candidate OCV curve (cell_soc.DEFAULT_REFERENCE); returns (path, reference).

    Only the features that use the curve call this: propulsion feedback (initial SOC and SOP) at
    startup, and OCV CHECK when it is typed. A plain bench run never needs the file.
    """
    starter = str(ROOT / 'aps380_torcs_starter')
    if starter not in sys.path:
        sys.path.insert(0, starter)
    import cell_soc
    path = Path(cell_soc.DEFAULT_REFERENCE)
    try:
        return path, cell_soc.load_reference(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OcvReferenceError(f'OCV reference {path} could not be loaded ({type(exc).__name__}: {exc})') from exc


def soc_init_record(args, initial_soc, reference_path, min_rest_s=60.0, reference_rest_s=3600.0,
                    continuation=None):
    """How the initial SOC was obtained, for config.json.

    The bench cannot observe the cell before it is connected, so an initial OCV is never
    'qualified': rest current and temperature are not measured, and a rest time can only be
    declared by the operator (--initial-rest-s). Qualification:
      asserted     --initial-soc (not derived from a voltage)
      approximate  --initial-ocv-V with a declared rest of at least min_rest_s
      unqualified  --initial-ocv-V without a declared rest, or a shorter one
      carried      --continue-from (the previous run's SOC_FINAL; see soc_continuity.py)
    """
    if continuation is not None:
        import soc_continuity
        return soc_continuity.carried_soc_init(continuation)
    if args.initial_soc is not None:
        method, source = 'operator_asserted_soc', {'initial_soc_argument': args.initial_soc}
        qualification = 'asserted'
        evidence = None
    else:
        method = 'ocv_lookup_single_voltage'
        source = {'initial_ocv_V': args.initial_ocv_V, 'ocv_reference': str(reference_path)}
        declared = getattr(args, 'initial_rest_s', None)
        evidence = {'rest_time_s': declared,
                    'rest_time_source': 'operator_declared' if declared is not None else 'not_provided',
                    'rest_current': 'not_measured_by_bench', 'temperature': 'not_measured',
                    'min_rest_s_for_approximate': min_rest_s, 'reference_rest_s': reference_rest_s}
        qualification = 'approximate' if declared is not None and declared >= min_rest_s else 'unqualified'
    return {'method': method, 'initial_soc': initial_soc, **source, 'qualification': qualification,
            'rest_evidence': evidence, 'rest_qualified': False,
            'note': ('Estimate only: no rest time, rest current or temperature check was made by the bench '
                     '(cell_soc.RestEvidence is not applied). Use OCV CHECK during the run to compare.')}


def bench_config(args, feedback_info=None):
    """Contents of config.json: everything needed to interpret and reproduce a run."""
    return {
        'device': args.device, 'limits': dataclasses.asdict(args.limits), 'esp32_port': args.esp32_port,
        'eload_port': args.eload_port, 'eload_baud': args.eload_baud, 'command_hz': args.command_hz,
        'demand': args.demand, 'torcs': args.torcs if args.demand == 'torcs' else None,
        'keyboard_profile': args.keyboard_profile, 'demand_gain': args.demand_gain,
        'demand_stale_s': args.demand_stale_s, 'cell_positive': args.cell_positive,
        'propulsion_feedback': bool(args.propulsion_feedback),
        'feedback': feedback_info,   # None unless --propulsion-feedback
        'control_log': {'file': 'control.jsonl', 'mode': 'live_append_flush_per_event'},
        'ocv_check_policy': getattr(args, 'ocv_check_policy', None),
        'started_wall_time': getattr(args, 'started_wall_time', None),   # orders runs for --continue-from
        # One pack-to-cell scaling (power_scaling.py); None when the gain path (0.06 x demand_gain) is used.
        'power_ratio': getattr(args, 'power_ratio', None),
        'scaling': getattr(args, 'scaling_summary', None),
        'charge_power_ratio': getattr(args, 'charge_power_ratio', None),
        # Absolute current ceilings (battery_bench.CURRENT_PROFILES); 10A is a mock-only development profile.
        'current_profile': getattr(getattr(args, 'limits', None), 'profile', '5A'),
        'mock_cell_model': getattr(args, 'mock_cell_info', None),
        # The measured cell SOC is the TORCS vehicle battery state (APS380_CELL_SOC=1).
        'unified_soc': bool(getattr(args, 'unified_soc', False)),
        # Charge-side SOP caps TORCS regeneration (mock only; details in feedback.charge_sop).
        'charge_sop': bool(getattr(args, 'charge_sop', False)),
        # Optional BK8500 measured-current readback (eload_readback.py); analysis only, not a safety input.
        'eload_readback': eload_readback_config(args),
        **({'temperature_sop_candidate': getattr(args, 'temperature_candidate_info', None),
            'mock_temperature_C': args.mock_temperature_C,
            'confirm_temperature_sop_unvalidated': bool(getattr(args, 'confirm_temperature_sop_unvalidated', False))}
           if getattr(args, 'temperature_sop_candidate', False) else {}),
        # Shadow: candidate evaluated from the measured (hardware: ESP32 RTD) temperature, logged only.
        **({'temperature_sop_shadow': getattr(args, 'temperature_candidate_info', None)}
           if getattr(args, 'temperature_sop_shadow', False) else {}),
    }


def eload_readback_config(args):
    rate = getattr(args, 'eload_readback_hz', 0.0) or 0.0
    if not rate:
        return {'enabled': False}
    import eload_readback as er
    return {'enabled': True, 'rate_hz': rate, 'event': 'eload_readback', 'command': 'BK8500 0x5F measure',
            'baud': args.eload_baud if args.device == 'hardware' else None,
            'source': 'MockBench (simulated e-load current)' if args.device == 'mock' else 'BK8500 instrument',
            'poll_states': list(er.POLL_STATES), 'max_timeout_s': er.MAX_TIMEOUT_S,
            'slot_margin_s': er.SLOT_MARGIN_S, 'pair_max_dt_s': er.PAIR_MAX_DT_S,
            'sign': 'nonnegative current into the e-load (same sense as ESP32 CH1); diff = BK8500 - CH1',
            'timestamp': 'midpoint of the query on the bench perf_counter clock (+/- query_s / 2)',
            'safety_role': 'none: control and safety never read it; it disables itself on a timeout'}


def shutdown_error(ctrl, stage, exc, log=print):
    """Report a cleanup error on the console and in control.jsonl; never raise."""
    detail = ''.join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    log(f'{stage} error: {exc!r}')
    ctrl._event('SHUTDOWN_ERROR', stage=stage, error=repr(exc), traceback=detail)


def record_soc_final(ctrl, observer, soc_init, out, device, sop_parameters, ocv_reference_id, log=print):
    """Write SOC_FINAL (full precision) or SOC_FINAL_UNAVAILABLE at shutdown; called after the devices are closed."""
    import soc_continuity
    record, reason = soc_continuity.soc_final_record(
        observer, soc_init or {}, run_dir=out, device=device, sop_parameters=sop_parameters,
        ocv_reference_id=ocv_reference_id, bench_state=ctrl.state, now_wall=dt.datetime.now(),
        now_perf=time.perf_counter())
    if record is None:
        ctrl._event('SOC_FINAL_UNAVAILABLE', reason=reason)
        log(f'No final SOC recorded: {reason}. This run cannot be continued with --continue-from.')
        return None
    ctrl._event('SOC_FINAL', **record)
    log(f"Final CC-SOC {100 * record['soc']:.4f} % (estimate). Next run: --continue-from \"{out}\" "
        f"(same as --initial-soc {record['soc']!r}).")
    if not record['exit_clean']:
        log(f"WARNING: exited in {record['bench_state_at_exit']}; --continue-from will refuse this run.")
    return record


# ------------------------------------------------------------------ devices

class Bk8500Load:
    """Thin adapter over the existing BK8500 driver (bench/bk8500/instrument.py)."""

    def __init__(self, port, max_setpoint_A, address=0, baud=9600):
        import serial
        from instrument import BK8500
        # A 26-byte reply takes ~7 ms at 38400 baud (~27 ms at 9600); 0.25 s bounds a lost reply.
        link = serial.Serial(port=None, baudrate=baud, timeout=0.25, write_timeout=0.25)
        link.port = port
        link.dtr = link.rts = True
        link.open()
        self.link = link
        self.device = BK8500(link, address, max_setpoint_A=max_setpoint_A)
        identity = self.device.identify()
        if identity['model'] != '8500':
            raise RuntimeError(f"Unexpected load model {identity['model']!r}")
        self.device.remote()
        self.device.fixed_cc()
        self.device.set_current(0)
        self.device.input(False)

    retries = 0

    def _retry(self, fn, *args, attempts=3):
        """Setpoint/input writes are idempotent, so a garbled or lost reply is simply retried.
        query() clears the input buffer before each attempt."""
        last = None
        for attempt in range(attempts):
            try:
                return fn(*args)
            except Exception as exc:
                last = exc
                if attempt < attempts - 1:
                    self.retries += 1
                    time.sleep(0.01)
        raise last

    def set_current(self, amps):
        self._retry(self.device.set_current, amps)

    def input(self, on):
        self._retry(self.device.input, on)

    def measure(self):
        return self._retry(self.device.measure)

    def measure_once(self, timeout_s):
        """One measurement query (0x5F) with the serial read timeout capped to timeout_s; no retry.

        Used only by the optional readback (eload_readback.py), never by control or safety.
        The link timeout is restored afterwards, also on error."""
        previous = self.link.timeout
        self.link.timeout = timeout_s
        try:
            return self.device.measure()
        finally:
            self.link.timeout = previous

    def close(self):
        try:
            self.device.query(0x20, b'\x00', setter=True)  # back to LOCAL so the front panel works
        except Exception:
            pass
        try:
            self.link.close()
        except Exception:
            pass


class MockCell:
    """MOCK cell for --mock-cell-model ocv-rc: OCV(SOC) + R0 + one RC branch, charging-positive current.

    OCV is the candidate literature curve (not validated on our cell). R0 0.085 ohm and the RC branch
    (0.05 ohm, 40 s) are mock values shaped after the 2026-11-30 bench observations (step dV/dI ~0.085 ohm;
    ~0.12-0.14 ohm effective after sustained ~4 A). They are not a fitted or validated cell model; nothing
    here is used on hardware.
    """

    def __init__(self, ocv_fn, soc, capacity_Ah=3.5, r0_ohm=0.085, r1_ohm=0.05, tau_s=40.0):
        if not 0 <= soc <= 1:
            raise ValueError('mock cell SOC must be in [0, 1]')
        self.ocv_fn, self.soc, self.capacity_Ah = ocv_fn, soc, capacity_Ah
        self.r0_ohm, self.r1_ohm, self.tau_s = r0_ohm, r1_ohm, tau_s
        self.v_rc = 0.0

    def step(self, i_cell, dt_s):
        self.soc = max(0.0, min(1.0, self.soc + i_cell * dt_s / 3600.0 / self.capacity_Ah))
        a = math.exp(-dt_s / self.tau_s)
        self.v_rc = self.v_rc * a + i_cell * self.r1_ohm * (1.0 - a)

    def terminal_V(self, i_cell):
        return self.ocv_fn(self.soc) + self.v_rc + i_cell * self.r0_ohm

    def describe(self):
        return {'model': 'MOCK ocv-rc (candidate OCV curve; mock R0/RC, not validated)', 'r0_ohm': self.r0_ohm,
                'r1_ohm': self.r1_ohm, 'tau_s': self.tau_s, 'capacity_Ah': self.capacity_Ah}


class MockBench:
    """Software stand-in for PSU + e-load + cell + ESP32 (no hardware)."""

    def __init__(self, psu_A=1.0, v_ocv=3.6, r_ohm=0.1, clock=time.perf_counter, eload_max_A=ABS_ELOAD_MAX_A,
                 cell_model=None):
        self.eload_max_A = eload_max_A
        # Optional MockCell (--mock-cell-model ocv-rc): SOC-dependent OCV + R0 + one RC branch. None keeps the
        # original fixed-OCV / single-resistance mock (v_ocv, r_ohm) used by the existing tests.
        self.cell_model = cell_model
        self.psu_on = False
        self.psu_A = psu_A
        self.psu_cv = v_ocv + 0.02       # PSU voltage set by hand to about the cell voltage
        self.cell_connected = False
        self.v_ocv, self.r_ohm = v_ocv, r_ohm
        self.load_A, self.load_on = 0.0, False
        self.clock = clock
        self.t_ms = 0
        self.overrides = {}
        self.readback_offset_A = 0.0     # tests only: a mock BK8500 reading offset against the mock CH1
        # Injected mock temperature (MOCK TEMP console command / --mock-temperature-C); NaN = not reported,
        # like the ESP32 with the RTD disabled. Only the opt-in temperature SOP candidate reads it.
        self.temp_C = math.nan
        self.rtd_fault = None

    # load interface
    def set_current(self, amps):
        if not 0 <= amps <= self.eload_max_A:
            raise ValueError('mock e-load setpoint out of range')
        self.load_A = amps

    def input(self, on):
        self.load_on = bool(on)

    def close(self):
        pass

    def measure_once(self, timeout_s):
        """Mock BK8500 measurement (0x5F): the current the mock e-load sinks, at its terminal voltage."""
        _i_psu, i_load, _i_cell, v = self._currents()
        measured = i_load + self.readback_offset_A if self.load_on else 0.0
        return {'voltage_V': v, 'measured_A': measured, 'power_W': v * measured, 'input_on': self.load_on,
                'remote_enabled': True, 'status': 0}

    # sensing
    def _currents(self):
        """(i_psu, i_load, i_cell, v) of the mock circuit for the present switch and setpoint state."""
        demand = self.load_A if self.load_on else 0.0
        if self.cell_connected:
            i_psu = self.psu_A if self.psu_on else 0.0   # PSU in CC (voltage limit above the cell)
            i_load = demand
            i_cell = i_psu - i_load
            v = (self.cell_model.terminal_V(i_cell) if self.cell_model is not None
                 else self.v_ocv + i_cell * self.r_ohm)
        elif self.psu_on:
            # No cell: the PSU holds its set voltage and supplies only what the e-load sinks.
            i_psu = i_load = min(demand, self.psu_A)
            i_cell, v = 0.0, self.psu_cv
        else:
            i_psu = i_load = i_cell = v = 0.0
        return i_psu, i_load, i_cell, v

    def sample(self):
        self.t_ms += 100
        if self.cell_model is not None:
            self.cell_model.step(self._currents()[2], 0.1)   # the 100 ms since the previous sample
        i_psu, i_load, i_cell, v = self._currents()
        row = dict(host_s=self.clock(), t_ms=self.t_ms, i1_A=i_load, i2_A=i_psu, i3_A=i_cell,
                   vbus3_V=v, state='OK', src='HW', temp_C=self.temp_C, rtd_fault=self.rtd_fault)
        row.update(self.overrides)
        return Sample.from_row(row, 'charging')


# ------------------------------------------------------------------ CLI

def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--device', choices=('mock', 'hardware'), default='mock')
    ap.add_argument('--esp32-port', help='ESP32 sensing board port (hardware), e.g. COM11')
    ap.add_argument('--eload-port', help='BK8500 IT-E132 port (hardware), e.g. COM10')
    ap.add_argument('--cell-positive', choices=('charging',), default='charging',
                    help='Flashed firmware must report charging as positive (APS380 copy)')
    ap.add_argument('--confirm-psu-1A-vlimit', action='store_true',
                    help='Operator confirms: PSU set by hand to 1 A CC with voltage limit <= 4.18 V')
    ap.add_argument('--confirm-10A-hardware', action='store_true',
                    help='Operator confirms for --current-profile 10A on hardware: fuse rated for the 10 A path, '
                         'wiring/connectors rated > 12 A, TA approval, operators ready to switch the e-load and PSU '
                         'off. The ESP32 must also confirm PROFILE 10A before ARM')
    ap.add_argument('--confirm-6A-hardware', action='store_true',
                    help='Operator confirms for --current-profile 6A on hardware: fuse, wiring, connectors and the PCB '
                         'current path rated for 7.5 A (e-load) / 6.5 A (cell), operators ready to switch the e-load '
                         'and PSU off, ESP32 flashed with bench firmware v2. The ESP32 must also confirm PROFILE 6A '
                         'before ARM')
    ap.add_argument('--confirm-fuse-and-operator', action='store_true',
                    help='Operator confirms: fuse in the cell path and a person ready to switch the PSU off')
    for name in ('eload-max-A', 'charge-max-A', 'discharge-max-A'):   # default: STAGE_DEFAULTS[--current-profile]
        ap.add_argument('--' + name, type=float)
    for name, default in (('v-min', 3.0), ('v-max', 4.18), ('slew-A-per-s', 5.0)):
        ap.add_argument('--' + name, type=float, default=default)
    ap.add_argument('--eload-baud', type=int, choices=(4800, 9600, 19200, 38400), default=9600,
                    help='Must match the BK8500 front-panel setting (38400 is the fastest the 8500 offers)')
    ap.add_argument('--command-hz', type=float, default=10.0, help='E-load command rate in RUNNING (1-30)')
    ap.add_argument('--eload-readback-hz', type=float, default=0.0,
                    help='Poll the BK8500 measured current at this rate for analysis (0 = off, the default; at most '
                         'half of --command-hz). Not a safety input; it stops itself if it could delay commands.')
    ap.add_argument('--demand', choices=('manual', 'torcs'), default='manual',
                    help='manual: SET <A>; torcs: follow live TORCS cell demand')
    ap.add_argument('--torcs', choices=('g29', 'keyboard', 'ai', 'listen'), default='g29',
                    help='With --demand torcs: input mode, or listen to an already running TORCS')
    ap.add_argument('--keyboard-profile', choices=('3s', '5s', '8s'))
    ap.add_argument('--demand-gain', type=float, default=1.0,
                    help='Multiplier on the standard TORCS cell demand (scale 0.06: ~-0.9 A at full power)')
    ap.add_argument('--power-ratio', type=float,
                    help='TORCS mode: one pack-to-cell scaling r (fraction of the energy-equivalent load) instead of '
                         'experiment scale 0.06 x --demand-gain; 0.27 = the 11/25 load (see power_scaling.py)')
    ap.add_argument('--charge-power-ratio', type=float,
                    help='With --power-ratio: a separate ratio for regeneration (default = --power-ratio), so a '
                         'larger discharge ratio does not raise the regen charge current (6A: 0.39 / 0.27, 10A: 0.65 / 0.27)')
    ap.add_argument('--current-profile', choices=tuple(CURRENT_PROFILES), default='5A',
                    help="Absolute current ceilings: 5A (approved bench envelope, default), 6A (cell 6.5 A, e-load "
                         "7.5 A; hardware with --confirm-6A-hardware and bench firmware v2) or 10A (development: "
                         "cell 10 A, e-load 12 A; MOCK ONLY until the 10 A protection is confirmed). Stage limits "
                         "(--discharge-max-A etc.) are still given explicitly and must lie within the profile")
    ap.add_argument('--mock-cell-model', choices=('fixed', 'ocv-rc'), default='fixed',
                    help='MOCK ONLY: fixed = 3.6 V + 0.1 ohm (original mock); ocv-rc = candidate OCV(SOC) + R0 + RC '
                         'polarisation for voltage-sag tests (starts at --mock-cell-soc, else --initial-soc)')
    ap.add_argument('--mock-cell-soc', type=float,
                    help='MOCK ONLY: starting SOC of the ocv-rc mock cell (default --initial-soc); lets a run '
                         'without propulsion feedback use the ocv-rc cell')
    ap.add_argument('--unified-soc', action='store_true',
                    help='With --propulsion-feedback and --power-ratio: the measured cell SOC is the TORCS vehicle '
                         'battery state (APS380_CELL_SOC=1)')
    ap.add_argument('--torcs-profile-dir', type=Path,
                    help='--torcs ai only: build the AI race profile in this folder instead of .local')
    ap.add_argument('--demand-stale-s', type=float, default=0.5,
                    help='TORCS demand older than this is ignored (cell target 0 A)')
    ap.add_argument('--propulsion-feedback', action='store_true',
                    help='TORCS mode: limit vehicle propulsion from measured-cell SOC -> Rint SOP')
    init = ap.add_mutually_exclusive_group()
    init.add_argument('--initial-soc', type=float, help='Initial cell SOC fraction (0-1), operator-asserted')
    init.add_argument('--initial-ocv-V', type=float, help='Rested cell voltage used as OCV for the initial SOC')
    init.add_argument('--continue-from', type=Path, metavar='RUN_DIR',
                      help='Start from the SOC_FINAL of a previous propulsion-feedback run (same cell and settings)')
    ap.add_argument('--initial-rest-s', type=float,
                    help='Operator-declared rest time (s) before the --initial-ocv-V reading; recorded, not verified')
    ap.add_argument('--ocv-min-rest-s', type=float, default=60.0,
                    help='Shortest measured rest (s) for an "approximate" OCV CHECK (default 60)')
    ap.add_argument('--sop-config', type=Path, help='Rint SOP parameters (default bench/battery/rint_sop_bench.json)')
    ap.add_argument('--temperature-sop-candidate', action='store_true',
                    help='Temperature-dependent SOP in control: literature-based candidate R(T) plus an assumed '
                         'cold/hot current derating (temperature_sop.py; NOT VALIDATED ON EVE INR18650/35V). '
                         'Mock: needs --mock-temperature-C. Hardware: uses the ESP32 RTD temperature and needs '
                         '--confirm-temperature-sop-unvalidated')
    ap.add_argument('--confirm-temperature-sop-unvalidated', action='store_true',
                    help='Hardware with --temperature-sop-candidate: confirm that an unvalidated temperature model '
                         'may lower (cold/hot) or raise (warm, up to the existing current ceiling) the propulsion '
                         'limit. The bench current and voltage limits are unchanged')
    ap.add_argument('--temperature-sop-shadow', action='store_true',
                    help='Evaluate the literature-based candidate temperature SOP from the measured cell temperature '
                         '(hardware: ESP32 RTD temp_C; mock: the injected temperature) and LOG it only '
                         '(sop_temperature_shadow_* telemetry). The existing SOP keeps control; propulsion is never '
                         'changed by it. Needs --propulsion-feedback')
    ap.add_argument('--candidate-cell-resistance-ohm', type=float,
                    help='With --temperature-sop-candidate: assumed 25 C cell share of R0 (default from '
                         'temperature_sop_candidate.json); an assumption, not a measurement')
    ap.add_argument('--mock-temperature-C', type=float,
                    help='MOCK ONLY: injected cell temperature of the mock bench (change it live with MOCK TEMP <C>)')
    ap.add_argument('--charge-sop', action=argparse.BooleanOptionalAction, default=None,
                    help='MOCK ONLY (pending review for the physical bench): charge-side Rint SOP limits TORCS '
                         'regeneration (brake pedal and lift-off) so the cell charge request stays within the '
                         'voltage/current headroom (charge_sop_bench.json). Needs --propulsion-feedback')
    ap.add_argument('--sop-current-basis', choices=('terminal', 'nominal'),
                    help='MOCK ONLY for nominal: how the discharge SOP becomes TORCS availability. terminal = cell '
                         'power at the predicted terminal voltage (original; the bench then requests ~V_term/V_nom of '
                         'the SOP current); nominal = SOP current x V_nominal, the inverse of the demand conversion '
                         '(full pedal requests the SOP current). Default: nominal for --current-profile 10A, else terminal')
    ap.add_argument('--sop-voltage-guard', action=argparse.BooleanOptionalAction, default=None,
                    help='MOCK ONLY: also limit discharge/charge availability from the measured terminal voltage so '
                         'the cell stays 0.05 V inside the SOP voltage floor/ceiling (only lowers the model limits). '
                         'Default: on for --current-profile 10A, else off')
    ap.add_argument('--charge-sop-config', type=Path, help='Charge SOP parameters (default bench/battery/charge_sop_bench.json)')
    ap.add_argument('--output-dir', type=Path)
    args = ap.parse_args(argv)
    if args.propulsion_feedback:
        if args.demand != 'torcs':
            ap.error('--propulsion-feedback needs --demand torcs')
        if args.initial_soc is None and args.initial_ocv_V is None and args.continue_from is None:
            ap.error('--propulsion-feedback needs --initial-soc, --initial-ocv-V or --continue-from')
        if args.initial_soc is not None and not 0 <= args.initial_soc <= 1:
            ap.error('--initial-soc must be a fraction in [0, 1]')
    elif (args.initial_soc is not None or args.initial_ocv_V is not None or args.continue_from is not None
          or args.sop_config is not None):
        ap.error('--initial-soc/--initial-ocv-V/--continue-from/--sop-config need --propulsion-feedback')
    if args.initial_rest_s is not None:
        if args.initial_ocv_V is None:
            ap.error('--initial-rest-s goes with --initial-ocv-V')
        if not (math.isfinite(args.initial_rest_s) and args.initial_rest_s >= 0):
            ap.error('--initial-rest-s must be >= 0')
    if not (math.isfinite(args.ocv_min_rest_s) and 30 <= args.ocv_min_rest_s <= 3600):
        ap.error('--ocv-min-rest-s must be in [30, 3600]')
    if not 1 <= args.command_hz <= 30:
        ap.error('--command-hz must be in [1, 30]')
    if args.eload_readback_hz != 0:
        import eload_readback
        problem = eload_readback.budget_error(args.eload_baud if args.device == 'hardware' else None,
                                              args.command_hz, args.eload_readback_hz)
        if problem:
            ap.error(problem)
    if not (math.isfinite(args.demand_gain) and 0 < args.demand_gain <= 10):
        ap.error('--demand-gain must be in (0, 10]')
    for key, value in STAGE_DEFAULTS[args.current_profile].items():
        if getattr(args, key) is None:
            setattr(args, key, value)
    if args.current_profile in RATIO_DEFAULTS and args.demand == 'torcs':
        ratio, charge_ratio = RATIO_DEFAULTS[args.current_profile]
        if args.power_ratio is None and args.demand_gain == 1.0:
            args.power_ratio = ratio
        if args.charge_power_ratio is None and args.power_ratio is not None and charge_ratio <= args.power_ratio:
            args.charge_power_ratio = charge_ratio
    if args.power_ratio is not None:
        import power_scaling
        if args.demand != 'torcs':
            ap.error('--power-ratio needs --demand torcs')
        if args.demand_gain != 1.0:
            ap.error('--power-ratio replaces --demand-gain; give only one of them')
        if not (math.isfinite(args.power_ratio) and 0 < args.power_ratio <= power_scaling.MAX_POWER_RATIO):
            ap.error(f'--power-ratio must be in (0, {power_scaling.MAX_POWER_RATIO:g}]')
        if args.charge_power_ratio is not None and not (
                math.isfinite(args.charge_power_ratio) and 0 < args.charge_power_ratio <= args.power_ratio):
            ap.error('--charge-power-ratio must be in (0, --power-ratio] (it may only lower the regen current)')
    elif args.charge_power_ratio is not None:
        ap.error('--charge-power-ratio goes with --power-ratio')
    if args.device != 'mock' and not hardware_allowed(args.current_profile):
        ap.error(f'--current-profile {args.current_profile} on hardware is prepared but DISABLED pending lab '
                 'verification (fuse rating, ESP32 firmware PROFILE 10A reply on the real board, hardware checks); '
                 'use --device mock')
    if args.confirm_6A_hardware and not (args.current_profile == '6A' and args.device == 'hardware'):
        ap.error('--confirm-6A-hardware goes with --device hardware --current-profile 6A')
    if args.device == 'hardware' and args.current_profile == '6A' and not args.confirm_6A_hardware:
        ap.error('--current-profile 6A on hardware needs --confirm-6A-hardware (and bench firmware v2: PROFILE 6A)')
    if args.confirm_10A_hardware and not (args.current_profile == '10A' and args.device == 'hardware'):
        ap.error('--confirm-10A-hardware goes with --device hardware --current-profile 10A')
    if args.device == 'hardware' and args.current_profile == '10A' and not args.confirm_10A_hardware:
        ap.error('--current-profile 10A on hardware needs --confirm-10A-hardware')
    # 6A / 10A profiles: consistent SOP current basis, measured-voltage guard and the charge-side SOP are the
    # defaults; the 5A profile keeps the original behaviour unless a mock run asks for them. (6A and 10A on
    # hardware are gated above.)
    ten = args.current_profile in EV_SOP_PROFILES
    explicit = args.sop_current_basis is not None or args.sop_voltage_guard is not None
    if args.sop_current_basis is None:
        args.sop_current_basis = 'nominal' if ten else 'terminal'
    if args.sop_voltage_guard is None:
        args.sop_voltage_guard = ten
    if args.device != 'mock' and not ten and (args.sop_current_basis != 'terminal' or args.sop_voltage_guard):
        ap.error('--sop-current-basis nominal and --sop-voltage-guard are for --device mock or the 10A profile only')
    if explicit and not args.propulsion_feedback:
        ap.error('--sop-current-basis/--sop-voltage-guard need --propulsion-feedback')
    if ten and args.propulsion_feedback and args.charge_sop is None:
        args.charge_sop = True        # 10A: regeneration limited by the charge-side SOP (mock only)
    if args.mock_cell_model != 'fixed':
        if args.device != 'mock':
            ap.error('--mock-cell-model is for --device mock only')
        if args.mock_cell_soc is None and args.initial_soc is None:
            ap.error('--mock-cell-model ocv-rc needs --mock-cell-soc or --initial-soc (its starting SOC)')
        if args.mock_cell_soc is not None and not 0 <= args.mock_cell_soc <= 1:
            ap.error('--mock-cell-soc must be a fraction in [0, 1]')
    elif args.mock_cell_soc is not None:
        ap.error('--mock-cell-soc goes with --mock-cell-model ocv-rc')
    if args.unified_soc and not (args.propulsion_feedback and args.power_ratio is not None):
        ap.error('--unified-soc needs --propulsion-feedback and --power-ratio')
    if args.temperature_sop_candidate:
        if args.device != 'mock' and not args.confirm_temperature_sop_unvalidated:
            ap.error('--temperature-sop-candidate on the physical bench needs --confirm-temperature-sop-unvalidated '
                     '(unvalidated model in control; ESP32 RTD input)')
        if not args.propulsion_feedback:
            ap.error('--temperature-sop-candidate needs --propulsion-feedback')
        if args.device == 'mock' and args.mock_temperature_C is None:
            ap.error('--temperature-sop-candidate needs --mock-temperature-C (no temperature is assumed)')
    elif args.confirm_temperature_sop_unvalidated:
        ap.error('--confirm-temperature-sop-unvalidated goes with --temperature-sop-candidate')
    if args.temperature_sop_shadow:
        if args.temperature_sop_candidate:
            ap.error('--temperature-sop-shadow and --temperature-sop-candidate are exclusive (shadow = logged only)')
        if not args.propulsion_feedback:
            ap.error('--temperature-sop-shadow needs --propulsion-feedback')
    if args.candidate_cell_resistance_ohm is not None and not (args.temperature_sop_candidate or
                                                               args.temperature_sop_shadow):
        ap.error('--candidate-cell-resistance-ohm goes with --temperature-sop-candidate or --temperature-sop-shadow')
    if args.mock_temperature_C is not None and args.device != 'mock':
        ap.error('--mock-temperature-C is for --device mock only')
    if args.charge_sop:
        if args.device != 'mock' and not ten:
            ap.error('--charge-sop is for --device mock or the 6A/10A profiles only (charging control not yet reviewed '
                     'for the 5A physical bench)')
        if not args.propulsion_feedback:
            ap.error('--charge-sop needs --propulsion-feedback')
    elif args.charge_sop_config is not None:
        ap.error('--charge-sop-config goes with --charge-sop')
    if args.mock_temperature_C is not None and not math.isfinite(args.mock_temperature_C):
        ap.error('--mock-temperature-C must be a finite number (use MOCK TEMP NAN to test a missing reading)')
    if args.torcs_profile_dir is not None and not (args.demand == 'torcs' and args.torcs == 'ai'):
        ap.error('--torcs-profile-dir is for --demand torcs --torcs ai')
    if not (math.isfinite(args.demand_stale_s) and 0.1 <= args.demand_stale_s <= 2):
        ap.error('--demand-stale-s must be in [0.1, 2]')
    try:
        args.limits = BenchLimits(eload_max_A=args.eload_max_A, charge_max_A=args.charge_max_A,
                                  discharge_max_A=args.discharge_max_A, v_min=args.v_min, v_max=args.v_max,
                                  slew_A_per_s=args.slew_A_per_s, profile=args.current_profile).validate()
    except ValueError as exc:
        ap.error(str(exc))
    if args.device == 'hardware':
        if not (args.esp32_port and args.eload_port):
            ap.error('hardware mode needs --esp32-port and --eload-port')
        if args.esp32_port.strip().upper() == args.eload_port.strip().upper():
            ap.error('ESP32 and e-load ports must differ')
        if not (args.confirm_psu_1A_vlimit and args.confirm_fuse_and_operator):
            ap.error('hardware mode needs --confirm-psu-1A-vlimit and --confirm-fuse-and-operator')
    elif args.esp32_port or args.eload_port:
        ap.error('mock mode does not take serial ports')
    return args


HELP = ('Commands: ' + ARM_PHRASE + ' | CONNECTED | SET <cell A, + = charge> (manual) | NEUTRAL (0 A; in '
        'TORCS mode toggles a hold) | STOP | DISCONNECTED | STATUS | OCV CHECK | QUIT | RESET POWER (propulsion feedback) | '
        '(mock only) PSU ON / PSU OFF / CELL ON / CELL OFF / MOCK TEMP <C>|NAN|FAULT|OK')


def start_torcs(args, out, feedback=None):
    """Reuse the existing TORCS receiver/launcher; returns (receiver, child, demand_fn)."""
    sys.path.insert(0, str(ROOT / 'aps380_torcs_starter'))
    sys.path.insert(0, str(ROOT / 'scripts'))
    import subprocess
    from instrument_control import LatestDemand
    from torcs_live import LiveReceiver
    demands = LatestDemand()
    if getattr(args, 'power_ratio', None) is not None:
        # One scaling (power_scaling.py): the receiver applies r once, with the bench limits as its bounds,
        # so the telemetry/HUD cell demand is the bench demand (the bench gain is 1).
        import power_scaling
        scaling_config, current_config, _summary = power_scaling.for_ratio(
            args.power_ratio, args.limits, charge_ratio=getattr(args, 'charge_power_ratio', None))
        receiver = LiveReceiver(0, out / 'telemetry', demand_sink=demands, power_feedback=feedback,
                                current_config=current_config, scaling_config=scaling_config)
    else:
        receiver = LiveReceiver(0, out / 'telemetry', demand_sink=demands, power_feedback=feedback)
    if feedback is not None:
        feedback.policy.configure(receiver.processor.cell, receiver.processor.profile)
    receiver.start()
    child = None
    if args.torcs != 'listen':
        import os
        from live_torcs import prepare_launch_profile, RUNTIME
        if args.torcs == 'ai' and getattr(args, 'torcs_profile_dir', None) is not None:
            local = prepare_launch_profile('ai', ai_destination=args.torcs_profile_dir)
        else:
            local = (prepare_launch_profile(args.torcs, args.keyboard_profile) if args.keyboard_profile
                     else prepare_launch_profile(args.torcs))
        env = dict(os.environ, APS380_LIVE_PORT=str(receiver.port),
                   APS380_LIVE_REALTIME='1' if args.torcs == 'ai' else '0', APS380_TORCS_PROFILE=str(local),
                   APS380_AI_LOG=str(out / 'driver.csv'))
        env.pop('APS380_CELL_SOC', None)
        env.pop('APS380_CHARGE_LIMIT', None)
        if feedback is not None:
            env['APS380_MOCK_POWER_LIMIT'] = '1'  # enable the native propulsion limiter
            if getattr(args, 'unified_soc', False):
                env['APS380_CELL_SOC'] = '1'      # the measured cell SOC is the vehicle battery state
            if getattr(args, 'charge_sop', False):
                env['APS380_CHARGE_LIMIT'] = '1'  # charge-side SOP caps native regeneration (APS380POWER3/4)
        command = [str(RUNTIME / 'wtorcs.exe')]
        if args.torcs == 'ai':
            command += ['-r', str(local / 'race.xml')]
        log = open(out / 'torcs.log', 'w', encoding='utf-8')
        child = subprocess.Popen(command, cwd=RUNTIME, env=env, stdout=log, stderr=subprocess.STDOUT)
    print(f'TORCS telemetry on UDP {receiver.port}' + ('' if child else ' (listen only)'))

    def demand_fn():
        value, _reason, _rev = demands.snapshot()
        if value is None or time.perf_counter() - value.received_s > args.demand_stale_s:
            return None
        raw = value.requested_current_A if value.requested_current_A is not None else value.current_A
        return raw * args.demand_gain

    return receiver, child, demand_fn


def esp32_session(port, output_dir, link_factory=None, log=lambda msg: print('ESP32: ' + str(msg)), send=()):
    """ESP32 reader for the bench: runs until the bench sets its stop_event (or the link fails).

    No time limit: the standalone monitor's --duration bound would end the sample stream mid-run
    (ESP32_STALE -> SAFE_HOLD with no samples to follow). The session is stopped in run()'s cleanup."""
    import esp32_monitor
    argv = ['--port', port, '--send', 'HDR', '--output-dir', str(output_dir)]
    for command in send:                       # e.g. 'PROFILE 10A' (10A hardware profile handshake)
        argv += ['--send', command]
    if send:
        argv.append('--allow-state-commands')  # PROFILE 10A changes the firmware alarm limits
    esp_args = esp32_monitor.parse_args(argv)
    kwargs = {} if link_factory is None else {'link_factory': link_factory}
    return esp32_monitor.Session(esp_args, log=log, until_stopped=True, **kwargs)


def esp32_sample_source(session, cell_positive):
    """Physical bench sample source: the newest unseen ESP32 DATA row as a Sample (None when nothing new).

    The row carries the RTD reading (temp_C, rtd_fault) next to the currents and voltage; the temperature SOP reads
    it from the controller's last sample, the SOC observer integrates the current of the same sample."""
    last_t = [None]

    def next_sample():
        with session.lock:
            row = session.state.latest()
        if row is None or row['t_ms'] == last_t[0]:
            return None
        last_t[0] = row['t_ms']
        return Sample.from_row(row, cell_positive)
    return next_sample


def temperature_sop_setup(args, params):
    """(model, mode, source label) of the optional temperature SOP; (None, 'active', None) when it is off.

    --temperature-sop-candidate: 'active' (Mock: injected temperature; hardware: ESP32 RTD, only with
    --confirm-temperature-sop-unvalidated, enforced by parse_args). --temperature-sop-shadow: 'shadow' (logged only).
    """
    temperature_model, temperature_mode, temperature_label = None, 'active', None
    if args.temperature_sop_candidate or args.temperature_sop_shadow:
        import temperature_sop
        try:
            temperature_model = temperature_sop.TemperatureCandidate.load(
                params.soc_budget_horizon_s, cell_resistance_ohm=args.candidate_cell_resistance_ohm)
            temperature_model.resistance(25.0, params.r0_ohm)
        except temperature_sop.CandidateConfigError as exc:
            raise SystemExit(f'ERROR: {exc}\nNothing was started.')
        temperature_mode = 'active' if args.temperature_sop_candidate else 'shadow'
        temperature_label = (temperature_sop.SOURCE_RTD if args.device == 'hardware' else
                             temperature_sop.SOURCE_MOCK)
        args.temperature_candidate_info = dict(temperature_model.describe(), mode=temperature_mode,
                                               source=temperature_label,
                                               applied_to_propulsion=temperature_mode == 'active')
        print(f"TEMPERATURE SOP {temperature_mode.upper()}: {temperature_sop.LABEL.replace(chr(0x2014), '-')}"
              f"{' - IN CONTROL' if temperature_mode == 'active' else ' - LOGGED ONLY, propulsion unchanged'}. "
              f'Assumed cell share '
              f'{1000 * temperature_model.cell_resistance_25C_ohm:g} mOhm of R0 {1000 * params.r0_ohm:g} mOhm; '
              f'k(T) {dict(zip(temperature_model.points_C, (round(k, 3) for k in temperature_model.k_points)))}; '
              f'R(T) data {temperature_model.range_C[0]:g}-{temperature_model.range_C[1]:g} C; '
              f'current derating: full {temperature_model.cold_full_current_C:g}-'
              f'{temperature_model.hot_full_current_C:g} C, 0 at {temperature_model.operating_range_C[0]:g} / '
              f'{temperature_model.operating_range_C[1]:g} C; '
              f'input: {temperature_label}'
              + (f' {args.mock_temperature_C:g} C.' if args.mock_temperature_C is not None else '.'))
    return temperature_model, temperature_mode, temperature_label


def run(args):
    import ocv_check                       # standard library only; the OCV curve is loaded only when needed
    start_wall = dt.datetime.now()
    args.started_wall_time = start_wall.isoformat(timespec='microseconds')
    stamp = start_wall.strftime('%Y%m%d_%H%M%S')
    out = args.output_dir or ROOT / '.local' / 'battery-bench' / stamp
    ocv_reference_path = ocv_reference = continuation = None
    if args.propulsion_feedback:
        # The initial SOC and the SOP model both use the OCV curve: fail before any port or file is opened.
        try:
            ocv_reference_path, ocv_reference = load_ocv_reference()
            ocv_policy = ocv_check.OcvCheckPolicy.from_reference(ocv_reference, min_rest_s=args.ocv_min_rest_s)
        except (OcvReferenceError, ValueError) as exc:
            raise SystemExit(f'ERROR: {exc}\n--propulsion-feedback needs a valid OCV reference; nothing was started.')
        ocv_policy_source = 'ocv_reference'
        import battery_feedback as bf
        default_sop = {'10A': bf.DEFAULT_SOP_CONFIG_10A, '6A': bf.DEFAULT_SOP_CONFIG_6A}.get(
            args.limits.profile, bf.DEFAULT_SOP_CONFIG)
        sop_path = Path(args.sop_config or default_sop)
        configured_params = bf.load_sop_parameters(sop_path)
        # The SOP may not assume more than this run's stage limits allow (tighter value wins; recorded).
        params, sop_constraints = bf.constrain_to_bench(configured_params, args.limits)
        charge_params = charge_constraints = charge_path = None
        if getattr(args, 'charge_sop', False):
            import charge_sop
            charge_path = Path(args.charge_sop_config or bf.DEFAULT_CHARGE_SOP_CONFIG)
            charge_params, charge_constraints = bf.constrain_charge_to_bench(
                charge_sop.load_charge_parameters(charge_path), args.limits)
        if args.continue_from is not None:   # validated before any port or file is opened
            import soc_continuity
            try:
                continuation = soc_continuity.load_continuation(
                    args.continue_from, out, device=args.device, sop_parameters=dataclasses.asdict(params),
                    ocv_reference_id=ocv_reference.reference_id, now_wall=start_wall)
            except soc_continuity.ContinuationError as exc:
                raise SystemExit(f'ERROR: cannot continue from {args.continue_from}: {exc}\nNothing was started.')
    else:
        # Plain run: the default criteria equal the shipped reference values (pinned by a test);
        # the curve itself is loaded on the first OCV CHECK.
        ocv_policy = ocv_check.OcvCheckPolicy(min_rest_s=args.ocv_min_rest_s).validate()
        ocv_policy_source = 'bench_defaults_until_first_ocv_check'
    out.mkdir(parents=True, exist_ok=True)
    session = None
    receiver = child = None
    firmware_check = None                      # 6A / 10A hardware: ESP32 PROFILE handshake before ARM
    if args.device == 'mock':
        cell_model = None
        if getattr(args, 'mock_cell_model', 'fixed') == 'ocv-rc':
            _ref_path, ref = load_ocv_reference()
            start = args.mock_cell_soc if args.mock_cell_soc is not None else args.initial_soc
            cell_model = MockCell(ref.voltage, start)
            args.mock_cell_info = dict(cell_model.describe(), initial_soc=start)
            print('MOCK cell: candidate OCV(SOC) + R0 0.085 ohm + RC 0.05 ohm / 40 s (mock values, not validated)')
        bench = MockBench(eload_max_A=CURRENT_PROFILES[args.limits.profile]['eload_max_A'], cell_model=cell_model)
        if args.mock_temperature_C is not None:
            bench.temp_C = args.mock_temperature_C
        load = bench
        last_mock = [0.0]

        def next_sample():  # the APS380 ESP32 firmware streams at 10 Hz; emulate that rate
            if time.perf_counter() - last_mock[0] < 0.1:
                return None
            last_mock[0] = time.perf_counter()
            return bench.sample()
    else:
        if args.limits.profile in FIRMWARE_HANDSHAKE_PROFILES:
            # The firmware boots in PROFILE 5A: ask for 6A / 10A and verify the reply before ARM (firmware_profile.py).
            import firmware_profile
            firmware_check = firmware_profile.FirmwareProfileCheck(args.limits.profile)
        session = esp32_session(args.esp32_port, out / 'esp32',
                                send=(firmware_check.command,) if firmware_check else ())
        if firmware_check:
            firmware_check.start()
        threading.Thread(target=session.read_loop, daemon=True, name='esp32',
                         kwargs={'on_line': firmware_check.on_line} if firmware_check else {}).start()
        # Wait briefly for the first ESP32 line so a dead link is reported at startup, not at ARM.
        deadline = time.perf_counter() + 3.0
        while time.perf_counter() < deadline and session.meta['stop_reason'] is None:
            with session.lock:
                if session.state.counts['DATA']:
                    break
            time.sleep(0.05)
        with session.lock:
            got = session.state.counts['DATA']
        if session.meta['stop_reason']:
            print(f"WARNING: ESP32 link failed on {args.esp32_port}: {session.meta['stop_reason']}. "
                  'ARM will be rejected. QUIT, fix the port, and restart.')
        elif not got:
            print(f'WARNING: no ESP32 DATA on {args.esp32_port} within 3 s. The board may be stuck '
                  '(press its EN/RST button or replug its USB). ARM will be rejected until data arrives.')
        else:
            print(f'ESP32 streaming on {args.esp32_port} ({got} lines in the first seconds).')
        load = Bk8500Load(args.eload_port, args.limits.eload_max_A, baud=args.eload_baud)
        next_sample = esp32_sample_source(session, args.cell_positive)

    ctrl = BenchController(load, args.limits)
    if firmware_check is not None:
        firmware_check.on_change = lambda state, reason: (ctrl._event('FIRMWARE_PROFILE', state=state, reason=reason),
                                                          print(f'ESP32 firmware PROFILE {args.limits.profile} check: {state} - {reason}'))
        ctrl.arm_guard = lambda: firmware_check.arm_error(session.meta['stop_reason'])
        ctrl._event('FIRMWARE_PROFILE', **firmware_check.snapshot())   # state so far (the reply may be in)
    readback = None
    if args.eload_readback_hz:
        import eload_readback
        readback = eload_readback.EloadReadback(load.measure_once, args.eload_readback_hz, ctrl._append,
                                                ctrl.clock, baud=args.eload_baud if args.device == 'hardware'
                                                else None)
    args.ocv_check_policy = dict(dataclasses.asdict(ocv_policy), source=ocv_policy_source)
    rest = ocv_check.RestTracker(ocv_policy)
    observer = feedback = feedback_info = None
    if args.propulsion_feedback:
        from vehicle_power_limit import PowerFeedback
        if continuation is not None:
            initial = continuation['soc']                     # exact float from the previous SOC_FINAL
        elif args.initial_soc is not None:
            initial = args.initial_soc
        else:
            initial = ocv_reference.soc_from_ocv(args.initial_ocv_V)
        observer = bf.MeasuredSocObserver(params.capacity_Ah, initial,
                                          stale_s=max(0.5, args.limits.esp32_stale_s),
                                          on_event=lambda name, **fields: ctrl._event(name, **fields))
        temperature_model, temperature_mode, temperature_label = temperature_sop_setup(args, params)
        policy = bf.MeasuredRintPolicy(params, observer, args.demand_gain, lambda: ctrl.state,
                                       temperature_model=temperature_model,
                                       temperature_source=(lambda: ctrl.last_sample) if temperature_model else None,
                                       temperature_mode=temperature_mode,
                                       temperature_source_label=temperature_label,
                                       charge_parameters=charge_params, current_basis=args.sop_current_basis,
                                       voltage_guard={'margin_V': 0.05} if args.sop_voltage_guard else None,
                                       measurement_source=lambda: ctrl.last_sample)
        # --unified-soc: every feedback packet also carries the measured cell SOC (APS380POWER2/4).
        # --charge-sop: every packet also carries the charge availability (APS380POWER3/4).
        feedback = PowerFeedback(policy, send_soc=bool(args.unified_soc), send_charge=charge_params is not None)
        feedback_info = {'soc_init': soc_init_record(args, initial, ocv_reference_path, ocv_policy.min_rest_s,
                                                     ocv_policy.reference_rest_s, continuation),
                         'sop_config': str(sop_path), 'sop_parameters': dataclasses.asdict(params),
                         'sop_current_basis': args.sop_current_basis,
                         'sop_voltage_guard': {'margin_V': 0.05} if args.sop_voltage_guard else None,
                         'sop_configured_parameters': dataclasses.asdict(configured_params),
                         'sop_runtime_constraints': sop_constraints,
                         'policy': policy.describe(), 'observer_stale_s': observer.stale_s}
        if sop_constraints['tightened']:
            print("SOP limited to this run's bench limits: " + ', '.join(
                f"{name} {f['configured']:g} -> {f['effective']:g} (--{f['bench_limit_name'].replace('_', '-')})"
                for name, f in sop_constraints['fields'].items() if f['tightened']) +
                '. TORCS gets no more propulsion than this cell current/voltage window supplies.')
        if charge_params is not None:
            feedback_info.update(charge_sop={'config': str(charge_path), 'parameters': dataclasses.asdict(charge_params),
                                              'runtime_constraints': charge_constraints,
                                              'status': 'MOCK ONLY; unvalidated charge-side Rint SOP (regen headroom)'})
            print(f'Charge-side SOP ON (mock only, unvalidated): charge <= {charge_params.maximum_charge_A:g} A, '
                  f'terminal <= {charge_params.maximum_voltage_V:g} V with R0 {params.r0_ohm + params.r0_margin_ohm:g} ohm '
                  f'and OCV margin {params.ocv_margin_V:g} V; TORCS regeneration (brake pedal and lift-off) is capped.')
        print(f"Initial SOC {100 * initial:.1f} % ({feedback_info['soc_init']['method']}, "
              f"{feedback_info['soc_init']['qualification']}; an estimate, not a measurement).")
        if continuation is not None:
            print(f"Continuing from {continuation['previous_run']} (SOC_FINAL {continuation['soc']!r}); "
                  f"chain origin: {(continuation['chain_origin'] or {}).get('run')}.")
            for warning in continuation['warnings']:
                print('WARNING: ' + warning)
        print(f'Propulsion feedback ON: initial SOC {initial:.3f}, gain {args.demand_gain:g}, '
              f'SOP max {params.maximum_discharge_A} A / floor {params.minimum_voltage_V} V / R0 {params.r0_ohm} ohm')
        if args.unified_soc:
            print('Unified battery SOC ON: TORCS uses the measured cell SOC as the vehicle battery state.')
    args.scaling_summary = None
    if getattr(args, 'power_ratio', None) is not None:
        import power_scaling
        args.scaling_summary = power_scaling.for_ratio(
            args.power_ratio, args.limits, charge_ratio=getattr(args, 'charge_power_ratio', None))[2]
        print(power_scaling.describe(args.scaling_summary))
    if args.demand == 'torcs':
        receiver, child, ctrl.demand_fn = start_torcs(args, out, feedback)
    (out / 'config.json').write_text(json.dumps(bench_config(args, feedback_info), indent=2), encoding='utf-8')
    sink = ctrl.event_sink = JsonlEventSink(out / 'control.jsonl')
    print(f'Battery bench ({args.device.upper()}, demand={args.demand}, {args.command_hz:g} Hz commands, '
          f'slew {args.limits.slew_A_per_s:g} A/s). Output: {out}')
    print(f'Stage limits: charge <= {args.limits.charge_max_A} A, discharge <= {args.limits.discharge_max_A} A, '
          f'e-load <= {args.limits.eload_max_A} A, cell {args.limits.v_min}-{args.limits.v_max} V')
    print('E-load input is OFF. Procedure: cell DISCONNECTED, PSU ON (voltage = cell voltage, 1 A) -> '
          + ARM_PHRASE + ' -> connect cell -> CONNECTED -> RUNNING -> SET ... -> STOP -> disconnect cell '
          '-> DISCONNECTED -> PSU OFF.')
    print(HELP)
    commands = []
    quit_event = threading.Event()

    def console():
        while not quit_event.is_set():
            try:
                commands.append(input('BATTERY> ').strip())
            except EOFError:
                commands.append('STOP')
                return

    threading.Thread(target=console, daemon=True).start()

    def handle(cmd):
        nonlocal ocv_reference, rest
        up = cmd.upper()
        if up == ARM_PHRASE:
            print(ctrl.arm())
        elif up.startswith('SET '):
            try:
                print(ctrl.set_cell(float(cmd.split()[1])))
            except (IndexError, ValueError):
                print('Usage: SET <amps>, e.g. SET -0.25 (discharge) or SET 0.25 (charge)')
        elif up == 'CONNECTED':
            print(ctrl.connected())
        elif up == 'DISCONNECTED':
            print(ctrl.disconnected())
        elif up == 'NEUTRAL':
            print(ctrl.toggle_hold())
        elif up == 'STOP':
            print(ctrl.stop())
        elif up == 'STATUS':
            print(ctrl.status())
            if readback is not None:
                r = readback.stats()
                print(f"  BK8500 readback {r['rate_hz']:g} Hz: {r['ok']} ok, {r['errors']} errors, "
                      f"{r['skipped_no_slot']} waits for a free slot, max query {r['max_query_s']} s"
                      + ('' if r['enabled'] else f" | STOPPED: {r['disabled_reason']}"))
            r = rest.snapshot()
            print(f"  Rest: {'%.0f s' % r['rest_s'] if r['at_rest'] else 'no (' + str(r['last_break']) + ')'} "
                  f"(|I| <= {rest.policy.rest_current_A * 1000:.0f} mA)")
            if feedback is not None:
                snap, last = observer.snapshot(), feedback.latest
                print(f"  SOC {100 * snap['soc']:.2f}% (gaps {snap['gaps']}) | SOP "
                      f"{last.get('sop_max_discharge_W', float('nan')):.2f} W | TORCS availability "
                      f"requested {last.get('vehicle_limit_requested_fraction', float('nan')):.3f} applied "
                      f"{last.get('vehicle_limit_applied_fraction', float('nan')):.3f} "
                      f"({last.get('vehicle_limit_state', '-')}) {feedback.error}")
        elif up == 'OCV CHECK':
            if ocv_reference is None:          # plain run: load the curve now; a failure never stops the bench
                try:
                    _path, loaded = load_ocv_reference()
                    reference_policy = ocv_check.OcvCheckPolicy.from_reference(loaded, min_rest_s=args.ocv_min_rest_s)
                except (OcvReferenceError, ValueError) as exc:
                    ctrl._event('OCV_CHECK_ERROR', error=str(exc))
                    print(f'OCV CHECK unavailable: {exc}. Nothing was recorded as a check; the bench keeps running.')
                    return
                ocv_reference = loaded
                if reference_policy != rest.policy:
                    rest = ocv_check.RestTracker(reference_policy)
                    ctrl._event('OCV_REST_TRACKING_RESTARTED', policy=dataclasses.asdict(reference_policy))
                    print('OCV reference rest criteria differ from the bench defaults: rest tracking restarted.')
            connected =(ctrl.cell_connected and ctrl.state in ('STARTING', 'RUNNING', 'SAFE_HOLD')
                         and not ctrl.disconnect_probe)
            record = ocv_check.ocv_check(ocv_reference, rest, ctrl.last_sample, time.perf_counter(),
                                         args.limits.esp32_stale_s, connected, ctrl.state,
                                         cc=observer.snapshot() if observer is not None else None,
                                         soc_init=feedback_info['soc_init'] if feedback_info else None)
            ctrl._event('OCV_CHECK', **record)
            print(ocv_check.describe(record))
            if observer is None:
                print('  (No Coulomb-counted SOC: start with --propulsion-feedback and an initial SOC to compare.)')
        elif up == 'RESET POWER':
            if feedback is None:
                print('Propulsion feedback is not enabled.')
            else:
                feedback.request_reset()
                print('Propulsion RESET requested (applies while the bench is RUNNING with fresh data).')
        elif up == 'QUIT':
            if ctrl.state in ('DISARMED', 'OFF'):
                quit_event.set()
            else:
                print(f'Cannot quit in {ctrl.state}: type STOP and switch the PSU off first.')
        elif args.device == 'mock' and up in ('PSU ON', 'PSU OFF'):
            bench.psu_on = up == 'PSU ON'
            print(f'(mock) PSU output {"ON" if bench.psu_on else "OFF"}')
        elif args.device == 'mock' and up.startswith('MOCK TEMP'):
            arg = up[len('MOCK TEMP'):].strip()
            if arg == 'NAN':
                bench.temp_C, bench.rtd_fault = math.nan, None
            elif arg == 'FAULT':
                bench.rtd_fault = 1
            elif arg == 'OK':
                bench.rtd_fault = None
            else:
                try:
                    value = float(arg)
                    if not math.isfinite(value):
                        raise ValueError
                    bench.temp_C = value
                except ValueError:
                    print('Usage: MOCK TEMP <C> | NAN | FAULT | OK (mock bench only)')
                    return
            ctrl._event('MOCK_TEMPERATURE', temp_C=None if math.isnan(bench.temp_C) else bench.temp_C,
                        rtd_fault=bench.rtd_fault)
            print(f'(mock) injected temperature {bench.temp_C} C, RTD fault {bench.rtd_fault} (simulation only)')
        elif args.device == 'mock' and up in ('CELL ON', 'CELL OFF'):
            bench.cell_connected = up == 'CELL ON'
            print(f'(mock) cell {"connected" if bench.cell_connected else "disconnected"}')
        elif cmd:
            print('Unknown. ' + HELP)

    interrupts = 0
    period = 1.0 / args.command_hz
    next_cmd = time.perf_counter()
    try:
        while not quit_event.is_set():
            try:
                while commands:
                    handle(commands.pop(0))
                if quit_event.is_set():
                    break
                try:
                    sample = next_sample()
                except Exception as exc:  # never let a sensing hiccup end the program
                    print(f'ESP32 sample error: {exc!r}')
                    sample = None
                if sample is not None:
                    ctrl.step(sample)          # safety path at the ESP32 rate (10 Hz)
                    rest.update(sample)        # OCV CHECK bookkeeping only
                    if observer is not None:
                        observer.update(sample)
                else:
                    ctrl.check_stale()
                now = time.perf_counter()
                if now >= next_cmd:
                    ctrl.command_tick()        # fast path: e-load setpoint at command_hz
                    next_cmd = max(next_cmd + period, now)
                if readback is not None:       # optional analysis readback, only in a free slot before next_cmd
                    readback.poll(ctrl.state, next_cmd, ctrl.setpoint_A)
                time.sleep(0.005)
            except KeyboardInterrupt:
                interrupts += 1
                if interrupts >= 2 or ctrl.state in ('DISARMED', 'OFF'):
                    break  # second Ctrl+C: leave now (warning printed below)
                print('Ctrl+C: STOP requested. The e-load keeps following the PSU so the cell stays at ~0 A.\n'
                      '>>> Switch the PSU OFF; the program exits by itself once the e-load is off. '
                      'Ctrl+C again to force exit. <<<')
                ctrl.stop('operator_interrupt')
            if ctrl.state == 'OFF' and interrupts:
                break
    finally:
        try:
            if session is not None:
                session.stop_event.set()
                session.finish()
            if receiver is not None:
                stage = 'TORCS receiver shutdown'
                try:
                    if feedback is not None:
                        feedback.request_stop()  # command zero propulsion before closing
                        time.sleep(0.3)
                    receiver.begin_shutdown()
                    if child is not None and child.poll() is None:
                        child.terminate()
                        child.wait(timeout=10)
                    # close() also writes telemetry/live_profile.csv, timing_report.* and live_profile.png
                    stage = 'TORCS receiver close / telemetry report'
                    receiver.close()
                except Exception as exc:  # never block the e-load warning/cleanup below
                    shutdown_error(ctrl, stage, exc)
            if readback is not None:
                readback.finish()
                stats = readback.stats()
                print(f"BK8500 readback: {stats['ok']} readings, {stats['errors']} errors"
                      + ('' if stats['enabled'] else f"; stopped: {stats['disabled_reason']}"))
            if ctrl.state not in ('DISARMED', 'OFF'):
                print(f'WARNING: exiting in {ctrl.state}. The e-load keeps its last setpoint '
                      f'({ctrl.setpoint_A:.3f} A). Switch the PSU off, then the e-load input off by hand.')
            load.close()
        finally:
            if observer is not None:      # after the devices are closed: no sample can follow SOC_FINAL
                try:
                    record_soc_final(ctrl, observer, feedback_info['soc_init'], out, args.device,
                                     dataclasses.asdict(params), ocv_reference.reference_id)
                except Exception as exc:  # never block saving control.jsonl
                    shutdown_error(ctrl, 'SOC_FINAL', exc)
            mode = sink.finish(ctrl.events)
            note = ' (rewritten at exit after a live write error)' if mode == 'rewritten' else ''
            print(f'Saved control.jsonl in {out}{note}')
    return 0


def main(argv=None):
    return run(parse_args(argv))


if __name__ == '__main__':
    sys.exit(main())
