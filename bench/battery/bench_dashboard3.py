"""APS380 battery-bench dashboard, three-page layout (read-only). Selected with --layout 3page.

    python -B bench/battery/bench_dashboard.py --layout 3page                     # newest run
    python -B bench/battery/bench_dashboard.py --layout 3page --run <run folder> --from-start
    python -B bench/battery/bench_dashboard.py --layout 3page --geometry 1920x1080+0+0

Pages:
  1  Main                      large SOC / propulsion / speed / temperature / pedals / drive state, simulated
                               pack vs physical cell, propulsion and power graphs, short status and one warning
  2  Modeling & Estimation     CC-SOC, initial SOC, OCV CHECK (shown only when qualified or approximate), SOC
                               history, SOP constraints (binding limit vs the model's reason), cell voltage vs
                               V_min and model OCV, SOP and propulsion trends, the implemented equations
  3  Bench & Electrical        current chain (TORCS -> gain -> clamp -> e-load -> slew -> measured), tracking
                               graphs and metrics, ESP32 sensing, KCL, offsets, setpoint vs readback, sources

Like the two-page layout it only reads the run logs through bench_live.py (one reader, shared with the
bench_validation metrics) and sends nothing anywhere; closing it has no effect on the bench. All numbers
come from bench_live / bench_validation and from the run's config.json; this module adds display rules
only (magnitude + direction words, run mode, binding constraint, OCV display). Sign conventions of the
data are unchanged: cell current/power positive = charging, pack power/current positive = discharging.

Run mode: REPLAY when the run folder holds REPLAY.json (written by replay_run.py into its copy), MOCK
BENCH for --device mock runs, HARDWARE otherwise. In REPLAY, LIVE is shown as PLAYBACK and measured
values as MEASURED (RECORDED).
"""
import json
import re
import time
from pathlib import Path

import bench_dashboard as bd
import bench_live as bl
import bench_validation as bv

THEME = dict(bd.THEME)
THEME.update({
    'pack': '#9887ef', 'cell': '#e76624', 'card_pack': '#c4bbf7', 'card_cell': '#f3a57c',
    'drive_bg': '#132538', 'drive_ink': '#8cc0f7', 'regen_bg': '#0f2b25', 'regen_ink': '#5fe0c3',
    'coast_bg': '#222222', 'coast_ink': '#cfcfcf',
    'alert_bg': '#3a2c08', 'alert_critical_bg': '#3d1414', 'alert_replay_bg': '#2a1f3a',
    'hardware_bg': '#1f3550', 'hardware_ink': '#cfe3fb', 'mock_bg': '#3a2c08', 'mock_ink': '#fbd27a',
    'replay_bg': '#3b2350', 'replay_ink': '#e7d3fb', 'eq_bg': '#111111', 'track': '#2a2a2a',
    'request': '#d9d9d9', 'vmin': '#dc3c3d', 'model': '#8a8a8a', 'sop': '#d28e05',
})
REPLAY_MARKER = 'REPLAY.json'
BASE_W, BASE_H = 1600, 900
STATE_INK = {'live': THEME['ink'], 'stale': THEME['dim'], 'ended': THEME['ink2'], 'na': THEME['dim'],
             'waiting': THEME['dim']}
SEVERITY = {'critical': 3, 'serious': 2, 'warning': 1}


# ------------------------------------------------------------------------------------------ display model

