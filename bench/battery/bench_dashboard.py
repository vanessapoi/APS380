"""APS380 battery-bench dashboard (read-only). Page 1: Main Battery Dashboard.

Runs as its own process beside the bench and only reads the run logs through bench_live.py. It
sends nothing to the bench, the instruments or TORCS; closing it has no effect on the bench.

    python -B bench/battery/bench_dashboard.py                     # newest run under .local/battery-bench
    python -B bench/battery/bench_dashboard.py --run <run folder>  # one run
    python -B bench/battery/bench_dashboard.py --root <folder> --geometry 1920x1080+1920+0   # second monitor

    python -B bench/battery/bench_dashboard.py --page2-window --geometry2 1920x1080+1920+0  # Page 2 on monitor 2

Structure (display logic is separate from Tk, so it can be tested without a window):
  LiveSource      one background reader (BenchLive + the Page 2 ValidationAccumulator); the UI reads
                  snapshots, histories and metrics under one lock, so all windows show the same data
  MainPageModel   Page 1 content from a bench_live snapshot (pure Python)
  MathPageModel   Page 2 content from a snapshot plus the incremental metrics (pure Python)
  PAGES           registry of pages: Page 1 Main Battery Dashboard, Page 2 Math / Validation
  DashboardApp    Tk window with a notebook; a page can also be shown in its own window

Display rules: a value is shown as a live measurement only when it is fresh. Stale values are
shown dimmed with their age ("STALE"), values of an ended run as "LAST VALUE", and values that are
not recorded as NOT AVAILABLE. Propulsion limiting by the SOP model is shown apart from propulsion
blocked by the TORCS limiter state (FAULT_STALE / WAITING / FAULT_INVALID).
"""
import argparse
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
for extra in (HERE, HERE.parents[1] / 'aps380_torcs_starter'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import bench_live as bl  # noqa: E402
import bench_validation as bv  # noqa: E402  incremental Page 2 metrics

# Dark theme (dataviz reference palette, dark steps; status colors are fixed and always paired with text).
THEME = {
    'page': '#0b0b0b', 'surface': '#191919', 'raised': '#222222', 'ink': '#efefef', 'ink2': '#9c9c9c',
    'dim': '#6b6b6b', 'grid': '#303030', 'axis': '#474747',
    'series': ['#338ced', '#e76624', '#00a888', '#d28e05', '#9887ef'],
    'good': '#0aac23', 'warning': '#fbb315', 'serious': '#f18a59', 'critical': '#dc3c3d', 'neutral': '#6b6b6b',
    # vehicle drive state (not health): same hues as the power plot series
    'drive': '#338ced', 'regen': '#00a888', 'regen_band': '#00a888',
}
STATUS_TEXT_ON = {'warning': '#0b0b0b'}          # dark text on the yellow chip; white elsewhere
TILE_FONT = 26
ICONS = {'good': '●', 'warning': '▲', 'serious': '▲', 'critical': '■', 'neutral': '○', 'drive': '▶', 'regen': '◀'}
SOURCE_LABELS = {'esp32_raw_log': 'ESP32 INA3221', 'bench_control_log': 'bench log', 'torcs_telemetry': 'TORCS',
                 'config': 'run config', 'torcs_receiver': 'TORCS receiver'}
KIND_LABELS = {'measured': 'MEASURED', 'mock': 'MOCK', 'commanded': 'COMMANDED', 'simulated': 'SIMULATED',
               'computed': 'COMPUTED', 'estimate': 'ESTIMATE', 'not_available': 'NOT AVAILABLE'}
LIMITER_HELP = {
    'FAULT_STALE': 'no SOP feedback for 0.5 s; fix the cause, then RESET POWER in the bench console',
    'FAULT_INVALID': 'invalid feedback packet; RESET POWER in the bench console after checking the bench',
    'WAITING': 'waiting for the first feedback acknowledgement from TORCS',
    'UNAVAILABLE': 'TORCS was built without the power limiter',
    'INVALID_ACK': 'TORCS sent an invalid acknowledgement',
}


# ------------------------------------------------------------------------------------------ display model

def source_label(source):
    if not source:
        return '-'
    if source.startswith('derived'):
        if 'MOCK' in source:
            return 'from MOCK values'
        if 'TORCS' in source or 'motor and vehicle speed' in source:
            return 'from TORCS'
        return 'from ESP32' if 'ESP32' in source else 'from bench values'
    return SOURCE_LABELS.get(source, source)


def format_number(value, fmt):
    return format(value, fmt)


def age_text(age):
    if age is None:
        return ''
    if age < -bl.CLOCK_TOLERANCE_S:
        return 'clock mismatch'
    if age < 1:
        return f'{age * 1000:.0f} ms'
    if age < 120:
        return f'{age:.1f} s'
    return f'{age / 60:.0f} min'


def value_view(r, fmt='.3f', scale=1.0, unit=None, run_status='LIVE'):
    """Text and state of one reading: state is live | stale | ended | na | waiting."""
    unit = r.get('unit', '') if unit is None else unit
    if r is None or r.get('value') is None:
        return {'text': bl.NOT_AVAILABLE, 'unit': '', 'state': 'na', 'kind': 'NOT AVAILABLE',
                'detail': (r or {}).get('note') or 'not recorded'}
    value = r['value']
    text = value if isinstance(value, str) else format_number(value * scale, fmt)
    meta = f"{KIND_LABELS.get(r['kind'], r['kind'])} · {source_label(r.get('source'))}"
    if r.get('stale'):
        state = 'ended' if run_status == 'ENDED' else 'stale'
        label = 'LAST VALUE (run ended)' if state == 'ended' else f"STALE · {age_text(r.get('age_s'))} old"
        detail = f'{label} · {meta}'
    else:
        state = 'live'
        detail = meta + (f" · {age_text(r['age_s'])}" if r.get('age_s') is not None else '')
    return {'text': text, 'unit': unit, 'state': state, 'kind': KIND_LABELS.get(r['kind'], r['kind']),
            'detail': detail}


def status_chip(role, title, text, detail=''):
    return {'role': role, 'icon': ICONS[role], 'title': title, 'text': text, 'detail': detail}


# OCV CHECK records (ocv_check.py) carry a qualification. Only 'qualified' and 'approximate' results are
# shown as an OCV-based SOC; an 'unqualified' result (not at rest, rest too short, stale, ...) is not an SOC
# check and its numbers are hidden. Display only: the record and the OCV CHECK algorithm are unchanged.
OCV_SHOWN = ('qualified', 'approximate')


def ocv_display(rec):
    """How one OCV CHECK record may be shown: qualification, whether its values may be shown, reasons."""
    if not rec:
        return {'qualification': 'NONE', 'show': False, 'ocv_soc': None, 'difference_pp': None, 'reasons': [],
                'text': 'no OCV CHECK recorded in this run'}
    q = str(rec.get('qualification') or 'unqualified').lower()
    reasons = [str(r) for r in rec.get('reasons') or []]
    ocv, diff = rec.get('ocv_soc'), rec.get('soc_difference_pp')
    show = q in OCV_SHOWN and bl._finite(ocv)
    if show:
        text = f"{diff:+.2f} %p (OCV {ocv * 100:.1f} %)" if bl._finite(diff) else f"OCV {ocv * 100:.1f} %"
    else:
        text = 'not an SOC check' + (f" ({', '.join(reasons)})" if reasons else '')
    return {'qualification': q.upper(), 'show': show, 'ocv_soc': ocv if show else None,
            'difference_pp': diff if show and bl._finite(diff) else None, 'reasons': reasons, 'text': text}


class MainPageModel:
    """Pure transformation of a bench_live snapshot into what Page 1 shows."""

    TILES = (  # key, title, path, fmt, scale, unit
        ('soc', 'Battery SOC', ('soc', 'cc_soc'), '.1f', 100.0, '%'),
        ('fraction', 'Available propulsion', ('propulsion', 'applied_fraction'), '.1f', 100.0, '%'),
        ('voltage', 'Cell voltage', ('cell', 'voltage_V'), '.3f', 1.0, 'V'),
        ('current', 'Cell current (+ charge)', ('cell', 'current_A'), '+.3f', 1.0, 'A'),
    )
    VALUES = (
        ('requested_fraction', 'Propulsion requested by SOP', ('propulsion', 'requested_fraction'), '.1f', 100.0, '%'),
        ('sop', 'SOP max discharge', ('sop', 'max_discharge_W'), '.2f', 1.0, 'W'),
        ('power', 'Cell power', ('cell', 'power_W'), '+.2f', 1.0, 'W'),
        ('temperature', 'Cell temperature', ('cell', 'temperature_C'), '.1f', 1.0, '°C'),
        ('requested', 'Requested cell current', ('currents', 'requested_A'), '+.3f', 1.0, 'A'),
        ('speed', 'Vehicle speed', ('vehicle', 'speed_kmh'), '.1f', 1.0, 'km/h'),
        ('torque', 'Motor torque', ('vehicle', 'motor_torque_Nm'), '+.1f', 1.0, 'Nm'),
        ('motor_power', 'Motor power', ('vehicle', 'motor_power_kW'), '+.1f', 1.0, 'kW'),
        ('throttle', 'Accelerator', ('vehicle', 'throttle'), '.0f', 100.0, '%'),
        ('brake', 'Brake', ('vehicle', 'brake'), '.0f', 100.0, '%'),
    )
    # Cell power moved to the pack-vs-cell panel and motor power to the VEHICLE chip and power plot.
    DISPLAY_VALUES = ('sop', 'requested', 'temperature', 'speed', 'torque', 'pedals')
    PLOTS = (  # key, title, unit, scale, [(series, label)]
        ('current', 'Cell current', 'A', 1.0, [('cell_current_A', 'measured'), ('requested_A', 'requested')]),
        ('voltage', 'Cell voltage', 'V', 1.0, [('cell_voltage_V', 'measured')]),
        ('soc', 'Battery SOC (Coulomb counting)', '%', 100.0, [('measured_soc', 'CC-SOC')]),
        ('fraction', 'Propulsion', '%', 100.0, [('requested_fraction', 'requested by SOP'),
                                               ('applied_fraction', 'applied by TORCS')]),
    )
    # Vehicle power plot (two y axes, both "+ = battery discharging"): simulated pack/motor in kW on the
    # left, the measured cell in W on the right (its own V x I sign flipped for this plot only).
    POWER_SERIES = (('pack_power_kW', 'SIMULATED pack kW (left)'), ('motor_power_kW', 'SIMULATED motor kW (left)'),
                    ('cell_discharge_power_W', 'cell W (right)'))
    # Simulated pack vs physical cell (Page 1 comparison panel): key, label, pack path, pack fmt/scale/unit,
    # cell path, cell fmt/scale/unit, sign rule for the direction word ('pack' = + discharge, 'cell' = + charge).
    COMPARISON = (
        ('power', 'Power', ('vehicle', 'pack_power_kW'), '+.2f', 1.0, 'kW',
         ('cell', 'power_W'), '+.3f', 1.0, 'W', True),
        ('voltage', 'Voltage', ('vehicle', 'pack_voltage_V'), '.1f', 1.0, 'V',
         ('cell', 'voltage_V'), '.3f', 1.0, 'V', False),
        ('current', 'Current', ('vehicle', 'pack_current_A'), '+.1f', 1.0, 'A',
         ('cell', 'current_A'), '+.3f', 1.0, 'A', True),
        ('soc', 'SOC', ('vehicle', 'pack_soc_simulated'), '.2f', 100.0, '%',
         ('soc', 'cc_soc'), '.2f', 100.0, '%', False),
        ('energy', 'Regen / charge (run)', ('energy', 'pack_regen_Wh'), '.2f', 1.0, 'Wh',
         ('energy', 'cell_charge_Wh'), '.4f', 1.0, 'Wh', False),
    )
    COMPARISON_NOTES = (
        'Signs: pack + = discharging (TORCS); cell + = charging (bench). Pack voltage is the model\'s constant '
        'nominal value, not a measurement.',
        'The two SOCs belong to different batteries and models: their difference is not an SOC estimation error.',
        'Energies: the pack total is vehicle scale; the cell total is one cell driven by the scaled, gain-multiplied '
        'demand after clamps and slew, so the two are not proportional. Page 2 shows the scaling chain.')

    @staticmethod
    def _get(snap, path):
        node = snap
        for key in path:
            node = (node or {}).get(key)
        return node

    @classmethod
    def build(cls, snap):
        health = snap['health']
        status = health['status']
        run = snap['run']
        view = {'header': cls.header(snap), 'tiles': {}, 'values': {}, 'status': {}}
        for key, title, path, fmt, scale, unit in cls.TILES + cls.VALUES:
            target = view['tiles'] if (key, title, path, fmt, scale, unit) in cls.TILES else view['values']
            target[key] = dict(value_view(cls._get(snap, path) or {}, fmt, scale, unit, status), title=title)
        view['tiles']['fraction']['sub'] = cls.fraction_sub(snap, status)
        view['tiles']['soc']['sub'] = cls.soc_sub(snap)
        view['status'] = {'bench': cls.bench_status(snap, status), 'esp32': cls.esp32_status(snap),
                          'limiter': cls.limiter_status(snap), 'propulsion': cls.propulsion_status(snap),
                          'vehicle': cls.vehicle_status(snap, status)}
        view['comparison'] = cls.comparison(snap, status)
        throttle, brake = view['values']['throttle'], view['values']['brake']
        view['values']['pedals'] = dict(
            throttle, title='Accelerator / brake',
            text=bl.NOT_AVAILABLE if throttle['state'] == 'na' else f"{throttle['text']} / {brake['text']}")
        view['run_name'] = run.get('name')
        return view

    @staticmethod
    def header(snap):
        health, run = snap['health'], snap['run']
        status = health['status']
        if health.get('clock_mismatch') and status != 'ENDED':
            chip = status_chip('warning', 'DATA', 'STALE', 'log timestamps come from another clock (reboot or replay)')
        else:
            role = {'LIVE': 'good', 'STALE': 'warning', 'ENDED': 'neutral', 'WAITING': 'neutral'}[status]
            detail = {'LIVE': 'bench data is current', 'STALE': 'no new bench data; values are dimmed',
                      'ENDED': 'run finished; last recorded values', 'WAITING': 'no bench data yet'}[status]
            chip = status_chip(role, 'DATA', status, detail)
        device = run.get('device')
        parts = [run.get('name') or 'no run']
        if device:
            parts.append('MOCK device' if device == 'mock' else 'hardware')
        if run.get('demand'):
            parts.append(f"demand {run['demand']}" + (f" x{run['demand_gain']:g}" if run.get('demand_gain') else ''))
        if run.get('propulsion_feedback') is not None:
            parts.append('SOP feedback ON' if run['propulsion_feedback'] else 'SOP feedback OFF')
        return {'chip': chip, 'run': ' · '.join(parts), 'run_changes': run.get('run_changes', 0)}

    @staticmethod
    def soc_sub(snap):
        init = snap['soc']['initial_soc']
        note = init.get('note') or ''
        if init.get('value') is None:
            return 'initial SOC not recorded'
        return f"start {init['value'] * 100:.1f} % ({note.replace('method ', '')})"

    @staticmethod
    def fraction_sub(snap, status):
        req = snap['propulsion']['requested_fraction']
        if req.get('value') is None:
            return 'requested by SOP: NOT AVAILABLE'
        stale = ' (stale)' if req.get('stale') else ''
        return f"requested by SOP {req['value'] * 100:.1f} %{stale}"

    @staticmethod
    def bench_status(snap, run_status):
        b = snap['bench']
        state = b['state']
        if state.get('value') is None:
            return status_chip('neutral', 'BENCH', 'NO DATA', 'no bench cycle yet')
        faults = b['faults'].get('value') or ''
        hold = b.get('last_safe_hold') or {}
        if state.get('stale'):
            text = state['value'] + (' (last)' if run_status == 'ENDED' else ' (stale)')
            return status_chip('neutral', 'BENCH', text, f"no new bench data for {age_text(state.get('age_s'))}")
        if faults:
            return status_chip('critical', 'BENCH', state['value'], 'faults: ' + faults.replace('|', ', '))
        if state['value'] == 'SAFE_HOLD':
            reason = hold.get('reason', 'stop')
            faults = ', '.join(hold.get('faults') or []) if hold.get('faults') else ''
            return status_chip('serious', 'BENCH', 'SAFE_HOLD',
                               f'cell held at ~0 A after {reason}' + (f' ({faults})' if faults else ''))
        role = {'RUNNING': 'good', 'STARTING': 'warning'}.get(state['value'], 'neutral')
        detail = {'RUNNING': 'following the requested cell current', 'STARTING': 'balancing to ~0 A before RUNNING',
                  'DISARMED': 'e-load input off', 'OFF': 'e-load input off; bench safe'}.get(state['value'], '')
        return status_chip(role, 'BENCH', state['value'], detail)

    @staticmethod
    def esp32_status(snap):
        state = snap['channels']['esp32_state']
        alarms = snap['bench'].get('esp32_active_alarms') or {}
        stream = snap['health']['streams']['esp32'] if snap['health']['streams']['esp32']['last_host_s'] is not None \
            else snap['health']['streams']['control_cycle']
        if state.get('value') is None:
            return status_chip('neutral', 'ESP32', 'NO DATA', 'no ESP32 sample yet')
        if state.get('stale') or stream['stale']:
            return status_chip('critical' if snap['health']['status'] == 'LIVE' else 'neutral', 'ESP32',
                               'NO FRESH DATA', f"last sample {age_text(state.get('age_s'))} old")
        alarm_text = ', '.join(sorted(alarms)) if alarms else 'no active alarm'
        role = {'OK': 'good', 'WARN': 'warning', 'CRIT': 'critical'}.get(state['value'], 'neutral')
        if alarms and role == 'good':
            role = 'warning'
        kind = ' (MOCK)' if state.get('kind') == 'mock' else ''
        return status_chip(role, 'ESP32', state['value'] + kind, alarm_text)

    @staticmethod
    def limiter_status(snap):
        s = snap['propulsion']['limiter_state']
        if s.get('value') is None:
            return status_chip('neutral', 'TORCS LIMITER', 'NOT AVAILABLE', s.get('note') or 'no propulsion feedback')
        if s.get('stale'):
            return status_chip('neutral', 'TORCS LIMITER', s['value'] + ' (stale)',
                               f"no new TORCS data for {age_text(s.get('age_s'))}")
        role = 'good' if s['value'] == 'ACTIVE' else ('warning' if s['value'] == 'WAITING' else 'critical')
        error = snap['propulsion']['limiter_error'].get('value')
        detail = LIMITER_HELP.get(s['value'], 'feedback loop active' if s['value'] == 'ACTIVE' else '')
        if error:
            detail = f'{detail}; {error}' if detail else error
        return status_chip(role, 'TORCS LIMITER', s['value'], detail)

    @staticmethod
    def propulsion_status(snap):
        p = snap['propulsion']
        cause, applied = p['limited_by'], p['applied_fraction']
        if cause.get('value') is None:
            return status_chip('neutral', 'PROPULSION', 'NO FEEDBACK',
                               'no TORCS propulsion feedback in this run (or no telemetry yet)')
        if cause.get('stale'):
            return status_chip('neutral', 'PROPULSION', 'UNKNOWN', 'TORCS data is stale')
        pct = f"{applied['value'] * 100:.1f} %" if applied.get('value') is not None else '?'
        if cause['value'] == 'LIMITER_STATE':
            state = p['limiter_state'].get('value') or '?'
            return status_chip('critical', 'PROPULSION', f'BLOCKED BY LIMITER ({state})',
                               f'{pct} available - cut by the limiter state, not by the SOP model')
        if cause['value'] == 'SOP':
            return status_chip('warning', 'PROPULSION', 'LIMITED BY SOP',
                               f'{pct} available - battery SOP estimate below the demand')
        return status_chip('good', 'PROPULSION', 'FULL PROPULSION', f'{pct} available')

    @staticmethod
    def direction_word(value, positive_is_discharge, threshold):
        """'discharging' / 'charging' / 'idle' from a signed value and its sign convention."""
        if value is None or not bl._finite(value) or abs(value) < threshold:
            return 'idle' if value is not None and bl._finite(value) else ''
        discharging = (value > 0) == positive_is_discharge
        return 'discharging' if discharging else 'charging'

    @classmethod
    def comparison(cls, snap, run_status):
        """Simulated Tesla reference pack (TORCS) next to the physical cell (ESP32), with signs spelled out."""
        cell_kind = snap['cell']['voltage_V'].get('kind')
        if cell_kind == 'mock':
            right = ('MOCK · single-cell stand-in', 'MockBench values, not a measurement of a cell')
        else:
            right = ('MEASURED · physical single cell', 'ESP32 INA3221 on the bench; SOC is a Coulomb-count ESTIMATE')
        left = ('SIMULATED · Tesla Model 3 ref. pack',
                'TORCS reduced-order model (Tesla-reference parameters), not measured on a real car')
        rows = []
        for key, label, ppath, pfmt, pscale, punit, cpath, cfmt, cscale, cunit, signed in cls.COMPARISON:
            pr, cr = cls._get(snap, ppath) or {}, cls._get(snap, cpath) or {}
            pv = value_view(pr, pfmt, pscale, punit, run_status)
            cv = value_view(cr, cfmt, cscale, cunit, run_status)
            if signed:
                # pack: 50 W / 0.15 A; cell: 0.02 A (ESP32 offset) x ~4 V = 0.08 W
                threshold = {'power': (0.05, 0.08), 'current': (0.15, 0.02)}[key]   # kW / W, A / A
                pv['word'] = cls.direction_word(pr.get('value'), True, threshold[0])
                cv['word'] = cls.direction_word(cr.get('value'), False, threshold[1])
            elif key == 'voltage':
                pv['word'], cv['word'] = 'model nominal (constant)', 'measured' if cell_kind == 'measured' else ''
            elif key == 'soc':
                pv['word'], cv['word'] = 'simulated pack energy', 'Coulomb-count estimate'
            else:
                pv['word'], cv['word'] = 'into the simulated pack', 'into the cell while charging'
            rows.append({'key': key, 'label': label, 'pack': pv, 'cell': cv})
        meta = snap.get('energy', {}).get('meta', {})
        scope = MathPageModel.scope(snap)
        energy_note = {'PARTIAL RUN': 'energy totals cover only the data read since the dashboard attached',
                       'FULL RUN (READING HISTORY)': 'energy totals are still catching up with the run history',
                       'NO DATA': 'no run data read yet'}.get(scope['text'], 'energy totals cover the whole run')
        if meta.get('cell_gap_s'):
            energy_note += f"; cell: {meta['cell_gap_s']:.1f} s in {meta['cell_gaps']} gap(s) not integrated"
        if meta.get('counter_resets'):
            energy_note += f"; pack: {meta['counter_resets']} TORCS counter reset(s) bridged"
        if meta.get('sessions', 0) > 1:
            energy_note += f"; {meta['sessions']} TORCS sessions summed"
        return {'left': left, 'right': right, 'rows': rows, 'notes': cls.COMPARISON_NOTES,
                'energy_scope': scope, 'energy_note': energy_note}

    @staticmethod
    def vehicle_status(snap, run_status):
        """DRIVE / REGEN (lift-off or brake-blended) / COAST of the simulated vehicle; never guessed."""
        v = snap['vehicle']
        state, source, direction = v.get('drive_state', {}), v.get('regen_source', {}), v.get('direction_inferred', {})
        if state.get('value') is None:
            return status_chip('neutral', 'VEHICLE', 'NOT AVAILABLE', state.get('note') or 'no TORCS telemetry')
        motor = v['motor_power_kW'].get('value')
        power = f'motor {motor:+.1f} kW' if motor is not None else 'motor power NOT AVAILABLE'
        way = (f"direction {direction['value']} (INFERRED, no gear telemetry)"
               if direction.get('value') else 'direction not inferred')
        if state.get('stale'):
            text = f"{state['value']} ({'last' if run_status == 'ENDED' else 'stale'})"
            return status_chip('neutral', 'VEHICLE', text, f"no new TORCS data for {age_text(state.get('age_s'))}")
        if state['value'] == 'REGEN':
            kind = source.get('value') or 'UNKNOWN'
            chip = status_chip('regen', 'VEHICLE', f'REGEN · {kind}', f'{power} · {way}')
            chip['note'] = source.get('note') or ''      # why this regeneration source (not shown: chip text says it)
            return chip
        role = 'drive' if state['value'] == 'DRIVE' else 'neutral'
        return status_chip(role, 'VEHICLE', state['value'], f'{power} · {way}')

    @staticmethod
    def plot_end(snap):
        """Plot window end: now while live; the last data time otherwise, so old data is not drawn as current."""
        now = snap['run']['now_host_s']
        lasts = [s['last_host_s'] for s in snap['health']['streams'].values() if s['last_host_s'] is not None]
        if not lasts or (snap['health']['status'] == 'LIVE' and not snap['health'].get('clock_mismatch')):
            return now
        return max(lasts)


def _ma(value, fmt='+.1f'):
    return '-' if value is None or not bl._finite(value) else format(value * 1000, fmt)


def metric_row(label, text, kind='COMPUTED', state='live', detail=''):
    if text == bl.NOT_AVAILABLE:
        kind, state = '', 'na'
    return {'label': label, 'text': text, 'kind': kind, 'state': state, 'detail': detail}


def reading_row(label, r, fmt, scale, unit, run_status):
    v = value_view(r or {}, fmt, scale, unit, run_status)
    text = v['text'] if v['state'] == 'na' else f"{v['text']} {v['unit']}".strip()
    meta = {'live': v['kind'], 'stale': 'STALE', 'ended': 'LAST VALUE', 'na': ''}[v['state']]
    return {'label': label, 'text': text, 'kind': meta, 'state': v['state'], 'detail': v['detail']}


def _pct(x):
    return '-' if x is None else f'{x * 100:.1f} %'


class MathPageModel:
    """Pure transformation of a snapshot plus the incremental validation summary into Page 2 content."""

    TRACKING_ROWS = (('All valid samples', 'measured_minus_requested', 'all'),
                     ('Steady request (1 s)', 'measured_minus_requested', 'steady_request'),
                     ('Transient', 'measured_minus_requested', 'transient'),
                     ('Measured - applied', 'measured_minus_applied', 'all'),
                     ('Applied - requested', 'applied_minus_requested', 'all'))
    PLOTS = (  # key, title, unit, [(series, label, scale)]
        ('chain', 'Current chain', 'A', [('pre_gain_torcs_A', 'raw', 1.0), ('demand_raw_A', 'x gain', 1.0),
                                          ('requested_A', 'clamped', 1.0), ('applied_A', 'setpoint', 1.0),
                                          ('cell_current_A', 'measured', 1.0)]),
        ('error', 'Tracking error (measured - requested)', 'mA', [('tracking_error_A', 'error', 1000.0)]),
        ('kcl', 'KCL residual (PSU - e-load - cell)', 'mA', [('kcl_residual_A', 'residual', 1000.0)]),
        ('soc', 'CC-SOC and OCV CHECK', '%', [('measured_soc', 'CC-SOC', 100.0)]),
        ('sop', 'SOP current limits', 'A', [('sop_max_discharge_A', 'SOP max discharge', 1.0),
                                            ('sop_voltage_constraint_A', 'voltage constraint', 1.0)]),
        ('fraction', 'Propulsion fraction', '%', [('requested_fraction', 'requested by SOP', 100.0),
                                                 ('applied_fraction', 'applied by TORCS', 100.0)]),
    )

    @classmethod
    def build(cls, snap, val):
        status = snap['health']['status']
        val = val or {}
        cov = val.get('coverage') or {}
        scope = cls.scope(snap)
        return {'status': status, 'scope': scope, 'tracking': cls.tracking(val), 'scaling': cls.scaling(val, snap),
                'sensing': cls.sensing(val, snap, status), 'soc': cls.soc_sop(val, snap, status),
                'chips': {'limiter': MainPageModel.limiter_status(snap),
                          'propulsion': MainPageModel.propulsion_status(snap)},
                # unqualified OCV CHECKs are not SOC checks: not plotted (display rule, see ocv_display)
                'ocv_points': [(c['host_s'], c['ocv_soc'] * 100) for c in val.get('ocv_checks') or []
                               if ocv_display(c)['show']],
                'coverage': (f"{cov.get('valid_tracking_samples', 0)} valid tracking samples, {cov.get('cycles', 0)} "
                             f"ESP32 samples, {cov.get('commands', 0)} commands "
                             + ('since the dashboard attached' if scope['text'] == 'PARTIAL RUN'
                                else 'since the start of the run'))}

    @staticmethod
    def scope(snap):
        """Whether the Page 2 metrics cover the whole run or only the part read since the dashboard attached."""
        files = {k: v for k, v in snap['health']['files'].items() if k in ('control', 'telemetry')}
        skipped = {k: v.get('skipped_bytes', 0) for k, v in files.items() if v.get('skipped_bytes', 0)}
        behind = sum(v.get('behind_bytes', 0) for v in files.values())
        if not any(v.get('bytes_read') for v in files.values()):
            return status_chip('neutral', 'METRICS', 'NO DATA', 'no run data read yet')
        if skipped:
            mb = sum(skipped.values()) / 1e6
            return status_chip('warning', 'METRICS', 'PARTIAL RUN',
                               f"only data since the dashboard attached: the first {mb:.1f} MB of "
                               f"{' and '.join(sorted(skipped))} were skipped; restart with --from-start for the "
                               'whole run')
        if behind:
            return status_chip('neutral', 'METRICS', 'FULL RUN (READING HISTORY)',
                               f'{behind / 1e6:.1f} MB of the run still to read; the metrics are incomplete until then')
        return status_chip('good', 'METRICS', 'FULL RUN', 'metrics cover the whole run from its first record')

    @classmethod
    def tracking(cls, val):
        trk = val.get('tracking') or {}
        metrics = trk.get('metrics') or {}
        rows = []
        for label, comparison, segment in cls.TRACKING_ROWS:
            m = (metrics.get(comparison) or {}).get(segment)
            if m is None:
                rows.append({'label': label, 'cells': ['-'] * 6, 'state': 'na'})
            else:
                rows.append({'label': label, 'state': 'live',
                             'cells': [str(m['n']), _ma(m['MAE_A'], '.1f'), _ma(m['RMSE_A'], '.1f'),
                                       _ma(m['max_abs_A'], '.1f'), _ma(m['p95_abs_A'], '.1f'), _ma(m['bias_A'])]})
        d = trk.get('delay') or {}
        if d.get('reliable'):
            delay = (f"{d['best_lag_s'] * 1000:.0f} ms  (RMSE {_ma(d['rmse_at_best_A'], '.0f')} vs "
                     f"{_ma(d['rmse_at_zero_lag_A'], '.0f')} mA at 0 s)")
            delay_state = 'live'
        else:
            delay, delay_state = 'NOT RELIABLE: ' + (d.get('reason') or 'no data yet'), 'na'
        return {'header': ['N', 'MAE', 'RMSE', 'Max', 'P95', 'Bias'], 'rows': rows, 'unit': 'mA',
                'delay': delay, 'delay_state': delay_state,
                'note': 'ESP32 measured vs bench commanded current: a tracking error, not instrument accuracy '
                        '(no readback). Same definitions as the offline analysis (P0-3).'}

    @staticmethod
    def scaling(val, snap):
        sc = val.get('scaling') or {}
        chain = sc.get('latest_chain')
        gain = sc.get('demand_gain')
        if chain is None:
            stages = [{'stage': 'No RUNNING sample with a fresh command yet', 'value': bl.NOT_AVAILABLE,
                       'change': '', 'kind': '', 'state': 'na'}]
        else:
            def amps(x):
                return bl.NOT_AVAILABLE if x is None or not bl._finite(x) else f'{x:+.3f} A'

            def delta(x, y):
                return '' if not (bl._finite(x) and bl._finite(y)) else f'{(x - y) * 1000:+.0f} mA'
            pre, raw, req = chain['pre_gain_A'], chain['demand_raw_A'], chain['requested_A']
            ach, app, meas = chain['achievable_A'], chain['applied_A'], chain['measured_A']
            state = 'live' if snap['health']['status'] == 'LIVE' else 'stale'
            stages = [
                {'stage': 'TORCS raw demand', 'value': amps(pre), 'change': '', 'kind': 'SIMULATED (aligned)'},
                {'stage': 'x demand gain', 'value': amps(raw), 'kind': 'COMMANDED',
                 'change': f'x{gain:g}' if bl._finite(gain) else ''},
                {'stage': 'Stage clamp', 'value': amps(req), 'change': delta(req, raw), 'kind': 'COMMANDED'},
                {'stage': 'E-load saturation', 'value': amps(ach), 'change': delta(ach, req), 'kind': 'COMPUTED'},
                {'stage': 'Slew limit (setpoint)', 'value': amps(app), 'change': delta(app, ach), 'kind': 'COMPUTED'},
                {'stage': 'Measured (ESP32 CH3)', 'value': amps(meas), 'change': delta(meas, app), 'kind': 'MEASURED'}]
            for s in stages:
                s['state'] = state if s['value'] != bl.NOT_AVAILABLE else 'na'
        g, cl, sat, sl = (sc.get(k) or {} for k in ('gain_check', 'stage_clamp', 'eload_saturation', 'slew'))
        if g.get('median_ratio') and bl._finite(gain):
            gain_text = f"x{g['median_ratio']:.4f} (set x{gain:g}), {g['outside_tolerance']}/{g['compared']} off"
        elif g.get('median_outside_range'):
            gain_text = f"MISMATCH: ratio far from x{gain:g}, {g['outside_tolerance']}/{g['compared']} off"
        else:
            gain_text = bl.NOT_AVAILABLE
        counters = [
            metric_row('Gain check', gain_text),
            metric_row('Stage clamp', f"{_pct(cl.get('fraction'))} of commands" if cl.get('commands_with_demand')
                       else bl.NOT_AVAILABLE),
            metric_row('E-load saturation', f"{_pct(sat.get('fraction'))} of RUNNING" if sat.get('running_samples')
                       else bl.NOT_AVAILABLE),
            metric_row('Slew limited', f"{_pct(sl.get('fraction'))} of RUNNING, mean {_ma(sl.get('mean_abs_gap_A'), '.0f')}"
                       ' mA' if sl.get('samples') else bl.NOT_AVAILABLE)]
        return {'stages': stages, 'counters': counters,
                'note': ('Latest valid sample' + (f", {age_text(snap['run']['now_host_s'] - chain['host_s'])} old"
                                                  if chain else '')
                         + ('' if snap['health']['status'] == 'LIVE' else f" ({snap['health']['status']})")
                         + '. TORCS raw is the sample aligned to the command time.')}

    @staticmethod
    def sensing(val, snap, status):
        se = val.get('sensing') or {}
        kcl, ch1, off = se.get('kcl_residual_A'), se.get('ch1_vs_setpoint') or {}, se.get('pre_arm_offsets_A') or {}
        fit = ch1.get('fit')
        if fit:
            ch1_text = f"slope {fit['slope']:.4f}, offset {_ma(fit['intercept_A'])} mA"
        elif ch1.get('n'):
            ch1_text = f"median {_ma(ch1.get('median_A'))} mA (n {ch1['n']})"
        else:
            ch1_text = bl.NOT_AVAILABLE
        return [
            reading_row('CH1 e-load', snap['channels']['eload_ch1_A'], '+.3f', 1.0, 'A', status),
            reading_row('CH2 PSU', snap['channels']['psu_ch2_A'], '+.3f', 1.0, 'A', status),
            reading_row('CH3 cell', snap['cell']['current_A'], '+.3f', 1.0, 'A', status),
            reading_row('Cell voltage', snap['cell']['voltage_V'], '.3f', 1.0, 'V', status),
            reading_row('KCL residual (now)', snap['derived']['kcl_residual_A'], '+.1f', 1000.0, 'mA', status),
            metric_row('KCL residual (run)', f"median {_ma(kcl['median'])}, p95 |r| {_ma(kcl['p95_abs'], '.1f')} mA"
                       if kcl else bl.NOT_AVAILABLE),
            metric_row('CH1 vs setpoint', ch1_text, detail='consistency with the commanded setpoint only'),
            metric_row('Pre-arm offsets', ' / '.join(_ma(off.get(k)) for k in ('i_eload', 'i_psu', 'i_cell')) + ' mA'
                       if off.get('i_cell') is not None else bl.NOT_AVAILABLE),
            reading_row('BK8500 readback', snap['readback']['bk8500_current_A'], '+.3f', 1.0, 'A', status),
            reading_row('PSU readback', snap['readback']['psu_current_A'], '+.3f', 1.0, 'A', status)]

    @staticmethod
    def sop_validity_row(r, status):
        """SOP model validity flag as VALID / NOT VALID (a bool reading, not a number)."""
        row = reading_row('SOP model', r, '', 1.0, '', status)
        if row['state'] != 'na':
            text = 'VALID' if r['value'] is True or r['value'] == 'True' else 'NOT VALID'
            row['text'] = text
        return row

    # cell_sop.py reasons, shortened for the row; the code itself stays in the row detail.
    SOP_REASONS = {'CONSTRAINED_RINT_ESTIMATE': 'Rint model', 'SOC_RESERVE': 'SOC RESERVE',
                   'VOLTAGE_FLOOR': 'VOLTAGE FLOOR', 'TEMPERATURE_OUTSIDE_ASSUMED_MODEL_RANGE': 'TEMP. RANGE'}

    @classmethod
    def sop_reason_row(cls, r, status):
        """What bounds the SOP: normally the Rint estimate; SOC reserve / voltage floor / temperature mean 0."""
        row = reading_row('SOP limiting reason', r, '', 1.0, '', status)
        if row['state'] != 'na':
            row['detail'] = f"{r['value']} (cell_sop.py)"
            row['text'] = cls.SOP_REASONS.get(r['value'], r['value'])
        return row

    @staticmethod
    def ocv_candidate_row(r, status):
        """The SOP model's OCV candidate: labelled MODEL ESTIMATE, never as a rested OCV measurement."""
        row = reading_row('Candidate OCV (model)', r, '.3f', 1.0, 'V', status)
        if row['state'] == 'live':
            row['kind'] = 'MODEL EST.'
        row['detail'] = 'MODEL ESTIMATE from the SOP model (CC-SOC on the OCV curve), not a rested OCV measurement'
        return row

    @staticmethod
    def soc_sop(val, snap, status):
        last = snap['soc'].get('last_ocv_check')
        shown = ocv_display(last)
        if last and shown['show']:
            ocv = metric_row('Last OCV CHECK', shown['text'], shown['qualification'],
                             detail='independent estimate from a candidate OCV curve, not ground truth')
        elif last:
            ocv = metric_row('Last OCV CHECK', 'not an SOC check', shown['qualification'], state='stale',
                             detail='UNQUALIFIED (' + (', '.join(shown['reasons']) or 'no reason recorded')
                                    + '): the OCV-SOC of this check is not shown')
        else:
            ocv = metric_row('Last OCV CHECK', bl.NOT_AVAILABLE, detail='no OCV CHECK recorded in this run')
        lim = val.get('limits') or {}
        p = snap['propulsion']
        return [
            reading_row('CC-SOC', snap['soc']['cc_soc'], '.2f', 100.0, '%', status), ocv,
            reading_row('SOP max discharge', snap['sop']['max_discharge_W'], '.2f', 1.0, 'W', status),
            reading_row('SOP max current', snap['sop']['max_discharge_A'], '.2f', 1.0, 'A', status),
            reading_row('Voltage constraint', snap['sop']['voltage_constraint_A'], '.2f', 1.0, 'A', status),
            reading_row('SOC budget constraint', snap['sop']['soc_budget_constraint_A'], '.1f', 1.0, 'A', status),
            MathPageModel.sop_validity_row(snap['sop']['model_valid'], status),
            MathPageModel.sop_reason_row(snap['sop']['reason'], status),
            MathPageModel.ocv_candidate_row(snap['sop']['ocv_candidate_V'], status),
            reading_row('Propulsion requested', p['requested_fraction'], '.1f', 100.0, '%', status),
            reading_row('Propulsion applied', p['applied_fraction'], '.1f', 100.0, '%', status),
            metric_row('Limited (run)', f"SOP {_pct(lim.get('sop_limited_fraction'))}, limiter state "
                                        f"{_pct(lim.get('state_limited_fraction'))}" if lim.get('samples')
                       else bl.NOT_AVAILABLE)]


# ---------------------------------------------------------------------------------------------- data source

class LiveSource:
    """Owns the BenchLive object; a background thread polls it, the UI reads under a lock."""

    def __init__(self, live, period_s=0.1, threaded=True, validation=None):
        self.live, self.period_s = live, period_s
        self.validation = validation          # a bench_validation.ValidationAccumulator registered on `live`
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.error = None
        self.thread = None
        if threaded:
            self.thread = threading.Thread(target=self._loop, name='bench-live', daemon=True)
            self.thread.start()

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                with self.lock:
                    self.live.poll()
                self.error = None
            except Exception as exc:          # a log problem must never end the display
                self.error = repr(exc)
            self.stop_event.wait(self.period_s)

    def poll_now(self):
        with self.lock:
            self.live.poll()

    def read(self, series, window_s, want_validation=False):
        """(snapshot, {series: [(host_s, value)]}, plot end, validation summary or None), taken under one lock."""
        with self.lock:
            snap = self.live.snapshot()
            end = MainPageModel.plot_end(snap)
            histories = {name: self.live.history(name, window_s, now=end) for name in series}
            summary = self.validation.summary() if want_validation and self.validation is not None else None
        return snap, histories, end, summary

    def close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)


