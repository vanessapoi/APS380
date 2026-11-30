"""Offline analysis of battery-bench run folders (.local/battery-bench/<stamp>/). Never opens ports.

Inputs (read only, never modified):
    config.json, control.jsonl, esp32/raw.log, esp32/summary.json, telemetry/received.jsonl
Outputs, per run, in a separate folder (default .local/battery-analysis/<run>/):
    timeline.csv          10 Hz grid, one row per ESP32 sample processed by the bench, with the
                          latest command and TORCS telemetry joined "as of" that time (ages kept)
    commands.csv          every e-load command (20 Hz) with the matched pre-gain TORCS current
    tracking_metrics.csv  requested vs applied vs measured cell current, by segment
    readback_pairs.csv    BK8500 measured-current readbacks paired with ESP32 CH1 (runs with --eload-readback-hz)
    rest_points.csv       live OCV CHECK events and offline rest-end checks (record only)
    events.csv            bench events, ESP32 firmware events and safe-hold reasons
    summary.json          every metric with its basis, plus inputs, settings, assumptions, limitations
    report.md             short human-readable summary of summary.json
    *.png                 figures for the report
A runs_overview.csv / runs_overview.json compares all analyzed runs (settings and initial SOC).

Every metric carries a basis:
    measured       ESP32 INA3221 samples (CH1 e-load, CH2 PSU, CH3 cell, bus voltage), and the BK8500's own
                   current reading when the run enabled the optional readback
    commanded      values the bench sent or requested (setpoints, requests); not a measurement
    simulated      TORCS telemetry (vehicle model output)
    computed       arithmetic on the above (integrals, residuals, replays)
    estimate       model- or assumption-based (OCV-SOC, SOP, delay, offsets)
    not_available  the data needed was not recorded in this run
Currents are charging-positive for the cell (I_cell = I_PSU - I_eload), as everywhere in the bench.
"""
import argparse
import bisect
import csv
import datetime as dt
import hashlib
import json
import math
import statistics
import sys
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for extra in (HERE, HERE.parent / 'esp32', HERE.parent / 'bk8500', ROOT / 'aps380_torcs_starter'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import battery_bench as bench                      # noqa: E402  Sample, kcl_error, load_ocv_reference
import battery_feedback as feedback                # noqa: E402  MeasuredSocObserver, SOP parameters
import eload_readback                              # noqa: E402  BK8500 readback pairing and metrics
import ocv_check                                    # noqa: E402  RestTracker, ocv_check()
import soc_continuity                               # noqa: E402  SOC_FINAL, run start times
from analyze_session import error_metrics          # noqa: E402  bench/bk8500 tracking metrics
from esp32_monitor import ParseError, parse_line   # noqa: E402  ESP32 protocol parser
from validate_ev_drive import phase_summary        # noqa: E402  TORCS drive phases

SCHEMA = 'aps380-bench-analysis-v1'
DEFAULT_ROOT = ROOT / '.local' / 'battery-bench'
DEFAULT_OUTPUT = ROOT / '.local' / 'battery-analysis'
CONNECTED_STATES = ('STARTING', 'RUNNING', 'SAFE_HOLD')

# Analysis settings (recorded in summary.json -> settings.analysis).
SETTINGS = dict(
    command_max_age_s=0.2,          # a command older than this is not the one in force (20 Hz nominal)
    telemetry_max_age_s=0.5,        # bench demand_stale_s default
    esp32_gap_s=0.15,               # 10 Hz nominal; a longer step is a missing sample
    zero_band_A=0.05,               # |request| <= this is the near-zero segment (bench neutral band)
    steady_request_s=1.0,           # request within zero_band_A over this window -> steady-state segment
    steady_setpoint_s=0.5,          # e-load setpoint unchanged this long -> steady for sensing check
    steady_setpoint_tol_A=0.001,
    gain_ratio_tol=0.01,            # demand_raw / (gain * TORCS pre-gain current) within 1 %
    gain_min_pre_gain_A=0.02,       # skip near-zero pre-gain currents in the gain check
    delay_search_s=(0.0, 1.0),
    delay_step_s=0.01,
    min_rest_report_s=30.0,
    limited_fraction=0.999,         # vehicle_limit_applied_fraction below this counts as limited
)

# Fixed categorical order (dataviz reference palette, light surface).
COLORS = dict(blue='#257de0', orange='#f47230', aqua='#00b894', yellow='#f2a600', magenta='#ee7fac',
              green='#008a17', violet='#6a4ce2', red='#ec4647', gray='#8c8c8c', ink='#191919')


# --------------------------------------------------------------------------------------------- utils

def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def fnum(value):
    """Float or NaN."""
    return float(value) if finite(value) else math.nan


def rounded(value, digits=6):
    if isinstance(value, float):
        return round(value, digits) if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: rounded(v, digits) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [rounded(v, digits) for v in value]
    if isinstance(value, np.generic):
        return rounded(value.item(), digits)
    return value


def file_info(path):
    if not path.exists():
        return {'path': str(path), 'present': False}
    data = path.read_bytes()
    return {'path': str(path), 'present': True, 'bytes': len(data), 'lines': data.count(b'\n'),
            'sha256': hashlib.sha256(data).hexdigest()}


def as_of(times, t):
    """Index of the last element with times[i] <= t, or None."""
    i = bisect.bisect_right(times, t) - 1
    return i if i >= 0 else None


def trapz_ah(t_s, i_a, max_dt_s=1.0):
    """Trapezoidal charge in Ah; steps longer than max_dt_s are not integrated (same rule as the observer)."""
    total = 0.0
    for k in range(1, len(t_s)):
        step = t_s[k] - t_s[k - 1]
        if 0 < step <= max_dt_s and finite(i_a[k]) and finite(i_a[k - 1]):
            total += (i_a[k] + i_a[k - 1]) / 2 * step / 3600.0
    return total


def stats(values):
    v = np.array([x for x in values if finite(x)], dtype=float)
    if not len(v):
        return {'n': 0}
    return {'n': int(len(v)), 'mean': float(v.mean()), 'median': float(np.median(v)), 'std': float(v.std()),
            'min': float(v.min()), 'max': float(v.max()), 'p95_abs': float(np.percentile(abs(v), 95))}


# ---------------------------------------------------------------------------------------------- load

class RunData:
    """Everything read from one run folder; plain lists of dicts, nothing modified on disk."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.name = self.folder.name
        self.limitations = []
        paths = dict(config=self.folder / 'config.json', control=self.folder / 'control.jsonl',
                     esp32_raw=self.folder / 'esp32' / 'raw.log',
                     esp32_summary=self.folder / 'esp32' / 'summary.json',
                     telemetry=self.folder / 'telemetry' / 'received.jsonl')
        self.inputs = {key: file_info(path) for key, path in paths.items()}
        self.config = json.loads(paths['config'].read_text(encoding='utf-8')) if paths['config'].exists() else {}
        if not self.config:
            self.limitations.append('config.json missing: settings unknown.')
        self.events = ([json.loads(line) for line in paths['control'].read_text(encoding='utf-8').splitlines()
                        if line.strip()] if paths['control'].exists() else [])
        self.cycles = [e for e in self.events if e.get('event') == 'cycle' and e.get('t_ms') is not None]
        self.cmds = [e for e in self.events if e.get('event') == 'cmd']
        self.readbacks = [e for e in self.events if e.get('event') == 'eload_readback' and finite(e.get('measured_A'))]
        finals = [e for e in self.events if e.get('event') == 'SOC_FINAL']
        self.soc_final = finals[-1] if finals else None
        self.soc_final_unavailable = next((e.get('reason') for e in self.events
                                           if e.get('event') == 'SOC_FINAL_UNAVAILABLE'), None)
        self.cell_connected = any(e.get('event') == 'CELL_CONNECTED' for e in self.events)
        self.esp32_rows, self.esp32_events, self.esp32_parse_errors = self._read_raw(paths['esp32_raw'])
        self.esp32_summary = (json.loads(paths['esp32_summary'].read_text(encoding='utf-8'))
                              if paths['esp32_summary'].exists() else {})
        self.telemetry, self.telemetry_states = self._read_telemetry(paths['telemetry'])

    @staticmethod
    def _read_raw(path):
        rows, events, errors = [], [], 0
        if not path.exists():
            return rows, events, errors
        columns = None
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines():
            parts = line.split('\t', 2)
            if len(parts) != 3:
                continue
            try:
                host_s = float(parts[0])
                kind, payload = parse_line(parts[2], columns)
            except (ValueError, ParseError):
                errors += 1
                continue
            if kind == 'HDR':
                columns = payload
            elif kind == 'DATA':
                rows.append(dict(payload, host_s=host_s))
            elif kind == 'EVENT':
                events.append(dict(payload, host_s=host_s))
        return rows, events, errors

    @staticmethod
    def _read_telemetry(path):
        rows, states = [], []
        if not path.exists():
            return rows, states
        for line in path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            record = json.loads(line)
            if record.get('kind') == 'sample' and record.get('row'):
                rows.append(record['row'])
            elif record.get('kind') == 'state':
                states.append(record)
        return rows, states


# ------------------------------------------------------------------------------------------ settings

def run_settings(run):
    """Bench settings for the run: recorded values first, inferred values labelled as such."""
    cfg = run.config
    limits = cfg.get('limits', {})
    fb_cfg = cfg.get('feedback')
    tel_soc = [r for r in run.telemetry if finite(r.get('measured_soc'))]
    if 'propulsion_feedback' in cfg:
        fb, fb_basis = bool(cfg['propulsion_feedback']), 'recorded (config.json)'
    elif tel_soc:
        fb, fb_basis = True, 'inferred: telemetry carries measured_soc (config.json predates the field)'
    else:
        fb, fb_basis = False, ('inferred: no measured_soc in telemetry' if run.telemetry
                               else 'inferred: no telemetry')
    gains = sorted({r['demand_gain'] for r in run.telemetry if finite(r.get('demand_gain'))})
    sop_params = None
    if fb_cfg and fb_cfg.get('sop_parameters'):
        sop_params, sop_basis = fb_cfg['sop_parameters'], 'recorded (config.json)'
    else:
        import dataclasses
        sop_params = dataclasses.asdict(feedback.load_sop_parameters())
        sop_basis = 'assumed: bench default rint_sop_bench.json (not recorded in config.json)'
    return dict(device=cfg.get('device'), demand=cfg.get('demand'), torcs=cfg.get('torcs'),
                demand_gain=cfg.get('demand_gain'), telemetry_demand_gains=gains,
                command_hz=cfg.get('command_hz'), cell_positive=cfg.get('cell_positive', 'charging'),
                limits={k: limits.get(k) for k in ('charge_max_A', 'discharge_max_A', 'eload_max_A',
                                                   'slew_A_per_s', 'v_min', 'v_max', 'kcl_tolerance_A',
                                                   'psu_nominal_A', 'esp32_stale_s')},
                propulsion_feedback=fb, propulsion_feedback_basis=fb_basis,
                soc_init=(fb_cfg or {}).get('soc_init'), capacity_Ah=sop_params.get('capacity_Ah'),
                sop_parameters_basis=sop_basis, started_wall_time=cfg.get('started_wall_time'),
                data_source=data_source(cfg).get('device'),
                temperature_sop_candidate=bool(cfg.get('temperature_sop_candidate')),
                mock_temperature_C=cfg.get('mock_temperature_C'),
                charge_sop=bool(cfg.get('charge_sop')))


def data_source(cfg):
    """Where the run's values come from, from config.json 'device' (the bench records it for every run)."""
    device = (cfg or {}).get('device')
    if device == 'mock':
        return {'device': 'MOCK', 'physical_measurement': False,
                'label': 'DEVICE: MOCK - simulated bench (MockBench). Currents, voltages, BK8500 readbacks and '
                         'temperatures are simulation outputs, NOT physical measurements.'}
    if device == 'hardware':
        return {'device': 'HARDWARE', 'physical_measurement': True,
                'label': 'DEVICE: HARDWARE - ESP32 / BK8500 readings from the physical bench.'}
    return {'device': 'UNKNOWN', 'physical_measurement': None,
            'label': 'DEVICE: UNKNOWN - config.json has no device; check the run before treating values as measured.'}


def relabel_simulated(obj):
    """MOCK runs: every 'basis' that says measured becomes simulated (summary.json and report)."""
    if isinstance(obj, dict):
        return {k: (v.replace('measured', 'simulated (mock)') if k == 'basis' and isinstance(v, str)
                    else relabel_simulated(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [relabel_simulated(v) for v in obj]
    return obj


def run_labels(cfg):
    """Report/figure labels for runs that are not baseline measurements."""
    labels = []
    if cfg.get('temperature_sop_candidate'):
        labels.append('TEMPERATURE SOP: LITERATURE-BASED CANDIDATE - NOT VALIDATED ON EVE INR18650/35V '
                      f"(injected mock temperature {cfg.get('mock_temperature_C')} C at start; MOCK TEMP may change it)")
    if cfg.get('charge_sop'):
        labels.append('CHARGE-SIDE SOP: unvalidated mock regeneration limit (--charge-sop)')
    return labels


# ------------------------------------------------------------------------------------------ timeline

def connection_flags(run):
    """Per cycle: cell connection as declared to the bench (CELL_CONNECTED until a probe or OFF)."""
    flags, connected = [], False
    for e in run.events:
        name = e.get('event')
        if name == 'CELL_CONNECTED':
            connected = True
        elif name in ('DISCONNECT_PROBE', 'OFF'):
            connected = False
        elif name == 'cycle' and e.get('t_ms') is not None:
            flags.append(connected and e.get('state') in CONNECTED_STATES)
    return flags


TELEMETRY_FIELDS = ('time_s', 'speed_mps', 'longitudinal_mps', 'throttle', 'brake', 'motor_power_W',
                    'motor_torque_Nm', 'motor_radps', 'pack_power_W', 'cell_power_requested_W',
                    'cell_current_unclamped_A', 'cell_current_command_A', 'command_saturated',
                    'measured_soc', 'sop_max_discharge_W', 'sop_max_discharge_A', 'sop_vehicle_fraction',
                    'vehicle_limit_requested_fraction', 'vehicle_limit_applied_fraction', 'vehicle_limit_state',
                    'demand_gain', 'bench_state')


def build_timeline(run, settings):
    """One row per bench cycle (ESP32 sample), with command and telemetry joined as of its host time."""
    flags = connection_flags(run)
    cmd_t = [c['host_s'] for c in run.cmds]
    tel_t = [r['received_qpc_s'] for r in run.telemetry if finite(r.get('received_qpc_s'))]
    tel = [r for r in run.telemetry if finite(r.get('received_qpc_s'))]
    raw_by_t = {r['t_ms']: r for r in run.esp32_rows}
    t0 = run.cycles[0]['host_s'] if run.cycles else 0.0
    rows = []
    for k, c in enumerate(run.cycles):
        sample = bench.Sample(host_s=c['host_s'], t_ms=c['t_ms'], i_eload=fnum(c.get('i_eload')),
                              i_psu=fnum(c.get('i_psu')), i_cell=fnum(c.get('i_cell')),
                              v_cell=fnum(c.get('v_cell')), state=c.get('esp32_state'), src='HW')
        values_ok = all(finite(v) for v in (sample.i_eload, sample.i_psu, sample.i_cell, sample.v_cell))
        row = dict(t_rel_s=c['host_s'] - t0, host_s=c['host_s'], t_ms=c['t_ms'], bench_state=c.get('state'),
                   esp32_state=c.get('esp32_state'), cell_connected=flags[k],
                   i_eload_A=sample.i_eload, i_psu_A=sample.i_psu, i_cell_A=sample.i_cell, v_cell_V=sample.v_cell,
                   # Residual as defined for the report: PSU - e-load - cell (= -kcl_error of the bench).
                   kcl_residual_A=-bench.kcl_error(sample) if values_ok else math.nan,
                   logged_kcl_error_A=fnum(c.get('kcl_error_A')), faults='|'.join(c.get('faults') or []),
                   values_ok=values_ok)
        raw = raw_by_t.get(c['t_ms'])
        row.update(vbus1_V=fnum(raw.get('vbus1_V')) if raw else math.nan,
                   vbus2_V=fnum(raw.get('vbus2_V')) if raw else math.nan,
                   temp_C=fnum(raw.get('temp_C')) if raw else math.nan,
                   fw_cell_chg_Ah=fnum(raw.get('cell_chg_Ah')) if raw else math.nan,
                   fw_cell_dis_Ah=fnum(raw.get('cell_dis_Ah')) if raw else math.nan,
                   raw_i3_A=fnum(raw.get('i3_A')) if raw else math.nan, raw_matched=raw is not None)
        j = as_of(cmd_t, c['host_s'])
        cmd = run.cmds[j] if j is not None else None
        age = c['host_s'] - cmd['host_s'] if cmd else math.nan
        fresh_cmd = cmd is not None and age <= settings['command_max_age_s'] and c.get('state') == 'RUNNING'
        row.update(cmd_age_s=age, cmd_fresh=fresh_cmd,
                   demand_raw_A=fnum(cmd.get('demand_raw_A')) if fresh_cmd else math.nan,
                   request_A=fnum(cmd.get('request_A')) if fresh_cmd else math.nan,
                   eload_setpoint_A=fnum(cmd.get('setpoint_A')) if fresh_cmd else math.nan,
                   psu_meas_for_cmd_A=fnum(cmd.get('psu_meas_A')) if fresh_cmd else math.nan,
                   achievable_cell_A=fnum(c.get('achievable_cell_A')) if c.get('state') == 'RUNNING' else math.nan,
                   eload_saturated=bool(c.get('saturated')) if c.get('state') == 'RUNNING' else False)
        # Cell current implied by the setpoint actually sent (after clamp, e-load saturation and slew).
        row['applied_cell_A'] = row['psu_meas_for_cmd_A'] - row['eload_setpoint_A']
        j = as_of(tel_t, c['host_s'])
        t_row = tel[j] if j is not None else None
        t_age = c['host_s'] - t_row['received_qpc_s'] if t_row else math.nan
        fresh_tel = t_row is not None and t_age <= settings['telemetry_max_age_s']
        row['telemetry_age_s'] = t_age
        row['telemetry_fresh'] = fresh_tel
        for name in TELEMETRY_FIELDS:
            value = t_row.get(name) if fresh_tel else None
            row['tel_' + name] = value if isinstance(value, str) else fnum(value)
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------------- analysis sections

def power_profile(run, timeline, settings):
    """TORCS power -> pre-gain cell current -> gain -> stage clamp -> e-load saturation."""
    if not run.telemetry:
        return {'basis': 'not_available', 'reason': 'no TORCS telemetry in this run'}, []
    gain = settings['demand_gain']
    lim = settings['limits']
    tel = [r for r in run.telemetry if finite(r.get('received_qpc_s'))]
    tel_t = [r['received_qpc_s'] for r in tel]
    cmd_rows, ratios, mismatches = [], [], 0
    for c in run.cmds:
        j = as_of(tel_t, c['host_s'])
        t_row = tel[j] if j is not None else None
        pre = fnum(t_row.get('cell_current_unclamped_A')) if t_row else math.nan
        raw = fnum(c.get('demand_raw_A'))
        ratio = raw / pre if finite(raw) and finite(pre) and abs(pre) >= settings['gain_min_pre_gain_A'] else math.nan
        if finite(ratio):
            ratios.append(ratio)
            if gain and abs(ratio / gain - 1) > settings['gain_ratio_tol']:
                mismatches += 1
        cmd_rows.append(dict(host_s=c['host_s'], t_rel_s=c['host_s'] - (run.cycles[0]['host_s'] if run.cycles else 0),
                             tel_pre_gain_unclamped_A=pre,
                             tel_pre_gain_command_A=fnum(t_row.get('cell_current_command_A')) if t_row else math.nan,
                             tel_age_s=c['host_s'] - t_row['received_qpc_s'] if t_row else math.nan,
                             demand_raw_A=raw, request_A=fnum(c.get('request_A')),
                             eload_setpoint_A=fnum(c.get('setpoint_A')), psu_meas_A=fnum(c.get('psu_meas_A')),
                             gain_ratio=ratio))
    demand = [r['demand_raw_A'] for r in cmd_rows if finite(r['demand_raw_A'])]
    above_charge = sum(1 for d in demand if lim['charge_max_A'] is not None and d > lim['charge_max_A'])
    below_dis = sum(1 for d in demand if lim['discharge_max_A'] is not None and d < -lim['discharge_max_A'])
    running = [r for r in timeline if r['bench_state'] == 'RUNNING']
    sat = sum(1 for r in running if r['eload_saturated'])
    tel_running = [r for r in tel if r.get('bench_state') in (None, 'RUNNING')]
    proto_sat = sum(1 for r in tel_running if r.get('command_saturated'))
    motor = [fnum(r.get('motor_power_W')) for r in tel_running]
    pre = [fnum(r.get('cell_current_unclamped_A')) for r in tel_running]
    result = {
        'basis': 'simulated (TORCS) -> commanded (bench); gain check computed',
        'chain': ('TORCS motor/pack power -> cell_current_unclamped_A (pre-gain, telemetry) x demand_gain '
                  '-> demand_raw_A (gain applied) -> stage clamp [-discharge_max, +charge_max] -> request_A '
                  '-> e-load setpoint clamp [0, eload_max] and slew -> applied cell current'),
        'demand_gain_config': gain,
        'gain_check': {'basis': 'computed', 'commands_compared': len(ratios),
                       'median_ratio': statistics.median(ratios) if ratios else None,
                       'ratio_outside_tolerance': mismatches, 'tolerance': settings['gain_ratio_tol'],
                       'note': 'demand_raw_A / telemetry cell_current_unclamped_A at the command time'},
        'motor_power_kW': stats([m / 1000 for m in motor]),
        'pre_gain_cell_current_A': stats(pre),
        'gain_applied_demand_A': stats(demand),
        'stage_clamp': {'basis': 'commanded', 'commands_with_demand': len(demand),
                        'above_charge_max': above_charge, 'below_minus_discharge_max': below_dis,
                        'fraction_clamped': (above_charge + below_dis) / len(demand) if demand else None},
        'eload_saturation': {'basis': 'commanded', 'running_samples': len(running), 'saturated_samples': sat,
                             'fraction': sat / len(running) if running else None},
        'telemetry_prototype_clamp': {
            'basis': 'simulated', 'samples_saturated': proto_sat, 'samples': len(tel_running),
            'note': ('cell_current_command_A uses the prototype effective_current_config limits; the bench '
                     'uses cell_current_unclamped_A x gain instead, so this clamp did not limit the bench')},
    }
    return result, cmd_rows


def segment_of(row, band):
    r = row['request_A']
    if r < -band:
        return 'propulsion'
    if r > band:
        return 'regen'
    return 'near_zero'


def estimate_delay(run, timeline, valid, settings):
    """Lag (s) that minimizes RMSE between measured cell current and the request shifted later in time."""
    cmd = [(c['host_s'], fnum(c.get('request_A'))) for c in run.cmds if finite(c.get('request_A'))]
    if len(cmd) < 10 or len(valid) < 50:
        return {'basis': 'not_available', 'reason': 'too few commanded/measured samples'}
    ct = np.array([c[0] for c in cmd])
    cv = np.array([c[1] for c in cmd])
    t = np.array([timeline[k]['host_s'] for k in valid])
    m = np.array([timeline[k]['i_cell_A'] for k in valid])
    if float(np.std(cv)) < 0.05:
        return {'basis': 'not_available', 'reason': 'request nearly constant; no dynamics to correlate'}
    lo, hi = settings['delay_search_s']
    lags = np.arange(lo, hi + 1e-9, settings['delay_step_s'])
    rmse = []
    for lag in lags:
        idx = np.searchsorted(ct, t - lag, side='right') - 1
        ok = idx >= 0
        pred = cv[np.clip(idx, 0, None)]
        rmse.append(float(np.sqrt(np.mean((m[ok] - pred[ok]) ** 2))))
    best = int(np.argmin(rmse))
    return {'basis': 'estimate', 'best_lag_s': float(lags[best]), 'at_search_edge': best in (0, len(lags) - 1),
            'rmse_at_best_A': rmse[best],
            'rmse_at_zero_lag_A': rmse[0], 'search_s': [lo, hi], 'step_s': settings['delay_step_s'],
            'note': ('lag of the zero-order-held request (host command time) that best matches the ESP32 cell '
                     'current (host processing time); includes e-load response, slew, ESP32 sampling and '
                     'serial latency; at the edge of the search range it is not a delay estimate')}


def current_tracking(run, timeline, settings):
    lim = settings['limits']
    valid = [k for k, r in enumerate(timeline) if r['bench_state'] == 'RUNNING' and r['cell_connected']
             and r['cmd_fresh'] and r['values_ok'] and finite(r['request_A'])]
    if len(valid) < 2:
        return {'basis': 'not_available', 'reason': 'no RUNNING samples with a fresh command'}, []
    full_scale = lim['discharge_max_A'] or 1.0
    band = settings['zero_band_A']
    steady = []
    for k in valid:       # request held within the band for the previous steady_request_s: steady-state accuracy
        lo = hi = timeline[k]['request_A']
        j, ok = k - 1, True
        while j >= 0 and timeline[k]['host_s'] - timeline[j]['host_s'] <= settings['steady_request_s']:
            r = timeline[j]['request_A']
            if not finite(r):
                ok = False
                break
            lo, hi = min(lo, r), max(hi, r)
            j -= 1
        if ok and j >= 0 and hi - lo <= band:
            steady.append(k)
    groups = {'all': valid,
              'steady_request': steady,
              'propulsion': [k for k in valid if segment_of(timeline[k], band) == 'propulsion'],
              'regen': [k for k in valid if segment_of(timeline[k], band) == 'regen'],
              'near_zero': [k for k in valid if segment_of(timeline[k], band) == 'near_zero'],
              'unclamped_unsaturated': [k for k in valid if not timeline[k]['eload_saturated'] and (
                  not finite(timeline[k]['demand_raw_A'])
                  or abs(timeline[k]['demand_raw_A'] - timeline[k]['request_A']) < 1e-4)]}
    pairs = {'measured_minus_requested': ('i_cell_A', 'request_A'),
             'measured_minus_applied': ('i_cell_A', 'applied_cell_A'),
             'applied_minus_requested': ('applied_cell_A', 'request_A')}
    table, metrics = [], {}
    for comparison, (a, b) in pairs.items():
        metrics[comparison] = {}
        for segment, idx in groups.items():
            err = np.array([timeline[k][a] - timeline[k][b] for k in idx
                            if finite(timeline[k][a]) and finite(timeline[k][b])])
            if len(err) < 2:
                continue
            m = error_metrics(err, full_scale)
            m['n'] = int(len(err))
            metrics[comparison][segment] = m
            table.append(dict(comparison=comparison, segment=segment, **m, full_scale_A=full_scale))
    result = {
        'basis': 'measured (ESP32 CH3) vs commanded (request, setpoint)',
        'definitions': {
            'requested': 'request_A: gain-applied TORCS demand after the stage clamp (bench target)',
            'applied': 'PSU current used for the command (ESP32 CH2) - e-load setpoint sent (after e-load '
                       'clamp and slew): the cell current the setpoint implies',
            'measured': 'ESP32 CH3 cell current (charging positive)',
            'error': 'first minus second, in A; MAE % is of discharge_max_A'},
        'samples_used': len(valid), 'segments_A_band': band, 'metrics': metrics,
        'delay': estimate_delay(run, timeline, valid, settings),
    }
    return result, table


def readback_rows(run):
    """BK8500 readbacks paired with the nearest ESP32 CH1 sample (eload_readback.pair_readbacks rules)."""
    if not run.readbacks:
        return []
    samples = [(c['host_s'], fnum(c.get('i_eload'))) for c in run.cycles]
    changes = sorted([(c['host_s'], c.get('setpoint_A')) for c in run.cmds]
                     + [(c['host_s'], c.get('setpoint_A')) for c in run.cycles], key=lambda x: x[0])
    t0 = run.cycles[0]['host_s'] if run.cycles else 0.0
    rows = eload_readback.pair_readbacks(run.readbacks, samples, changes)
    for row in rows:
        row['t_rel_s'] = row['host_s'] - t0
    return rows


def instrument_readback(run, rows):
    """BK8500 measured current vs ESP32 CH1: offsets and errors, with the pairing and timing basis."""
    cfg = run.config.get('eload_readback') if isinstance(run.config.get('eload_readback'), dict) else None
    events = [e for e in run.events if e.get('event', '').startswith('ELOAD_READBACK')]
    stats_event = next((e for e in reversed(events) if e['event'] == 'ELOAD_READBACK_STATS'), None)
    disabled = next((e for e in events if e['event'] == 'ELOAD_READBACK_DISABLED'), None)
    if not run.readbacks:
        reason = ('readback enabled but no reading recorded' if cfg and cfg.get('enabled') else
                  'readback not enabled in this run (--eload-readback-hz 0)' if cfg is not None else
                  'BK8500 readback is not recorded by the bench in this run')
        return {'basis': 'not_available', 'recorded': False, 'reason': reason,
                'disabled': disabled and disabled.get('reason')}
    paired = [r for r in rows if r['paired']]
    steady = [r for r in paired if r['steady']]
    by_state = {}
    for state in sorted({r['state'] for r in paired if r['state']}):
        by_state[state] = eload_readback.comparison_metrics([r['diff_A'] for r in paired if r['state'] == state])
    query = [r['query_s'] for r in run.readbacks if finite(r.get('query_s'))]
    mock = run.config.get('device') == 'mock'
    return {
        'basis': ('mock (MockBench e-load current) vs mock CH1' if mock else
                  'measured (BK8500 readback) vs measured (ESP32 CH1)'),
        'recorded': True, 'definition': 'difference = BK8500 measured - ESP32 CH1 (A); both positive into the e-load',
        'claim': ('Agreement between two instruments. Neither is a calibrated reference, so the offset is not the '
                  'absolute error of either device. Steady pairs are the basis for offsets; all pairs also contain '
                  'timing differences during setpoint changes.'),
        'readbacks': len(run.readbacks), 'paired': len(paired), 'steady_pairs': len(steady),
        'all_pairs': eload_readback.comparison_metrics([r['diff_A'] for r in paired]),
        'steady': eload_readback.comparison_metrics([r['diff_A'] for r in steady]),
        'by_bench_state': by_state,
        'sign_check': eload_readback.sign_check(rows),
        'pairing': {'rule': f'nearest bench cycle (ESP32 sample) within {eload_readback.PAIR_MAX_DT_S} s',
                    'steady_rule': f'setpoint within {eload_readback.STEADY_TOL_A} A for {eload_readback.STEADY_S} s '
                                   'before the readback and up to the paired sample',
                    'dt_s': stats([r['dt_s'] for r in paired]),
                    'timestamp': 'readback = query midpoint on the bench clock (+/- query_s / 2); sample = bench '
                                 'processing time of the ESP32 sample'},
        'query_s': stats(query), 'config': cfg, 'stats_event': stats_event,
        'errors': sum(1 for e in events if e['event'] == 'ELOAD_READBACK_ERROR'),
        'disabled': disabled and disabled.get('reason'),
    }


def battery_sensing(run, timeline, settings):
    """ESP32 channels vs commanded setpoints; BK8500 readback vs CH1 is reported in instrument_readback."""
    readback_keys = ('eload_meas_A', 'eload_readback_A', 'psu_readback_A')
    has_readback = bool(run.readbacks) or any(k in e for e in run.events for k in readback_keys)
    lim = settings['limits']
    steady, last_change, last_sp = [], None, None
    for k, r in enumerate(timeline):
        sp = r['eload_setpoint_A']
        if not finite(sp):
            last_sp, last_change = None, None
            continue
        if last_sp is None or abs(sp - last_sp) > settings['steady_setpoint_tol_A']:
            last_sp, last_change = sp, r['host_s']
        if r['host_s'] - last_change >= settings['steady_setpoint_s'] and r['values_ok']:
            steady.append(k)
    ch1 = np.array([timeline[k]['i_eload_A'] for k in steady])
    sp = np.array([timeline[k]['eload_setpoint_A'] for k in steady])
    fit = None
    use = sp > 0.2
    if use.sum() >= 10 and np.ptp(sp[use]) > 0.2:
        slope, intercept = np.polyfit(sp[use], ch1[use], 1)
        fit = {'slope': float(slope), 'intercept_A': float(intercept), 'n': int(use.sum()),
               'setpoint_range_A': [float(sp[use].min()), float(sp[use].max())]}
    running = [r for r in timeline if r['bench_state'] == 'RUNNING' and r['values_ok']]
    connected = [r for r in timeline if r['cell_connected'] and r['values_ok']]
    vb = [(r['vbus1_V'], r['vbus2_V'], r['v_cell_V']) for r in connected
          if all(finite(v) for v in (r['vbus1_V'], r['vbus2_V'], r['v_cell_V']))]
    temps = [r['temp_C'] for r in timeline if finite(r['temp_C'])]
    return {
        'basis': 'measured (ESP32) vs commanded; instrument readback ' + ('present' if has_readback else 'not recorded'),
        'instrument_readback_recorded': has_readback,
        'claim': ('Consistency between ESP32 CH1 and the commanded e-load setpoint only; not a measurement-'
                  'accuracy result for either device. BK8500 readback vs CH1, when recorded, is in '
                  'instrument_readback.'),
        'eload_ch1_vs_setpoint_steady': {
            'basis': 'measured vs commanded', 'samples': len(steady),
            'difference_A': stats(ch1 - sp) if len(steady) else {'n': 0}, 'linear_fit_setpoint_gt_0p2A': fit,
            'steady_rule': f"setpoint unchanged (+/-{settings['steady_setpoint_tol_A']} A) for "
                           f">= {settings['steady_setpoint_s']} s"},
        'psu_ch2_running': {'basis': 'measured vs nominal setting', 'nominal_A': lim.get('psu_nominal_A'),
                            'ch2_A': stats([r['i_psu_A'] for r in running]),
                            'note': 'PSU readback not recorded; nominal is the operator CC setting'},
        'bus_voltage_spread_connected': {
            'basis': 'measured', 'vbus1_minus_vcell_V': stats([a - c for a, b, c in vb]),
            'vbus2_minus_vcell_V': stats([b - c for a, b, c in vb]),
            'note': 'channels sit on different sides of their shunts; differences include shunt/wiring drop'},
        'temperature': ({'basis': 'measured', 'C': stats(temps)} if temps else
                        {'basis': 'not_available', 'reason': 'RTD disabled (temp_C is NaN)'}),
    }


def current_balance(run, timeline, settings):
    ok = [r for r in timeline if r['values_ok']]
    if not ok:
        return {'basis': 'not_available', 'reason': 'no complete ESP32 samples'}
    tol = settings['limits'].get('kcl_tolerance_A') or 0.1
    by_state = {}
    for state in sorted({r['bench_state'] for r in ok}):
        by_state[state] = stats([r['kcl_residual_A'] for r in ok if r['bench_state'] == state])
    pre_arm = [r for r in ok if r['bench_state'] == 'DISARMED']
    quiet = [r for r in pre_arm if max(abs(r['i_eload_A']), abs(r['i_psu_A']), abs(r['i_cell_A'])) < 0.05]
    logged = [(r['kcl_residual_A'], r['logged_kcl_error_A']) for r in ok if finite(r['logged_kcl_error_A'])]
    sign_check = max((abs(a + b) for a, b in logged), default=None)
    return {
        'basis': 'computed from measured ESP32 currents',
        'definition': 'residual = I_PSU (CH2) - I_eload (CH1) - I_cell (CH3); 0 if the three channels agree',
        'residual_A_all': stats([r['kcl_residual_A'] for r in ok]),
        'residual_A_by_bench_state': by_state,
        'samples_above_kcl_tolerance': sum(1 for r in ok if abs(r['kcl_residual_A']) > tol), 'kcl_tolerance_A': tol,
        'zero_current_offsets_pre_arm': {
            'basis': 'estimate', 'samples': len(quiet),
            'ch1_eload_A': stats([r['i_eload_A'] for r in quiet]),
            'ch2_psu_A': stats([r['i_psu_A'] for r in quiet]),
            'ch3_cell_A': stats([r['i_cell_A'] for r in quiet]),
            'assumption': ('DISARMED samples with all |I| < 50 mA, assumed true zero current. The PSU or the '
                           'cell may still have been connected, so this is an upper-bound style estimate.')},
        'logged_kcl_error_consistency': {
            'basis': 'computed', 'compared': len(logged), 'max_abs_residual_plus_logged_A': sign_check,
            'note': 'bench logs kcl_error = I_cell - (I_PSU - I_eload) = -residual; expected ~0 (rounding)'},
    }


def replay_soc(run, timeline, settings):
    """Offline Coulomb count with the bench observer; initial SOC recorded or inferred from telemetry."""
    capacity = settings['capacity_Ah']
    soc_init = settings.get('soc_init')
    tel = [r for r in run.telemetry if finite(r.get('measured_soc')) and finite(r.get('received_qpc_s'))]
    if soc_init and finite(soc_init.get('initial_soc')):
        initial, basis = soc_init['initial_soc'], 'recorded (config.json feedback.soc_init)'
    elif tel:
        probe = _replay(run, timeline, capacity, 0.5)
        j = as_of([r['host_s'] for r in timeline], tel[0]['received_qpc_s'])
        initial = tel[0]['measured_soc'] - (probe[j] - 0.5) if j is not None else tel[0]['measured_soc']
        initial = min(1.0, max(0.0, initial))
        basis = 'inferred: first live measured_soc in telemetry minus the replayed change before it'
    else:
        return None, None, 'not_available: no recorded initial SOC and no live SOC in telemetry'
    return _replay(run, timeline, capacity, initial), initial, basis


def _replay(run, timeline, capacity, initial):
    obs = feedback.MeasuredSocObserver(capacity, initial, clock=lambda: 0.0)
    out = []
    for r in timeline:
        obs.update(bench.Sample(host_s=r['host_s'], t_ms=r['t_ms'], i_eload=r['i_eload_A'], i_psu=r['i_psu_A'],
                                i_cell=r['i_cell_A'], v_cell=r['v_cell_V'], state=r['esp32_state'], src='HW'))
        out.append(obs.soc)
    return out


def rest_points(run, timeline, settings, replay):
    """Live OCV_CHECK events plus offline checks at the end of each connected rest (record only)."""
    points = []
    for e in run.events:
        if e.get('event') == 'OCV_CHECK':
            points.append(dict(source='live_OCV_CHECK', host_s=e['host_s'], rest_s=e.get('rest_s'),
                               v_cell_V=e.get('v_cell_V'), i_cell_A=e.get('i_cell_A'), ocv_soc=e.get('ocv_soc'),
                               cc_soc=e.get('cc_soc'), soc_difference_pp=e.get('soc_difference_pp'),
                               qualification=e.get('qualification'), reasons='|'.join(e.get('reasons') or [])))
    try:
        _path, reference = bench.load_ocv_reference()
    except bench.OcvReferenceError as exc:
        return points, f'offline rest checks skipped: {exc}'
    tracker = ocv_check.RestTracker(ocv_check.OcvCheckPolicy.from_reference(reference))
    pending = None

    def flush():
        if pending and pending['rest_s'] >= settings['min_rest_report_s']:
            points.append(pending)

    for k, r in enumerate(timeline):
        sample = bench.Sample(host_s=r['host_s'], t_ms=r['t_ms'], i_eload=r['i_eload_A'], i_psu=r['i_psu_A'],
                              i_cell=r['i_cell_A'], v_cell=r['v_cell_V'], state=r['esp32_state'], src='HW',
                              temp_C=r['temp_C'])
        tracker.update(sample)
        snap = tracker.snapshot()
        if not (snap['at_rest'] and r['cell_connected']):
            flush()
            pending = None
            continue
        if pending and snap['rest_s'] < pending['rest_s']:
            flush()
        cc = {'soc': replay[k]} if replay else None
        rec = ocv_check.ocv_check(reference, tracker, sample, sample.host_s, math.inf, True, r['bench_state'], cc=cc)
        pending = dict(source='offline_rest_end', host_s=r['host_s'], rest_s=rec['rest_s'], v_cell_V=rec.get('v_cell_V'),
                       i_cell_A=rec.get('i_cell_A'), ocv_soc=rec['ocv_soc'], cc_soc=rec['cc_soc'],
                       soc_difference_pp=rec['soc_difference_pp'], qualification=rec['qualification'],
                       reasons='|'.join(rec['reasons']))
    flush()
    return points, None


def soc_final_section(run, replay):
    """The SOC_FINAL record written by the bench at shutdown, checked against the offline replay."""
    final = run.soc_final
    if final is None:
        return {'basis': 'not_available',
                'reason': run.soc_final_unavailable or 'no SOC_FINAL in control.jsonl (no feedback, older bench, or '
                                                       'abnormal exit)'}
    return {'basis': 'computed (bench observer at shutdown, full precision)', 'soc': final.get('soc'),
            'end_wall_time': final.get('end_wall_time'), 'last_sample_wall_time': final.get('last_sample_wall_time'),
            'exit_clean': final.get('exit_clean'), 'bench_state_at_exit': final.get('bench_state_at_exit'),
            'chain_origin': final.get('chain_origin'),
            'replay_end_minus_recorded_pp': (100 * (replay[-1] - final['soc'])
                                             if replay and finite(final.get('soc')) else None)}


def soc_sop(run, timeline, settings):
    replay, initial, basis = replay_soc(run, timeline, settings)
    connected = [r for r in timeline if r['cell_connected']]
    net_ah = trapz_ah([r['host_s'] for r in connected], [r['i_cell_A'] for r in connected])
    # Same-sensor cross-check: the firmware integrates CH3 itself (cell_chg_Ah / cell_dis_Ah).
    fw = [r for r in connected if finite(r['fw_cell_chg_Ah']) and finite(r['fw_cell_dis_Ah'])]
    fw_net = ((fw[-1]['fw_cell_chg_Ah'] - fw[0]['fw_cell_chg_Ah']) - (fw[-1]['fw_cell_dis_Ah'] - fw[0]['fw_cell_dis_Ah'])
              if len(fw) >= 2 else None)
    bench_net = trapz_ah([r['host_s'] for r in fw], [r['i_cell_A'] for r in fw]) if len(fw) >= 2 else None
    tel = [r for r in run.telemetry if finite(r.get('measured_soc')) and finite(r.get('received_qpc_s'))]
    live_vs_replay = None
    if replay and tel:
        times = [r['host_s'] for r in timeline]
        diffs = []
        for r in tel:
            j = as_of(times, r['received_qpc_s'])
            if j is not None:
                diffs.append(100 * (r['measured_soc'] - replay[j]))
        live_vs_replay = {'basis': 'computed', 'compared': len(diffs),
                          'max_abs_pp': max((abs(d) for d in diffs), default=None),
                          'note': 'live observer SOC (telemetry) minus offline replay at the same host time'}
    for k, r in enumerate(timeline):
        r['replay_cc_soc'] = replay[k] if replay else math.nan
    points, rest_note = rest_points(run, timeline, settings, replay)
    sop = [r for r in timeline if finite(r['tel_sop_max_discharge_W'])]
    capacity = settings['capacity_Ah']
    result = {
        'basis': 'computed (Coulomb count of measured CH3) and estimate (OCV-SOC, SOP)',
        'capacity_Ah': capacity, 'capacity_basis': settings['sop_parameters_basis'],
        'initial_soc': initial, 'initial_soc_basis': basis,
        'initial_soc_qualification': (settings.get('soc_init') or {}).get('qualification', 'unknown (not recorded)'),
        'net_cell_charge_connected_Ah': net_ah,
        'net_cell_charge_connected_pp': 100 * net_ah / capacity if capacity else None,
        'firmware_counter_cross_check': {
            'basis': 'computed, same sensor (not independent)', 'firmware_net_Ah': fw_net, 'bench_trapz_net_Ah': bench_net,
            'note': 'firmware cell_chg_Ah - cell_dis_Ah change vs bench trapezoid over the same samples'},
        'soc_final': soc_final_section(run, replay),
        'replay_soc': ({'start': replay[0], 'end': replay[-1], 'min': min(replay), 'max': max(replay)} if replay
                       else {'basis': 'not_available'}),
        'live_vs_replay': live_vs_replay,
        'rest_points': {'live_ocv_checks': sum(1 for p in points if p['source'] == 'live_OCV_CHECK'),
                        'offline_rest_ends': sum(1 for p in points if p['source'] == 'offline_rest_end'),
                        'qualifications': {q: sum(1 for p in points if p['qualification'] == q)
                                           for q in ('qualified', 'approximate', 'unqualified')},
                        'note': rest_note or ('OCV-SOC vs CC-SOC at rests; a disagreement between two estimates, '
                                              'not a validated SOC error; never used to correct SOC')},
        'sop_max_discharge_W': ({'basis': 'estimate', **stats([r['tel_sop_max_discharge_W'] for r in sop])} if sop
                                else {'basis': 'not_available'}),
        'propulsion_fraction_running': limit_breakdown(
            [r for r in run.telemetry if r.get('bench_state') in (None, 'RUNNING')], settings),
    }
    return result, points


def limit_breakdown(rows, settings):
    """Split propulsion limiting by cause: SOP model (ACTIVE, requested < 1) vs limiter state (latch/waiting)."""
    rows = [r for r in rows if finite(r.get('vehicle_limit_applied_fraction'))]
    if not rows:
        return {'basis': 'not_available', 'reason': 'no propulsion feedback in this run'}
    cut = settings['limited_fraction']
    n = len(rows)
    states = {}
    for r in rows:
        states[r.get('vehicle_limit_state')] = states.get(r.get('vehicle_limit_state'), 0) + 1
    active = [r for r in rows if r.get('vehicle_limit_state') == 'ACTIVE']
    sop = [r for r in active if finite(r.get('vehicle_limit_requested_fraction'))
           and r['vehicle_limit_requested_fraction'] < cut]
    other = [r for r in rows if r.get('vehicle_limit_state') != 'ACTIVE' and r['vehicle_limit_applied_fraction'] < cut]
    requested = [r['vehicle_limit_requested_fraction'] for r in active if finite(r.get('vehicle_limit_requested_fraction'))]
    return {
        'basis': 'estimate (SOP model) -> commanded to the TORCS limiter; telemetry samples while the bench was RUNNING',
        'samples': n, 'limiter_state_fraction_of_samples': {k: v / n for k, v in states.items()},
        'applied_fraction': stats([r['vehicle_limit_applied_fraction'] for r in rows]),
        'sop_limited_fraction_of_samples': len(sop) / n,
        'min_requested_fraction_active': min(requested) if requested else None,
        'state_limited_fraction_of_samples': len(other) / n,
        'note': ('sop_limited: limiter ACTIVE and the SOP model requested < 1 (expected below ~32.5 % SOC at gain '
                 '4.5). state_limited: propulsion cut by the limiter state (FAULT_STALE latch after 0.5 s without '
                 'feedback until RESET POWER, or WAITING before the first acknowledgement), not by SOP.'),
    }


def vehicle(run, settings):
    tel = [r for r in run.telemetry if r.get('bench_state') in (None, 'RUNNING')]
    if not tel:
        return {'basis': 'not_available', 'reason': 'no TORCS telemetry'}
    t = np.array([fnum(r.get('time_s')) for r in tel])
    v = np.array([fnum(r.get('longitudinal_mps')) for r in tel])
    rows = []
    for k, r in enumerate(tel):
        a = 0.0
        if 0 < k < len(tel) - 1 and t[k + 1] > t[k - 1]:
            a = (v[k + 1] - v[k - 1]) / (t[k + 1] - t[k - 1])
        rows.append({**{key: fnum(r.get(key)) for key in ('time_s', 'longitudinal_mps', 'brake', 'motor_power_W',
                                                         'discharge_Wh', 'charge_Wh')}, 'accel_mps2': a})
    phases = {}
    for p in phase_summary(rows) if len(rows) > 1 else []:
        agg = phases.setdefault(p['phase'], {'segments': 0, 'duration_s': 0.0})
        agg['segments'] += 1
        agg['duration_s'] += p['duration_s']
    speed = [fnum(r.get('speed_mps')) * 3.6 for r in tel]
    dist = float(np.nansum(np.diff(t) * (v[1:] + v[:-1]) / 2)) if len(t) > 1 else 0.0
    return {
        'basis': 'simulated (TORCS telemetry while the bench was RUNNING, or all if bench_state absent)',
        'samples': len(tel), 'sim_duration_s': float(np.nanmax(t) - np.nanmin(t)) if len(t) else 0.0,
        'distance_km': dist / 1000, 'speed_kmh': stats(speed),
        'motor_power_kW': stats([fnum(r.get('motor_power_W')) / 1000 for r in tel]),
        'motor_torque_Nm': stats([fnum(r.get('motor_torque_Nm')) for r in tel]),
        'throttle': stats([fnum(r.get('throttle')) for r in tel]),
        'brake': stats([fnum(r.get('brake')) for r in tel]),
        'power_limit': limit_breakdown(tel, settings),
        'phases': {'basis': 'computed (validate_ev_drive.phase)', 'by_phase': phases},
    }


def data_quality(run, timeline, settings):
    t_ms = [r['t_ms'] for r in timeline]
    steps = [(b - a) / 1000 for a, b in zip(t_ms, t_ms[1:])]
    host_steps = [b['host_s'] - a['host_s'] for a, b in zip(timeline, timeline[1:])]
    running_cmds = [c for c in run.cmds]
    tel = run.telemetry
    seq = [r.get('sequence') for r in tel if isinstance(r.get('sequence'), int)]
    tel_t = [r['received_qpc_s'] for r in tel if finite(r.get('received_qpc_s'))]
    tel_steps = [b - a for a, b in zip(tel_t, tel_t[1:])]
    raw_mismatch = sum(1 for r in timeline if r['raw_matched'] and finite(r['raw_i3_A']) and finite(r['i_cell_A'])
                       and abs(abs(r['raw_i3_A']) - abs(r['i_cell_A'])) > 1e-9)
    sign = [math.copysign(1, r['raw_i3_A']) * math.copysign(1, r['i_cell_A']) for r in timeline
            if r['raw_matched'] and finite(r['raw_i3_A']) and abs(r['i_cell_A']) > 0.05]
    states = {}
    for r in timeline:
        states[r['esp32_state']] = states.get(r['esp32_state'], 0) + 1
    faults = {}
    for r in timeline:
        for f in filter(None, r['faults'].split('|')):
            faults[f] = faults.get(f, 0) + 1
    return {
        'esp32': {'basis': 'measured', 'samples': len(timeline),
                  'gaps_over_s': settings['esp32_gap_s'], 'gaps': sum(1 for s in steps if s > settings['esp32_gap_s']),
                  'max_step_s': max(steps, default=None), 'reboots_or_reorders': sum(1 for s in steps if s <= 0),
                  'samples_with_missing_values': sum(1 for r in timeline if not r['values_ok']),
                  'max_host_step_s': max(host_steps, default=None), 'esp32_state_counts': states,
                  'raw_log_line_counts': run.esp32_summary.get('line_counts'),
                  'raw_log_parse_errors': run.esp32_parse_errors,
                  'firmware_events': len(run.esp32_events)},
        'control_vs_raw_log': {'basis': 'computed', 'cycles_matched_by_t_ms': sum(1 for r in timeline if r['raw_matched']),
                               'cycles': len(timeline), 'i3_magnitude_mismatches': raw_mismatch,
                               'cell_sign_vs_raw_i3': (None if not sign else
                                                       'same' if all(s > 0 for s in sign) else
                                                       'inverted' if all(s < 0 for s in sign) else 'mixed')},
        'commands': {'basis': 'commanded', 'count': len(running_cmds),
                     'with_null_demand': sum(1 for c in running_cmds if c.get('demand_raw_A') is None),
                     'note': ('null demand_raw_A in TORCS mode = no fresh TORCS demand (stale, hold or not yet '
                              'received); the bench then requests 0 A')},
        'telemetry': ({'basis': 'simulated', 'samples': len(tel),
                       'continuity_breaks': sum(1 for r in tel if r.get('continuity_break')),
                       'sequence_gaps': sum(1 for a, b in zip(seq, seq[1:]) if b != a + 1),
                       'max_receive_step_s': max(tel_steps, default=None),
                       'receive_steps_over_stale_s': sum(1 for s in tel_steps if s > settings['telemetry_max_age_s']),
                       'states': [s.get('state') for s in run.telemetry_states]} if tel
                      else {'basis': 'not_available'}),
        'bench_faults_in_cycles': faults,
    }


# --------------------------------------------------------------------------------------------- output

def write_csv(path, rows, columns=None):
    columns = columns or (list(dict.fromkeys(k for r in rows for k in r)) if rows else [])
    with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=columns, restval='', extrasaction='ignore')
        writer.writeheader()
        for r in rows:
            writer.writerow({k: ('' if isinstance(v, float) and not math.isfinite(v) else
                                 round(v, 6) if isinstance(v, float) else v) for k, v in r.items()})


def event_rows(run):
    t0 = run.cycles[0]['host_s'] if run.cycles else 0.0
    rows = [dict(t_rel_s=e['host_s'] - t0, host_s=e['host_s'], source='bench', event=e['event'],
                 detail=json.dumps({k: v for k, v in e.items() if k not in ('host_s', 'event', 'traceback')}))
            for e in run.events if e.get('event') not in ('cycle', 'cmd', 'eload_readback')]   # readbacks: readback_pairs.csv
    rows += [dict(t_rel_s=e['host_s'] - t0, host_s=e['host_s'], source='esp32_firmware',
                  event=f"{e['level']}:{e['code']}:{e['action']}", detail=json.dumps({'value': e['value'], 't_ms': e['t_ms']}))
             for e in run.esp32_events]
    return sorted(rows, key=lambda r: r['host_s'])


def plot_run(out, run, timeline, cmd_rows, points, settings, rb_rows=()):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size': 9, 'axes.grid': True, 'grid.color': '#e6e6e6', 'axes.edgecolor': '#999999',
                         'axes.spines.top': False, 'axes.spines.right': False, 'legend.frameon': False})
    t = np.array([r['t_rel_s'] for r in timeline])
    col = lambda name: np.array([fnum(r[name]) for r in timeline])  # noqa: E731
    running = [r['t_rel_s'] for r in timeline if r['bench_state'] == 'RUNNING']
    lim = settings['limits']
    files = []
    LEGEND = dict(loc='lower left', bbox_to_anchor=(0, 1.0), ncol=4, fontsize=8, borderaxespad=0.2)
    mock = settings.get('data_source') == 'MOCK'
    meas = 'simulated' if mock else 'measured'          # never call MockBench values "measured"
    source = {'MOCK': 'DEVICE: MOCK (simulated, not a measurement)', 'HARDWARE': 'DEVICE: HARDWARE'}.get(
        settings.get('data_source'), 'DEVICE: UNKNOWN')
    if settings.get('temperature_sop_candidate'):
        source += ' | TEMPERATURE SOP CANDIDATE (literature, not EVE-validated)'
    if settings.get('charge_sop'):
        source += ' | CHARGE SOP (mock)'

    def finish(fig, axes, name, title):
        for ax in axes:
            if running:
                ax.axvspan(min(running), max(running), color='#f3f3f3', zorder=0, lw=0)
        axes[-1].set_xlabel('time since first bench sample (s); shaded = bench RUNNING')
        fig.suptitle(f'{run.name}: {title}\n{source}', fontsize=10, x=0.01, ha='left',
                     color='#b3261e' if mock else '#222222')
        fig.savefig(out / name, dpi=130)
        plt.close(fig)
        files.append(name)

    # 1 Power profile: TORCS power, then pre-gain vs gain-applied vs clamped current.
    if run.telemetry and cmd_rows:
        fig, axes = plt.subplots(2, 1, figsize=(10, 6.8), sharex=True, layout='constrained')
        axes[0].plot(t, col('tel_motor_power_W') / 1000, color=COLORS['blue'], lw=1, label='TORCS motor power')
        axes[0].set_ylabel('kW (simulated)')
        axes[0].legend(**LEGEND)
        ct = np.array([r['t_rel_s'] for r in cmd_rows])
        axes[1].plot(ct, [r['tel_pre_gain_unclamped_A'] for r in cmd_rows], color=COLORS['gray'], lw=0.8,
                     label='TORCS cell current, pre-gain (telemetry)')
        axes[1].plot(ct, [r['demand_raw_A'] for r in cmd_rows], color=COLORS['orange'], lw=2.2,
                     label=f"gain-applied demand (x{settings['demand_gain']}; hidden where equal to request)")
        axes[1].plot(ct, [r['request_A'] for r in cmd_rows], color=COLORS['blue'], lw=1, label='request after stage clamp')
        for y in (lim['charge_max_A'], -(lim['discharge_max_A'] or 0)):
            if y:
                axes[1].axhline(y, color=COLORS['ink'], lw=0.8, ls='--')
        axes[1].set_ylabel('cell A (+ = charge)')
        axes[1].legend(**LEGEND)
        finish(fig, axes, 'power_profile.png', 'power profile and current scaling (dashed = stage limits)')

    # 2 Current tracking.
    if any(finite(x) for x in col('request_A')):
        fig, axes = plt.subplots(2, 1, figsize=(10, 6.8), sharex=True, layout='constrained')
        axes[0].plot(t, col('request_A'), color=COLORS['blue'], lw=1, label='requested (commanded)')
        axes[0].plot(t, col('applied_cell_A'), color=COLORS['orange'], lw=0.8, label='applied (setpoint-implied)')
        axes[0].plot(t, col('i_cell_A'), color=COLORS['aqua'], lw=0.8, label=f'{meas} (ESP32 CH3)')
        axes[0].set_ylabel('cell A (+ = charge)')
        axes[0].legend(**LEGEND)
        axes[1].plot(t, col('i_cell_A') - col('request_A'), color=COLORS['violet'], lw=0.8, label=f'{meas} - requested')
        axes[1].set_ylabel('error A')
        axes[1].legend(**LEGEND)
        finish(fig, axes, 'current_tracking.png', 'current tracking')

    # 3 Sensing and current balance.
    fig, axes = plt.subplots(2, 1, figsize=(10, 6.8), sharex=True, layout='constrained')
    axes[0].plot(t, col('eload_setpoint_A'), color=COLORS['blue'], lw=1, label='e-load setpoint (commanded)')
    axes[0].plot(t, col('i_eload_A'), color=COLORS['orange'], lw=0.8, label=f'ESP32 CH1 e-load ({meas})')
    axes[0].plot(t, col('i_psu_A'), color=COLORS['aqua'], lw=0.8, label=f'ESP32 CH2 PSU ({meas})')
    if rb_rows:
        axes[0].plot([r['t_rel_s'] for r in rb_rows], [r['bk8500_A'] for r in rb_rows], ls='none', marker='o',
                     ms=2.5, color=COLORS['magenta'], label=f'BK8500 readback ({meas})')
    axes[0].set_ylabel('A')
    axes[0].legend(**LEGEND)
    axes[1].plot(t, col('kcl_residual_A') * 1000, color=COLORS['violet'], lw=0.8, label='PSU - e-load - cell')
    axes[1].set_ylabel('residual mA')
    axes[1].legend(**LEGEND)
    finish(fig, axes, 'sensing_current_balance.png', 'sensing vs commanded setpoint and KCL residual' +
           (' (BK8500 readback dots)' if rb_rows else ' (no instrument readback)'))

    # 3b BK8500 readback vs ESP32 CH1.
    paired = [r for r in rb_rows if r['paired']]
    if paired:
        fig, axes = plt.subplots(2, 1, figsize=(10, 6.8), sharex=True, layout='constrained')
        axes[0].plot([r['t_rel_s'] for r in paired], [r['bk8500_A'] for r in paired], ls='none', marker='o', ms=2.5,
                     color=COLORS['magenta'], label='BK8500 readback')
        axes[0].plot([r['t_rel_s'] for r in paired], [r['esp32_ch1_A'] for r in paired], ls='none', marker='.',
                     ms=3, color=COLORS['orange'], label='ESP32 CH1 (paired sample)')
        axes[0].set_ylabel(f'e-load A ({meas})')
        axes[0].legend(**LEGEND)
        for steady, color, label in ((True, COLORS['blue'], 'steady setpoint'),
                                     (False, COLORS['gray'], 'setpoint changing (includes timing)')):
            sel = [r for r in paired if r['steady'] is steady]
            axes[1].plot([r['t_rel_s'] for r in sel], [1000 * r['diff_A'] for r in sel], ls='none', marker='o',
                         ms=2.5, color=color, label=label)
        axes[1].axhline(0, color=COLORS['ink'], lw=0.6)
        axes[1].set_ylabel('BK8500 - CH1 (mA)')
        axes[1].legend(**LEGEND)
        finish(fig, axes, 'readback_vs_ch1.png',
               'MockBench e-load current vs mock CH1 (simulation)' if mock else
               'BK8500 measured current vs ESP32 CH1 (two measurements, neither a calibrated reference)')

    # 4 SOC / SOP.
    soc_live = col('tel_measured_soc')
    if any(finite(x) for x in col('replay_cc_soc')) or any(finite(x) for x in soc_live):
        fig, axes = plt.subplots(3, 1, figsize=(10, 8.7), sharex=True, layout='constrained')
        axes[0].plot(t, col('replay_cc_soc') * 100, color=COLORS['blue'], lw=1.2, label='CC-SOC (offline replay)')
        axes[0].plot(t, soc_live * 100, color=COLORS['orange'], lw=0.8, ls='--', label='CC-SOC live (telemetry)')
        pts = [p for p in points if finite(p.get('ocv_soc'))]
        if pts:
            t0 = timeline[0]['host_s']
            axes[0].scatter([p['host_s'] - t0 for p in pts], [100 * p['ocv_soc'] for p in pts], s=24,
                            color=COLORS['aqua'], edgecolor='white', linewidth=1, zorder=3,
                            label='OCV-SOC at rest ends (estimate)')
        axes[0].set_ylabel('SOC %')
        axes[0].legend(**LEGEND)
        axes[1].plot(t, col('tel_sop_max_discharge_W'), color=COLORS['violet'], lw=1, label='SOP max discharge (estimate)')
        axes[1].set_ylabel('cell W')
        axes[1].set_ylim(bottom=0)
        axes[1].legend(**LEGEND)
        axes[2].plot(t, col('tel_vehicle_limit_requested_fraction'), color=COLORS['blue'], lw=1, label='requested')
        axes[2].plot(t, col('tel_vehicle_limit_applied_fraction'), color=COLORS['orange'], lw=0.8, ls='--', label='applied')
        axes[2].set_ylabel('propulsion fraction')
        axes[2].set_ylim(-0.05, 1.05)
        axes[2].legend(**LEGEND)
        finish(fig, axes, 'soc_sop.png', 'SOC, SOP and available propulsion fraction')

    # 5 Vehicle.
    if run.telemetry:
        fig, axes = plt.subplots(4, 1, figsize=(10, 10.1), sharex=True, layout='constrained')
        axes[0].plot(t, col('tel_speed_mps') * 3.6, color=COLORS['blue'], lw=1, label='speed')
        axes[0].set_ylabel('km/h')
        axes[1].plot(t, col('tel_motor_power_W') / 1000, color=COLORS['orange'], lw=0.8, label='motor power')
        axes[1].set_ylabel('kW')
        axes[2].plot(t, col('tel_motor_torque_Nm'), color=COLORS['aqua'], lw=0.8, label='motor torque')
        axes[2].set_ylabel('Nm')
        axes[3].plot(t, col('tel_throttle'), color=COLORS['blue'], lw=0.8, label='accelerator')
        axes[3].plot(t, col('tel_brake'), color=COLORS['orange'], lw=0.8, label='brake')
        axes[3].plot(t, col('tel_vehicle_limit_applied_fraction'), color=COLORS['violet'], lw=1, ls='--',
                     label='applied propulsion fraction')
        axes[3].set_ylabel('0..1')
        axes[3].set_ylim(-0.05, 1.05)
        for ax in axes:
            ax.legend(**LEGEND)
        finish(fig, axes, 'vehicle.png', 'vehicle performance (TORCS, simulated)')
    return files


ASSUMPTIONS = [
    'All host timestamps (control.jsonl host_s, raw.log host_s, telemetry received_qpc_s) are the same '
    'perf_counter clock on the bench PC, so they are aligned directly without offset.',
    'Cycle host_s is the bench processing time of an ESP32 sample, a few ms after serial receipt; the '
    'measurement itself happened earlier (serial latency). The tracking delay includes this.',
    'Command and telemetry values are joined "as of" each ESP32 sample (latest value at or before it); a '
    'command older than command_max_age_s or telemetry older than telemetry_max_age_s is treated as missing.',
    'Cell connection is taken from the operator CONNECTED declaration until a disconnect probe or OFF.',
    'The applied cell current is PSU current (ESP32 CH2, as used by the bench) minus the e-load setpoint sent; '
    'it is not an e-load readback.',
    'Coulomb counting uses the bench observer (trapezoid, efficiency 1, no integration over gaps > 1 s).',
]

LIMITATIONS = [
    'No PSU readback is recorded; ESP32-vs-setpoint differences are consistency checks, not device accuracy.',
    'Zero-current offsets assume the PSU and cell carried no current in the selected DISARMED samples.',
    'OCV-SOC uses the candidate literature curve and short rests; OCV vs CC differences are disagreements '
    'between estimates, not validated SOC errors.',
    'SOP and the propulsion fraction are model estimates with unvalidated R0/OCV parameters.',
    'TORCS values are simulator outputs, not vehicle measurements.',
]


def run_wall_times(run, timeline):
    """Start/end wall-clock times of a run, recorded when available, otherwise approximated."""
    start, start_basis = soc_continuity.run_start_wall(run.folder)
    final = run.soc_final
    if final and final.get('end_wall_time'):
        end, end_basis = dt.datetime.fromisoformat(final['end_wall_time']), 'recorded (SOC_FINAL end_wall_time)'
    elif start is not None and timeline:
        first = min(e['host_s'] for e in run.events if finite(e.get('host_s')))
        end = start + dt.timedelta(seconds=timeline[-1]['host_s'] - first)
        end_basis = 'approximate (start + logged duration)'
    else:
        end, end_basis = None, 'unknown'
    return {'start_wall_time': start.isoformat(timespec='microseconds') if start else None,
            'start_wall_time_basis': start_basis,
            'end_wall_time': end.isoformat(timespec='microseconds') if end else None, 'end_wall_time_basis': end_basis}


def analyze_run(folder, out_root, plots=True):
    run = RunData(folder)
    out = Path(out_root) / run.name
    if out.resolve() == run.folder.resolve() or run.folder.resolve() in out.resolve().parents:
        raise ValueError('output folder must not be inside the run folder (raw logs are read only)')
    out.mkdir(parents=True, exist_ok=True)
    settings = dict(run_settings(run), analysis=SETTINGS)
    summary = {'schema': SCHEMA, 'run': run.name, 'run_folder': str(run.folder),
               'generated': dt.datetime.now().isoformat(timespec='seconds'), 'tool': 'bench/battery/analyze_bench_run.py',
               'inputs': run.inputs, 'settings': settings,
               'conventions': {'cell_current': 'charging positive; I_cell = I_PSU - I_eload',
                               'kcl_residual': 'I_PSU - I_eload - I_cell (A)',
                               'soc_difference': 'percentage points (%p)'},
               'assumptions': ASSUMPTIONS, 'limitations': LIMITATIONS + run.limitations,
               'data_source': data_source(run.config), 'run_labels': run_labels(run.config or {})}
    if summary['data_source']['device'] != 'HARDWARE':
        summary['limitations'] = [summary['data_source']['label']] + summary['limitations']
    if not run.cycles:
        summary['status'] = 'NO_CYCLES'
        summary['limitations'] = summary['limitations'] + ['control.jsonl has no ESP32 cycles: nothing to analyze.']
        (out / 'summary.json').write_text(json.dumps(rounded(summary), indent=2), encoding='utf-8')
        write_report(out, summary)
        return summary
    flat = dict(settings, **SETTINGS)       # run settings plus analysis settings, one lookup table
    timeline = build_timeline(run, flat)
    power, cmd_rows = power_profile(run, timeline, flat)
    rb_rows = readback_rows(run)
    readback = instrument_readback(run, rb_rows)
    run_limits = ([] if readback['recorded'] else
                  ['No BK8500 readback in this run: e-load accuracy cannot be compared with an instrument reading.'])
    if not any(finite(r['temp_C']) for r in timeline):
        run_limits.append('Temperature was not measured (no valid temp_C; RTD disabled).')
    elif (run.config or {}).get('device') == 'mock':
        run_limits.append('temp_C values are injected mock temperatures (simulation), not measurements.')
    summary['limitations'] = summary['limitations'] + run_limits
    tracking, tracking_table = current_tracking(run, timeline, flat)
    soc, points = soc_sop(run, timeline, flat)
    running = [r for r in timeline if r['bench_state'] == 'RUNNING']
    summary.update(
        status='OK',
        time={'first_sample_host_s': timeline[0]['host_s'], 'last_sample_host_s': timeline[-1]['host_s'],
              'duration_s': timeline[-1]['host_s'] - timeline[0]['host_s'],
              'running_s': (running[-1]['host_s'] - running[0]['host_s']) if running else 0.0,
              'end_reason': next((e for e in reversed(run.events) if e.get('event') == 'SAFE_HOLD'), None),
              **run_wall_times(run, timeline), 'cell_connected': run.cell_connected},
        power_profile=power, current_tracking=tracking, battery_sensing=battery_sensing(run, timeline, flat),
        instrument_readback=readback,
        current_balance=current_balance(run, timeline, flat), soc_sop=soc, vehicle=vehicle(run, flat),
        data_quality=data_quality(run, timeline, flat))
    if summary['time']['end_reason'] is None:
        summary['limitations'] = summary['limitations'] + [
            'No SAFE_HOLD event: the run ended without a recorded stop (interrupted or crashed).']
    write_csv(out / 'timeline.csv', timeline)
    write_csv(out / 'commands.csv', cmd_rows)
    write_csv(out / 'tracking_metrics.csv', tracking_table)
    if rb_rows:
        write_csv(out / 'readback_pairs.csv', rb_rows, ['t_rel_s', 'host_s', 'state', 'setpoint_A', 'bk8500_A',
                                                        'esp32_ch1_A', 'diff_A', 'dt_s', 'steady', 'paired', 'query_s'])
    write_csv(out / 'rest_points.csv', points, ['source', 'host_s', 'rest_s', 'v_cell_V', 'i_cell_A', 'ocv_soc',
                                                'cc_soc', 'soc_difference_pp', 'qualification', 'reasons'])
    write_csv(out / 'events.csv', event_rows(run), ['t_rel_s', 'host_s', 'source', 'event', 'detail'])
    summary['figures'] = plot_run(out, run, timeline, cmd_rows, points, flat, rb_rows) if plots else []
    summary['outputs'] = sorted(p.name for p in out.iterdir())
    if summary['data_source']['device'] == 'MOCK':
        summary = relabel_simulated(summary)
    (out / 'summary.json').write_text(json.dumps(rounded(summary), indent=2), encoding='utf-8')
    write_report(out, summary)
    return summary


def _get(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _fmt(value, spec='.3f'):
    return '-' if not finite(value) else format(value, spec)


def readback_text(rb):
    if not rb or not rb.get('recorded'):
        return 'not recorded' + (f" ({rb['reason']})" if rb and rb.get('reason') else '')
    m = rb.get('steady') or {}
    return (f"offset {_fmt(m.get('mean_offset_A'), '.4f')} A, MAE {_fmt(m.get('MAE_A'), '.4f')} A, "
            f"RMSE {_fmt(m.get('RMSE_A'), '.4f')} A (n {m.get('n', 0)} of {rb.get('paired')} pairs; "
            f"sign {(rb.get('sign_check') or {}).get('status')})")


def write_report(out, s):
    src = s.get('data_source') or data_source(None)
    lines = [f"# Bench run analysis: {s['run']}", '', f"**{src['label']}**", '']
    lines += [f'**{label}**' for label in s.get('run_labels') or []] + ([''] if s.get('run_labels') else [])
    lines += [f"Status: {s.get('status')}. Generated {s['generated']} by `{s['tool']}` (offline; no ports opened).", '']
    mock = src['device'] == 'MOCK'
    if s.get('status') == 'OK':
        st = s['settings']
        trk = _get(s, 'current_tracking', 'metrics', 'measured_minus_requested', 'all') or {}
        steady = _get(s, 'current_tracking', 'metrics', 'measured_minus_requested', 'steady_request') or {}
        dl = _get(s, 'current_tracking', 'delay') or {}
        kcl = _get(s, 'current_balance', 'residual_A_all') or {}
        soc = s['soc_sop']
        rows = [
            ('Bench settings', f"device {st.get('device')}, {st['demand']} demand, gain {st['demand_gain']}, "
                               f"feedback {st['propulsion_feedback']} ({st['propulsion_feedback_basis']})"
                               + (', temperature SOP candidate' if st.get('temperature_sop_candidate') else '')
                               + (', charge-side SOP' if st.get('charge_sop') else ''), 'recorded/inferred'),
            ('Running time', f"{_fmt(s['time']['running_s'], '.0f')} s", 'measured'),
            ('Tracking measured - requested', f"MAE {_fmt(trk.get('MAE_A'))} A, RMSE {_fmt(trk.get('RMSE_A'))} A, "
                                              f"p95 {_fmt(trk.get('p95_abs_A'))} A, max {_fmt(trk.get('max_abs_A'))} A, "
                                              f"bias {_fmt(trk.get('bias_A'))} A", 'measured vs commanded'),
            ('BK8500 - ESP32 CH1 (steady)', readback_text(s.get('instrument_readback')),
             (s.get('instrument_readback') or {}).get('basis') or 'measured vs measured'),
            ('Tracking delay', f"{_fmt(dl.get('best_lag_s'), '.2f')} s"
                               + (' (at search edge: not a delay estimate)' if dl.get('at_search_edge') else ''),
             'estimate'),
            ('KCL residual', f"median {_fmt(kcl.get('median'), '.4f')} A, p95 |.| {_fmt(kcl.get('p95_abs'), '.4f')} A",
             'computed'),
            ('Net cell charge (connected)', f"{_fmt(1000 * soc['net_cell_charge_connected_Ah'], '.1f')} mAh "
                                            f"({_fmt(soc['net_cell_charge_connected_pp'], '.2f')} %p at "
                                            f"{soc['capacity_Ah']} Ah)", 'computed'),
            ('Initial SOC', f"{_fmt(100 * soc['initial_soc'] if finite(soc['initial_soc']) else None, '.1f')} % "
                            f"({soc['initial_soc_basis']})", 'estimate'),
            ('Gain check', f"median ratio {_fmt(_get(s, 'power_profile', 'gain_check', 'median_ratio'))}",
             'computed'),
            ('E-load saturation', f"{_fmt(_get(s, 'power_profile', 'eload_saturation', 'fraction'), '.3f')} of RUNNING",
             'commanded'),
            ('Tracking, steady request', f"MAE {_fmt(steady.get('MAE_A'))} A, p95 {_fmt(steady.get('p95_abs_A'))} A, "
                                         f"bias {_fmt(steady.get('bias_A'))} A (n {steady.get('n', 0)})",
             'measured vs commanded'),
            ('Propulsion limited by SOP', f"{_fmt(_get(s, 'vehicle', 'power_limit', 'sop_limited_fraction_of_samples'), '.3f')}"
                                          f" of samples, min requested "
                                          f"{_fmt(_get(s, 'vehicle', 'power_limit', 'min_requested_fraction_active'))}",
             'estimate'),
            ('Propulsion cut by limiter state', f"{_fmt(_get(s, 'vehicle', 'power_limit', 'state_limited_fraction_of_samples'), '.3f')}"
                                                ' of samples (FAULT_STALE latch / WAITING)', 'commanded'),
        ]
        if mock:
            rows = [(a, b_, c.replace('measured', 'simulated (mock)')) for a, b_, c in rows]
        lines += ['| Item | Value | Basis |', '|---|---|---|'] + [f'| {a} | {b_} | {c} |' for a, b_, c in rows] + ['']
        lines += ['Figures: ' + ', '.join(s.get('figures') or ['none']), '']
    lines += ['## Assumptions', ''] + [f'- {a}' for a in s['assumptions']] + ['']
    lines += ['## Limitations', ''] + [f'- {a}' for a in s['limitations']] + ['']
    (out / 'report.md').write_text('\n'.join(lines), encoding='utf-8')


CHAIN_TOLERANCE = 0.0005      # 0.05 %p: a typed --initial-soc that matches the previous final SOC


def final_soc(summary):
    """(final CC-SOC, source): the bench's SOC_FINAL when recorded, else the offline replay end."""
    soc = summary.get('soc_sop') or {}
    recorded = _get(soc, 'soc_final', 'soc')
    if finite(recorded):
        return recorded, 'SOC_FINAL'
    end = _get(soc, 'replay_soc', 'end')
    return (end, 'offline replay') if finite(end) else (None, None)


def classify_boundary(soc_init, initial, previous, unaccounted):
    """Continuity class of a run start against the previous run with a CC-SOC, plus a note."""
    soc_init = soc_init or {}
    method = soc_init.get('method')
    if previous is None:
        note = 'first run with a Coulomb-counted SOC'
        if unaccounted:
            note += '; earlier runs without CC used the cell: ' + ', '.join(unaccounted)
        return 'START', note
    gap = initial - previous['final']
    if method == 'ocv_lookup_single_voltage':
        return 'REANCHORED_OCV', (f"new OCV anchor ({soc_init.get('qualification')}); the jump of {100 * gap:+.2f} %p "
                                  'is a CC vs OCV disagreement, not an error of either run')
    if unaccounted:
        return 'BROKEN_CHAIN', 'runs without a CC-SOC used the cell in between: ' + ', '.join(unaccounted)
    if method == soc_continuity.METHOD:
        if soc_init.get('previous_run') != previous['run']:
            return 'BROKEN_CHAIN', f"carried from {soc_init.get('previous_run')}, not from {previous['run']}"
        if abs(gap) > 1e-12:
            return 'BROKEN_CHAIN', f"carried value differs from {previous['run']} by {100 * gap:+.6f} %p"
        return 'CHAINED', f"carried from {previous['run']} (SOC_FINAL)"
    if abs(gap) <= CHAIN_TOLERANCE:
        return 'CHAINED', (f"value matches {previous['run']} within {100 * CHAIN_TOLERANCE:.2f} %p "
                           f"(method {method or 'not recorded'}; link not recorded)")
    return 'REDECLARED', (f"started {100 * gap:+.2f} %p away from {previous['run']}'s final SOC "
                          f"(method {method or 'not recorded'})")


def overview(summaries, out_root):
    """Compare runs: settings, SOC continuity at every run boundary, unobserved time between runs, key metrics.

    Continuity classes:
      START          first run with a CC-SOC in the list
      CHAINED        starts exactly where the previous CC-SOC run ended (carried, or a matching typed value)
      REANCHORED_OCV re-initialized from an OCV reading; the jump is a CC vs OCV disagreement
      REDECLARED     started from a value that does not match the previous final SOC
      BROKEN_CHAIN   a run without CC used the cell in between, or the carried link skips a run
      NO_SOC         this run has no CC-SOC (no propulsion feedback); its charge is not in any chain
      NO_DATA        no ESP32 cycles
    """
    rows, groups = [], {}
    previous = None          # last run with a final CC-SOC: {'run', 'final', 'initial'}
    previous_end_wall = None
    unaccounted = []         # runs without CC that connected the cell since `previous`
    for s in summaries:
        st = s['settings']
        key = json.dumps([st['device'], st['demand'], st['demand_gain'], st['limits'], st['propulsion_feedback'],
                          bool(st.get('temperature_sop_candidate')), bool(st.get('charge_sop'))], sort_keys=True)
        group = groups.setdefault(key, f'G{len(groups) + 1}')
        soc = s.get('soc_sop') or {}
        soc_init = st.get('soc_init') or {}
        initial = soc.get('initial_soc')
        final, final_source = final_soc(s)
        time = s.get('time') or {}
        start = time.get('start_wall_time')
        unobserved = None
        if start and previous_end_wall:
            unobserved = (dt.datetime.fromisoformat(start) - dt.datetime.fromisoformat(previous_end_wall)).total_seconds()
        if s.get('status') != 'OK':
            continuity, note = 'NO_DATA', 'no ESP32 cycles'
        elif not finite(initial):
            continuity, note = 'NO_SOC', 'no Coulomb-counted SOC in this run (no propulsion feedback)'
            if time.get('cell_connected'):
                unaccounted.append(f"{s['run']} ({1000 * (soc.get('net_cell_charge_connected_Ah') or 0):+.1f} mAh)")
                note += '; it used the cell, so a chain through it is not verified'
        else:
            continuity, note = classify_boundary(soc_init, initial, previous, unaccounted)
        gap_pp = 100 * (initial - previous['final']) if previous and finite(initial) else None
        redeclared = (abs(initial - previous['initial']) < 1e-4 and abs(gap_pp) > 100 * CHAIN_TOLERANCE
                      if previous and finite(initial) and finite(previous['initial']) else None)
        trk = _get(s, 'current_tracking', 'metrics', 'measured_minus_requested', 'all') or {}
        rows.append(dict(run=s['run'], status=s.get('status'), config_group=group, device=st['device'],
                         temperature_sop_candidate=bool(st.get('temperature_sop_candidate')),
                         charge_sop=bool(st.get('charge_sop')),
                         demand=st['demand'], demand_gain=st['demand_gain'],
                         charge_max_A=st['limits'].get('charge_max_A'), discharge_max_A=st['limits'].get('discharge_max_A'),
                         eload_max_A=st['limits'].get('eload_max_A'), propulsion_feedback=st['propulsion_feedback'],
                         soc_init_method=soc_init.get('method'), carried_from=soc_init.get('previous_run'),
                         initial_soc=initial, initial_soc_basis=soc.get('initial_soc_basis'),
                         final_soc=final, final_soc_source=final_source,
                         previous_run_end_soc=previous['final'] if previous else None,
                         initial_minus_previous_end_pp=gap_pp, same_initial_soc_as_previous_run=redeclared,
                         continuity=continuity, continuity_note=note,
                         start_wall_time=start, start_wall_time_basis=time.get('start_wall_time_basis'),
                         end_wall_time=time.get('end_wall_time'), end_wall_time_basis=time.get('end_wall_time_basis'),
                         unobserved_since_previous_run_s=unobserved, running_s=time.get('running_s'),
                         net_charge_mAh=1000 * soc['net_cell_charge_connected_Ah'] if finite(
                             soc.get('net_cell_charge_connected_Ah')) else None,
                         tracking_MAE_A=trk.get('MAE_A'), tracking_RMSE_A=trk.get('RMSE_A'),
                         tracking_delay_s=_get(s, 'current_tracking', 'delay', 'best_lag_s'),
                         end_reason=json.dumps(time.get('end_reason')) if time.get('end_reason') else ''))
        if time.get('end_wall_time'):
            previous_end_wall = time['end_wall_time']
        if finite(final) and finite(initial):
            previous, unaccounted = {'run': s['run'], 'final': final, 'initial': initial}, []
    write_csv(Path(out_root) / 'runs_overview.csv', rows)
    notes = ['config_group: runs with identical device, demand, gain, stage limits and feedback setting.',
             'continuity: START / CHAINED / REANCHORED_OCV / REDECLARED / BROKEN_CHAIN / NO_SOC / NO_DATA; see '
             'continuity_note. Only CHAINED means the SOC trace continues; a chain is never verified across a run '
             'without a CC-SOC that used the cell.',
             'final_soc: SOC_FINAL recorded by the bench when present, else the offline replay end (final_soc_source).',
             'initial_minus_previous_end_pp: initial CC-SOC minus the final CC-SOC of the previous run with a CC-SOC.',
             'same_initial_soc_as_previous_run: true means the run started again from the same declared value '
             '(e.g. --initial-ocv-V 3.70) although the cell had been used in between; such runs must not be joined '
             'into one SOC trace, and their absolute SOC values are not comparable.',
             'unobserved_since_previous_run_s: time between the previous run end and this start, when nothing logged '
             'the cell; charge in that time is unknown and never corrected. Times marked approximate come from '
             'folder timestamps.']
    (Path(out_root) / 'runs_overview.json').write_text(json.dumps(rounded({'runs': rows, 'notes': notes}), indent=2),
                                                       encoding='utf-8')
    return rows


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('runs', nargs='*', type=Path, help='run folders (default: every folder under --root)')
    ap.add_argument('--root', type=Path, default=DEFAULT_ROOT)
    ap.add_argument('--output-dir', type=Path, default=DEFAULT_OUTPUT)
    ap.add_argument('--no-plots', action='store_true')
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    runs = args.runs or sorted(p for p in args.root.iterdir() if p.is_dir() and (p / 'control.jsonl').exists())
    if not runs:
        print('No run folders found.')
        return 1
    args.output_dir.mkdir(parents=True, exist_ok=True)
    summaries = []
    for folder in runs:
        s = analyze_run(folder, args.output_dir, plots=not args.no_plots)
        summaries.append(s)
        trk = _get(s, 'current_tracking', 'metrics', 'measured_minus_requested', 'all') or {}
        print(f"{s['run']}: {s['status']}; RMSE {_fmt(trk.get('RMSE_A'))} A; "
              f"outputs in {args.output_dir / s['run']}")
    overview(summaries, args.output_dir)
    print(f'Overview: {args.output_dir / "runs_overview.csv"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