def run_mode(snap):
    """REPLAY (marker in the run folder) / MOCK (device mock) / HARDWARE / UNKNOWN (no config yet)."""
    folder = snap['run'].get('folder')
    marker = None
    if folder:
        path = Path(folder) / REPLAY_MARKER
        if path.is_file():
            try:
                marker = json.loads(path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                marker = {}
            if not isinstance(marker, dict):
                marker = {}
    if marker is not None:
        source = marker.get('source_run') or 'unknown run'
        return {'mode': 'REPLAY', 'text': 'REPLAY · RECORDED', 'source_run': source,
                'detail': f'recorded run {source} replayed on this PC; not live hardware',
                'recorded_start': marker.get('source_started_wall_time')}
    device = snap['run'].get('device')
    if device == 'mock':
        return {'mode': 'MOCK', 'text': 'MOCK BENCH', 'detail': 'MockBench stand-in: no instrument values'}
    if device:
        return {'mode': 'HARDWARE', 'text': 'HARDWARE', 'detail': 'ESP32 / BK8500 bench'}
    return {'mode': 'UNKNOWN', 'text': 'NO RUN CONFIG', 'detail': 'run mode unknown until config.json is read'}


def data_chip(snap, mode):
    """The DATA chip (update state), kept apart from the run mode. In REPLAY, LIVE reads PLAYBACK."""
    chip = dict(bd.MainPageModel.header(snap)['chip'])
    if mode['mode'] == 'REPLAY':
        status = snap['health']['status']
        if status == 'LIVE' and chip['text'] == 'LIVE':
            chip.update(role='neutral', icon='▶', text='PLAYBACK', detail='recorded data arriving in real time')
        elif status == 'STALE':
            chip.update(role='neutral', text='PAUSED', detail='no new recorded data')
    return chip


def recorded(kind, mode):
    """Kind label in a replay: a recorded measurement is never shown as a live one."""
    if mode['mode'] == 'REPLAY' and kind in ('MEASURED', 'MOCK'):
        return kind + ' (RECORDED)'
    return kind


def short_state(v):
    """One short line for a tile below its big number ('' while live)."""
    if v['state'] == 'live':
        return ''
    if v['state'] == 'na':
        return v['detail'].split(' (')[0]               # e.g. 'no TORCS telemetry', without the long reason
    return 'LAST VALUE' if v['state'] == 'ended' else v['detail'].split(' · ')[0]


def directed(r, positive_is_discharge, threshold, fmt, scale, unit, status):
    """Magnitude plus a direction word (CHARGING / DISCHARGING / IDLE). Display only; data signs unchanged."""
    r = r or {}
    v = bd.value_view(r, fmt, scale, unit, status)
    value = r.get('value')
    word = bd.MainPageModel.direction_word(value, positive_is_discharge, threshold)
    if v['state'] != 'na' and bl._finite(value):
        v['text'] = format(abs(value) * scale, fmt)
    v['direction'] = word.upper() if word else ''
    return v


def fraction_of(r):
    value = (r or {}).get('value')
    return max(0.0, min(1.0, value)) if bl._finite(value) else None


def config_params(cfg):
    """SOP parameters, assumed SOP temperature and OCV CHECK policy recorded in the run's config.json."""
    cfg = cfg or {}
    fb = cfg.get('feedback') or {}
    return {'sop': fb.get('sop_parameters') or {}, 'policy': fb.get('policy') or {},
            'ocv_policy': cfg.get('ocv_check_policy') or {}, 'limits': cfg.get('limits') or {},
            'demand_gain': cfg.get('demand_gain')}


class SocEventCounter:
    """bench_live listener: SOC observer events in the control log (re-anchors, clamping, missing samples)."""

    def __init__(self):
        self.on_reset('run')

    def on_reset(self, reason):
        if reason in ('run', 'control'):
            self.reanchors = {'gap': 0, 'reboot': 0, 'other': 0}
            self.clamp_episodes = 0
            self.missing_episodes = 0

    def on_control(self, record):
        name = record.get('event')
        if name == 'SOC_REANCHOR':
            kind = record.get('kind')
            self.reanchors[kind if kind in ('gap', 'reboot') else 'other'] += 1
        elif name == 'SOC_CLAMPED':
            self.clamp_episodes += 1
        elif name == 'SOC_SAMPLE_MISSING':
            self.missing_episodes += 1

    def on_telemetry(self, row):
        pass

    def summary(self):
        return {'reanchors': dict(self.reanchors), 'clamp_episodes': self.clamp_episodes,
                'missing_episodes': self.missing_episodes}


class RunTrends:
    """bench_live listener: whole-run trends for the Page 1 bottom graphs, one point per STEP_S.

    cell SOC (the logged measured_soc: Coulomb count, the Unified SOC when enabled), ESP32 cell temperature (valid
    RTD readings) or the injected MOCK temperature, and the first moment the SOP limited propulsion (limiter ACTIVE
    and requested fraction below the analysis threshold), taken from the logged telemetry, never inferred from SOC.
    The run start is the bench RUNNING event; without it (the reader skipped the start) the first value read.
    """
    STEP_S = 1.0

    def __init__(self):
        self.on_reset('run')

    def on_reset(self, reason):
        if reason in ('run', 'control'):
            self.run_start = None
        if reason in ('run', 'telemetry'):
            self.soc, self.injected, self.sop_onset = [], [], None
            self._last_soc = self._last_inj = None
        if reason in ('run', 'esp32'):
            self.temp, self._last_temp = [], None

    def on_control(self, record):
        if record.get('event') == 'RUNNING' and self.run_start is None and bl._finite(record.get('host_s')):
            self.run_start = record['host_s']

    def on_telemetry(self, row):
        host = row.get('received_qpc_s')
        if not bl._finite(host):
            return
        soc = row.get('measured_soc')
        if bl._finite(soc) and (self._last_soc is None or host - self._last_soc >= self.STEP_S):
            self.soc.append((host, 100.0 * soc))
            self._last_soc = host
        inj = row.get('sop_temperature_input_C')
        if bl._finite(inj) and (self._last_inj is None or host - self._last_inj >= self.STEP_S):
            self.injected.append((host, inj))
            self._last_inj = host
        requested = row.get('vehicle_limit_requested_fraction')
        if (self.sop_onset is None and row.get('vehicle_limit_state') == 'ACTIVE' and bl._finite(requested)
                and requested < bl.ANALYSIS_SETTINGS['limited_fraction']):
            self.sop_onset = (host, 100.0 * soc if bl._finite(soc) else None, requested)

    def on_esp32(self, row):
        host = row.get('host_s')
        if bl._finite(host) and bl.temperature_valid(row) and (
                self._last_temp is None or host - self._last_temp >= self.STEP_S):
            self.temp.append((host, row['temp_C']))
            self._last_temp = host

    def snapshot(self):
        firsts = [s[0][0] for s in (self.soc, self.temp, self.injected) if s]
        start = self.run_start if self.run_start is not None else (min(firsts) if firsts else None)
        return {'start': start, 'from_running': self.run_start is not None, 'soc': list(self.soc),
                'temp': list(self.temp), 'injected': list(self.injected), 'sop_onset': self.sop_onset}


def torcs_status(snap):
    stream = snap['health']['streams']['telemetry']
    if stream['last_host_s'] is None:
        return bd.status_chip('neutral', 'TORCS', 'NO TELEMETRY', 'manual demand, not started, or not received yet')
    if stream['stale']:
        live = snap['health']['status'] == 'LIVE'
        return bd.status_chip('critical' if live else 'neutral', 'TORCS', 'NO FRESH DATA',
                              f"last sample {bd.age_text(stream['age_s'])} old")
    lim = bd.MainPageModel.limiter_status(snap)
    if lim['role'] not in ('good', 'neutral'):
        return dict(lim, title='TORCS')
    return bd.status_chip('good', 'TORCS', 'OK', 'telemetry arriving')


def alert_of(chips, mode):
    """The one warning line on Page 1: the most severe chip, else the replay notice, else none."""
    worst = max(chips, key=lambda c: SEVERITY.get(c['role'], 0))
    if SEVERITY.get(worst['role'], 0):
        return {'role': worst['role'], 'title': 'WARNING' if worst['role'] == 'warning' else 'ALERT',
                'text': f"{worst['title']}: {worst['text']}", 'detail': worst['detail']}
    if mode['mode'] == 'REPLAY':
        return {'role': 'replay', 'title': 'REPLAY', 'text': 'Recorded run, not live hardware',
                'detail': mode['detail']}
    return {'role': 'none', 'title': '', 'text': 'No active warnings', 'detail': ''}


def unified_view(snap, scaling=None, mode=None):
    """Whether TORCS uses the measured cell SOC as its battery state, and how well its echo matches.

    'recorded' (a replay) and 'mock' (a MockBench cell) say what the unified state was demonstrated with, so a
    replay or a mock run never reads like a live check on the real cell."""
    unified = bool(snap['run'].get('unified_soc') or (scaling or {}).get('unified_soc'))
    veh = snap['vehicle']
    source = (veh.get('battery_state_source') or {}).get('value')
    echo_r = veh.get('battery_soc_torcs') or {}
    echo, cc = echo_r.get('value'), snap['soc']['cc_soc'].get('value')
    diff = (echo - cc) * 100 if bl._finite(echo) and bl._finite(cc) else None
    if source == 'cell' and bl._finite(echo):
        state, text = 'UNIFIED', 'TORCS battery = measured cell SOC'
    elif unified:
        state, text = 'WAITING', 'unified SOC requested; no cell SOC echoed by TORCS yet'
    else:
        state, text = 'INDEPENDENT', 'TORCS battery = independent 50 kWh pack model'
    recorded_run = (mode or {}).get('mode') == 'REPLAY'
    mock = snap['run'].get('device') == 'mock'
    tags = [t for t, on in (('recorded', recorded_run), ('MOCK cell', mock)) if on]
    return {'unified': unified, 'state': state, 'text': text, 'echo': echo, 'diff_pp': diff,
            'echo_stale': bool(echo_r.get('stale')), 'recorded': recorded_run, 'mock': mock,
            'qualifier': ', '.join(tags)}


def scaling_line(snap, scaling):
    """The live pack-to-cell scaling: Tesla pack kW x k_eff -> cell W -> requested current (display)."""
    if not scaling:
        return {'text': 'scaled to one cell (scaling not recorded)', 'ratio': None}
    pack = (snap['vehicle'].get('pack_power_kW') or {}).get('value')
    head = f"r {scaling['ratio']:.3g} · k_eff {scaling['k_eff']:.3g} W/W · 1 cell = {scaling['virtual_pack_Wh'] / 1000:.0f} kWh"
    if not bl._finite(pack):
        return {'text': head, 'ratio': scaling['ratio']}
    k = scaling.get('k_charge', scaling['k_eff']) if pack < 0 else scaling['k_eff']   # regen may use r_chg
    cell_W = -pack * 1000 * k                                      # charging positive
    return {'text': f"Tesla {pack:+.1f} kW × k_eff → cell {cell_W:+.2f} W → {cell_W / scaling['nominal_V']:+.2f} A   ({head})",
            'ratio': scaling['ratio'], 'cell_W': cell_W}


class Page1Model:
    """Page 1 (Main) content from a snapshot: big numbers, pack vs cell, short status."""

    @classmethod
    def build(cls, snap, ctx):
        status = snap['health']['status']
        mode = ctx['mode']
        uni = unified_view(snap, ctx.get('scaling'), mode)
        cell_kind = recorded(bd.KIND_LABELS.get(snap['cell']['voltage_V'].get('kind'), 'NOT AVAILABLE'), mode)
        tiles = {}
        soc = bd.value_view(snap['soc']['cc_soc'], '.1f', 100.0, '%', status)
        if uni['unified']:
            sub = {'UNIFIED': 'TORCS used it' if uni['recorded'] else 'TORCS uses this SOC',
                   'WAITING': 'TORCS echo: waiting'}.get(uni['state'], '')
            if uni['qualifier']:
                sub += f" ({uni['qualifier']})"
            tiles['soc'] = dict(soc, title='BATTERY SOC (CELL CC)', bar=fraction_of(snap['soc']['cc_soc']),
                                sub=short_state(soc) or sub)
        else:
            tiles['soc'] = dict(soc, title='CELL SOC (CC ESTIMATE)', bar=fraction_of(snap['soc']['cc_soc']),
                                sub=short_state(soc) or 'ESTIMATE')
        prop = bd.value_view(snap['propulsion']['applied_fraction'], '.0f', 100.0, '%', status)
        applied = snap['propulsion']['applied_fraction'].get('value')
        if prop['state'] != 'na' and bl._finite(applied):
            prop['text'] = propulsion_pct(applied)          # 99.8 % is not rounded up to 100 %
        sop = bd.value_view(snap['sop']['max_discharge_W'], '.1f', 1.0, 'W', status)
        tiles['propulsion'] = dict(prop, title='AVAILABLE PROPULSION',
                                   bar=fraction_of(snap['propulsion']['applied_fraction']),
                                   sub=short_state(prop) or (f"SOP {sop['text']} W (cell)" if sop['state'] != 'na'
                                                            else 'SOP NOT AVAILABLE'))
        speed = bd.value_view(snap['vehicle']['speed_kmh'], '.0f', 1.0, 'km/h', status)
        direction = snap['vehicle']['direction_inferred'].get('value')
        tiles['speed'] = dict(speed, title='SPEED', sub=short_state(speed) or (
            f'{direction} (INFERRED)' if direction else 'direction not inferred'))
        temp = bd.value_view(snap['cell']['temperature_C'], '.1f', 1.0, '°C', status)
        tiles['temperature'] = dict(temp, title='CELL TEMPERATURE',
                                    sub=short_state(temp) if temp['state'] != 'na' else 'no sensor in this run')
        cand = snap['sop'].get('temperature_candidate')
        if temp['state'] == 'na' and cand and not cand.get('measured'):
            injected = bd.value_view(cand['input_C'], '.1f', 1.0, '°C', status)
            tiles['temperature'] = dict(injected, title='CELL TEMP · INJECTED (MOCK)',
                                        sub=(short_state(injected) or 'simulation input, not measured')
                                        if injected['state'] != 'na' else
                                        str(cand['status'].get('value') or 'no injected temperature'))
        throttle = bd.value_view(snap['vehicle']['throttle'], '.0f', 100.0, '%', status)
        brake = bd.value_view(snap['vehicle']['brake'], '.0f', 100.0, '%', status)
        tiles['pedals'] = {'title': 'PEDALS', 'throttle': dict(throttle, bar=fraction_of(snap['vehicle']['throttle'])),
                           'brake': dict(brake, bar=fraction_of(snap['vehicle']['brake']))}
        tiles['drive'] = cls.drive(snap, status)
        cards = cls.cards(snap, status, cell_kind, uni)
        chips = [bd.MainPageModel.esp32_status(snap), torcs_status(snap), bd.MainPageModel.bench_status(snap, status),
                 minor_propulsion_chip(bd.MainPageModel.propulsion_status(snap), snap)]
        scope = bd.MathPageModel.scope(snap)
        return {'status': status, 'tiles': tiles, 'cards': cards, 'chips': chips + [scope],
                'alert': alert_of(chips, mode), 'unified': uni, 'scaling': scaling_line(snap, ctx.get('scaling')),
                'limit': sop_limit_view(snap, config_params(ctx.get('config'))['sop'])}

    @staticmethod
    def drive(snap, status):
        v = snap['vehicle']
        state = v.get('drive_state') or {}
        value = state.get('value')
        if value is None:
            return {'title': 'DRIVE STATE', 'text': bl.NOT_AVAILABLE, 'kind': 'COAST', 'sub': 'no TORCS telemetry',
                    'state': 'na'}
        if state.get('stale'):
            return {'title': 'DRIVE STATE', 'text': value, 'kind': 'COAST', 'state': 'stale',
                    'sub': 'LAST VALUE' if status == 'ENDED' else 'STALE'}
        if value == 'REGEN':
            sub = (v.get('regen_source') or {}).get('value') or 'UNKNOWN'
        elif value == 'DRIVE':
            sub = 'power from the pack'
        else:
            sub = 'no traction power'
        return {'title': 'DRIVE STATE', 'text': value, 'kind': value, 'sub': sub, 'state': 'live'}

    @staticmethod
    def cards(snap, status, cell_kind, uni=None):
        veh, cell = snap['vehicle'], snap['cell']
        uni = uni or {'unified': False, 'state': 'INDEPENDENT'}
        # Unified: the SOC TORCS reports it used (the cell); otherwise the independent pack model's SOC.
        soc_r = veh.get('battery_soc_torcs') if uni['unified'] else veh['pack_soc_simulated']
        pack = {'power': directed(veh['pack_power_kW'], True, 0.05, '.1f', 1.0, 'kW', status),
                'current': directed(veh['pack_current_A'], True, 0.15, '.0f', 1.0, 'A', status),
                'soc': bd.value_view(soc_r or {}, '.1f', 100.0, '%', status)}
        cur = snap['currents']
        req = bd.value_view(cur.get('requested_A') or {}, '+.2f', 1.0, 'A', status)
        app = bd.value_view(cur.get('applied_A') or {}, '+.2f', 1.0, 'A', status)
        meas = bd.value_view(cell['current_A'], '+.2f', 1.0, 'A', status)
        currents = '   '.join(f"{name} {v['text']} A" if v['state'] != 'na' else f'{name} —'
                               for name, v in (('requested', req), ('setpoint', app), ('measured', meas)))
        cel = {'power': directed(cell['power_W'], False, 0.08, '.2f', 1.0, 'W', status),
               'current': directed(cell['current_A'], False, 0.02, '.2f', 1.0, 'A', status),
               'voltage': bd.value_view(cell['voltage_V'], '.3f', 1.0, 'V', status)}
        e = snap.get('energy') or {}

        def wh(key, fmt):
            v = bd.value_view(e.get(key) or {}, fmt, 1.0, 'Wh', status)
            return bl.NOT_AVAILABLE if v['state'] == 'na' else f"{v['text']} Wh"
        pack_energy = f"run energy: regen {wh('pack_regen_Wh', '.1f')} · discharge {wh('pack_discharge_Wh', '.1f')}"
        cell_energy = f"run energy: charge {wh('cell_charge_Wh', '.3f')} · discharge {wh('cell_discharge_Wh', '.3f')}"
        pack_kind = 'SIMULATED · SOC = CELL' if uni['unified'] else 'SIMULATED · SOC = PACK MODEL'
        return {'pack': dict(pack, direction=pack['power']['direction'] or pack['current']['direction'],
                             kind=pack_kind, energy=pack_energy),
                'cell': dict(cel, direction=cel['current']['direction'] or cel['power']['direction'],
                             kind=cell_kind, energy=cell_energy, currents=currents)}


def binding_constraint(sop, params=None):
    """Which of min(I_max, I_V, I_SOC) gives the SOP current, from the logged currents (cell_sop.py).

    The model's own sop_reason is kept separately: it names VOLTAGE_FLOOR / SOC_RESERVE only when that
    constraint is 0 A, and CONSTRAINED_RINT_ESTIMATE otherwise. This is the display's argmin.
    """
    def val(key):
        v = (sop.get(key) or {}).get('value')
        return v if bl._finite(v) else None
    allowed, iv, isoc = val('max_discharge_A'), val('voltage_constraint_A'), val('soc_budget_constraint_A')
    imax = (params or {}).get('maximum_discharge_A')
    imax = imax if bl._finite(imax) else None
    reason = (sop.get('reason') or {}).get('value')
    bars = [('I_max', 'I_max (config)', imax), ('I_V', 'I_V voltage floor', iv), ('I_SOC', 'I_SOC reserve budget', isoc)]
    if allowed is None:
        return {'binding': None, 'label': bl.NOT_AVAILABLE, 'allowed': None, 'bars': bars, 'inferred_imax': False}
    tol = 1e-6 + 1e-6 * abs(allowed)
    inferred = False
    if isinstance(reason, str) and reason.startswith('TEMPERATURE'):
        binding = 'TEMPERATURE'
    elif iv is not None and abs(allowed - iv) <= tol:
        binding = 'VOLTAGE_FLOOR'
    elif isoc is not None and abs(allowed - isoc) <= tol:
        binding = 'SOC_RESERVE'
    elif imax is not None and abs(allowed - imax) <= tol:
        binding = 'MAX_DISCHARGE'
    elif iv is not None and isoc is not None and allowed < min(iv, isoc) - tol:
        binding, inferred = 'MAX_DISCHARGE', True          # neither I_V nor I_SOC: it is the I_max ceiling
    else:
        binding = 'UNKNOWN'
    if inferred and imax is None:
        bars[0] = ('I_max', 'I_max (= SOP current)', allowed)
    label = {'VOLTAGE_FLOOR': 'VOLTAGE FLOOR', 'SOC_RESERVE': 'SOC RESERVE', 'MAX_DISCHARGE': 'MAX DISCHARGE',
             'TEMPERATURE': 'TEMPERATURE GATE (0 A)', 'UNKNOWN': 'UNKNOWN'}[binding]
    return {'binding': binding, 'label': label, 'allowed': allowed, 'bars': bars, 'inferred_imax': inferred}


LIMIT_TITLES = {
    'NONE': 'NO LIMITATION', 'DISCHARGE_VOLTAGE': 'DISCHARGE VOLTAGE LIMITED', 'CURRENT': 'CURRENT LIMITED',
    'POWER': 'SOP POWER LIMITED', 'TEMPERATURE': 'TEMPERATURE LIMITED', 'SOC_RESERVE': 'SOC RESERVE LIMITED',
    'CHARGE': 'CHARGE VOLTAGE / HIGH-SOC REGEN LIMITED', 'MULTIPLE': 'MULTIPLE LIMITS ACTIVE',
    'UNAVAILABLE': 'FAULT / SOP UNAVAILABLE', 'UNKNOWN': 'LIMITED (CAUSE NOT IDENTIFIED)'}
LIMIT_SHORT = {'DISCHARGE_VOLTAGE': 'discharge voltage', 'CURRENT': 'current ceiling', 'POWER': 'SOP power',
               'TEMPERATURE': 'temperature', 'SOC_RESERVE': 'SOC reserve', 'CHARGE': 'regen (charge voltage)',
               'UNKNOWN': 'other'}
LIMIT_ROLE = {'NONE': 'good', 'DISCHARGE_VOLTAGE': 'warning', 'CURRENT': 'warning', 'POWER': 'warning',
              'TEMPERATURE': 'serious', 'SOC_RESERVE': 'warning', 'CHARGE': 'warning', 'MULTIPLE': 'serious',
              'UNAVAILABLE': 'critical', 'UNKNOWN': 'warning'}
# Display only: a propulsion (or regen) reduction below this is shown as MINOR, not as a warning. The SOP and the
# limiter are unchanged; the analysis threshold (limited_fraction 0.999) still decides what counts as limited.
MINOR_REDUCTION = 0.01
# Page 1 propulsion graph: shading opacity by reduction (1 - applied fraction), display only.
LIMIT_SHADE_LEVELS = ((0.0, 0.01, 0.05), (0.01, 0.05, 0.12), (0.05, 0.20, 0.22), (0.20, 1.01, 0.34))
TEMPERATURE_SOP_ZERO = 'TEMPERATURE_OUTSIDE_OPERATING_RANGE'


def propulsion_limit_kind(row, cut=None):
    """Display only: why one telemetry row's propulsion is below 1, for the Page 1 shading.

    'SOP'   genuine SOP derating: limiter ACTIVE, SOP model valid (or not logged, older runs) and the SOP asked < cut;
            also the Mock temperature SOP outside its range, which deliberately sets the SOP to 0.
    'FAULT' limiter fault latch (FAULT_*): propulsion cut by the limiter state, RESET POWER required.
    None    full propulsion, start-up (WAITING / OFF) or SOP not valid yet (e.g. bench safe hold before the run).
    The logged fractions are only read; nothing here changes the limiter or the SOP.
    """
    cut = bl.ANALYSIS_SETTINGS['limited_fraction'] if cut is None else cut
    applied = row.get('vehicle_limit_applied_fraction')
    if not bl._finite(applied) or applied >= cut:
        return None
    state = row.get('vehicle_limit_state')
    if isinstance(state, str) and state.startswith('FAULT'):
        return 'FAULT'
    requested = row.get('vehicle_limit_requested_fraction')
    if state != 'ACTIVE' or not bl._finite(requested) or requested >= cut:
        return None
    valid = row.get('sop_model_valid')
    if valid is False or valid == 0:
        return 'SOP' if row.get('sop_temperature_status') == TEMPERATURE_SOP_ZERO else None
    return 'SOP'


def propulsion_pct(fraction):
    """Percent text for a propulsion fraction: one decimal between 95 and 99.95 %, so 99.8 % is not shown as 100."""
    pct = 100.0 * fraction
    return f'{pct:.1f}' if 95.0 <= pct < 99.95 else f'{pct:.0f}'


def sop_limit_view(snap, params=None, cut=None):
    """Page 1 'SOP limiting reason': which constraint the live SOP / limiter actually applies right now.

    Only logged controller/model state is used (limiter state, requested fractions, the SOP currents, the SOP
    current basis and the reason/binding fields); nothing is inferred from SOC.
      - Nominal current basis (6A/10A): the SOP current is what full pedal requests, so the binding current
        constraint (voltage floor, measured-voltage guard, current ceiling, SOC reserve) is the cause.
      - Terminal-voltage basis (the original 5A path, also runs that did not log the basis): the limit is the SOP
        POWER = allowed current x predicted terminal voltage, compared with the demand power. It is reported as
        SOP POWER LIMITED with the binding current constraint and the predicted terminal voltage, because the
        current request itself stays below that current.
    Temperature is reported as limiting only when the temperature SOP model is active and really lowered the
    allowed current. A reduction below MINOR_REDUCTION is marked MINOR (neutral colour).
    """
    cut = bl.ANALYSIS_SETTINGS['limited_fraction'] if cut is None else cut
    sop, prop, cell = snap['sop'], snap['propulsion'], snap['cell']

    def num(r):
        v = (r or {}).get('value')
        return v if bl._finite(v) else None

    def word(r):
        v = (r or {}).get('value')
        return v if isinstance(v, str) and v else None

    cand = sop.get('temperature_candidate')
    temp_status = word((cand or {}).get('status'))
    k = num((cand or {}).get('k'))
    if cand:
        t_in = num(cand.get('input_C'))
        derate = num(cand.get('derate'))
        temp_line = ('Temperature SOP' + (' (RTD): ' if cand.get('measured') else ' (MOCK injected): ') +
                     (f'{t_in:.1f} °C' if t_in is not None else (temp_status or 'no input')) +
                     (f' · R×{k:.2f}' if k is not None else '') +
                     (' (held)' if (cand.get('k_held') or {}).get('value') is True else '') +
                     (f' · current ×{derate:.2f}' if derate is not None else ''))
    elif sop.get('temperature_shadow'):
        temp_line = shadow_line(sop['temperature_shadow'])
    else:
        rtd = num(cell.get('temperature_C'))
        temp_line = (f'Temperature {rtd:.1f} °C (RTD, uncalibrated): monitoring only, not used by the SOP'
                     if rtd is not None else 'Temperature: no reading · not used by the SOP')

    stale = bool((prop.get('limiter_state') or {}).get('stale'))

    def out(kind, detail, items=(), minor=False):
        return {'kind': kind, 'title': LIMIT_TITLES[kind] + (' · MINOR' if minor else ''), 'minor': minor,
                'role': 'neutral' if minor else LIMIT_ROLE[kind], 'stale': stale,
                'detail': detail + (' (last value)' if stale else ''), 'items': list(items), 'temperature': temp_line}

    state = word(prop.get('limiter_state'))
    if state is None:
        return out('UNAVAILABLE', 'no SOP feedback in this run (feedback off or not started)')
    if state != 'ACTIVE':
        hint = ' — RESET POWER required' if state.startswith('FAULT') else ''
        return out('UNAVAILABLE', f'propulsion limiter {state}{hint}')
    reason = word(sop.get('reason')) or ''
    if (sop.get('model_valid') or {}).get('value') is False:
        if cand and temp_status == TEMPERATURE_SOP_ZERO:
            return out('TEMPERATURE', f"temperature outside {cand.get('operating_range_C') or 'the operating range'}"
                                      ' °C: no discharge (SOP 0)')
        return out('UNAVAILABLE', reason[:90] or 'SOP model invalid')

    items, minors = [], []
    requested = num(prop.get('requested_fraction'))
    allowed, iv, isoc = num(sop.get('max_discharge_A')), num(sop.get('voltage_constraint_A')), \
        num(sop.get('soc_budget_constraint_A'))
    watts = num(sop.get('max_discharge_W'))
    guard = num(sop.get('measured_guard_A'))
    basis = word(sop.get('current_basis')) or 'terminal'
    imax = (params or {}).get('maximum_discharge_A')
    imax = imax if bl._finite(imax) else None
    if requested is not None and requested < cut and allowed is not None:
        tol = 1e-6 + 1e-6 * abs(allowed)
        pct = f'{propulsion_pct(requested)} % propulsion'
        if reason == 'MEASURED_VOLTAGE_GUARD' or (guard is not None and abs(guard - allowed) <= tol):
            kind, constraint = 'DISCHARGE_VOLTAGE', 'measured-voltage guard'
        elif cand and reason == 'TEMPERATURE_DERATING':
            t_in, derate = num(cand.get('input_C')), num(cand.get('derate'))
            side = 'cold' if t_in is not None and t_in < 25.0 else 'hot'
            kind, constraint = 'TEMPERATURE', (f'{side} derating ×{derate:.2f} at {t_in:.1f} °C'
                                               if None not in (t_in, derate) else 'temperature derating')
        elif iv is not None and abs(iv - allowed) <= tol:
            temp_cut = bool(cand) and temp_status == 'VALID' and k is not None and k > 1.0 + 1e-9
            kind, constraint = (('TEMPERATURE', f'R(T) ×{k:.2f} voltage floor') if temp_cut else
                                ('DISCHARGE_VOLTAGE', 'voltage floor (model)'))
        elif isoc is not None and abs(isoc - allowed) <= tol:
            kind, constraint = 'SOC_RESERVE', 'SOC reserve budget'
        elif (imax is not None and abs(imax - allowed) <= tol) or (
                iv is not None and isoc is not None and allowed < min(iv, isoc) - tol):
            kind, constraint = 'CURRENT', 'current ceiling'
        else:
            kind, constraint = 'UNKNOWN', 'SOP'
        if basis != 'nominal' and kind != 'TEMPERATURE' and constraint != 'measured-voltage guard':
            volts = watts / allowed if watts is not None and allowed > 0 else None
            detail = (f'{watts:.1f} W = {allowed:.2f} A × {volts:.2f} V · {constraint} · {pct}'
                      if volts is not None else f'{constraint} {allowed:.2f} A, terminal-voltage power basis · {pct}')
            kind = 'POWER'
        else:
            detail = f'{constraint} {allowed:.2f} A · {pct}'
        items.append((kind, detail))
        minors.append(1.0 - requested < MINOR_REDUCTION)
    charge = sop.get('charge') or {}
    c_req, c_bind = num(charge.get('requested_fraction')), word(charge.get('binding'))
    if c_req is not None and c_req < cut and c_bind in ('VOLTAGE_CEILING', 'MEASURED_VOLTAGE_GUARD', 'SOC_CEILING'):
        c_max = num(charge.get('max_charge_A'))
        items.append(('CHARGE', f"regen capped {propulsion_pct(c_req)} % (charge ≤ {c_max:.2f} A, "
                                f"{c_bind.replace('_', ' ').lower()})" if c_max is not None else
                                f'regen capped {propulsion_pct(c_req)} %'))
        minors.append(1.0 - c_req < MINOR_REDUCTION)
    if not items:
        free = f'SOP {allowed:.2f} A available' if allowed is not None else 'SOP current not reported'
        return out('NONE', free + ' · full propulsion')
    if len(items) == 1:
        return out(items[0][0], items[0][1], items, minor=minors[0])
    return out('MULTIPLE', ' + '.join(LIMIT_SHORT[k] for k, _ in items), items, minor=all(minors))


def minor_propulsion_chip(chip, snap):
    """Display only: an SOP trim below MINOR_REDUCTION is not a warning (the banner then shows no warning); a real
    SOP limit keeps its warning, with the percent written as on the tile and the SOP LIMIT panel."""
    applied = (snap['propulsion'].get('applied_fraction') or {}).get('value')
    if chip.get('text') != 'LIMITED BY SOP' or not bl._finite(applied):
        return chip
    if 1.0 - applied < MINOR_REDUCTION:
        return bd.status_chip('good', 'PROPULSION', 'MINOR SOP TRIM',
                              f'{propulsion_pct(applied)} % available (reduction below 1 %)')
    return bd.status_chip('warning', 'PROPULSION', 'LIMITED BY SOP',
                          f'{propulsion_pct(applied)} % available - battery SOP estimate below the demand')


def _cfg_value(value, fmt, unit=''):
    return bl.NOT_AVAILABLE if not bl._finite(value) else f'{value:{fmt}}{(" " + unit) if unit else ""}'


class Page2Model:
    """Page 2 (Modeling & Estimation) content."""

    @classmethod
    def build(cls, snap, val, ctx):
        status = snap['health']['status']
        val = val or {}
        mode, params = ctx['mode'], config_params(ctx.get('config'))
        sopp = params['sop']
        cc = bd.value_view(snap['soc']['cc_soc'], '.1f', 100.0, '%', status)
        init_r = snap['soc']['initial_soc']
        init = bd.value_view(init_r, '.1f', 100.0, '%', status if init_r.get('value') is None else 'LIVE')
        init['method'] = (init_r.get('note') or '').replace('method ', '') if init_r.get('value') is not None \
            else 'not recorded'
        ocv = bd.ocv_display(snap['soc'].get('last_ocv_check'))
        ocv['role'] = {'QUALIFIED': 'good', 'APPROXIMATE': 'warning'}.get(ocv['qualification'], 'neutral')
        events = ctx.get('soc_events') or {}
        rea = events.get('reanchors') or {}
        scaling = ctx.get('scaling')
        uni = unified_view(snap, scaling, mode)
        table = [bd.metric_row('Capacity Q', _cfg_value(sopp.get('capacity_Ah'), 'g', 'Ah'), 'CONFIG'),
                 bd.metric_row('TORCS battery state', {'UNIFIED': 'cell SOC (unified)', 'WAITING': 'waiting for echo',
                                                       'INDEPENDENT': 'pack model'}[uni['state']]
                               + (f" · {uni['qualifier']}" if uni['qualifier'] and uni['state'] != 'INDEPENDENT' else ''),
                               'LOGGED'),
                 bd.metric_row('TORCS echo − cell CC-SOC', f"{uni['diff_pp']:+.2f} %p" if uni['diff_pp'] is not None
                               else bl.NOT_AVAILABLE, 'COMPUTED',
                               detail='TORCS reports the SOC it used; the bench sends the observer SOC every packet'),
                 cls.soc_consistency_row(snap, scaling),
                 bd.metric_row('SOC re-anchors (gap / reboot)', f"{rea.get('gap', 0)} / {rea.get('reboot', 0)}"
                               if events else bl.NOT_AVAILABLE, 'LOGGED'),
                 bd.metric_row('SOC clamped at 0 / 100 %', f"{events.get('clamp_episodes', 0)} episode(s)"
                               if events else bl.NOT_AVAILABLE, 'LOGGED')]
        lim = val.get('limits') or {}
        p = snap['propulsion']
        req = bd.value_view(p['requested_fraction'], '.0f', 100.0, '%', status)
        app = bd.value_view(p['applied_fraction'], '.0f', 100.0, '%', status)
        sop_w = bd.value_view(snap['sop']['max_discharge_W'], '.1f', 1.0, 'W', status)
        cards = {'sop': sop_w,
                 'fraction': {'text': f"{req['text']} / {app['text']} %" if app['state'] != 'na' else bl.NOT_AVAILABLE,
                              'state': app['state'] if app['state'] != 'na' else 'na'},
                 'limited': {'text': bd._pct(lim.get('sop_limited_fraction')) if lim.get('samples') else bl.NOT_AVAILABLE,
                             'state': 'live' if lim.get('samples') else 'na',
                             'sub': (f"limiter state {bd._pct(lim.get('state_limited_fraction'))}"
                                     if lim.get('samples') else 'of RUNNING samples')}}
        constraints = binding_constraint(snap['sop'], sopp)
        reason = bd.MathPageModel.sop_reason_row(snap['sop']['reason'], status)
        raw_reason = snap['sop']['reason'].get('value')
        validity = bd.MathPageModel.sop_validity_row(snap['sop']['model_valid'], status)
        t_assumed = params['policy'].get('sop_temperature_C')
        temperature = (f'T assumed {t_assumed:g} °C (config, not measured)' if bl._finite(t_assumed)
                       else 'T assumed by the SOP model (not measured; value not in this run config)')
        cand = snap['sop'].get('temperature_candidate')
        if cand:
            temperature = candidate_line(cand)
        ocv_model = bd.MathPageModel.ocv_candidate_row(snap['sop']['ocv_candidate_V'], status)
        vmin = sopp.get('minimum_voltage_V')
        if bl._finite(vmin):
            vmin_line = (vmin, 'V_min (SOP)')
        elif bl._finite(params['limits'].get('v_min')):
            vmin_line = (params['limits']['v_min'], 'bench V min limit')
        else:
            vmin_line = None
        return {'status': status, 'cc': cc, 'initial': init, 'ocv': ocv, 'table': table, 'cards': cards,
                'constraints': constraints, 'reason': dict(reason, raw=raw_reason), 'validity': validity,
                'temperature': temperature, 'ocv_model': dict(ocv_model, kind=ocv_model['kind']),
                'vmin': vmin_line, 'ocv_points': cls.ocv_points(val),
                'variables': cls.variables(params, scaling, cand), 'temperature_candidate': cand,
                'unified': uni,
                'policy_text': cls.policy_text(params)}

    @staticmethod
    def ocv_points(val):
        """(host_s, OCV-SOC %, qualified?) of OCV CHECKs that may be shown; unqualified ones are left out."""
        out = []
        for c in val.get('ocv_checks') or []:
            shown = bd.ocv_display(c)
            if shown['show'] and bl._finite(c.get('host_s')):
                out.append((c['host_s'], shown['ocv_soc'] * 100.0, shown['qualification'] == 'QUALIFIED'))
        return out

    @staticmethod
    def policy_text(params):
        import ocv_check
        d = ocv_check.OcvCheckPolicy()
        pol = params['ocv_policy']

        def g(key):
            v = pol.get(key)
            return v if bl._finite(v) else getattr(d, key)
        source = 'run config' if pol else 'ocv_check.py defaults'
        return (f"APPROXIMATE: |I| ≤ {g('rest_current_A') * 1000:g} mA, rest ≥ {g('min_rest_s'):g} s, ΔV ≤ "
                f"{g('settle_max_dv_V') * 1000:g} mV over {g('settle_window_s'):g} s.  QUALIFIED: also rest ≥ "
                f"{g('reference_rest_s'):g} s and {g('reference_temperature_C'):g} ± {g('temperature_tolerance_C'):g} °C "
                f"measured ({source}).")

    @staticmethod
    def soc_consistency_row(snap, scaling):
        """Cell SOC change since the start vs the change the Tesla pack energy predicts on E_virt."""
        init = snap['soc']['initial_soc'].get('value')
        cc = snap['soc']['cc_soc'].get('value')
        e = snap.get('energy') or {}
        dis, reg = (e.get('pack_discharge_Wh') or {}).get('value'), (e.get('pack_regen_Wh') or {}).get('value')
        if not (scaling and bl._finite(init) and bl._finite(cc) and bl._finite(dis) and bl._finite(reg)):
            return bd.metric_row('ΔSOC measured / from Tesla energy', bl.NOT_AVAILABLE)
        expected = (dis / scaling['virtual_pack_Wh']
                    - reg / scaling.get('charge_virtual_pack_Wh', scaling['virtual_pack_Wh'])) * 100
        return bd.metric_row('ΔSOC measured / from Tesla energy', f"{(cc - init) * 100:+.2f} / {-expected:+.2f} %p",
                             'COMPUTED', detail='expected = -(pack discharge - regen) / E_virt; differences: '
                                                'losses, auxiliary load, nominal-voltage current, clamps, slew')

    @staticmethod
    def variables(params, scaling=None, cand=None):
        s, pol = params['sop'], params['policy']
        rows = [('r, k_eff', 'pack-to-cell power ratio, cell W per pack W',
                 f"{scaling['ratio']:.3g}, {scaling['k_eff']:.3g}" if scaling else bl.NOT_AVAILABLE),
                ('E_virt', 'Tesla energy one cell represents (E_pack / r)',
                 f"{scaling['virtual_pack_Wh'] / 1000:.0f} kWh" if scaling else bl.NOT_AVAILABLE),
                ('Q', 'cell capacity', _cfg_value(s.get('capacity_Ah'), 'g', 'Ah')),
                ('R0, ΔR', 'assumed resistance, margin', bl.NOT_AVAILABLE if not bl._finite(s.get('r0_ohm')) else
                 f"{s['r0_ohm']:g} Ω, {s.get('r0_margin_ohm', 0):g} Ω"),
                ('V_min', 'voltage floor', _cfg_value(s.get('minimum_voltage_V'), 'g', 'V')),
                ('I_max', 'discharge ceiling', _cfg_value(s.get('maximum_discharge_A'), 'g', 'A')),
                ('SOC_res, T_h', 'SOC reserve, budget horizon', bl.NOT_AVAILABLE if not bl._finite(
                    s.get('soc_reserve_fraction')) else f"{s['soc_reserve_fraction'] * 100:g} %, "
                    f"{s.get('soc_budget_horizon_s', float('nan')):g} s"),
                ('ΔSOC, ΔV', 'SOC and OCV margins', bl.NOT_AVAILABLE if not bl._finite(s.get('soc_margin_fraction'))
                 else f"{s['soc_margin_fraction'] * 100:g} %, {s.get('ocv_margin_V', float('nan')) * 1000:g} mV"),
                ('T', 'assumed temperature (not measured)', _cfg_value(pol.get('sop_temperature_C'), 'g', '°C')),
                ('gain', 'bench demand gain', _cfg_value(params.get('demand_gain'), 'g'))]
        if cand:                         # literature-based candidate: R(T) = R_fixed + R_cell,25 k(T)
            def ohm(key):
                v = cand[key].get('value')
                return f'{v * 1000:.1f} mΩ' if bl._finite(v) else bl.NOT_AVAILABLE
            k = cand['k'].get('value')
            t = cand['input_C'].get('value')
            rows[3] = ('R(T)', 'R_fixed + R_cell,25·k(T) (candidate)',
                       f"{ohm('r_fixed_ohm')} + {ohm('r_cell_ohm')} = {ohm('r_effective_ohm')}")
            rows[-2] = ('T, k(T)', 'INJECTED (MOCK) temperature; Zatta 2024 ratio',
                        f'{t:g} °C, ×{k:.3f}' if bl._finite(t) and bl._finite(k) else
                        f"{cand['status'].get('value') or bl.NOT_AVAILABLE}")
        return rows


def shadow_line(shadow):
    """Page 1 line for the logged-only temperature SOP (--temperature-sop-shadow): never a limiting reason."""
    def num(key):
        v = (shadow.get(key) or {}).get('value')
        return v if bl._finite(v) else None
    t, k, amps, frac = num('input_C'), num('k'), num('max_discharge_A'), num('vehicle_fraction')
    status = (shadow.get('status') or {}).get('value') or bl.NOT_AVAILABLE
    if status != 'VALID' or None in (t, k, amps):
        return f'Temperature SOP SHADOW (not applied): {status}'
    pct = f' · {propulsion_pct(frac)} %' if frac is not None else ''
    return f'T-SOP SHADOW (not applied): {t:.1f} °C · R×{k:.2f} · would allow {amps:.2f} A{pct}'


def candidate_line(cand):
    """One line for the literature-based temperature SOP candidate (labelled; injected temperature)."""
    t, k, r = cand['input_C'].get('value'), cand['k'].get('value'), cand['r_effective_ohm'].get('value')
    status = cand['status'].get('value') or bl.NOT_AVAILABLE
    src = 'RTD (measured)' if cand.get('measured') else 'INJECTED (MOCK)'
    d = (cand.get('derate') or {}).get('value')
    head = (f'T {t:.1f} °C {src} · k {k:.3f} · R {r * 1000:.1f} mΩ' + (f' · I×{d:.2f}' if bl._finite(d) else '')
            if all(bl._finite(x) for x in (t, k, r)) else f'T SOP NOT EVALUATED: {status}')
    return f"{head} · supported {cand.get('range_C') or '?'} °C · LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE"


class Tracking3(bd.MathPageModel):
    """The validation metrics with the request-sign segments that bench_validation already computes."""
    TRACKING_ROWS = (('All valid samples', 'measured_minus_requested', 'all'),
                     ('Steady request (1 s)', 'measured_minus_requested', 'steady_request'),
                     ('Transient', 'measured_minus_requested', 'transient'),
                     ('Discharge request', 'measured_minus_requested', 'propulsion'),
                     ('Charge request', 'measured_minus_requested', 'regen'),
                     ('Measured − applied', 'measured_minus_applied', 'all'),
                     ('Applied − requested', 'applied_minus_requested', 'all'))


class Page3Model:
    """Page 3 (Bench & Electrical) content."""

    STREAMS = (('esp32', 'esp32/raw.log (ESP32)'), ('control_cycle', 'control.jsonl (cycles)'),
               ('command', 'control.jsonl (commands)'), ('telemetry', 'telemetry (TORCS)'))

    @classmethod
    def build(cls, snap, val, ctx):
        status = snap['health']['status']
        val = val or {}
        mode, params = ctx['mode'], config_params(ctx.get('config'))
        chain = bd.MathPageModel.scaling(val, snap)
        for s in chain['stages']:
            s['kind'] = recorded(s['kind'], mode)
        tracking = Tracking3.tracking(val)
        band = bv.SETTINGS.get('zero_band_A')
        sensing = {r['label']: dict(r, kind=recorded(r['kind'], mode)) for r in bd.MathPageModel.sensing(val, snap, status)}
        lim = params['limits']
        psu = lim.get('psu_nominal_A')
        readback = readback_view(snap, val, mode)
        instruments = [
            dict(bd.reading_row('BK8500 setpoint', snap['currents'].get('eload_setpoint_A'), '.3f', 1.0, 'A', status),
                 detail='e-load setpoint sent by the bench (command, not a measurement)'),
            dict(sensing['BK8500 readback'], label='BK8500 readback'),
            readback['row'],
            bd.metric_row('PSU CC setting (manual)', _cfg_value(psu, 'g', 'A'), 'CONFIG',
                          detail='set by hand on the PSU and entered in the run config; not commanded'),
            dict(sensing['PSU readback'], label='PSU readback')]
        tol = lim.get('kcl_tolerance_A')
        sources = []
        for key, label in cls.STREAMS:
            st = snap['health']['streams'][key]
            if st['last_host_s'] is None:
                chip = ('neutral', 'NO DATA')
            elif st['stale']:
                chip = ('neutral' if status in ('ENDED', 'WAITING') else 'warning', 'STALE')
            else:
                chip = ('good', 'PLAYBACK' if mode['mode'] == 'REPLAY' else 'LIVE')
            sources.append({'label': label, 'age': bd.age_text(st['age_s']) if st['age_s'] is not None else '-',
                            'role': chip[0], 'text': chip[1]})
        skipped = sum(v.get('skipped_bytes', 0) for v in snap['health']['files'].values())
        invalid = sum(v.get('invalid_lines', 0) for v in snap['health']['files'].values())
        return {'status': status, 'chain': chain, 'tracking': tracking, 'band_A': band, 'sensing': sensing,
                'instruments': instruments, 'readback': readback, 'kcl_tolerance': _cfg_value(tol * 1000 if bl._finite(tol) else None, 'g', 'mA'),
                'kcl_tolerance_A': tol if bl._finite(tol) else None, 'sources': sources,
                'skipped': f'{skipped / 1e6:.1f} MB' if skipped else '0', 'invalid_lines': invalid,
                'scope': bd.MathPageModel.scope(snap), 'coverage': val.get('coverage') or {},
                'scaling': scaling_line(snap, ctx.get('scaling')),
                'scaling_source': (ctx.get('scaling') or {}).get('source') or 'not recorded'}


def _ma(x, fmt='+.1f'):
    return format(x * 1000, fmt) if bl._finite(x) else '-'


def readback_view(snap, val, mode):
    """BK8500 readback vs ESP32 CH1 for Page 3: one instrument row, a status note and the plot note.

    The row shows the steady-pair mean offset and RMSE (setpoint unchanged for 0.5 s: no timing part).
    Nothing is shown in place of a missing reading; a command is never shown as the measurement.
    """
    rb = snap.get('readback') or {}
    summary = ((val or {}).get('sensing') or {}).get('bk8500_vs_ch1') or {}
    status = rb.get('status') or 'NOT ENABLED'
    label = 'BK8500 − CH1 (steady)'
    if status == 'NOT ENABLED':
        note = rb.get('status_note') or 'BK8500 readback not recorded'
        return {'row': bd.metric_row(label, bl.NOT_AVAILABLE, '', 'na', note), 'status': status, 'note': note,
                'plot_note': note + '  ·  enable with --eload-readback-hz (bench)'}
    steady, every = summary.get('steady') or {}, summary.get('all') or {}
    if steady.get('n'):
        text = f"{_ma(steady.get('mean_offset_A'))} mA (RMSE {_ma(steady.get('RMSE_A'), '.1f')})"
        row = bd.metric_row(label, text, recorded('COMPUTED', mode), 'live', 'mean offset and RMSE of steady pairs')
    else:
        row = bd.metric_row(label, 'no steady pair yet', '', 'na', 'needs the setpoint unchanged for 0.5 s')
    sign = (summary.get('sign_check') or {}).get('status', 'NOT_ASSESSED')
    now = (rb.get('bk8500_minus_ch1_A') or {}).get('value')
    parts = [f"readback {status}" + (f" ({rb['status_note']})" if status == 'STOPPED' else
                                     f" {rb.get('rate_hz'):g} Hz" if bl._finite(rb.get('rate_hz')) else ''),
             f"steady n {steady.get('n', 0)}: MAE {_ma(steady.get('MAE_A'), '.1f')} mA",
             f"all pairs n {every.get('n', 0)}: RMSE {_ma(every.get('RMSE_A'), '.1f')} mA (incl. timing)",
             f"sign {sign}", f"now {_ma(now)} mA"]
    return {'row': row, 'status': status, 'note': '  ·  '.join(parts), 'plot_note': None, 'sign': sign}


EQUATIONS = (
    ('CC-SOC   (I > 0 = charging)', [
        'SOC_k = clip[0,1]( SOC_k−1 + ½(I_k−1 + I_k)·Δt / (3600·Q) )',
        'Δt ≤ 1 s; a longer gap or ESP32 reboot re-anchors (not integrated); unity charge efficiency',
        'Unified (--unified-soc): TORCS battery SOC = latest valid SOC_cc (APS380POWER2)']),
    ('Scaling   (power_scaling.py, one ratio r)', [
        'k_eff = r·E_cell / E_pack;   E_virt = E_pack / r',
        'I_req = −P_pack·k_eff / V_nom   (cell, + = charging)']),
    ('OCV CHECK   (recorded only; SOC never corrected)', [
        'SOC_OCV = OCV⁻¹(V_cell);   Δ = 100·(SOC_cc − SOC_OCV) %p']),
    ('SOP   (cell_sop.py; I_allow = discharge size)', [
        's = max(0, SOC_cc − ΔSOC);   R = R0 + ΔR;   V_g = OCV(s) − ΔV',
        'I_V = max(0, (V_g − V_min) / R)',
        'I_SOC = max(0, 3600·Q·(s − SOC_res) / T_h)',
        'I_allow = min(I_max, I_V, I_SOC)   (0 if T ∉ [T_min, T_max])',
        'I_p = min(I_allow, V_g / (2R));   P_SOP = max(0, (V_g − I_p·R)·I_p)']),
    ('Propulsion fraction   (vehicle_mapping, battery_feedback)', [
        'P_pack = P_SOP / k_eff   (k_eff = gain·k on the gain path)',
        'f = min(P_rated, max(0, η·(P_pack − P_aux))) / P_rated',
        'f rounded down to 1e-9; f = 0 unless bench RUNNING and ESP32 fresh']),
)


# ---------------------------------------------------------------------------------------------- data source

def scaling_info(folder, config):
    """Pack-to-cell scaling of a run, from what the run recorded (None if not recorded).

    --power-ratio runs record r directly; older runs (gain path) used experiment_scale x demand_gain, which
    is the same ratio of the energy-equivalent load. E_cell and E_pack come from the receiver's saved
    telemetry/scaling_config.json and vehicle_profile.json (the values the run actually used).
    """
    if not folder:
        return None
    tel = Path(folder) / 'telemetry'
    try:
        scaling = json.loads((tel / 'scaling_config.json').read_text(encoding='utf-8'))
        profile = json.loads((tel / 'vehicle_profile.json').read_text(encoding='utf-8'))
        cell = scaling['cell']
        v, q, scale = float(cell['nominal_voltage_V']), float(cell['capacity_Ah']), float(cell['experiment_scale'])
        e_pack = float(profile['unvalidated']['capacity_Wh'])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    cfg = config or {}
    gain = cfg.get('demand_gain') if bl._finite(cfg.get('demand_gain')) else 1.0
    ratio = scale * gain
    if not (ratio > 0 and v > 0 and q > 0 and e_pack > 0):
        return None
    k_eff = ratio * v * q / e_pack
    # --charge-power-ratio: regeneration uses its own scale (experiment scale for regen x the same gain).
    charge_scale = cell.get('charge_experiment_scale')
    charge_ratio = float(charge_scale) * gain if bl._finite(charge_scale) and charge_scale > 0 else ratio
    source = (f"--power-ratio {cfg['power_ratio']:g}" if bl._finite(cfg.get('power_ratio'))
              else f'experiment scale {scale:g} x demand gain {gain:g}')
    return {'ratio': ratio, 'k_eff': k_eff, 'virtual_pack_Wh': e_pack / ratio, 'pack_Wh': e_pack,
            'charge_ratio': charge_ratio, 'k_charge': charge_ratio * v * q / e_pack,
            'charge_virtual_pack_Wh': e_pack / charge_ratio,
            'cell_Wh': v * q, 'nominal_V': v, 'source': source, 'gain': gain, 'experiment_scale': scale,
            'unified_soc': bool(cfg.get('unified_soc'))}


class LiveSource3(bd.LiveSource):
    """The two-page LiveSource plus the run mode, config, scaling, SOC events and extra telemetry series."""

    EXTRA_SERIES = {'pack_soc': ('soc', 100.0), 'sop_ocv_candidate_V': ('sop_ocv_candidate_V', 1.0),
                    'torcs_battery_soc': ('vehicle_limit_battery_soc', 100.0),
                    'injected_temperature_C': ('sop_temperature_input_C', 1.0)}

    def __init__(self, live, period_s=0.1, threaded=True, validation=None, soc_events=None, trends=None):
        self.soc_events = soc_events
        self.trends = trends
        self._mode = (None, None)
        self._scaling = (None, None)
        super().__init__(live, period_s, threaded, validation)

    def _extra(self, name, window_s, end):
        key, scale = self.EXTRA_SERIES[name]
        start = end - window_s
        return [(r['received_qpc_s'], r[key] * scale if bl._finite(r.get(key)) else None)
                for r in self.live.buf.telemetry if r['received_qpc_s'] >= start]

    def _limit_series(self, window_s, end):
        """[(host_s, (kind, applied fraction))] for the Page 1 shading; kind from propulsion_limit_kind."""
        start = end - window_s
        return [(r['received_qpc_s'], (propulsion_limit_kind(r), r.get('vehicle_limit_applied_fraction')))
                for r in self.live.buf.telemetry if r['received_qpc_s'] >= start]

    def read3(self, series, window_s, want_validation=False):
        """(snapshot, histories, plot end, validation summary or None, context) under one lock."""
        with self.lock:
            snap = self.live.snapshot()
            end = bd.MainPageModel.plot_end(snap)
            histories = {name: (self._extra(name, window_s, end) if name in self.EXTRA_SERIES else
                                self._limit_series(window_s, end) if name == 'propulsion_limit' else
                                self.live.history(name, window_s, now=end)) for name in series}
            summary = self.validation.summary() if want_validation and self.validation is not None else None
            folder = snap['run'].get('folder')
            if self._mode[0] != (folder, snap['run'].get('device')):
                self._mode = ((folder, snap['run'].get('device')), run_mode(snap))
            key = (folder, self.live.config is not None, bool(self.live.buf.telemetry))
            if self._scaling[0] != key or self._scaling[1] is None and self.live.buf.telemetry:
                self._scaling = (key, scaling_info(folder, self.live.config))
            first = getattr(self.validation, 'first_host', None) if self.validation is not None else None
            ctx = {'mode': self._mode[1], 'config': self.live.config, 'scaling': self._scaling[1],
                   'soc_events': self.soc_events.summary() if self.soc_events is not None else None,
                   'trends': self.trends.snapshot() if self.trends is not None else None,
                   'elapsed_s': (end - first) if first is not None and end is not None else None}
        return snap, histories, end, summary, ctx


# ----------------------------------------------------------------------------------------------------- Tk UI

class UI:
    """Pixel fonts and sizes scaled to the window (1.0 = 1600 x 900)."""

    def __init__(self, scale=1.0):
        self.s = scale

    def px(self, value):
        return max(1, int(round(value * self.s)))

    def font(self, size, bold=False, family='Segoe UI'):
        return (family, -self.px(size), 'bold' if bold else 'normal')


def style_axes(ax, ui, title=''):
    ax.set_facecolor(THEME['surface'])
    ax.tick_params(colors=THEME['ink2'], labelsize=8)
    for name, spine in ax.spines.items():
        spine.set_color(THEME['axis'])
        spine.set_visible(name in ('left', 'bottom'))
    ax.grid(True, color=THEME['grid'], linewidth=0.6)
    if title:
        ax.set_title(title, color=THEME['ink'], fontsize=10.5, loc='left', fontweight='bold')


def thin(points, n=700):
    from live_display import thin_trace
    return thin_trace(points, n)


GAP_S = 2.0      # gaps=True: a step longer than this between readings is drawn as a gap


def set_line(line, history, end, scale=1.0, alpha=1.0, gaps=False):
    """Plot a history. gaps=True breaks the line where a value is missing (None, or no reading for more than
    GAP_S) instead of joining across it."""
    if not gaps:
        pts = thin([(h - end, v * scale) for h, v in history if v is not None])
        line.set_data([p[0] for p in pts], [p[1] for p in pts])
        line.set_alpha(alpha)
        return [p[1] for p in pts]
    segments, current = [], []
    for h, v in history:
        if v is None or (current and h - end - current[-1][0] > GAP_S):
            if current:
                segments.append(current)
                current = []
        if v is not None:
            current.append((h - end, v * scale))
    if current:
        segments.append(current)
    total = sum(len(s) for s in segments) or 1
    xs, ys, values = [], [], []
    for seg in segments:
        pts = thin(seg, max(2, int(700 * len(seg) / total)))
        if xs:
            xs.append(pts[0][0])
            ys.append(float('nan'))                   # visible gap: no reading in between
        xs += [p[0] for p in pts]
        ys += [p[1] for p in pts]
        values += [p[1] for p in pts]
    line.set_data(xs, ys)
    line.set_alpha(alpha)
    return values


def autoscale(ax, values, floor=1e-3, pad_frac=0.12):
    if not values:
        return
    low, high = min(values), max(values)
    pad = max((high - low) * pad_frac, 0.02 * max(abs(high), abs(low), floor), floor)
    ax.set_ylim(low - pad, high + pad)


SOC_MIN_SPAN_PCT = 2.0      # Page 1 SOC axis spans at least this many %-points, so small changes are not magnified


def soc_axis_limits(values, min_span=SOC_MIN_SPAN_PCT):
    """Y limits (%) for a SOC trace: the data range padded 15 %, at least min_span wide, kept within 0-100."""
    low, high = min(values), max(values)
    span = max(high - low, min_span)
    mid = (low + high) / 2
    low, high = mid - 0.575 * span, mid + 0.575 * span
    if low < 0:
        low, high = 0.0, min(100.0, high - low)
    if high > 100:
        low, high = max(0.0, low - (high - 100.0)), 100.0
    return low, high


def legend_above(ax, handles=None, ncol=3, row=False, fontsize=8.5):
    """Legend above the axes so it never covers the data: on the title line (right-aligned), or with row=True
    in its own row between the title (set with pad=TITLE_PAD_ROW) and the axes, for narrow plots."""
    kw = {'handles': handles} if handles is not None else {}
    ax.legend(loc='lower left' if row else 'lower right', bbox_to_anchor=(0.0 if row else 1.0, 1.0), ncol=ncol,
              fontsize=fontsize, frameon=False, labelcolor=THEME['ink2'], borderaxespad=0.15, handlelength=1.6,
              columnspacing=1.0, **kw)


TITLE_PAD_ROW = 20
# Page 1 graph text (live demonstrations); Pages 2/3 keep the shared smaller defaults.
P1_TICK_PT, P1_LEGEND_PT, P1_LABEL_PT, P1_TITLE_PT = 11, 10.5, 10.5, 12.5
P1_TITLE_PAD_ROW = 21        # room for the 10.5 pt legend row under the 12.5 pt title
# Page 1 graph margins and gaps in points (fixed, so resizing gives the extra height to the graphs, not to gaps):
# top/row12 hold a title + legend row, row23 a title, bottom the time labels + axis label, col the right graph's
# y labels, right the power graph's right-hand axis labels.
P1_GAPS_PT = {'top': 42, 'row12': 46, 'row23': 30, 'bottom': 40, 'left': 44, 'right': 40, 'col': 64}
P1_ROW_RATIOS = (1.0, 1.15, 0.95)


class BasePage(bd.Page):
    """Shared widget helpers for the three pages."""
    needs_validation = False

    def __init__(self, parent, app):
        super().__init__(parent, app)
        import tkinter as tk
        self.tk, self.ui = tk, app.ui
        self.frame = tk.Frame(parent, bg=THEME['page'])
        self.frame.pack(fill='both', expand=True)

    def label(self, parent, text='', size=12, color=None, bold=False, bg=None, anchor='w', family='Segoe UI', **kw):
        return self.tk.Label(parent, text=text, fg=color or THEME['ink'], bg=bg or THEME['surface'], anchor=anchor,
                             font=self.ui.font(size, bold, family), **kw)

    def card(self, parent, bg=None, padx=14, pady=10, border=None):
        f = self.tk.Frame(parent, bg=bg or THEME['surface'], padx=self.ui.px(padx), pady=self.ui.px(pady))
        if border:
            f.configure(highlightthickness=self.ui.px(1) if border != 'top' else 0, highlightbackground=border)
        return f

    def bar(self, parent, height=8, bg=None):
        c = self.tk.Canvas(parent, height=self.ui.px(height), bg=THEME['track'], highlightthickness=0, bd=0)
        c.fill = c.create_rectangle(0, 0, 0, self.ui.px(height), width=0, fill=THEME['ink2'])
        return c

    def set_bar(self, canvas, fraction, color):
        width = canvas.winfo_width()
        if width <= 1:
            width = int(canvas.cget('width') or 200)
        canvas.coords(canvas.fill, 0, 0, 0 if fraction is None else width * fraction, int(canvas.cget('height')))
        canvas.itemconfigure(canvas.fill, fill=color)

    def chip(self, widget, c):
        """'● TITLE TEXT', or '● TEXT' when the text already names it (e.g. FULL PROPULSION)."""
        title = c.get('title') or ''
        text = c['text'] if not title or title.split()[0] in c['text'] else f"{title} {c['text']}"
        widget.configure(text=f"{c['icon']} {text}", bg=THEME[c['role']], fg=bd.STATUS_TEXT_ON.get(c['role'], '#ffffff'))

    def rows(self, parent, n, label_size=12, value_size=12.5, kind_width=14):
        grid = self.tk.Frame(parent, bg=THEME['surface'])
        grid.pack(fill='x')
        grid.columnconfigure(0, weight=1)
        out = []
        for r in range(n):
            a = self.label(grid, '', label_size, THEME['ink2'])
            a.grid(row=r, column=0, sticky='w', pady=self.ui.px(1))
            b = self.label(grid, '', value_size, bold=True, anchor='e')
            b.grid(row=r, column=1, sticky='e', padx=(self.ui.px(8), self.ui.px(8)))
            c = self.label(grid, '', 9.5, THEME['ink2'], anchor='e', **({'width': kind_width} if kind_width else {}))
            c.grid(row=r, column=2, sticky='e')
            out.append((a, b, c))
        return out

    def fill_rows(self, widgets, rows):
        for (a, b, c), row in zip(widgets, list(rows) + [None] * (len(widgets) - len(rows))):
            if row is None:
                for w in (a, b, c):
                    w.configure(text='')
                continue
            a.configure(text=row['label'])
            b.configure(text=row['text'], fg=STATE_INK.get(row['state'], THEME['ink']))
            c.configure(text=row['kind'])

    def figure(self, parent, width_in, height_in):
        import matplotlib
        matplotlib.use('TkAgg')
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure
        fig = Figure(figsize=(width_in, height_in), dpi=100 * self.ui.s, facecolor=THEME['surface'])   # text scales
        canvas = FigureCanvasTkAgg(fig, master=parent)
        canvas.get_tk_widget().configure(bg=THEME['surface'], highlightthickness=0)
        return fig, canvas

    @staticmethod
    def title_suffix(status):
        return '' if status == 'LIVE' else f'  — {status}'


class Page1Main(BasePage):
    title = '1  Main'
    series = ('applied_fraction', 'requested_fraction', 'throttle', 'measured_soc', 'pack_power_kW', 'motor_power_kW',
              'cell_discharge_power_W', 'temperature_C', 'injected_temperature_C', 'propulsion_limit')

    def __init__(self, parent, app):
        super().__init__(parent, app)
        ui, tk = self.ui, self.tk
        body = tk.Frame(self.frame, bg=THEME['page'])
        body.pack(fill='both', expand=True, padx=ui.px(16), pady=(ui.px(8), ui.px(8)))
        self.alert = tk.Frame(body, bg=THEME['alert_bg'], height=ui.px(34), highlightthickness=1,
                              highlightbackground=THEME['warning'])
        self.alert.pack(fill='x')
        self.alert.pack_propagate(False)
        self.alert_title = self.label(self.alert, '', 14, THEME['warning'], True, bg=THEME['alert_bg'])
        self.alert_title.pack(side='left', padx=(ui.px(12), ui.px(10)))
        self.alert_text = self.label(self.alert, '', 14, bg=THEME['alert_bg'])
        self.alert_text.pack(side='left', fill='x', expand=True)
        self._build_tiles(body)
        status = tk.Frame(body, bg=THEME['page'])            # packed before the middle so it is never pushed out
        status.pack(side='bottom', fill='x', pady=(ui.px(8), 0))
        self.chips = []
        for _ in range(5):
            w = self.label(status, '', 13, bold=True, bg=THEME['neutral'], padx=ui.px(10), pady=ui.px(3))
            w.pack(side='left', padx=(0, ui.px(8)))
            self.chips.append(w)
        middle = tk.Frame(body, bg=THEME['page'])
        middle.pack(fill='both', expand=True, pady=(ui.px(10), 0))
        left = tk.Frame(middle, bg=THEME['page'], width=ui.px(520))
        left.pack(side='left', fill='y')
        left.pack_propagate(False)
        self._build_cards(left)
        right = tk.Frame(middle, bg=THEME['surface'])
        right.pack(side='left', fill='both', expand=True, padx=(ui.px(12), 0))
        self._build_plots(right)

    def _build_tiles(self, body):
        ui, tk = self.ui, self.tk
        row = tk.Frame(body, bg=THEME['page'], height=ui.px(136))
        row.pack(fill='x', pady=(ui.px(10), 0))
        row.pack_propagate(False)
        row.grid_propagate(False)
        row.rowconfigure(0, weight=1)
        self.tiles = {}
        for i, key in enumerate(('soc', 'propulsion', 'speed', 'temperature', 'pedals', 'drive')):
            row.columnconfigure(i, weight=1, uniform='tiles')
            box = self.card(row, padx=14, pady=10)
            box.grid(row=0, column=i, sticky='nsew', padx=(0 if i == 0 else ui.px(5), 0 if i == 5 else ui.px(5)))
            box.pack_propagate(False)
            w = {'box': box, 'title': self.label(box, '', 12.5, THEME['ink2'], True)}
            w['title'].pack(fill='x')
            if key == 'pedals':
                for name in ('throttle', 'brake'):
                    line = tk.Frame(box, bg=THEME['surface'])
                    line.pack(fill='x', pady=(ui.px(8), 0))
                    self.label(line, 'Accel' if name == 'throttle' else 'Brake', 13, THEME['ink2'], width=5).pack(
                        side='left')
                    value = self.label(line, '', 16, bold=True, anchor='e', width=5)
                    value.pack(side='right')
                    bar = self.bar(line, 16)
                    bar.pack(side='left', fill='x', expand=True, padx=(ui.px(6), ui.px(6)))
                    w[name] = (bar, value)
            else:
                w['value'] = self.label(box, bl.NOT_AVAILABLE, 44, bold=True)
                w['value'].pack(fill='x')
                if key in ('soc', 'propulsion'):
                    w['bar'] = self.bar(box, 8)
                    w['bar'].pack(fill='x', pady=(ui.px(4), 0))
                w['sub'] = self.label(box, '', 13, THEME['ink2'])
                w['sub'].pack(fill='x', side='bottom')
            self.tiles[key] = w

    def _build_cards(self, left):
        ui, tk = self.ui, self.tk
        self.cards = {}
        for side, title, keys in (('pack', 'SIMULATED TESLA PACK', (('power', 'Power'), ('current', 'Current'),
                                                                     ('soc', 'SOC'))),
                                  ('cell', 'PHYSICAL TEST CELL', (('power', 'Power'), ('current', 'Current'),
                                                                  ('voltage', 'Voltage')))):
            if side == 'cell':
                link = tk.Frame(left, bg=THEME['page'])
                link.pack(fill='x', pady=ui.px(2))
                # Live scaling: Tesla pack kW x k_eff -> cell W -> requested A (one ratio r).
                self.scaling_label = self.label(link, '↓  scaled to one cell', 12, THEME['coast_ink'],
                                                bg=THEME['page'], wraplength=ui.px(490), justify='left')
                self.scaling_label.pack(side='left', padx=ui.px(10))
            accent = THEME['pack'] if side == 'pack' else THEME['cell']
            outer = tk.Frame(left, bg=accent)
            outer.pack(fill='x')
            box = self.card(outer, padx=16, pady=12)
            box.pack(fill='x', pady=(ui.px(3), 0))
            head = tk.Frame(box, bg=THEME['surface'])
            head.pack(fill='x')
            self.label(head, title, 16, THEME['card_' + side], True).pack(side='left')
            kind = self.label(head, '', 10, THEME['ink2'], True)
            kind.pack(side='right')
            badge = self.label(box, '', 13, bold=True, padx=ui.px(10), pady=ui.px(2))
            badge.pack(anchor='w', pady=(ui.px(6), ui.px(6)))
            grid = tk.Frame(box, bg=THEME['surface'])
            grid.pack(fill='x')
            values = {}
            for c, (key, name) in enumerate(keys):
                grid.columnconfigure(c, weight=1, uniform=side)
                self.label(grid, name.upper(), 12, THEME['ink2'], True).grid(row=0, column=c, sticky='w')
                v = self.label(grid, bl.NOT_AVAILABLE, 28, bold=True)
                v.grid(row=1, column=c, sticky='w')
                values[key] = v
            energy = self.label(box, '', 12, THEME['ink2'])
            energy.pack(fill='x', pady=(ui.px(6), 0))
            self.cards[side] = {'kind': kind, 'badge': badge, 'values': values, 'energy': energy}
            if side == 'cell':                                   # requested / applied / measured current
                currents = self.label(box, '', 12, THEME['coast_ink'])
                currents.pack(fill='x', pady=(ui.px(2), 0))
                self.cards[side]['currents'] = currents
        self.label(left, 'Sizes shown; direction by badge (display only).', 11.5, THEME['ink2'],
                   bg=THEME['page']).pack(fill='x', pady=(ui.px(6), 0), padx=ui.px(4))
        # SOP limiting reason (fills the space under the cards; packed last so the cards keep priority).
        panel = self.card(left, padx=12, pady=6, border=THEME['axis'])
        panel.pack(side='bottom', fill='x')
        head = tk.Frame(panel, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'SOP LIMIT', 11, THEME['ink2'], True).pack(side='left')
        self.limit_title = self.label(head, '', 13.5, bold=True)
        self.limit_title.pack(side='left', padx=(ui.px(10), 0))
        self.limit_detail = self.label(panel, '', 12)
        self.limit_detail.pack(fill='x')
        self.limit_temp = self.label(panel, '', 11, THEME['ink2'])
        self.limit_temp.pack(fill='x')

    def _build_plots(self, parent):
        ui = self.ui
        self.figure_, self.canvas = self.figure(parent, 10.4, 5.9)
        # Rows: propulsion, power (full width); battery SOC | cell temperature side by side (half width each).
        grid = self.figure_.add_gridspec(3, 1, height_ratios=[1.0, 1.15, 0.95])
        bottom = grid[2].subgridspec(1, 2, wspace=0.22)
        self.ax_prop = self.figure_.add_subplot(grid[0])
        self.ax_pow = self.figure_.add_subplot(grid[1], sharex=self.ax_prop)
        # Own x axes (limits set in _redraw): fewer ticks at half width without changing the top graphs' ticks.
        self.ax_soc = self.figure_.add_subplot(bottom[0])
        self.ax_temp = self.figure_.add_subplot(bottom[1])
        for ax in (self.ax_prop, self.ax_pow, self.ax_soc, self.ax_temp):
            style_axes(ax, ui)
            ax.tick_params(labelsize=P1_TICK_PT)
        self.lines = {}
        ax = self.ax_prop
        self.lines['throttle_prop'], = ax.plot([], [], color=THEME['request'], linewidth=1.3, alpha=0.8,
                                              label='accelerator pedal')
        self.lines['requested_fraction'], = ax.plot([], [], color=THEME['ink2'], linewidth=1.6, linestyle='--',
                                                    label='requested by SOP')
        self.lines['applied_fraction'], = ax.plot([], [], color=THEME['drive'], linewidth=2.8, label='available')
        from matplotlib.patches import Patch
        handles = [self.lines['applied_fraction'], self.lines['requested_fraction'], self.lines['throttle_prop'],
                   Patch(facecolor=THEME['serious'], alpha=0.3, label='SOP limited (darker = larger cut)'),
                   Patch(facecolor='none', edgecolor=THEME['critical'], hatch='///', label='limiter fault')]
        legend_above(ax, handles, 5, row=True, fontsize=P1_LEGEND_PT)     # own row: no clash with the larger title
        ax.set_ylim(-3, 105)
        ax.set_yticks([0, 50, 100])                       # keep a mid reference on the shorter axis
        ax.tick_params(labelbottom=False)
        ax2 = self.ax_pow
        self.pow_right = ax2.twinx()
        r = self.pow_right
        r.tick_params(colors=THEME['ink2'], labelsize=P1_TICK_PT)
        for name, spine in r.spines.items():
            spine.set_color(THEME['axis'])
            spine.set_visible(name == 'right')
        ax2.axhline(0, color=THEME['axis'], linewidth=0.9)
        self.lines['pack_power_kW'], = ax2.plot([], [], color=THEME['pack'], linewidth=2.6, label='pack kW (left)')
        self.lines['cell_discharge_power_W'], = r.plot([], [], color=THEME['cell'], linewidth=1.8, linestyle='--',
                                                       label='cell W (right)')
        legend_above(ax2, [self.lines['pack_power_kW'], self.lines['cell_discharge_power_W'],
                           Patch(facecolor=THEME['regen_band'], alpha=0.3, label='REGEN')], 3, row=True,
                     fontsize=P1_LEGEND_PT)
        ax2.tick_params(labelbottom=False)
        ax3 = self.ax_soc                                  # the cell Coulomb-counted SOC (Unified SOC when enabled)
        self.lines['measured_soc'], = ax3.plot([], [], color=THEME['cell'], linewidth=2.0)
        self.soc_text = ax3.text(0.5, 0.5, '', transform=ax3.transAxes, ha='center', va='center',
                                 color=THEME['ink2'], fontsize=P1_LABEL_PT, linespacing=1.3)
        ax4 = self.ax_temp
        self.lines['temperature_C'], = ax4.plot([], [], color=THEME['warning'], linewidth=1.8)
        self.temp_text = ax4.text(0.5, 0.5, '', transform=ax4.transAxes, ha='center', va='center',
                                  color=THEME['ink2'], fontsize=P1_LABEL_PT, linespacing=1.3)
        from matplotlib.ticker import MaxNLocator
        for half in (ax3, ax4):                            # whole-run trends: minutes since the run start
            half.xaxis.set_major_locator(MaxNLocator(5, steps=[1, 2, 2.5, 5, 10]))
            half.set_xlabel('minutes since run start', color=THEME['ink2'], fontsize=P1_LABEL_PT)
        self.bands, self.limited, self.trend_artists = None, None, []
        self._layout()
        self.canvas.mpl_connect('resize_event', self._layout)   # keep the gaps fixed when the window resizes
        self.canvas.get_tk_widget().pack(fill='both', expand=True, padx=ui.px(6), pady=ui.px(6))

    def _layout(self, event=None):
        """Place the four graphs with the fixed point gaps of P1_GAPS_PT; the rows share the rest of the height."""
        fig = self.figure_
        width, height = fig.get_size_inches() * fig.dpi
        g = {k: v * fig.dpi / 72.0 for k, v in P1_GAPS_PT.items()}
        usable = height - g['top'] - g['row12'] - g['row23'] - g['bottom']
        plot_w = width - g['left'] - g['right']
        if usable <= 30 or plot_w <= 2 * g['col']:
            return                                           # window too small: keep the last layout
        h1, h2, h3 = (r * usable / sum(P1_ROW_RATIOS) for r in P1_ROW_RATIOS)
        y3 = g['bottom']
        y2 = y3 + h3 + g['row23']
        y1 = y2 + h2 + g['row12']
        half = (plot_w - g['col']) / 2.0

        def box(x, y, w, h):
            return [x / width, y / height, w / width, h / height]
        self.ax_prop.set_position(box(g['left'], y1, plot_w, h1))
        for ax in (self.ax_pow, self.pow_right):
            ax.set_position(box(g['left'], y2, plot_w, h2))
        self.ax_soc.set_position(box(g['left'], y3, half, h3))
        self.ax_temp.set_position(box(g['left'] + half + g['col'], y3, half, h3))

    # ---- refresh
    def refresh(self, snap, histories, end, redraw_plots, validation=None, ctx=None):
        view = Page1Model.build(snap, ctx)
        a = view['alert']
        bg = {'critical': THEME['alert_critical_bg'], 'serious': THEME['alert_critical_bg'],
              'warning': THEME['alert_bg'], 'replay': THEME['alert_replay_bg']}.get(a['role'], THEME['surface'])
        edge = {'critical': THEME['critical'], 'serious': THEME['serious'], 'warning': THEME['warning'],
                'replay': THEME['pack']}.get(a['role'], THEME['surface'])
        ink = {'critical': '#f3a0a0', 'serious': THEME['serious'], 'warning': THEME['warning'],
               'replay': THEME['card_pack']}.get(a['role'], THEME['ink2'])
        self.alert.configure(bg=bg, highlightbackground=edge)
        self.alert_title.configure(text=a['title'], bg=bg, fg=ink)
        detail = f"  —  {a['detail']}" if a['detail'] else ''
        self.alert_text.configure(text=(a['text'] + detail)[:150], bg=bg,
                                  fg=THEME['ink'] if a['role'] != 'none' else THEME['ink2'])
        t = view['tiles']
        for key in ('soc', 'propulsion', 'speed', 'temperature'):
            v, w = t[key], self.tiles[key]
            w['title'].configure(text=v['title'])
            text = f"{v['text']} {v['unit']}".strip() if v['state'] != 'na' else v['text']
            w['value'].configure(text=text, fg=STATE_INK.get(v['state'], THEME['ink']),
                                 font=self.ui.font(44 if v['state'] != 'na' else 24, True))
            w['sub'].configure(text=v.get('sub', ''))
            if 'bar' in w:
                self.set_bar(w['bar'], v.get('bar'), THEME['cell'] if key == 'soc' else THEME['drive'])
        ped = t['pedals']
        self.tiles['pedals']['title'].configure(text=ped['title'])
        for name, color in (('throttle', THEME['drive']), ('brake', THEME['serious'])):
            bar, value = self.tiles['pedals'][name]
            v = ped[name]
            value.configure(text=f"{v['text']}%" if v['state'] != 'na' else '—', fg=STATE_INK.get(v['state']))
            self.set_bar(bar, v.get('bar'), color if v['state'] == 'live' else THEME['dim'])
        d, w = t['drive'], self.tiles['drive']
        bg, ink = {'DRIVE': (THEME['drive_bg'], THEME['drive_ink']), 'REGEN': (THEME['regen_bg'], THEME['regen_ink'])}.get(
            d['kind'] if d['state'] == 'live' else '', (THEME['coast_bg'], THEME['coast_ink']))
        icon = {'DRIVE': '▶ ', 'REGEN': '◀ '}.get(d['kind'], '') if d['state'] == 'live' else ''
        for widget in (w['box'], w['title'], w['value'], w['sub']):
            widget.configure(bg=bg)
        w['title'].configure(text=d['title'], fg=ink if d['state'] == 'live' else THEME['ink2'])
        w['value'].configure(text=icon + d['text'], fg=ink if d['state'] == 'live' else STATE_INK.get(d['state']),
                             font=self.ui.font(40 if d['state'] != 'na' else 24, True))
        w['sub'].configure(text=d['sub'], fg=ink if d['state'] == 'live' else THEME['ink2'])
        self._refresh_cards(view['cards'])
        lim = view['limit']
        self.limit_title.configure(text=lim['title'], fg=THEME['dim'] if lim['stale'] else THEME[lim['role']])
        self.limit_detail.configure(text=lim['detail'][:72], fg=THEME['ink2'] if lim['stale'] else THEME['ink'])
        self.limit_temp.configure(text=lim['temperature'][:80])
        self.scaling_label.configure(text='↓  ' + view['scaling']['text'])
        for widget, c in zip(self.chips, view['chips']):
            self.chip(widget, c)
        if redraw_plots:
            self._redraw(snap, histories, end, ctx)
        return view

    def _refresh_cards(self, cards):
        for side in ('pack', 'cell'):
            c, w = cards[side], self.cards[side]
            w['kind'].configure(text=c['kind'])
            direction = c['direction']
            if direction == 'CHARGING':
                w['badge'].configure(text='CHARGING', bg=THEME['regen_bg'], fg=THEME['regen_ink'])
            elif direction == 'DISCHARGING':
                w['badge'].configure(text='DISCHARGING', bg=THEME['drive_bg'], fg=THEME['drive_ink'])
            elif direction == 'IDLE':
                w['badge'].configure(text='IDLE', bg=THEME['raised'], fg=THEME['ink2'])
            else:
                w['badge'].configure(text='NO DATA', bg=THEME['raised'], fg=THEME['ink2'])
            for key, label in w['values'].items():
                v = c[key]
                label.configure(text=f"{v['text']} {v['unit']}".strip() if v['state'] != 'na' else '—',
                                fg=STATE_INK.get(v['state'], THEME['ink']))
            w['energy'].configure(text=c['energy'])
            if 'currents' in w:
                w['currents'].configure(text=c.get('currents', ''))

    def _redraw(self, snap, histories, end, ctx=None):
        status = snap['health']['status']
        window = self.app.window_s
        alpha = 1.0 if status == 'LIVE' else 0.5
        suffix = self.title_suffix(status)
        ink = THEME['ink'] if status == 'LIVE' else THEME['ink2']
        set_line(self.lines['applied_fraction'], histories.get('applied_fraction', []), end, 100.0, alpha)
        set_line(self.lines['requested_fraction'], histories.get('requested_fraction', []), end, 100.0, alpha)
        set_line(self.lines['throttle_prop'], histories.get('throttle', []), end, 100.0, alpha * 0.8)
        for band in self.limited or []:
            band.remove()
        self.limited = []
        # Shading only for genuine SOP derating (darker = larger reduction) and, hatched, for a limiter fault;
        # start-up / SOP-not-valid rows stay unshaded although propulsion is 0 there (display only).
        rows = [(h - end, kind, v) for h, (kind, v) in histories.get('propulsion_limit', [])]
        xs, trans = [p[0] for p in rows], self.ax_prop.get_xaxis_transform()
        for low, high, shade in LIMIT_SHADE_LEVELS:
            where = [k == 'SOP' and bl._finite(v) and low <= 1.0 - v < high for _x, k, v in rows]
            if any(where):
                self.limited.append(self.ax_prop.fill_between(xs, 0, 1, where=where, color=THEME['serious'],
                                                              transform=trans, alpha=shade, linewidth=0, step='post'))
        where = [k == 'FAULT' for _x, k, _v in rows]
        if any(where):
            self.limited.append(self.ax_prop.fill_between(xs, 0, 1, where=where, facecolor='none',
                                                          edgecolor=THEME['critical'], hatch='///', alpha=0.6,
                                                          transform=trans, linewidth=0, step='post'))
        self.ax_prop.set_title('Available propulsion [%]' + suffix, color=ink, fontsize=P1_TITLE_PT, loc='left',
                               fontweight='bold', pad=P1_TITLE_PAD_ROW)
        pack = set_line(self.lines['pack_power_kW'], histories.get('pack_power_kW', []), end, 1.0, alpha)
        cell = set_line(self.lines['cell_discharge_power_W'], histories.get('cell_discharge_power_W', []), end, 1.0,
                        alpha)
        for axis, values, floor in ((self.ax_pow, pack, 1.0), (self.pow_right, cell, 0.5)):
            limit = max([abs(v) for v in values] + [floor]) * 1.15
            axis.set_ylim(-limit, limit)
        if self.bands is not None:
            self.bands.remove()
        motor = [(h - end, v) for h, v in histories.get('motor_power_kW', []) if v is not None]
        self.bands = self.ax_pow.fill_between([p[0] for p in motor], 0, 1,
                                              where=[p[1] < -bl.DRIVE_POWER_W / 1000.0 for p in motor],
                                              transform=self.ax_pow.get_xaxis_transform(), color=THEME['regen_band'],
                                              alpha=0.2, linewidth=0, step='post')
        self.ax_pow.set_title('Power: pack and cell  (+ = discharging)' + suffix, color=ink, fontsize=P1_TITLE_PT,
                              loc='left', fontweight='bold', pad=P1_TITLE_PAD_ROW)
        self._redraw_trends(snap, histories, end, (ctx or {}).get('trends'), alpha, suffix, ink, window)
        self.ax_prop.set_xlim(-window, 0)
        self.canvas.draw_idle()

    def _redraw_trends(self, snap, histories, end, trends, alpha, suffix, ink, window):
        """Bottom row: whole-run SOC and temperature (minutes since the run start), with the start SOC, the current
        value, the first SOP limit and a band marking the window the top graphs show."""
        from matplotlib.ticker import MaxNLocator
        for artist in self.trend_artists:
            artist.remove()
        self.trend_artists = []
        tr = trends or {}
        if trends is None:          # no trend collector (e.g. a bare source): fall back to the plotted window
            tr = {'start': end - window if end is not None else None, 'from_running': False,
                  'soc': [(h, 100.0 * v) for h, v in histories.get('measured_soc', []) if v is not None],
                  'temp': [(h, v) for h, v in histories.get('temperature_C', []) if v is not None],
                  'injected': [(h, v) for h, v in histories.get('injected_temperature_C', []) if v is not None],
                  'sop_onset': None}
        start = tr.get('start')
        soc, temp = tr.get('soc') or [], tr.get('temp') or []
        injected = not temp and bool(tr.get('injected'))
        if injected:                     # no measured temperature: the labelled mock input instead
            temp = tr['injected']
        if start is None or end is None:
            now_min = 0.0
        else:
            now_min = max(0.0, (end - start) / 60.0)
        span = max(now_min, 2.0)                             # start with a 2 min axis, then zoom out
        xlabel = 'minutes since run start' if tr.get('from_running') else 'minutes since the first data read'
        cell_ink, mark = THEME['cell'], THEME['serious']

        def to_xy(series):
            pts = thin([((h - start) / 60.0, v) for h, v in series if end is None or h <= end + 1.0], 700)
            return [p[0] for p in pts], [p[1] for p in pts]

        for ax, line, series in ((self.ax_soc, self.lines['measured_soc'], soc),
                                 (self.ax_temp, self.lines['temperature_C'], temp)):
            xs, ys = to_xy(series) if start is not None else ([], [])
            line.set_data(xs, ys)
            line.set_alpha(alpha)
            ax.set_xlim(0, span * 1.06)                      # small right margin; the value label may extend past it
            ax.set_xlabel(xlabel, color=THEME['ink2'], fontsize=P1_LABEL_PT)
            if start is not None and end is not None:          # the 120 s the top graphs show
                band = ax.axvspan(max(0.0, (end - window - start) / 60.0), now_min, color=THEME['axis'], alpha=0.16,
                                  linewidth=0)
                self.trend_artists.append(band)

        # SOC: start line, current value, first SOP limit.
        init = (snap['soc'].get('initial_soc') or {}).get('value')
        init = 100.0 * init if bl._finite(init) else None
        if soc and start is not None:
            xs, ys = to_xy(soc)
            values = ys + ([init] if init is not None else [])
            self.ax_soc.yaxis.set_major_locator(MaxNLocator(3))
            self.ax_soc.set_ylim(*soc_axis_limits(values))
            self.soc_text.set_text('')
            if init is not None:
                self.trend_artists.append(self.ax_soc.axhline(init, color=THEME['ink2'], linewidth=1.0, linestyle='--'))
                self.trend_artists.append(self.ax_soc.annotate(f'start {init:.1f} %', (0.0, init), xytext=(4, -3),
                                                               textcoords='offset points', color=THEME['ink2'],
                                                               fontsize=P1_LABEL_PT - 1, va='top', ha='left'))
            dot, = self.ax_soc.plot([xs[-1]], [ys[-1]], 'o', color=cell_ink, markersize=6, alpha=alpha)
            self.trend_artists.append(dot)
            self.trend_artists.append(self.ax_soc.annotate(f'{ys[-1]:.1f} %', (xs[-1], ys[-1]), xytext=(6, 0),
                                                           textcoords='offset points', ha='left', va='center',
                                                           color=THEME['ink'], fontsize=P1_LABEL_PT, fontweight='bold'))
            onset = tr.get('sop_onset')
            if onset and onset[0] is not None:
                ox = (onset[0] - start) / 60.0
                self.trend_artists.append(self.ax_soc.axvline(ox, color=mark, linewidth=1.4, linestyle=':'))
                label = 'SOP limit' + (f' · {onset[1]:.1f} %' if onset[1] is not None else '')
                right = ox > 0.6 * span
                self.trend_artists.append(self.ax_soc.text(ox + (-0.01 if right else 0.01) * span, 0.06, label,
                                                           transform=self.ax_soc.get_xaxis_transform(), color=mark,
                                                           fontsize=P1_LABEL_PT - 0.5, fontweight='bold', va='bottom',
                                                           ha='right' if right else 'left'))
        else:
            self.ax_soc.set_ylim(0, 1)
            self.ax_soc.set_yticks([])
            self.soc_text.set_text(bl.NOT_AVAILABLE + '\nno Coulomb-counted cell SOC in this run\n'
                                   '(needs --propulsion-feedback)')
        self.ax_soc.set_title('Battery SOC [%] · cell CC' + suffix, color=ink, fontsize=P1_TITLE_PT, loc='left',
                              fontweight='bold')

        if temp and start is not None:
            self.ax_temp.yaxis.set_major_locator(MaxNLocator(3))
            autoscale(self.ax_temp, [v for _h, v in temp], floor=0.5)
            self.temp_text.set_text('')
            # Half width: short titles. The injected value stays labelled as MOCK, never as a measurement.
            title = 'Cell temp [°C] · INJECTED (MOCK)' if injected else 'Cell temperature [°C] · ESP32 RTD'
        else:
            self.ax_temp.set_ylim(0, 1)
            self.ax_temp.set_yticks([])                     # no axis values without a reading
            self.temp_text.set_text(bl.NOT_AVAILABLE + '\nno valid temperature sensor data in this run\n'
                                    '(RTD disabled, faulted or out of range)')
            title = 'Cell temperature [°C]'
        self.ax_temp.set_title(title + suffix, color=ink, fontsize=P1_TITLE_PT, loc='left', fontweight='bold')


class Page2Modeling(BasePage):
    title = '2  Modeling & Estimation'
    series = ('measured_soc', 'pack_soc', 'torcs_battery_soc', 'cell_voltage_V', 'sop_ocv_candidate_V', 'sop_max_discharge_A',
              'sop_voltage_constraint_A', 'requested_fraction', 'applied_fraction', 'sop_max_discharge_W')
    needs_validation = True

    def __init__(self, parent, app):
        super().__init__(parent, app)
        ui, tk = self.ui, self.tk
        body = tk.Frame(self.frame, bg=THEME['page'])
        body.pack(fill='both', expand=True, padx=ui.px(16), pady=(ui.px(8), ui.px(8)))
        cols = [tk.Frame(body, bg=THEME['page'], width=ui.px(w)) for w in (480, 560)]
        for i, c in enumerate(cols):
            c.pack(side='left', fill='y', padx=(0, ui.px(12)))
            c.pack_propagate(False)
        right = tk.Frame(body, bg=THEME['page'])
        right.pack(side='left', fill='both', expand=True)
        self._build_soc(cols[0])
        self._build_sop(cols[1])
        self._build_equations(right)

    def section(self, parent, text):
        self.label(parent, text, 13, THEME['coast_ink'], True, bg=THEME['page']).pack(fill='x', pady=(0, self.ui.px(6)))

    def _small_card(self, parent, title, kind=''):
        box = self.card(parent, padx=12, pady=8)
        head = self.tk.Frame(box, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, title, 11.5, THEME['ink2'], True).pack(side='left')
        k = self.label(head, kind, 9.5, THEME['ink2'], True)
        k.pack(side='right')
        value = self.label(box, bl.NOT_AVAILABLE, 24, bold=True)
        value.pack(fill='x')
        sub = self.label(box, '', 11, THEME['ink2'], wraplength=self.ui.px(210), justify='left')
        sub.pack(fill='x')
        return box, value, sub, k

    def _build_soc(self, col):
        ui, tk = self.ui, self.tk
        self.section(col, 'SOC ESTIMATION (CELL)')
        top = tk.Frame(col, bg=THEME['page'])
        top.pack(fill='x')
        top.columnconfigure(0, weight=1, uniform='s')
        top.columnconfigure(1, weight=1, uniform='s')
        b1, self.cc_value, self.cc_sub, self.cc_kind = self._small_card(top, 'CELL CC-SOC', 'ESTIMATE')
        b1.grid(row=0, column=0, sticky='nsew', padx=(0, ui.px(4)))
        b2, self.init_value, self.init_sub, _k = self._small_card(top, 'INITIAL SOC', 'CONFIG')
        b2.grid(row=0, column=1, sticky='nsew', padx=(ui.px(4), 0))
        self.cc_sub.configure(text='Coulomb count of the ESP32 cell current')
        ocv = self.card(col, padx=12, pady=8, border=THEME['axis'])
        ocv.pack(fill='x', pady=(ui.px(8), 0))
        head = tk.Frame(ocv, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'LAST OCV CHECK', 13, bold=True).pack(side='left')
        self.ocv_chip = self.label(head, '', 11, bold=True, padx=ui.px(8))
        self.ocv_chip.pack(side='right')
        line = tk.Frame(ocv, bg=THEME['surface'])
        line.pack(fill='x', pady=(ui.px(4), 0))
        for i, name in enumerate(('OCV-SOC', 'CC − OCV')):
            f = tk.Frame(line, bg=THEME['surface'])
            f.pack(side='left', padx=(0, ui.px(18)))
            self.label(f, name, 10.5, THEME['ink2'], True).pack(anchor='w')
            w = self.label(f, '—', 22, bold=True)
            w.pack(anchor='w')
            if i == 0:
                self.ocv_soc = w
            else:
                self.ocv_diff = w
        self.ocv_note = self.label(line, '', 11, THEME['coast_ink'], anchor='e', justify='right',
                                   wraplength=ui.px(200))
        self.ocv_note.pack(side='right')
        self.ocv_rule = self.label(ocv, '', 10, '#d9c48f', bg='#241d0a', wraplength=ui.px(440), justify='left',
                                   padx=ui.px(6), pady=ui.px(4))
        self.ocv_rule.pack(fill='x', pady=(ui.px(6), 0))
        plot = self.card(col, padx=6, pady=4)
        plot.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        self.fig_soc, self.canvas_soc = self.figure(plot, 4.7, 2.4)
        ax = self.ax_soc = self.fig_soc.add_subplot(1, 1, 1)
        style_axes(ax, ui)
        self.l_cc, = ax.plot([], [], color=THEME['cell'], linewidth=2.2, label='cell CC-SOC')
        self.l_pack, = ax.plot([], [], color=THEME['pack'], linewidth=1.6, label='TORCS battery SOC')
        self.l_echo, = ax.plot([], [], color=THEME['regen_ink'], linewidth=1.2, linestyle='--',
                               label='TORCS echo (unified)')
        self.m_qual, = ax.plot([], [], linestyle='none', marker='o', markersize=7, color=THEME['ink'],
                               label='OCV qualified')
        self.m_appr, = ax.plot([], [], linestyle='none', marker='o', markersize=7, markerfacecolor='none',
                               markeredgecolor=THEME['ink'], markeredgewidth=1.5, label='OCV approx.')
        legend_above(ax, None, 3, row=True)
        self.fig_soc.subplots_adjust(left=0.12, right=0.97, top=0.76, bottom=0.12)
        self.canvas_soc.get_tk_widget().pack(fill='both', expand=True)
        table = self.card(col, padx=12, pady=6)
        table.pack(fill='x', pady=(ui.px(8), 0))
        self.soc_rows = self.rows(table, 6, 11, 11.5, 9)

    def _build_sop(self, col):
        ui, tk = self.ui, self.tk
        self.section(col, 'SOP (DISCHARGE, CELL)')
        top = tk.Frame(col, bg=THEME['page'])
        top.pack(fill='x')
        self.sop_cards = {}
        for i, (key, title, kind) in enumerate((('sop', 'CELL SOP', 'ESTIMATE'),
                                                ('fraction', 'FRACTION REQ. / APPLIED', ''),
                                                ('limited', 'LIMITED BY SOP', 'COMPUTED'))):
            top.columnconfigure(i, weight=1, uniform='p')
            box, value, sub, _k = self._small_card(top, title, kind)
            value.configure(font=ui.font(21, True))
            sub.configure(wraplength=ui.px(160))
            box.grid(row=0, column=i, sticky='nsew', padx=(0 if i == 0 else ui.px(4), 0 if i == 2 else ui.px(4)))
            self.sop_cards[key] = (value, sub)
        self.sop_cards['fraction'][1].configure(text='applied = TORCS acknowledgement')
        box = self.card(col, padx=12, pady=8)
        box.pack(fill='x', pady=(ui.px(8), 0))
        head = tk.Frame(box, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'Allowed current = min of three', 13, bold=True).pack(side='left')
        self.label(head, 'smallest = binding', 10.5, THEME['ink2']).pack(side='right')
        grid = tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x', pady=(ui.px(4), 0))
        grid.columnconfigure(1, weight=1)
        self.bars = []
        for r in range(3):
            name = self.label(grid, '', 12, THEME['coast_ink'], width=19)
            name.grid(row=r, column=0, sticky='w', pady=ui.px(2))
            bar = self.bar(grid, 14)
            bar.grid(row=r, column=1, sticky='ew', padx=ui.px(8))
            value = self.label(grid, '', 12, bold=True, anchor='e', width=9)
            value.grid(row=r, column=2, sticky='e')
            self.bars.append((name, bar, value))
        chips = tk.Frame(box, bg=THEME['surface'])
        chips.pack(fill='x', pady=(ui.px(6), 0))
        self.binding_chip = self.label(chips, '', 11, bold=True, padx=ui.px(8), pady=ui.px(2))
        self.binding_chip.pack(side='left')
        self.reason_chip = self.label(chips, '', 10.5, THEME['coast_ink'], bg=THEME['raised'], padx=ui.px(8),
                                      pady=ui.px(2))
        self.reason_chip.pack(side='left', padx=ui.px(6))
        self.validity_chip = self.label(chips, '', 10.5, THEME['coast_ink'], bg=THEME['raised'], padx=ui.px(8),
                                        pady=ui.px(2))
        self.validity_chip.pack(side='left')
        self.temp_note = self.label(box, '', 10.5, THEME['ink2'], wraplength=ui.px(520), justify='left')
        self.temp_note.pack(fill='x', pady=(ui.px(4), 0))
        plot = self.card(col, padx=6, pady=4)
        plot.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        self.fig_sop, self.canvas_sop = self.figure(plot, 5.5, 4.4)
        axes = self.fig_sop.subplots(3, 1, sharex=True)
        self.ax_v, self.ax_i, self.ax_f = axes
        for ax in axes:
            style_axes(ax, ui)
        self.l_v, = self.ax_v.plot([], [], color=THEME['cell'], linewidth=1.8, label='V_cell (measured)')
        self.l_ocv, = self.ax_v.plot([], [], color=THEME['model'], linewidth=1.5, label='model OCV')
        self.vmin_line = self.ax_v.axhline(float('nan'), color=THEME['vmin'], linewidth=1.5, linestyle='--',
                                           label='V_min')
        self.l_allow, = self.ax_i.plot([], [], color=THEME['sop'], linewidth=2.0, label='I_allow (SOP)')
        self.l_iv, = self.ax_i.plot([], [], color=THEME['ink2'], linewidth=1.3, linestyle='--', label='I_V')
        self.l_req, = self.ax_f.plot([], [], color=THEME['ink2'], linewidth=1.4, linestyle='--',
                                     label='requested by SOP')
        self.l_app, = self.ax_f.plot([], [], color=THEME['drive'], linewidth=2.0, label='applied (TORCS)')
        for ax in axes:
            legend_above(ax, None, 3, row=True)
        self.ax_f.set_ylim(-3, 105)
        self.fig_sop.subplots_adjust(left=0.1, right=0.98, top=0.88, bottom=0.07, hspace=0.85)
        self.canvas_sop.get_tk_widget().pack(fill='both', expand=True)

    def _build_equations(self, col):
        ui, tk = self.ui, self.tk
        self.section(col, 'EQUATIONS (AS IMPLEMENTED)')
        box = self.card(col, padx=12, pady=8)
        box.pack(fill='both', expand=True)
        wrap = ui.px(460)
        for title, lines in EQUATIONS:
            self.label(box, title, 10.5, THEME['ink2'], True).pack(fill='x', pady=(ui.px(5), ui.px(2)))
            for text in lines:
                if text.startswith(('Δt', 'f rounded', 'Unified')):
                    self.label(box, text, 10, THEME['ink2'], wraplength=wrap, justify='left').pack(fill='x')
                else:
                    self.label(box, text, 12.5, family='Cambria', bg=THEME['eq_bg'], padx=ui.px(8),
                               pady=ui.px(2), wraplength=wrap, justify='left').pack(fill='x', pady=ui.px(1))
            if title.startswith('OCV'):
                self.policy = self.label(box, '', 10, THEME['ink2'], wraplength=wrap, justify='left')
                self.policy.pack(fill='x')
        sep = tk.Frame(box, bg=THEME['grid'], height=1)
        sep.pack(fill='x', pady=(ui.px(8), ui.px(4)))
        self.label(box, "VARIABLES (this run's config; NOT AVAILABLE if not recorded)", 10, THEME['ink2'], True).pack(
            fill='x')
        grid = tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x')
        grid.columnconfigure(1, weight=1)
        self.var_rows = []
        for r in range(10):
            a = self.label(grid, '', 11, family='Cambria')
            a.grid(row=r, column=0, sticky='w')
            b = self.label(grid, '', 10.5, THEME['ink2'])
            b.grid(row=r, column=1, sticky='w', padx=ui.px(8))
            c = self.label(grid, '', 11, bold=True, anchor='e')
            c.grid(row=r, column=2, sticky='e')
            self.var_rows.append((a, b, c))

    # ---- refresh
    def refresh(self, snap, histories, end, redraw_plots, validation=None, ctx=None):
        view = Page2Model.build(snap, validation, ctx)
        cc = view['cc']
        self.cc_value.configure(text=f"{cc['text']} {cc['unit']}".strip() if cc['state'] != 'na' else cc['text'],
                                fg=STATE_INK.get(cc['state']))
        init = view['initial']
        self.init_value.configure(text=f"{init['text']} {init['unit']}".strip() if init['state'] != 'na'
                                  else init['text'], fg=STATE_INK.get(init['state']))
        self.init_sub.configure(text=init['method'])
        o = view['ocv']
        self.ocv_chip.configure(text=o['qualification'] if o['qualification'] != 'NONE' else 'NO CHECK',
                                bg=THEME[o['role']], fg=bd.STATUS_TEXT_ON.get(o['role'], '#ffffff'))
        if o['show']:
            self.ocv_soc.configure(text=f"{o['ocv_soc'] * 100:.1f} %", fg=THEME['ink'])
            self.ocv_diff.configure(text=f"{o['difference_pp']:+.2f} %p" if o['difference_pp'] is not None else '—',
                                    fg=THEME['ink'])
            self.ocv_note.configure(text='independent estimate,\nnot ground truth')
        else:
            self.ocv_soc.configure(text='—', fg=THEME['dim'])
            self.ocv_diff.configure(text='—', fg=THEME['dim'])
            reasons = ', '.join(o['reasons'][:2])
            self.ocv_note.configure(text='Not an SOC check' + (f'\n{reasons}' if reasons else '')
                                    if o['qualification'] != 'NONE' else 'no OCV CHECK in this run')
        self.ocv_rule.configure(text='Values are shown only for APPROXIMATE or QUALIFIED checks. Not ground truth. '
                                     'Recorded only; the CC-SOC is never corrected.')
        self.fill_rows(self.soc_rows, view['table'])
        cards = view['cards']
        sop = cards['sop']
        for value, _sub in self.sop_cards.values():           # NOT AVAILABLE in a smaller size, so it fits
            value.configure(font=self.ui.font(21, True))
        for key in ('sop', 'fraction', 'limited'):
            if (sop if key == 'sop' else cards[key])['state'] == 'na':
                self.sop_cards[key][0].configure(font=self.ui.font(15, True))
        self.sop_cards['sop'][0].configure(text=f"{sop['text']} W" if sop['state'] != 'na' else sop['text'],
                                           fg=STATE_INK.get(sop['state']))
        self.sop_cards['fraction'][0].configure(text=cards['fraction']['text'], fg=STATE_INK.get(cards['fraction']['state']))
        self.sop_cards['limited'][0].configure(text=cards['limited']['text'], fg=STATE_INK.get(cards['limited']['state']))
        self.sop_cards['limited'][1].configure(text=cards['limited']['sub'])
        c = view['constraints']
        # bar scale: twice the SOP current (or I_max); a far larger constraint (often I_SOC) is drawn full length
        cap = 2.0 * max([c['allowed'] or 0.0] + [v for k, _l, v in c['bars'] if k == 'I_max' and v is not None] + [0.1])
        binding_key = {'MAX_DISCHARGE': 'I_max', 'VOLTAGE_FLOOR': 'I_V', 'SOC_RESERVE': 'I_SOC'}.get(c['binding'])
        for (name, bar, value), (key, label, v) in zip(self.bars, c['bars']):
            is_binding = key == binding_key
            name.configure(text=label, fg=THEME['ink'] if is_binding else THEME['coast_ink'],
                           font=self.ui.font(12, is_binding))
            if v is None:
                value.configure(text='—', fg=THEME['dim'])
                self.set_bar(bar, None, THEME['dim'])
            else:
                value.configure(text=f'{v:.2f} A' if v < 100 else f'{v:.0f} A',
                                fg=THEME['warning'] if is_binding else THEME['ink'])
                self.set_bar(bar, min(v, cap) / cap if cap else 0, THEME['warning'] if is_binding else '#5a5a5a')
        self.binding_chip.configure(text=f"BINDING: {c['label']}",
                                    bg=THEME['warning'] if c['binding'] not in (None, 'UNKNOWN') else THEME['neutral'],
                                    fg='#0b0b0b' if c['binding'] not in (None, 'UNKNOWN') else '#ffffff')
        r = view['reason']
        code = re.split(r'[:;]', r['raw'])[0].strip() if r['raw'] else bl.NOT_AVAILABLE   # full text: log / T line
        self.reason_chip.configure(text=f"model reason: {code}"[:60])
        self.validity_chip.configure(text=f"model: {view['validity']['text']}")
        self.temp_note.configure(text=view['temperature'] + '   ·   ' + (
            f"model OCV {view['ocv_model']['text']} ({view['ocv_model']['kind'] or 'MODEL EST.'})"))
        self.policy.configure(text=view['policy_text'])
        for (a, b, cw), (sym, meaning, value) in zip(self.var_rows, view['variables']):
            a.configure(text=sym)
            b.configure(text=meaning)
            cw.configure(text=value, fg=THEME['dim'] if value == bl.NOT_AVAILABLE else THEME['ink'])
        if redraw_plots:
            self._redraw(view, snap, histories, end)
        return view

    def _redraw(self, view, snap, histories, end):
        status = snap['health']['status']
        window = self.app.window_s
        alpha = 1.0 if status == 'LIVE' else 0.5
        suffix = self.title_suffix(status)
        ink = THEME['ink'] if status == 'LIVE' else THEME['ink2']
        fs = 10.5
        vals = set_line(self.l_cc, histories.get('measured_soc', []), end, 100.0, alpha)
        vals += set_line(self.l_pack, histories.get('pack_soc', []), end, 1.0, alpha)
        vals += set_line(self.l_echo, histories.get('torcs_battery_soc', []), end, 1.0, alpha)
        pts = [(h - end, v, q) for h, v, q in view['ocv_points'] if -window <= h - end <= 0]
        self.m_qual.set_data([p[0] for p in pts if p[2]], [p[1] for p in pts if p[2]])
        self.m_appr.set_data([p[0] for p in pts if not p[2]], [p[1] for p in pts if not p[2]])
        autoscale(self.ax_soc, vals + [p[1] for p in pts], floor=0.5)
        self.ax_soc.set_xlim(-window, 0)
        self.ax_soc.set_title('SOC history [%]' + suffix, color=ink, fontsize=fs, loc='left', fontweight='bold',
                              pad=2 * TITLE_PAD_ROW)
        v = set_line(self.l_v, histories.get('cell_voltage_V', []), end, 1.0, alpha)
        v += set_line(self.l_ocv, histories.get('sop_ocv_candidate_V', []), end, 1.0, alpha)
        if view['vmin'] is not None:
            self.vmin_line.set_ydata([view['vmin'][0]] * 2)
            self.vmin_line.set_label(view['vmin'][1])
            v.append(view['vmin'][0])
        else:
            self.vmin_line.set_ydata([float('nan')] * 2)
            self.vmin_line.set_label('V_min not in run config')
        legend_above(self.ax_v, None, 3, row=True)
        autoscale(self.ax_v, v, floor=0.01, pad_frac=0.15)
        self.ax_v.set_title('Cell voltage [V]' + suffix, color=ink, fontsize=fs, loc='left', fontweight='bold',
                            pad=TITLE_PAD_ROW)
        i = set_line(self.l_allow, histories.get('sop_max_discharge_A', []), end, 1.0, alpha)
        i += set_line(self.l_iv, histories.get('sop_voltage_constraint_A', []), end, 1.0, alpha)
        autoscale(self.ax_i, i + [0.0], floor=0.1)
        self.ax_i.set_title('SOP current limits [A]' + suffix, color=ink, fontsize=fs, loc='left', fontweight='bold',
                            pad=TITLE_PAD_ROW)
        set_line(self.l_req, histories.get('requested_fraction', []), end, 100.0, alpha)
        set_line(self.l_app, histories.get('applied_fraction', []), end, 100.0, alpha)
        self.ax_f.set_title('Propulsion fraction [%]' + suffix, color=ink, fontsize=fs, loc='left', fontweight='bold',
                            pad=TITLE_PAD_ROW)
        self.ax_f.set_xlim(-window, 0)
        self.canvas_soc.draw_idle()
        self.canvas_sop.draw_idle()


class Page3Bench(BasePage):
    title = '3  Bench & Electrical'
    series = ('pre_gain_torcs_A', 'demand_raw_A', 'requested_A', 'applied_A', 'cell_current_A', 'tracking_error_A',
              'kcl_residual_A', 'bk8500_minus_ch1_A', 'bk8500_minus_ch1_steady_A')
    needs_validation = True
    CHAIN = ('TORCS raw', '× gain', 'Stage clamp', 'E-load sat.', 'Slew (setpoint)', 'Measured CH3')

    def __init__(self, parent, app):
        super().__init__(parent, app)
        ui, tk = self.ui, self.tk
        body = tk.Frame(self.frame, bg=THEME['page'])
        body.pack(fill='both', expand=True, padx=ui.px(16), pady=(ui.px(8), ui.px(8)))
        left = tk.Frame(body, bg=THEME['page'], width=ui.px(760))
        left.pack(side='left', fill='y')
        left.pack_propagate(False)
        right = tk.Frame(body, bg=THEME['page'])
        right.pack(side='left', fill='both', expand=True, padx=(ui.px(12), 0))
        self._build_chain(left)
        self._build_plots(left)
        self._build_right(right)

    def _build_chain(self, col):
        ui, tk = self.ui, self.tk
        self.label(col, 'CURRENT CHAIN AND TRACKING  ·  cell current, + = charging', 13, THEME['coast_ink'], True,
                   bg=THEME['page']).pack(fill='x', pady=(0, ui.px(6)))
        box = self.card(col, padx=10, pady=8)
        box.pack(fill='x')
        head = tk.Frame(box, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'TORCS demand → cell current', 13, bold=True).pack(side='left')
        self.chain_note = self.label(head, '', 10, THEME['ink2'])
        self.chain_note.pack(side='right')
        self.chain_scaling = self.label(box, '', 11, THEME['coast_ink'])
        self.chain_scaling.pack(fill='x', pady=(ui.px(2), 0))
        steps = tk.Frame(box, bg=THEME['surface'])
        steps.pack(fill='x', pady=(ui.px(6), 0))
        self.steps = []
        for i, name in enumerate(self.CHAIN):
            steps.columnconfigure(i * 2, weight=1, uniform='step')
            f = tk.Frame(steps, bg=THEME['raised'], padx=ui.px(6), pady=ui.px(5),
                         highlightthickness=ui.px(1) if i == 5 else 0, highlightbackground=THEME['cell'])
            f.grid(row=0, column=i * 2, sticky='nsew')
            self.label(f, name.upper(), 9.5, THEME['ink2'], True, bg=THEME['raised']).pack(fill='x')
            v = self.label(f, '—', 14.5, bold=True, bg=THEME['raised'])
            v.pack(fill='x')
            d = self.label(f, '', 9.5, THEME['ink2'], bg=THEME['raised'])
            d.pack(fill='x')
            k = self.label(f, '', 8.5, THEME['ink2'], True, bg=THEME['raised'], wraplength=ui.px(80),
                           justify='left')
            k.pack(fill='x')
            self.steps.append((v, d, k))
            if i < 5:
                self.label(steps, '→', 14, THEME['dim']).grid(row=0, column=i * 2 + 1, padx=ui.px(2))
        counters = tk.Frame(box, bg=THEME['surface'])
        counters.pack(fill='x', pady=(ui.px(6), 0))
        self.counters = []
        for i in range(4):                                  # 2 x 2, so long counter texts are not cut
            counters.columnconfigure(i % 2, weight=1, uniform='cnt')
            w = self.label(counters, '', 10.5, THEME['coast_ink'])
            w.grid(row=i // 2, column=i % 2, sticky='w')
            self.counters.append(w)

    def _build_plots(self, col):
        ui = self.ui
        plot = self.card(col, padx=6, pady=4)
        plot.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        self.fig, self.canvas = self.figure(plot, 7.9, 5.3)
        grid = self.fig.add_gridspec(4, 1, height_ratios=[1.45, 0.9, 0.75, 0.75])
        self.ax_c = self.fig.add_subplot(grid[0])
        self.ax_e = self.fig.add_subplot(grid[1], sharex=self.ax_c)
        self.ax_k = self.fig.add_subplot(grid[2], sharex=self.ax_c)
        self.ax_rb = self.fig.add_subplot(grid[3], sharex=self.ax_c)
        for ax in (self.ax_c, self.ax_e, self.ax_k, self.ax_rb):
            style_axes(ax, ui)
        self.lines = {}
        for series, label, color, width, style in (
                ('pre_gain_torcs_A', 'TORCS raw', '#6b6b6b', 1.0, ':'),
                ('demand_raw_A', '× gain', '#9c9c9c', 1.0, '--'),
                ('requested_A', 'requested', THEME['request'], 2.0, '-'),
                ('applied_A', 'setpoint', THEME['drive'], 1.5, '-'),
                ('cell_current_A', 'measured', THEME['cell'], 1.8, '-')):
            self.lines[series], = self.ax_c.plot([], [], color=color, linewidth=width, linestyle=style, label=label)
        self.ax_c.axhline(0, color=THEME['axis'], linewidth=0.8)
        legend_above(self.ax_c, None, 5, row=True)
        self.lines['tracking_error_A'], = self.ax_e.plot([], [], color=THEME['drive'], linewidth=1.4)
        self.ax_e.axhline(0, color=THEME['axis'], linewidth=0.8)
        self.lines['kcl_residual_A'], = self.ax_k.plot([], [], color=THEME['regen'], linewidth=1.3)
        self.ax_k.axhline(0, color=THEME['axis'], linewidth=0.8)
        self.tol_lines = [self.ax_k.axhline(float('nan'), color=THEME['warning'], linewidth=0.9, linestyle='--')
                          for _ in range(2)]
        self.lines['bk8500_minus_ch1_A'], = self.ax_rb.plot([], [], linestyle='none', marker='o', markersize=2.5,
                                                            color=THEME['dim'], label='all pairs (incl. timing)')
        self.lines['bk8500_minus_ch1_steady_A'], = self.ax_rb.plot([], [], linestyle='none', marker='o',
                                                                   markersize=3.2, color=THEME['pack'],
                                                                   label='steady setpoint')
        self.ax_rb.axhline(0, color=THEME['axis'], linewidth=0.8)
        self.rb_text = self.ax_rb.text(0.5, 0.5, '', transform=self.ax_rb.transAxes, ha='center', va='center',
                                       color=THEME['ink2'], fontsize=8.5)
        self.ax_rb.set_xlabel('seconds before the latest data', color=THEME['ink2'], fontsize=8.5)
        for ax in (self.ax_c, self.ax_e, self.ax_k):
            ax.tick_params(labelbottom=False)
        self.fig.subplots_adjust(left=0.085, right=0.98, top=0.9, bottom=0.08, hspace=0.5)
        self.canvas.get_tk_widget().pack(fill='both', expand=True)

    def _build_right(self, col):
        ui, tk = self.ui, self.tk
        box = self.card(col, padx=12, pady=8)
        box.pack(fill='x')
        head = tk.Frame(box, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'Tracking metrics [mA]', 13, bold=True).pack(side='left')
        self.scope_chip = self.label(head, '', 10, bold=True, padx=ui.px(6))
        self.scope_chip.pack(side='right')
        grid = tk.Frame(box, bg=THEME['surface'])
        grid.pack(fill='x', pady=(ui.px(4), 0))
        grid.columnconfigure(0, weight=1)
        for c, text in enumerate(('segment', 'N', 'MAE', 'RMSE', 'P95', 'Max', 'Bias')):
            self.label(grid, text.upper(), 9.5, THEME['ink2'], True, anchor='e' if c else 'w').grid(
                row=0, column=c, sticky='ew', padx=(0, ui.px(6)))
        self.track_cells = []
        for r, (label, _c, _s) in enumerate(Tracking3.TRACKING_ROWS, start=1):
            self.label(grid, label, 11.5, THEME['coast_ink']).grid(row=r, column=0, sticky='w')
            row = [self.label(grid, '-', 11.5, bold=True, anchor='e', width=6) for _ in range(6)]
            for c, w in enumerate(row, start=1):
                w.grid(row=r, column=c, sticky='e', padx=(0, ui.px(6)))
            self.track_cells.append(row)
        self.track_note = self.label(box, '', 10, THEME['ink2'], wraplength=ui.px(720), justify='left')
        self.track_note.pack(fill='x', pady=(ui.px(4), 0))
        lower = tk.Frame(col, bg=THEME['page'])
        lower.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        lower.columnconfigure(0, weight=1, uniform='low')
        lower.columnconfigure(1, weight=1, uniform='low')
        lower.rowconfigure(0, weight=1)
        a = tk.Frame(lower, bg=THEME['page'])
        a.grid(row=0, column=0, sticky='nsew', padx=(0, ui.px(4)))
        b = tk.Frame(lower, bg=THEME['page'])
        b.grid(row=0, column=1, sticky='nsew', padx=(ui.px(4), 0))
        self.sense_rows, self.sense_kind = self._titled_rows(a, 'Sensing (ESP32 INA3221)', 5)
        kcl = self.card(a, padx=12, pady=8)
        kcl.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        head = tk.Frame(kcl, bg=THEME['surface'])
        head.pack(fill='x')
        self.label(head, 'KCL check', 13, bold=True).pack(side='left')
        self.kcl_tol = self.label(head, '', 10, THEME['ink2'])
        self.kcl_tol.pack(side='right')
        self.label(kcl, 'residual = I_PSU − I_e-load − I_cell  (CH2 − CH1 − CH3)', 11.5, family='Cambria',
                   bg=THEME['eq_bg'], padx=ui.px(6), pady=ui.px(2)).pack(fill='x', pady=(ui.px(4), ui.px(4)))
        self.kcl_rows = self.rows(kcl, 3, 11, 11.5, None)
        inst = self.card(b, padx=12, pady=8)
        inst.pack(fill='x')
        self.label(inst, 'Instruments  (setpoint ≠ measurement)', 13, bold=True).pack(fill='x', pady=(0, ui.px(4)))
        self.inst_rows = self.rows(inst, 5, 11, 11.5, None)
        self.inst_note = self.label(inst, '', 9.5, THEME['ink2'], wraplength=ui.px(340), justify='left')
        self.inst_note.pack(fill='x', pady=(ui.px(3), 0))
        src = self.card(b, padx=12, pady=8)
        src.pack(fill='both', expand=True, pady=(ui.px(8), 0))
        self.label(src, 'Data sources and validity', 13, bold=True).pack(fill='x')
        grid = tk.Frame(src, bg=THEME['surface'])
        grid.pack(fill='x', pady=(ui.px(4), 0))
        grid.columnconfigure(0, weight=1)
        self.src_rows = []
        for r in range(4):
            a1 = self.label(grid, '', 11, THEME['coast_ink'])
            a1.grid(row=r, column=0, sticky='w', pady=ui.px(1))
            b1 = self.label(grid, '', 11, bold=True, anchor='e')
            b1.grid(row=r, column=1, sticky='e', padx=ui.px(6))
            c1 = self.label(grid, '', 9.5, bold=True, padx=ui.px(5))
            c1.grid(row=r, column=2, sticky='e')
            self.src_rows.append((a1, b1, c1))
        self.src_note = self.label(src, '', 10, THEME['ink2'], wraplength=ui.px(340), justify='left')
        self.src_note.pack(fill='x', pady=(ui.px(4), 0))

    def _titled_rows(self, parent, title, n):
        """A card with a title, a kind label on the title line (for rows that share one kind) and n rows."""
        box = self.card(parent, padx=12, pady=8)
        box.pack(fill='x')
        head = self.tk.Frame(box, bg=THEME['surface'])
        head.pack(fill='x', pady=(0, self.ui.px(4)))
        self.label(head, title, 13, bold=True).pack(side='left')
        kind = self.label(head, '', 9.5, THEME['ink2'], True)
        kind.pack(side='right')
        return self.rows(box, n, 11, 11.5, None), kind

    def refresh(self, snap, histories, end, redraw_plots, validation=None, ctx=None):
        view = Page3Model.build(snap, validation, ctx)
        chain = view['chain']
        stages = chain['stages']
        for i, (v, d, k) in enumerate(self.steps):
            s = stages[i] if len(stages) == 6 else None
            if s is None:
                v.configure(text='—', fg=THEME['dim'])
                d.configure(text='')
                k.configure(text='')
                continue
            v.configure(text=s['value'] if s['value'] != bl.NOT_AVAILABLE else '—', fg=STATE_INK.get(s['state']))
            d.configure(text=s['change'])
            k.configure(text=s['kind'])
        self.chain_note.configure(text=chain['note'].split('. TORCS raw')[0] if len(stages) == 6
                                  else stages[0]['stage'])
        self.chain_scaling.configure(text=f"{view['scaling']['text']}   ·   source: {view['scaling_source']}")
        for w, row in zip(self.counters, chain['counters']):
            w.configure(text=f"{row['label']}: {row['text']}", fg=THEME['dim'] if row['state'] == 'na'
                        else THEME['coast_ink'])
        trk = view['tracking']
        for cells, row in zip(self.track_cells, trk['rows']):
            for w, text in zip(cells, row['cells']):
                w.configure(text=text, fg=STATE_INK['na'] if row['state'] == 'na' else (
                    THEME['ink'] if view['status'] == 'LIVE' else THEME['ink2']))
        band = view['band_A']
        self.track_note.configure(
            text=f"Delay estimate: {trk['delay']}   ·   discharge / charge request = request below / above "
                 f"∓{band * 1000:g} mA (request sign, not the vehicle drive state)   ·   valid samples: RUNNING, cell "
                 'connected, fresh command, complete ESP32 values' if bl._finite(band) else trk['delay'])
        self.chip(self.scope_chip, view['scope'])
        s = view['sensing']
        measured = [s['CH1 e-load'], s['CH2 PSU'], dict(s['CH3 cell'], label='CH3 cell (+ charge)'), s['Cell voltage']]
        kinds = {r['kind'] for r in measured if r['state'] != 'na'}
        shared = kinds.pop() if len(kinds) == 1 else ''          # one kind for the four channels: on the title line
        self.sense_kind.configure(text=shared)
        self.fill_rows(self.sense_rows, [dict(r, kind='' if shared and r['kind'] == shared else r['kind'])
                                         for r in measured] + [s['CH1 vs setpoint']])
        self.kcl_tol.configure(text=f"tolerance ±{view['kcl_tolerance']} (config)" if view['kcl_tolerance'] !=
                               bl.NOT_AVAILABLE else 'tolerance not in run config')
        self.fill_rows(self.kcl_rows, [dict(s['KCL residual (now)'], label='Residual now'),
                                       dict(s['KCL residual (run)'], label='Residual (run)'),
                                       dict(s['Pre-arm offsets'], label='Offsets CH1/2/3', kind='ESTIMATE'
                                            if s['Pre-arm offsets']['state'] != 'na' else '')])
        self.fill_rows(self.inst_rows, view['instruments'])
        self.inst_note.configure(text=view['readback']['note'],
                                 fg=THEME['warning'] if view['readback'].get('sign') == 'SIGN_MISMATCH'
                                 or view['readback']['status'] == 'STOPPED' else THEME['ink2'])
        for (a, b, c), src in zip(self.src_rows, view['sources']):
            a.configure(text=src['label'])
            b.configure(text=src['age'])
            c.configure(text=src['text'], bg=THEME[src['role']], fg=bd.STATUS_TEXT_ON.get(src['role'], '#ffffff'))
        reader = self.app.source.error
        self.src_note.configure(text=f"skipped at open: {view['skipped']}  ·  invalid lines: {view['invalid_lines']}"
                                + (f'  ·  reader error: {reader}' if reader else ''),
                                fg=THEME['warning'] if reader else THEME['ink2'])
        if redraw_plots:
            self._redraw(view, snap, histories, end)
        return view

    def _redraw(self, view, snap, histories, end):
        status = snap['health']['status']
        window = self.app.window_s
        alpha = 1.0 if status == 'LIVE' else 0.5
        suffix = self.title_suffix(status)
        ink = THEME['ink'] if status == 'LIVE' else THEME['ink2']
        fs = 10.5
        vals = []
        for series in ('pre_gain_torcs_A', 'demand_raw_A', 'requested_A', 'applied_A', 'cell_current_A'):
            vals += set_line(self.lines[series], histories.get(series, []), end, 1.0, alpha)
        autoscale(self.ax_c, vals + [0.0], floor=0.05)
        self.ax_c.set_title('Cell current: requested (COMMANDED) vs measured (ESP32) [A]' + suffix, color=ink,
                            fontsize=fs, loc='left', fontweight='bold', pad=TITLE_PAD_ROW)
        e = set_line(self.lines['tracking_error_A'], histories.get('tracking_error_A', []), end, 1000.0, alpha)
        autoscale(self.ax_e, e + [0.0], floor=5.0)
        self.ax_e.set_title('Tracking error, measured − requested [mA]' + suffix, color=ink, fontsize=fs, loc='left',
                            fontweight='bold')
        k = set_line(self.lines['kcl_residual_A'], histories.get('kcl_residual_A', []), end, 1000.0, alpha)
        tol = view['kcl_tolerance_A']
        for line, sign in zip(self.tol_lines, (1, -1)):
            line.set_ydata([sign * tol * 1000] * 2 if tol else [float('nan')] * 2)
        autoscale(self.ax_k, k + [0.0], floor=5.0)
        self.ax_k.set_title('KCL residual [mA]' + suffix, color=ink, fontsize=fs, loc='left', fontweight='bold')
        rb_all = set_line(self.lines['bk8500_minus_ch1_A'], histories.get('bk8500_minus_ch1_A', []), end, 1000.0, alpha)
        rb_steady = set_line(self.lines['bk8500_minus_ch1_steady_A'], histories.get('bk8500_minus_ch1_steady_A', []),
                             end, 1000.0, alpha)
        autoscale(self.ax_rb, rb_all + rb_steady + [0.0], floor=5.0)
        note = view['readback']['plot_note'] or ('' if rb_all else 'no paired readback in this window')
        self.rb_text.set_text(note)
        self.ax_rb.set_title('BK8500 − ESP32 CH1, e-load [mA]  (grey: setpoint changing)' + suffix, color=ink,
                             fontsize=fs, loc='left', fontweight='bold')
        self.ax_c.set_xlim(-window, 0)
        self.canvas.draw_idle()


PAGES3 = [Page1Main, Page2Modeling, Page3Bench]


def parse_geometry(geometry, default=(BASE_W, BASE_H)):
    m = re.match(r'^\s*(\d+)x(\d+)', geometry or '')
    return (int(m.group(1)), int(m.group(2))) if m else default


class Dashboard3App:
    """Tk window: header (run mode, data state, run), notebook with the three pages. Optionally Pages 2 and 3
    in a second window (its own notebook) that shares the one log reader."""

    def __init__(self, source, refresh_ms=150, plot_ms=500, window_s=120.0, geometry='1600x900', second_window=False,
                 window_geometry='1600x900', pages=PAGES3):
        import tkinter as tk
        from tkinter import ttk
        self.source, self.refresh_ms, self.plot_ms, self.window_s = source, refresh_ms, plot_ms, window_s
        w, h = parse_geometry(geometry)
        self.ui = UI(max(0.75, min(1.6, min(w / BASE_W, h / BASE_H))))
        self.root = tk.Tk()
        # All fonts are in pixels (UI.font). A fixed Tk scaling of 96 dpi keeps matplotlib's Tk canvas from
        # enlarging the plots again on a scaled display (it multiplies by tk scaling / (96/72)).
        self.root.tk.call('tk', 'scaling', 96 / 72)
        self.root.title('APS380 Battery Bench Dashboard (read-only, 3-page)')
        self.root.configure(bg=THEME['page'])
        if geometry:
            self.root.geometry(geometry)
        self.root.minsize(1280, 720)
        style = ttk.Style(self.root)
        style.theme_use('clam')
        style.configure('D3.TNotebook', background=THEME['page'], borderwidth=0, tabmargins=(self.ui.px(14), 0, 0, 0))
        style.configure('D3.TNotebook.Tab', background=THEME['raised'], foreground=THEME['ink2'],
                        padding=(self.ui.px(16), self.ui.px(6)), font=self.ui.font(14, True), borderwidth=0)
        style.map('D3.TNotebook.Tab', background=[('selected', THEME['surface'])],
                  foreground=[('selected', THEME['ink'])])
        self.header = self._build_header(self.root, self.ui)
        tk.Label(self.root, bg=THEME['page'], fg=THEME['dim'], font=self.ui.font(10), anchor='w',
                 text='Read-only display: it only reads the run logs and never sends commands; closing it does not '
                      'affect the bench.').pack(side='bottom', fill='x', padx=self.ui.px(16), pady=(0, self.ui.px(3)))
        self.notebook = ttk.Notebook(self.root, style='D3.TNotebook')
        self.notebook.pack(fill='both', expand=True)
        self.pages = []
        main_pages = pages[:1] if second_window else pages
        for page_cls in main_pages:
            frame = tk.Frame(self.notebook, bg=THEME['page'])
            self.notebook.add(frame, text=page_cls.title)
            self.pages.append(page_cls(frame, self))
        self.second = None
        if second_window:
            self.second = self._open_second(tk, ttk, pages[1:], window_geometry)
        self.last_plot = 0.0
        self.last_run = None
        self._validation = None
        self._shown = None
        self.closed = False
        self.job = None
        self.last_view = None
        self.last_views = []
        self.root.protocol('WM_DELETE_WINDOW', self.close)

    def _build_header(self, parent, ui):
        tk = __import__('tkinter')
        bar = tk.Frame(parent, bg=THEME['page'])
        bar.pack(fill='x', padx=ui.px(16), pady=(ui.px(8), ui.px(4)))
        tk.Label(bar, text='APS380 Battery Bench', bg=THEME['page'], fg=THEME['ink'],
                 font=ui.font(21, True)).pack(side='left')
        run = tk.Label(bar, bg=THEME['page'], fg=THEME['ink2'], font=ui.font(13))
        run.pack(side='left', padx=ui.px(16))
        widgets = {'run': run}
        for key, title in (('time', 'RUN TIME'), ('data', 'DATA'), ('mode', 'RUN MODE')):
            col = tk.Frame(bar, bg=THEME['page'])
            col.pack(side='right', padx=(ui.px(14), 0))
            tk.Label(col, text=title, bg=THEME['page'], fg=THEME['ink2'], font=ui.font(10)).pack(anchor='e')
            if key == 'time':
                w = tk.Label(col, bg=THEME['page'], fg=THEME['ink'], font=ui.font(16, True))
            else:
                w = tk.Label(col, font=ui.font(14, True), padx=ui.px(10), pady=ui.px(2), highlightthickness=1)
            w.pack(anchor='e')
            widgets[key] = w
        return widgets

    def _open_second(self, tk, ttk, pages, geometry):
        win = tk.Toplevel(self.root)
        win.title('APS380 Pages 2 and 3 (read-only)')
        win.configure(bg=THEME['page'])
        if geometry:
            win.geometry(geometry)
        header = self._build_header(win, self.ui)
        nb = ttk.Notebook(win, style='D3.TNotebook')
        nb.pack(fill='both', expand=True)
        built = []
        for page_cls in pages:
            frame = tk.Frame(nb, bg=THEME['page'])
            nb.add(frame, text=page_cls.title)
            built.append(page_cls(frame, self))
        entry = {'window': win, 'notebook': nb, 'pages': built, 'header': header}
        win.protocol('WM_DELETE_WINDOW', lambda: self._close_second())
        return entry

    def _close_second(self):
        if self.second is not None:
            self.second['window'].destroy()
            self.second = None

    def visible_pages(self):
        pages = [self.pages[self.notebook.index(self.notebook.select())]] if self.pages else []
        if self.second is not None:
            nb = self.second['notebook']
            pages.append(self.second['pages'][nb.index(nb.select())])
        return pages

    def _paint_header(self, header, snap, ctx):
        mode = ctx['mode']
        palette = {'HARDWARE': ('hardware_bg', 'hardware_ink', 'drive'), 'MOCK': ('mock_bg', 'mock_ink', 'warning'),
                   'REPLAY': ('replay_bg', 'replay_ink', 'pack')}.get(mode['mode'], ('raised', 'ink2', 'axis'))
        header['mode'].configure(text=mode['text'], bg=THEME[palette[0]], fg=THEME[palette[1]],
                                 highlightbackground=THEME[palette[2]])
        chip = data_chip(snap, mode)
        role = chip['role']
        if mode['mode'] == 'REPLAY' and chip['text'] in ('PLAYBACK', 'PAUSED'):
            header['data'].configure(text=f"{chip['icon']} {chip['text']}", bg=THEME['raised'], fg=THEME['ink'],
                                     highlightbackground=THEME['pack'])
        else:
            header['data'].configure(text=f"{chip['icon']} {chip['text']}", bg=THEME[role],
                                     fg=bd.STATUS_TEXT_ON.get(role, '#ffffff'), highlightbackground=THEME[role])
        name = snap['run'].get('name') or 'no run'
        if mode['mode'] == 'REPLAY':
            name = f"replay of {mode.get('source_run')}  ·  folder {name}"
        else:
            run = bd.MainPageModel.header(snap)['run']
            name = run
        sc = ctx.get('scaling')
        if sc:
            name += f"  ·  r {sc['ratio']:.3g}"
        uni = unified_view(snap, sc, ctx.get('mode'))
        if uni['unified']:
            name += '  ·  unified SOC' + ('' if uni['state'] == 'UNIFIED' else ' (waiting)') + (
                f" ({uni['qualifier']})" if uni['qualifier'] else '')
        header['run'].configure(text=name[:90] + (f"   ·   reader error: {self.source.error}"[:60]
                                                  if self.source.error else ''))
        el = ctx.get('elapsed_s')
        header['time'].configure(text='--:--' if el is None or el < 0 else
                                 f'{int(el // 3600)}:{int(el % 3600 // 60):02d}:{int(el % 60):02d}' if el >= 3600
                                 else f'{int(el // 60):02d}:{int(el % 60):02d}')

    def tick(self):
        """One refresh of the visible pages; called by the Tk timer (and directly by tests)."""
        if self.closed:
            return None
        now = time.perf_counter()
        visible = self.visible_pages()
        series = sorted({s for p in visible for s in p.series})
        wants_validation = any(p.needs_validation for p in visible)
        # Plot histories and the validation summary are the costly reads: only when the plots are redrawn
        # (every plot_ms); in between the pages refresh their numbers with the last summary.
        shown = [id(p) for p in visible]
        redraw = now - self.last_plot >= self.plot_ms / 1000.0 or shown != self._shown   # a page switch draws at once
        self._shown = shown
        need_validation = wants_validation and (redraw or self._validation is None)
        snap, histories, end, validation, ctx = self.source.read3(series if redraw else (), self.window_s,
                                                                  need_validation)
        run_changed = self.last_run is not None and snap['run'].get('name') != self.last_run
        if run_changed and not redraw:          # redraw at once, so no plot of the previous run stays on screen
            redraw = True
            snap, histories, end, validation, ctx = self.source.read3(series, self.window_s, wants_validation)
        if wants_validation:
            if validation is not None:
                self._validation = validation
            validation = self._validation
        self._paint_header(self.header, snap, ctx)
        if self.second is not None:
            self._paint_header(self.second['header'], snap, ctx)
        self.last_run = snap['run'].get('name')
        if redraw:
            self.last_plot = now
        views = [p.refresh(snap, histories, end, redraw, validation=validation, ctx=ctx) for p in visible]
        self.last_views = views
        self.last_view = views[0] if views else None
        self.last_ctx = ctx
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


def enable_dpi_awareness():
    """Use physical pixels on a scaled Windows display (e.g. 125 %), so 1600x900 means 1600x900 pixels."""
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            ctypes.windll.user32.SetProcessDPIAware()
    except (AttributeError, OSError, ImportError):
        pass


def build_source(args, threaded=True):
    backfill = None if args.from_start else 4_000_000
    live = (bl.BenchLive(run_dir=args.run, backfill_bytes=backfill) if args.run
            else bl.BenchLive(root=args.root or bl.DEFAULT_ROOT, backfill_bytes=backfill))
    validation = bv.ValidationAccumulator(config_fn=lambda: live.config)
    events = SocEventCounter()
    trends = RunTrends()
    live.add_listener(validation)             # one reader feeds every page and window
    live.add_listener(events)
    live.add_listener(trends)
    return LiveSource3(live, period_s=min(0.1, args.refresh_ms / 1000.0), threaded=threaded, validation=validation,
                       soc_events=events, trends=trends)


def run(args):
    """Entry point from bench_dashboard.main(--layout 3page)."""
    enable_dpi_awareness()
    source = build_source(args)
    app = Dashboard3App(source, args.refresh_ms, args.plot_ms, args.window_s, args.geometry,
                        second_window=args.page2_window, window_geometry=args.geometry2)
    try:
        app.run()
    finally:
        source.close()
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(bd.main(['--layout', '3page'] + sys.argv[1:]))