# ----------------------------------------------------------------------------------------------------- Tk UI

class Page:
    """Base class for dashboard pages. A page builds its widgets once and refreshes from a snapshot."""
    title = 'Page'
    series = ()

    def __init__(self, parent, app):
        self.parent, self.app = parent, app

    needs_validation = False

    def refresh(self, snap, histories, end, redraw_plots, validation=None):
        raise NotImplementedError


class MainPage(Page):
    title = 'Main Battery Dashboard'
    series = (tuple(name for _k, _t, _u, _s, items in MainPageModel.PLOTS for name, _label in items)
              + tuple(name for name, _label in MainPageModel.POWER_SERIES))

    def __init__(self, parent, app):
        super().__init__(parent, app)
        import tkinter as tk
        self.tk = tk
        self.frame = tk.Frame(parent, bg=THEME['page'])
        self.frame.pack(fill='both', expand=True)
        self._build_tiles()
        middle = tk.Frame(self.frame, bg=THEME['page'])
        middle.pack(fill='both', expand=True, padx=12, pady=(0, 4))
        left = tk.Frame(middle, bg=THEME['page'], width=480)
        left.pack(side='left', fill='y')
        left.pack_propagate(False)
        self._build_status(left)
        self._build_values(left)
        right = tk.Frame(middle, bg=THEME['page'])
        right.pack(side='left', fill='both', expand=True, padx=(10, 0))
        self._build_comparison(right)
        self._build_plots(right)

    # ---- widgets
    def _label(self, parent, text='', size=11, color=None, bold=False, bg=None, **kw):
        return self.tk.Label(parent, text=text, fg=color or THEME['ink'], bg=bg or THEME['surface'],
                             font=('Segoe UI', size, 'bold' if bold else 'normal'), **kw)

    def _build_tiles(self):
        row = self.tk.Frame(self.frame, bg=THEME['page'])
        row.pack(fill='x', padx=12, pady=(8, 6))
        self.tiles = {}
        for i, (key, title, *_rest) in enumerate(MainPageModel.TILES):
            row.columnconfigure(i, weight=1, uniform='tiles')
            box = self.tk.Frame(row, bg=THEME['surface'], padx=16, pady=3)
            box.grid(row=0, column=i, sticky='nsew', padx=6)
            widgets = {'title': self._label(box, title.upper(), 10, THEME['ink2'], True, anchor='w'),
                       'value': self._label(box, bl.NOT_AVAILABLE, TILE_FONT, bold=True, anchor='w'),
                       'sub': self._label(box, '', 10, THEME['ink2'], anchor='w'),
                       'detail': self._label(box, '', 9, THEME['ink2'], anchor='w', wraplength=380, justify='left')}
            for w in widgets.values():
                w.pack(fill='x')
            self.tiles[key] = widgets

    def _build_status(self, parent):
        self.chips = {}
        for key in ('bench', 'esp32', 'limiter', 'propulsion', 'vehicle'):
            box = self.tk.Frame(parent, bg=THEME['surface'], padx=12, pady=2)
            box.pack(fill='x', pady=(0, 3))
            top = self.tk.Frame(box, bg=THEME['surface'])
            top.pack(fill='x')
            title = self._label(top, '', 10, THEME['ink2'], True, anchor='w')
            title.pack(side='left')
            chip = self._label(top, '', 11, bold=True, padx=8)
            chip.pack(side='right')
            detail = self._label(box, '', 9, THEME['ink2'], anchor='w', wraplength=450, justify='left')
            detail.pack(fill='x', pady=(2, 0))
            self.chips[key] = {'title': title, 'chip': chip, 'detail': detail}

    def _build_values(self, parent):
        box = self.tk.Frame(parent, bg=THEME['page'])
        box.pack(fill='both', expand=True)
        self.values = {}
        titles = {key: title for key, title, *_rest in MainPageModel.VALUES}
        titles['pedals'] = 'Accelerator / brake'
        for i, key in enumerate(MainPageModel.DISPLAY_VALUES):              # two columns of compact cells
            title = titles[key]
            box.columnconfigure(i % 2, weight=1, uniform='values')
            cell = self.tk.Frame(box, bg=THEME['surface'], padx=10, pady=1)
            cell.grid(row=i // 2, column=i % 2, sticky='nsew', padx=(0, 5) if i % 2 == 0 else 0, pady=(0, 3))
            self._label(cell, title, 9, THEME['ink2'], anchor='w').pack(fill='x')
            value = self._label(cell, bl.NOT_AVAILABLE, 13, bold=True, anchor='w')
            value.pack(fill='x')
            detail = self._label(cell, '', 8, THEME['dim'], anchor='w', wraplength=225, justify='left')
            detail.pack(fill='x')
            self.values[key] = {'value': value, 'detail': detail}

    def _build_comparison(self, parent):
        """Simulated Tesla reference pack (top row) vs physical cell (bottom row), one column per quantity."""
        tk = self.tk
        box = tk.Frame(parent, bg=THEME['surface'], padx=10, pady=5)
        box.pack(fill='x', pady=(0, 6))
        grid = tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x')
        for c in range(1, len(MainPageModel.COMPARISON) + 1):
            grid.columnconfigure(c, weight=1, uniform='cmp')
        self._label(grid, 'SIMULATED PACK vs PHYSICAL CELL', 9, THEME['ink2'], True, anchor='w').grid(
            row=0, column=0, sticky='w', padx=(0, 8))
        for c, (_key, label, *_rest) in enumerate(MainPageModel.COMPARISON, start=1):
            self._label(grid, label, 9, THEME['ink2'], True, anchor='w').grid(row=0, column=c, sticky='w', padx=4)
        heads, cells = {}, {}
        for r, (side, head) in enumerate((('pack', 'left'), ('cell', 'right')), start=1):
            frame = tk.Frame(grid, bg=THEME['raised'], padx=6, pady=2)
            frame.grid(row=r, column=0, sticky='nsew', pady=2, padx=(0, 8))
            heads[head] = (self._label(frame, '', 9, bold=True, bg=THEME['raised'], anchor='w'),
                           self._label(frame, '', 7, THEME['ink2'], bg=THEME['raised'], anchor='w', wraplength=270,
                                       justify='left'))
            for w in heads[head]:
                w.pack(fill='x')
            for c, (key, *_rest) in enumerate(MainPageModel.COMPARISON, start=1):
                frame = tk.Frame(grid, bg=THEME['surface'])
                frame.grid(row=r, column=c, sticky='nsew', padx=4, pady=2)
                value = self._label(frame, bl.NOT_AVAILABLE, 12, bold=True, anchor='w')
                value.pack(fill='x')
                meta = self._label(frame, '', 7, THEME['dim'], anchor='w', wraplength=170, justify='left')
                meta.pack(fill='x')
                cells.setdefault(key, {})[side] = (value, meta)
        notes = self._label(box, '', 7, THEME['ink2'], anchor='w', justify='left', wraplength=1060)
        notes.pack(fill='x', pady=(3, 0))
        energy = self._label(box, '', 7, THEME['dim'], anchor='w', justify='left', wraplength=1060)
        energy.pack(fill='x')
        self.comparison = {'heads': heads, 'rows': cells, 'notes': notes, 'energy': energy}

    def _build_plots(self, parent):
        import matplotlib
        matplotlib.use('TkAgg')
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(10, 5.0), dpi=100, facecolor=THEME['surface'])
        grid = self.figure.add_gridspec(2, 3)
        slots = [grid[0, 0], grid[0, 1], grid[0, 2], grid[1, 0]]          # existing plots keep their order
        self.axes, self.lines = {}, {}
        for i, (key, title, unit, _scale, items) in enumerate(MainPageModel.PLOTS):
            ax = self.figure.add_subplot(slots[i])
            ax.set_facecolor(THEME['surface'])
            ax.set_title(f'{title} [{unit}]', color=THEME['ink'], fontsize=10, loc='left')
            ax.tick_params(colors=THEME['ink2'], labelsize=8)
            for spine in ax.spines.values():
                spine.set_color(THEME['axis'])
            ax.spines['top'].set_visible(False)
            ax.spines['right'].set_visible(False)
            ax.grid(True, color=THEME['grid'], linewidth=0.6)
            if i == 3:                                   # bottom row only
                ax.set_xlabel('seconds before the latest data', color=THEME['ink2'], fontsize=8)
            for j, (series, label) in enumerate(items):
                (line,) = ax.plot([], [], color=THEME['series'][j], linewidth=1.6, label=label)
                self.lines[series] = (line, key)
            if len(items) > 1:      # legend inside the plot (the title row is too narrow at 1600 px)
                ax.legend(loc='lower left' if key == 'fraction' else 'best', ncol=1 if key == 'fraction' else len(items),
                          fontsize=7, frameon=True,
                          facecolor=THEME['surface'],
                          edgecolor=THEME['surface'], framealpha=0.8, labelcolor=THEME['ink2'], borderaxespad=0.2)
            self.axes[key] = ax
        # Vehicle power: simulated pack/motor (kW, left) and the measured cell (W, right), both drawn as
        # "+ = battery discharging" so drive and regeneration point the same way; REGEN bands shaded.
        ax = self.figure.add_subplot(grid[1, 1:])
        right = ax.twinx()
        for a in (ax, right):
            a.set_facecolor('none')
            a.tick_params(colors=THEME['ink2'], labelsize=8)
            for name, spine in a.spines.items():
                spine.set_color(THEME['axis'])
                spine.set_visible(name in ('left', 'bottom', 'right'))
        ax.set_facecolor(THEME['surface'])
        ax.grid(True, color=THEME['grid'], linewidth=0.6)
        ax.axhline(0, color=THEME['axis'], linewidth=0.8)
        styles = {'pack_power_kW': (ax, THEME['series'][0], '-'), 'motor_power_kW': (ax, THEME['series'][4], ':'),
                  'cell_discharge_power_W': (right, THEME['series'][1], '-')}
        handles = []
        for series, label in MainPageModel.POWER_SERIES:
            target, color, style = styles[series]
            (line,) = target.plot([], [], color=color, linestyle=style, linewidth=1.5, label=label)
            self.lines[series] = (line, 'power')
            handles.append(line)
        from matplotlib.patches import Patch
        handles.append(Patch(facecolor=THEME['regen_band'], alpha=0.25, label='REGEN'))
        ax.legend(handles=handles, loc='upper center', bbox_to_anchor=(0.5, -0.30), ncol=4, fontsize=7,
                  frameon=False, labelcolor=THEME['ink2'], borderaxespad=0.2, handlelength=1.5, columnspacing=1.2)
        self.axes['power'], self.power_right, self.regen_bands = ax, right, None
        self.figure.subplots_adjust(left=0.06, right=0.95, top=0.92, bottom=0.17, hspace=0.55, wspace=0.30)
        self.canvas = FigureCanvasTkAgg(self.figure, master=parent)
        self.canvas.get_tk_widget().configure(bg=THEME['surface'], highlightthickness=0)
        self.canvas.get_tk_widget().pack(side='top', fill='both', expand=True)
        self.plot_state = None

    # ---- refresh
    def _color(self, state):
        return {'live': THEME['ink'], 'stale': THEME['dim'], 'ended': THEME['ink2'], 'na': THEME['dim']}.get(
            state, THEME['ink'])

    def refresh(self, snap, histories, end, redraw_plots, validation=None):
        view = MainPageModel.build(snap)
        for key, widgets in self.tiles.items():
            v = view['tiles'][key]
            widgets['value'].configure(text=f"{v['text']} {v['unit']}".strip() if v['state'] != 'na' else v['text'],
                                       fg=self._color(v['state']), font=('Segoe UI', TILE_FONT if v['state'] != 'na' else 22,
                                                                         'bold'))
            widgets['sub'].configure(text=v.get('sub', ''))
            widgets['detail'].configure(text=v['detail'])
        for key, widgets in self.values.items():
            v = view['values'][key]
            widgets['value'].configure(text=f"{v['text']} {v['unit']}".strip() if v['state'] != 'na' else v['text'],
                                       fg=self._color(v['state']))
            # one line in these small cells; the header chip already says the run ended
            widgets['detail'].configure(text=v['detail'].replace('LAST VALUE (run ended)', 'LAST VALUE'))
        for key, widgets in self.chips.items():
            c = view['status'][key]
            widgets['title'].configure(text=c['title'])
            widgets['chip'].configure(text=f"{c['icon']} {c['text']}", bg=THEME[c['role']],
                                      fg=STATUS_TEXT_ON.get(c['role'], '#ffffff'))
            widgets['detail'].configure(text=c['detail'])
        self._refresh_comparison(view['comparison'])
        if redraw_plots:
            self._redraw(snap, histories, end)
        return view

    def _refresh_comparison(self, cmp):
        heads = self.comparison['heads']
        for side, (title, sub) in heads.items():
            text, note = cmp[side]
            title.configure(text=text, fg=THEME['series'][0] if side == 'left' else THEME['series'][1])
            sub.configure(text=note)
        for row in cmp['rows']:
            for side in ('pack', 'cell'):
                v = row[side]
                value, meta = self.comparison['rows'][row['key']][side]
                value.configure(text=f"{v['text']} {v['unit']}".strip() if v['state'] != 'na' else v['text'],
                                fg=self._color(v['state']))
                word = v.get('word') or ''
                parts = [word] if v['state'] != 'na' and word else []
                # compact: the full age/source detail is too long for these cells
                parts.append({'live': v['kind'], 'stale': f"STALE · {v['kind']}", 'ended': f"LAST VALUE · {v['kind']}",
                              'na': v['detail']}.get(v['state'], v['kind']))
                meta.configure(text='  ·  '.join(p for p in parts if p))
        self.comparison['notes'].configure(text='   '.join(cmp['notes']))
        scope = cmp['energy_scope']
        self.comparison['energy'].configure(
            text=f"{scope['icon']} {scope['text']}: {cmp['energy_note']}",
            fg=THEME['warning'] if scope['role'] == 'warning' else THEME['dim'])

    def _redraw(self, snap, histories, end):
        from live_display import thin_trace
        status = snap['health']['status']
        window = self.app.window_s
        for key, title, unit, scale, items in MainPageModel.PLOTS:
            ax = self.axes[key]
            lows, highs = [], []
            for series, _label in items:
                line, _ = self.lines[series]
                points = [(h - end, v * scale) for h, v in histories.get(series, []) if v is not None]
                points = thin_trace(points, 800)
                line.set_data([p[0] for p in points], [p[1] for p in points])
                line.set_alpha(1.0 if status == 'LIVE' else 0.45)
                if points:
                    lows.append(min(p[1] for p in points))
                    highs.append(max(p[1] for p in points))
            ax.set_xlim(-window, 0)
            if key == 'fraction':
                ax.set_ylim(-3, 105)                        # a fraction always on the full 0-100 % scale
            elif lows:
                low, high = min(lows), max(highs)
                pad = max((high - low) * 0.12, 0.02 * max(abs(high), abs(low), 1e-3), 1e-3)
                ax.set_ylim(low - pad, high + pad)
            suffix = '' if status == 'LIVE' else f'  — {status}'
            ax.set_title(f'{title} [{unit}]{suffix}', color=THEME['ink'] if status == 'LIVE' else THEME['ink2'],
                         fontsize=10, loc='left')
        self._redraw_power(histories, end, status, window)
        self.canvas.draw_idle()

    def _redraw_power(self, histories, end, status, window):
        """Two y axes with zero on the same height (symmetric limits); REGEN bands from the motor power."""
        from live_display import thin_trace
        ax, right = self.axes['power'], self.power_right
        peaks = {ax: 0.0, right: 0.0}
        for series, _label in MainPageModel.POWER_SERIES:
            line, _ = self.lines[series]
            points = thin_trace([(h - end, v) for h, v in histories.get(series, []) if v is not None], 800)
            line.set_data([p[0] for p in points], [p[1] for p in points])
            line.set_alpha(1.0 if status == 'LIVE' else 0.45)
            axis = ax if series != 'cell_discharge_power_W' else right
            if points:
                peaks[axis] = max(peaks[axis], max(abs(p[1]) for p in points))
        for a, floor in ((ax, 1.0), (right, 0.5)):
            limit = max(peaks[a], floor) * 1.15
            a.set_ylim(-limit, limit)
        ax.set_xlim(-window, 0)
        if self.regen_bands is not None:
            self.regen_bands.remove()
        motor = [(h - end, v) for h, v in histories.get('motor_power_kW', []) if v is not None]
        xs = [p[0] for p in motor]
        mask = [p[1] < -bl.DRIVE_POWER_W / 1000.0 for p in motor]
        self.regen_bands = ax.fill_between(xs, 0, 1, where=mask, transform=ax.get_xaxis_transform(),
                                           color=THEME['regen_band'], alpha=0.18, linewidth=0, step='post')
        suffix = '' if status == 'LIVE' else f'  — {status}'
        ax.set_title('Power (+ = discharging)' + suffix,
                     color=THEME['ink'] if status == 'LIVE' else THEME['ink2'], fontsize=10, loc='left')


class MathPage(Page):
    """Page 2: engineering validation of current tracking, sensing/KCL, SOC/SOP and power scaling."""
    title = 'Math / Validation'
    series = tuple(name for _k, _t, _u, items in MathPageModel.PLOTS for name, _label, _scale in items)
    needs_validation = True

    def __init__(self, parent, app):
        super().__init__(parent, app)
        import tkinter as tk
        self.tk = tk
        self.frame = tk.Frame(parent, bg=THEME['page'])
        self.frame.pack(fill='both', expand=True)
        scope_row = tk.Frame(self.frame, bg=THEME['page'])
        scope_row.pack(fill='x', padx=14, pady=(8, 0))
        self.scope_chip = tk.Label(scope_row, font=('Segoe UI', 10, 'bold'), padx=8)
        self.scope_chip.pack(side='left')
        self.scope_detail = tk.Label(scope_row, bg=THEME['page'], fg=THEME['ink2'], font=('Segoe UI', 9), anchor='w')
        self.scope_detail.pack(side='left', padx=8)
        top = tk.Frame(self.frame, bg=THEME['page'])
        top.pack(fill='x', padx=10, pady=(8, 4))
        for i in range(4):
            top.columnconfigure(i, weight=1, uniform='panels')
        self.tracking = self._tracking_panel(self._panel(top, 0, 'CURRENT TRACKING  [mA]'))
        self.scaling = self._scaling_panel(self._panel(top, 1, 'POWER SCALING  (latest valid sample)'))
        self.sensing = self._rows_panel(self._panel(top, 2, 'BATTERY SENSING / KCL'), 10)
        soc_box = self._panel(top, 3, 'SOC / SOP VALIDATION')
        self.soc = self._rows_panel(soc_box, 12)
        self.chips = {}
        for key in ('limiter', 'propulsion'):
            row = tk.Frame(soc_box, bg=THEME['surface'])
            row.pack(fill='x', pady=(3, 0))
            chip = tk.Label(row, font=('Segoe UI', 9, 'bold'), padx=6)
            chip.pack(side='left')
            detail = tk.Label(row, bg=THEME['surface'], fg=THEME['ink2'], font=('Segoe UI', 8), anchor='w')
            detail.pack(side='left', fill='x', padx=4)
            self.chips[key] = (chip, detail)
        self.coverage = tk.Label(self.frame, bg=THEME['page'], fg=THEME['dim'], font=('Segoe UI', 8), anchor='w')
        self.coverage.pack(fill='x', padx=14)
        self._build_plots()

    # ---- panels
    def _panel(self, parent, column, title):
        box = self.tk.Frame(parent, bg=THEME['surface'], padx=10, pady=6)
        box.grid(row=0, column=column, sticky='nsew', padx=4)
        self.tk.Label(box, text=title, bg=THEME['surface'], fg=THEME['ink2'], font=('Segoe UI', 9, 'bold'),
                      anchor='w').pack(fill='x', pady=(0, 3))
        return box

    def _label(self, parent, text='', size=9, color=None, bold=False, anchor='w', **kw):
        return self.tk.Label(parent, text=text, bg=THEME['surface'], fg=color or THEME['ink'], anchor=anchor,
                             font=('Segoe UI', size, 'bold' if bold else 'normal'), **kw)

    def _tracking_panel(self, box):
        grid = self.tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x')
        grid.columnconfigure(0, weight=1)
        header = [''] + ['N', 'MAE', 'RMSE', 'Max', 'P95', 'Bias']
        for c, text in enumerate(header):
            self._label(grid, text, 8, THEME['ink2'], True, anchor='e' if c else 'w').grid(row=0, column=c, sticky='ew',
                                                                                        padx=(0, 4))
        cells = []
        for r, (label, _comparison, _segment) in enumerate(MathPageModel.TRACKING_ROWS, start=1):
            self._label(grid, label, 8, THEME['ink2']).grid(row=r, column=0, sticky='w')
            row = [self._label(grid, '-', 9, bold=True, anchor='e') for _ in range(6)]
            for c, w in enumerate(row, start=1):
                w.grid(row=r, column=c, sticky='e', padx=(0, 4))
            cells.append(row)
        delay = self._label(box, '', 9, bold=True, wraplength=360, justify='left')
        delay.pack(fill='x', pady=(6, 0))
        note = self._label(box, '', 8, THEME['dim'], wraplength=360, justify='left')
        note.pack(fill='x', pady=(4, 0))
        return {'cells': cells, 'delay': delay, 'note': note}

    def _scaling_panel(self, box):
        grid = self.tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x')
        grid.columnconfigure(0, weight=1)
        stages = []
        for r in range(6):
            stage = self._label(grid, '', 8, THEME['ink2'])
            stage.grid(row=r, column=0, sticky='w')
            value = self._label(grid, '', 9, bold=True, anchor='e')
            value.grid(row=r, column=1, sticky='e', padx=(0, 6))
            change = self._label(grid, '', 8, THEME['ink2'], anchor='e', width=8)
            change.grid(row=r, column=2, sticky='e')
            kind = self._label(grid, '', 7, THEME['dim'], anchor='e', width=17)
            kind.grid(row=r, column=3, sticky='e')
            stages.append((stage, value, change, kind))
        counters = self._rows_panel(box, 4, pady=(6, 0))
        note = self._label(box, '', 8, THEME['dim'], wraplength=360, justify='left')
        note.pack(fill='x', pady=(4, 0))
        return {'stages': stages, 'counters': counters, 'note': note}

    def _rows_panel(self, box, n, pady=(0, 0)):
        grid = self.tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x', pady=pady)
        grid.columnconfigure(1, weight=1)
        rows = []
        for r in range(n):
            label = self._label(grid, '', 8, THEME['ink2'])
            label.grid(row=r, column=0, sticky='w')
            value = self._label(grid, '', 9, bold=True, anchor='e')
            value.grid(row=r, column=1, sticky='e', padx=(6, 6))
            kind = self._label(grid, '', 7, THEME['dim'], anchor='e', width=11)
            kind.grid(row=r, column=2, sticky='e')
            rows.append((label, value, kind))
        return rows

    def _build_plots(self):
        import matplotlib
        matplotlib.use('TkAgg')
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        self.figure = Figure(figsize=(15, 4.6), dpi=100, facecolor=THEME['surface'])
        self.axes, self.lines = {}, {}
        for i, (key, title, unit, items) in enumerate(MathPageModel.PLOTS):
            ax = self.figure.add_subplot(2, 3, i + 1)
            ax.set_facecolor(THEME['surface'])
            ax.tick_params(colors=THEME['ink2'], labelsize=7)
            for name, spine in ax.spines.items():
                spine.set_color(THEME['axis'])
                spine.set_visible(name in ('left', 'bottom'))
            ax.grid(True, color=THEME['grid'], linewidth=0.6)
            for j, (series, label, _scale) in enumerate(items):
                (line,) = ax.plot([], [], color=THEME['series'][j], linewidth=1.3, label=label)
                self.lines[(key, series)] = line
            if key == 'soc':
                (self.ocv_marks,) = ax.plot([], [], linestyle='none', marker='o', markersize=7,
                                            markerfacecolor=THEME['series'][2], markeredgecolor=THEME['surface'],
                                            label='OCV-SOC (independent estimate)')
            if len(items) > 1 or key == 'soc':
                ax.legend(loc='lower right', bbox_to_anchor=(1.0, 1.0), ncol=5 if key == 'chain' else 2, fontsize=7,
                          frameon=False, labelcolor=THEME['ink2'], borderaxespad=0.1, handlelength=1.2,
                          columnspacing=0.8)
            self.axes[key] = ax
        self.figure.subplots_adjust(left=0.04, right=0.99, top=0.88, bottom=0.08, hspace=0.62, wspace=0.16)
        self.canvas = FigureCanvasTkAgg(self.figure, master=self.frame)
        self.canvas.get_tk_widget().configure(bg=THEME['surface'], highlightthickness=0)
        self.canvas.get_tk_widget().pack(fill='both', expand=True, padx=10, pady=(4, 8))

    # ---- refresh
    @staticmethod
    def _color(state):
        return {'live': THEME['ink'], 'stale': THEME['dim'], 'ended': THEME['ink2'], 'na': THEME['dim']}.get(
            state, THEME['ink'])

    def _fill_rows(self, widgets, rows):
        for (label, value, kind), row in zip(widgets, rows + [None] * (len(widgets) - len(rows))):
            if row is None:
                label.configure(text='')
                value.configure(text='')
                kind.configure(text='')
                continue
            label.configure(text=row['label'])
            value.configure(text=row['text'], fg=self._color(row['state']))
            kind.configure(text=row['kind'])

    def refresh(self, snap, histories, end, redraw_plots, validation=None):
        view = MathPageModel.build(snap, validation)
        trk = view['tracking']
        for cells, row in zip(self.tracking['cells'], trk['rows']):
            for w, text in zip(cells, row['cells']):
                w.configure(text=text, fg=self._color(row['state'] if view['status'] == 'LIVE' or row['state'] == 'na'
                                                      else 'ended'))
        self.tracking['delay'].configure(text='Estimated delay: ' + trk['delay'],
                                         fg=self._color(trk['delay_state']))
        self.tracking['note'].configure(text=trk['note'])
        sc = view['scaling']
        for (stage, value, change, kind), row in zip(self.scaling['stages'], sc['stages'] + [None] * 6):
            if row is None:
                for w in (stage, value, change, kind):
                    w.configure(text='')
                continue
            stage.configure(text=row['stage'])
            value.configure(text=row['value'], fg=self._color(row['state']))
            change.configure(text=row['change'])
            kind.configure(text=row['kind'])
        self._fill_rows(self.scaling['counters'], sc['counters'])
        self.scaling['note'].configure(text=sc['note'])
        self._fill_rows(self.sensing, view['sensing'])
        self._fill_rows(self.soc, view['soc'])
        for key, (chip, detail) in self.chips.items():
            c = view['chips'][key]
            chip.configure(text=f"{c['icon']} {c['title']}: {c['text']}", bg=THEME[c['role']],
                           fg=STATUS_TEXT_ON.get(c['role'], '#ffffff'))
            detail.configure(text='')
        scope = view['scope']
        self.scope_chip.configure(text=f"{scope['icon']} {scope['title']}: {scope['text']}", bg=THEME[scope['role']],
                                  fg=STATUS_TEXT_ON.get(scope['role'], '#ffffff'))
        self.scope_detail.configure(text=scope['detail'])
        self.coverage.configure(text=view['coverage'] + '  ·  OCV-SOC points are independent estimates, '
                                     'not ground truth  ·  values without a recorded source show NOT AVAILABLE')
        if redraw_plots:
            self._redraw(view, snap, histories, end)
        return view

    def _redraw(self, view, snap, histories, end):
        from live_display import thin_trace
        status = snap['health']['status']
        window = self.app.window_s
        for key, title, unit, items in MathPageModel.PLOTS:
            ax = self.axes[key]
            lows, highs = [], []
            for series, _label, scale in items:
                points = [(h - end, v * scale) for h, v in histories.get(series, []) if v is not None]
                points = thin_trace(points, 700)
                line = self.lines[(key, series)]
                line.set_data([p[0] for p in points], [p[1] for p in points])
                line.set_alpha(1.0 if status == 'LIVE' else 0.45)
                if points:
                    lows.append(min(p[1] for p in points))
                    highs.append(max(p[1] for p in points))
            if key == 'soc':
                marks = [(h - end, v) for h, v in view['ocv_points'] if -window <= h - end <= 0]
                self.ocv_marks.set_data([m[0] for m in marks], [m[1] for m in marks])
                lows += [m[1] for m in marks]
                highs += [m[1] for m in marks]
            ax.set_xlim(-window, 0)
            if key == 'fraction':
                ax.set_ylim(-3, 105)
            elif lows:
                low, high = min(lows), max(highs)
                pad = max((high - low) * 0.12, 0.02 * max(abs(high), abs(low), 1e-3), 1e-3)
                ax.set_ylim(low - pad, high + pad)
            suffix = '' if status == 'LIVE' else f' — {status}'
            ax.set_title(f'{title} [{unit}]{suffix}', color=THEME['ink'] if status == 'LIVE' else THEME['ink2'],
                         fontsize=9, loc='left')
        self.canvas.draw_idle()


PAGES = [MainPage, MathPage]


class DashboardApp:
    def __init__(self, source, refresh_ms=150, plot_ms=500, window_s=120.0, geometry='1600x900', pages=PAGES,
                 window_pages=(), window_geometry='1600x900'):
        import tkinter as tk
        from tkinter import ttk
        self.source, self.refresh_ms, self.plot_ms, self.window_s = source, refresh_ms, plot_ms, window_s
        self.root = tk.Tk()
        self.root.title('APS380 Battery Bench Dashboard (read-only)')
        self.root.configure(bg=THEME['page'])
        if geometry:
            self.root.geometry(geometry)
        self.root.minsize(1280, 760)
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('TNotebook', background=THEME['page'], borderwidth=0)
        style.configure('TNotebook.Tab', background=THEME['raised'], foreground=THEME['ink2'],
                        padding=(16, 6), font=('Segoe UI', 10, 'bold'))
        style.map('TNotebook.Tab', background=[('selected', THEME['surface'])], foreground=[('selected', THEME['ink'])])
        self._build_header(tk)
        footer = tk.Label(self.root, bg=THEME['page'], fg=THEME['dim'], font=('Segoe UI', 9), anchor='w',
                          text='Read-only display: it only reads the run logs and never sends commands. Closing it '
                               'does not affect the bench.  MEASURED = ESP32 INA3221 · COMMANDED = bench '
                               'request/setpoint · SIMULATED = TORCS vehicle model · ESTIMATE = SOC/SOP model')
        footer.pack(side='bottom', fill='x', padx=14, pady=(0, 6))   # always visible
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill='both', expand=True)
        self.pages = []
        for page_cls in pages:
            if page_cls in window_pages:
                continue
            frame = tk.Frame(self.notebook, bg=THEME['page'])
            self.notebook.add(frame, text=page_cls.title)
            self.pages.append(page_cls(frame, self))
        self.windows = []                     # (Toplevel, page, header widgets) for pages shown in their own window
        for page_cls in window_pages:
            self._open_window(tk, page_cls, window_geometry)
        self.last_plot = 0.0
        self.last_run = None
        self.banner_until = 0.0
        self.job = None
        self.closed = False
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.last_view = None

    def _open_window(self, tk, page_cls, geometry):
        """Show a page in its own window (e.g. on a second monitor). It shares the one log reader."""
        win = tk.Toplevel(self.root)
        win.title(f'APS380 {page_cls.title} (read-only)')
        win.configure(bg=THEME['page'])
        if geometry:
            win.geometry(geometry)
        win.minsize(1280, 760)
        bar = tk.Frame(win, bg=THEME['page'])
        bar.pack(fill='x', padx=18, pady=(10, 4))
        tk.Label(bar, text=f'APS380  {page_cls.title.upper()}', bg=THEME['page'], fg=THEME['ink'],
                 font=('Segoe UI', 16, 'bold')).pack(side='left')
        run_label = tk.Label(bar, bg=THEME['page'], fg=THEME['ink2'], font=('Segoe UI', 11))
        run_label.pack(side='left', padx=16)
        chip = tk.Label(bar, font=('Segoe UI', 12, 'bold'), padx=10, pady=2)
        chip.pack(side='right')
        tk.Label(win, bg=THEME['page'], fg=THEME['dim'], font=('Segoe UI', 9), anchor='w',
                 text='Read-only display: closing this window affects neither the main window nor the bench.'
                 ).pack(side='bottom', fill='x', padx=14, pady=(0, 6))
        body = tk.Frame(win, bg=THEME['page'])
        body.pack(fill='both', expand=True)
        entry = {'window': win, 'page': page_cls(body, self), 'run': run_label, 'chip': chip}
        win.protocol('WM_DELETE_WINDOW', lambda: self._close_window(entry))
        self.windows.append(entry)
        return entry

    def _close_window(self, entry):
        if entry in self.windows:
            self.windows.remove(entry)
            entry['window'].destroy()

    def visible_pages(self):
        pages = [w['page'] for w in self.windows]
        if self.pages:
            pages.insert(0, self.pages[self.notebook.index(self.notebook.select())])
        return pages

    def _build_header(self, tk):
        bar = tk.Frame(self.root, bg=THEME['page'])
        bar.pack(fill='x', padx=18, pady=(12, 0))
        tk.Label(bar, text='APS380  BATTERY BENCH', bg=THEME['page'], fg=THEME['ink'],
                 font=('Segoe UI', 18, 'bold')).pack(side='left')
        self.run_label = tk.Label(bar, bg=THEME['page'], fg=THEME['ink2'], font=('Segoe UI', 11))
        self.run_label.pack(side='left', padx=16)
        self.data_chip = tk.Label(bar, font=('Segoe UI', 13, 'bold'), padx=12, pady=2)
        self.data_chip.pack(side='right')
        self.data_detail = tk.Label(bar, bg=THEME['page'], fg=THEME['ink2'], font=('Segoe UI', 10))
        self.data_detail.pack(side='right', padx=10)
        # Run-change notice: packed only while it is shown, so it takes no height otherwise.
        self.banner = tk.Label(self.root, bg=THEME['page'], fg=THEME['warning'], font=('Segoe UI', 10, 'bold'))

    def tick(self):
        """One refresh of the visible page; called by the Tk timer (and directly by tests)."""
        if self.closed:
            return None
        now = time.perf_counter()
        visible = self.visible_pages()
        series = sorted({s for p in visible for s in p.series})
        snap, histories, end, validation = self.source.read(series, self.window_s,
                                                            any(p.needs_validation for p in visible))
        header = MainPageModel.header(snap)
        chip = header['chip']
        self.data_chip.configure(text=f"{chip['icon']} {chip['text']}", bg=THEME[chip['role']],
                                 fg=STATUS_TEXT_ON.get(chip['role'], '#ffffff'))
        self.data_detail.configure(text=chip['detail'] + (f'  ·  reader error: {self.source.error}'
                                                           if self.source.error else ''))
        self.run_label.configure(text=header['run'])
        run_changed = self.last_run is not None and snap['run']['name'] != self.last_run
        if run_changed:
            self.banner_until = now + 6.0
            self.banner.configure(text=f"New run {snap['run']['name']}: data of {self.last_run} was cleared.")
            self.banner.pack(fill='x', padx=18, before=self.notebook)
        if now > self.banner_until and self.banner.cget('text'):
            self.banner.configure(text='')
            self.banner.pack_forget()
        self.last_run = snap['run']['name']
        # Redraw at once on a run change, so no plot of the previous run stays on screen.
        redraw = run_changed or now - self.last_plot >= self.plot_ms / 1000.0
        if redraw:
            self.last_plot = now
        views = [p.refresh(snap, histories, end, redraw, validation=validation) for p in visible]
        for entry in self.windows:
            entry['run'].configure(text=header['run'])
            entry['chip'].configure(text=f"{chip['icon']} {chip['text']}", bg=THEME[chip['role']],
                                    fg=STATUS_TEXT_ON.get(chip['role'], '#ffffff'))
        self.last_views = views
        self.last_view = views[0] if views else None
        return self.last_view

    def _schedule(self):
        if self.closed:
            return
        try:
            self.tick()
        finally:
            if not self.closed:
                self.job = self.root.after(self.refresh_ms, self._schedule)

    def run(self):
        self._schedule()
        self.root.mainloop()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.job is not None:
            try:
                self.root.after_cancel(self.job)
            except Exception:
                pass
        self.source.close()
        self.root.destroy()


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description='APS380 battery-bench dashboard (read-only).')
    group = ap.add_mutually_exclusive_group()
    group.add_argument('--run', type=Path, help='run folder to show')
    group.add_argument('--root', type=Path, help=f'show the newest run under this folder (default {bl.DEFAULT_ROOT})')
    ap.add_argument('--refresh-ms', type=int, default=150, help='display refresh period (100-1000 ms, default 150)')
    ap.add_argument('--plot-ms', type=int, default=500, help='plot redraw period (200-5000 ms, default 500)')
    ap.add_argument('--window-s', type=float, default=120.0, help='plot window in seconds (10-600, default 120)')
    ap.add_argument('--geometry', default='1600x900', help='Tk geometry, e.g. 1920x1080+1920+0 for a second monitor')
    ap.add_argument('--page2-window', action='store_true',
                    help='show Page 2 (Math / Validation) in its own window instead of a tab')
    ap.add_argument('--geometry2', default='1600x900', help='geometry of the Page 2 window, e.g. 1920x1080+1920+0')
    ap.add_argument('--from-start', action='store_true',
                    help='read the whole run from its start (default: only the last 4 MB of each log on attach), '
                         'so the Page 2 metrics cover the full run')
    ap.add_argument('--layout', choices=('2page', '3page'), default='2page',
                    help='2page: Main + Math / Validation (default); 3page: Main / Modeling & Estimation / '
                         'Bench & Electrical (bench_dashboard3.py). With 3page, --page2-window shows Pages 2 and 3 '
                         'in a second window')
    args = ap.parse_args(argv)
    if not 100 <= args.refresh_ms <= 1000:
        ap.error('--refresh-ms must be in [100, 1000]')
    if not 200 <= args.plot_ms <= 5000:
        ap.error('--plot-ms must be in [200, 5000]')
    if not 10 <= args.window_s <= 600:
        ap.error('--window-s must be in [10, 600]')
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.layout == '3page':
        import bench_dashboard3                # the three-page layout; the default two-page path is unchanged
        return bench_dashboard3.run(args)
    backfill = None if args.from_start else 4_000_000
    live = (bl.BenchLive(run_dir=args.run, backfill_bytes=backfill) if args.run
            else bl.BenchLive(root=args.root or bl.DEFAULT_ROOT, backfill_bytes=backfill))
    validation = bv.ValidationAccumulator(config_fn=lambda: live.config)
    live.add_listener(validation)             # one reader feeds Page 1, Page 2 and every window
    source = LiveSource(live, period_s=min(0.1, args.refresh_ms / 1000.0), validation=validation)
    app = DashboardApp(source, args.refresh_ms, args.plot_ms, args.window_s, args.geometry,
                       window_pages=(MathPage,) if args.page2_window else (), window_geometry=args.geometry2)
    try:
        app.run()
    finally:
        source.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
