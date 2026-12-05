"""Final-results figures and tables from the 2026-12-02 and 2026-12-04 lab runs (read-only on the archived copies).

usage: python make_final_figures.py <archive 2026-12-02_lab> <archive 2026-12-04_lab> <out_dir> [cache_dir]

Outputs r1..r8 PNG, APS380_final_results_figures.pdf and the CSV tables behind every figure. The aggregation rules for
launches, power/torque bins, laps and tracking error are the ones of docs/figures/lab_2026-12-02/make_figures.py; the
loader keeps only the fields it needs because one 2026-12-04 telemetry file is 409 MB. The optional cache_dir stores
the reduced rows (pickle) so that a second run does not parse the logs again.
Track: TORCS e-speedway, centre-line length 4,103.8 m (from tracks/oval/e-speedway.xml).
"""
import bisect
import csv
import json
import math
import pickle
import sys
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

a02, a04, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
cache = Path(sys.argv[4]) if len(sys.argv) > 4 else None
out.mkdir(parents=True, exist_ok=True)
repo = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(repo / 'bench' / 'battery'), str(repo / 'aps380_torcs_starter')]
import battery_feedback as bf                                    # noqa: E402
from cell_soc import load_reference                              # noqa: E402
from charge_sop import ChargeEstimator, load_charge_parameters   # noqa: E402

TRACK_M = 1800 + 4 * (400 + 300 + 400) * math.pi / 6
RUNS = [('12-02 R1', a02, '20261202_140036', '6A'), ('12-02 R2', a02, '20261202_141411', '10A'),
        ('12-02 R3', a02, '20261202_143010', '6A'), ('12-02 R4', a02, '20261202_144226', '10A'),
        ('12-04 R1', a04, '20261204_131901', '10A'), ('12-04 R2', a04, '20261204_135314', '10A'),
        ('12-04 R3', a04, '20261204_142440', '10A'), ('12-04 R4', a04, '20261204_143729', '6A')]
NOTES = {'12-02 R2': 'FAULT_STALE 34 s at race start (RESET POWER)',
         '12-04 R1': 'FAULT_INVALID (TORCS packet), then ESP32 sample gap 0.53 s -> SAFE_HOLD',
         '12-04 R2': 'ESP32 USB unplugged -> SAFE_HOLD, forced exit'}
# Rested cell voltage after the last 2026-12-04 run (DMM at the cell, bench off): (minutes after the run, volts)
RESTED_1204 = [(5, 3.767), (10, 3.775)]
CEILING_A = {'6A': 6.5, '10A': 10.0}
V_MIN, V_MAX, CHARGE_MAX_A = 3.0, 4.18, 1.0
V_NOM, E_CELL_WH, E_PACK_WH = 3.65, 3.65 * 3.5, 50000.0
RATIO, RATIO_CHG = {'6A': 0.39, '10A': 0.65}, 0.27
K = {p: RATIO[p] * E_CELL_WH / E_PACK_WH for p in RATIO}
K_CHG = RATIO_CHG * E_CELL_WH / E_PACK_WH
COL = {'6A': '#257de0', '10A': '#f47230'}
MRK = {'6A': 'o', '10A': 's'}
INK, MUTED, GRID, LIMIT = '#1f1f1f', '#6b6b6b', '#e6e6e6', '#7b5ea7'
plt.rcParams.update({'font.size': 10, 'axes.edgecolor': '#bdbdbd', 'axes.labelcolor': INK, 'xtick.color': MUTED,
                     'ytick.color': MUTED, 'axes.titleweight': 'bold', 'axes.titlesize': 11, 'axes.titlelocation': 'left'})
KEEP = ('time_s', 'speed_mps', 'throttle', 'brake', 'longitudinal_mps', 'motor_power_W', 'motor_torque_Nm', 'motor_radps',
        'pack_power_W', 'measured_soc', 'vehicle_limit_state', 'vehicle_limit_requested_fraction', 'sop_motor_allowable_W',
        'sop_max_discharge_A', 'cell_current_unclamped_A', 'received_qpc_s', 'charge_sop_max_charge_A',
        'charge_sop_binding', 'charge_regen_shaft_allowable_W', 'sop_cell_per_pack_scale', 'charge_cell_per_pack_scale')
num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool)


def style(ax):
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ('top', 'right'):
        ax.spines[s].set_visible(False)


def load(arch, rid):
    """Telemetry rows (reduced), RUNNING control cycles and the SOC_FINAL record of one run."""
    pkl = cache / f'{rid}.pkl' if cache else None
    if pkl and pkl.exists():
        return pickle.loads(pkl.read_bytes())
    d = arch / 'battery-bench' / rid
    rows, cyc, final = [], [], {}
    with open(d / 'telemetry/received.jsonl', encoding='utf-8') as fh:
        for line in fh:
            if '"row"' not in line:
                continue
            try:
                r = json.loads(line).get('row')
            except ValueError:
                continue
            if r and num(r.get('speed_mps')) and num(r.get('time_s')):
                rows.append({k: r.get(k) for k in KEEP})
    with open(d / 'control.jsonl', encoding='utf-8') as fh:
        for line in fh:
            try:
                c = json.loads(line)
            except ValueError:
                continue
            if c.get('event') == 'cycle' and c.get('state') == 'RUNNING' and num(c.get('i_cell')) \
                    and num(c.get('request_A')) and num(c.get('v_cell')):
                cyc.append({k: c[k] for k in ('host_s', 'i_cell', 'request_A', 'v_cell')})
            elif c.get('event') == 'SOC_FINAL':
                final = {k: c.get(k) for k in ('soc', 'initial_soc', 'bench_state_at_exit', 'exit_clean')}
    if pkl:
        cache.mkdir(parents=True, exist_ok=True)
        pkl.write_bytes(pickle.dumps((rows, cyc, final)))
    return rows, cyc, final


data = {name: (prof,) + load(arch, rid) for name, arch, rid, prof in RUNS}
soc = lambda r: 100 * r['measured_soc'] if num(r.get('measured_soc')) else None
ref = load_reference()
CHG = ChargeEstimator(load_charge_parameters(bf.DEFAULT_CHARGE_SOP_CONFIG), bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_6A), ref)
figs, tables = [], {}


def window(cyc, t0, t1):
    hs = [c['host_s'] for c in cyc]
    return cyc[bisect.bisect_left(hs, t0):bisect.bisect_right(hs, t1)]


# ---------------------------------------------------------------- launches (used by R1 and R4)
launches = []
for name, (prof, rows, _, _) in data.items():
    i = 0
    while i < len(rows) - 1:
        if rows[i]['speed_mps'] < 3 and (rows[i].get('throttle') or 0) > 0.95:
            j = i
            while j < len(rows) - 1 and (rows[j].get('throttle') or 0) > 0.9 and rows[j]['speed_mps'] < 27.78:
                j += 1
            if rows[j]['speed_mps'] >= 27.78:
                k = j
                while k < len(rows) - 1 and rows[k]['time_s'] - rows[i]['time_s'] < 25 \
                        and (rows[k].get('throttle') or 0) > 0.9:
                    k += 1
                launches.append(dict(run=name, profile=prof, soc=soc(rows[i]),
                                     fraction=rows[i].get('vehicle_limit_requested_fraction') or 1.0,
                                     t0_100=rows[j]['time_s'] - rows[i]['time_s'], host_s=rows[i]['received_qpc_s'],
                                     trace=[(r['time_s'] - rows[i]['time_s'], 3.6 * r['speed_mps']) for r in rows[i:k]]))
            i = j + 1
        else:
            i += 1

# ---------------------------------------------------------------- regeneration events (used by R2, R7, R8)
# An event is a continuous stretch of motor regeneration above 5 m/s while the limiter is ACTIVE. "Full request" means the
# accelerator is fully released above the motor base speed: the vehicle model then asks for its 60 kW regeneration cap,
# so whatever is delivered below 60 kW was cut by the charge SOP. "Settled" means the measured cell current reached the
# requested charge current: the e-load slews at 5 A/s, so after a hard acceleration a short event ends before it does.
regen = []
for name, (prof, rows, cyc, _) in data.items():
    ep, last_end = [], -1e9
    for r in rows + [None]:
        if r is not None and num(r.get('motor_power_W')) and r['motor_power_W'] < -500 and r['speed_mps'] > 5 \
                and r.get('vehicle_limit_state') == 'ACTIVE' and num(r.get('received_qpc_s')) and soc(r) is not None:
            ep.append(r)
            continue
        if len(ep) >= 25:
            full = [q for q in ep if (q.get('throttle') or 0) < 0.01 and (q.get('motor_radps') or 0) > 650]
            t0, t1 = ep[0]['received_qpc_s'], ep[-1]['received_qpc_s']
            win = window(cyc, t0 + 0.5, t1 + 0.3)
            if win:
                meas, req = max(c['i_cell'] for c in win), max(c['request_A'] for c in win)
                regen.append(dict(run=name, profile=prof, soc_pct=round(soc(ep[0]), 2), duration_s=round(len(ep) / 50, 1),
                                  full_request_s=round(len(full) / 50, 1), start_speed_kmh=round(3.6 * ep[0]['speed_mps']),
                                  peak_regen_motor_kW=round(-min(q['motor_power_W'] for q in ep) / 1e3, 1),
                                  allowed_charge_A=round(max(q['charge_sop_max_charge_A'] for q in ep), 3),
                                  requested_peak_charge_A=round(req, 3), measured_peak_charge_A=round(meas, 3),
                                  settled=meas >= req - 0.1, peak_cell_V=round(max(c['v_cell'] for c in win), 3),
                                  binding='+'.join(sorted({q['charge_sop_binding'] for q in ep})),
                                  clean_start=t0 - last_end > 2.0, host_s=t0))
        if ep:
            last_end = ep[-1]['received_qpc_s']
        ep = []
full_regen = [e for e in regen if e['full_request_s'] >= 1.0 and e['settled']]

# ---------------------------------------------------------------- R1: power profile and scaling
fig = plt.figure(figsize=(13, 6.2), dpi=130)
gs = fig.add_gridspec(3, 2, width_ratios=(1, 1.25), hspace=0.18, wspace=0.2, left=0.06, right=0.985, top=0.93, bottom=0.14)
a = fig.add_subplot(gs[:, 0])
dev = {}
for prof in ('6A', '10A'):
    xs, ys = [], []
    for name, (p, rows, _, _) in data.items():
        if p != prof:
            continue
        for r in rows:
            if not (num(r.get('pack_power_W')) and num(r.get('cell_current_unclamped_A'))):
                continue
            pk = r['pack_power_W']
            theory = -pk * (K[prof] if pk >= 0 else K_CHG) / V_NOM
            dev[prof] = max(dev.get(prof, 0.0), abs(r['cell_current_unclamped_A'] - theory))
        sub = [r for r in rows[::9] if num(r.get('pack_power_W')) and num(r.get('cell_current_unclamped_A'))
               and r.get('vehicle_limit_state') == 'ACTIVE']
        xs += [r['pack_power_W'] / 1e3 for r in sub]
        ys += [r['cell_current_unclamped_A'] for r in sub]
    a.scatter(xs, ys, s=5, color=COL[prof], alpha=0.35, linewidth=0, label=f'{prof} logged requests', rasterized=True)
    pp = [0, 240]
    a.plot(pp, [-1e3 * q * K[prof] / V_NOM for q in pp], color=COL[prof], linewidth=1, linestyle='--')
a.plot([-60, 0], [60e3 * K_CHG / V_NOM, 0], color=MUTED, linewidth=1, linestyle='--')
for p in ('6A', '10A'):
    a.axhline(-CEILING_A[p], color=COL[p], linewidth=1, linestyle=':')
    a.text(-55, -CEILING_A[p] + 0.15, f'{p} discharge ceiling {CEILING_A[p]:g} A', fontsize=8.5, color=MUTED)
a.axhline(CHARGE_MAX_A, color=MUTED, linewidth=1, linestyle=':')
a.text(60, CHARGE_MAX_A + 0.15, 'charge limit 1 A', fontsize=8.5, color=MUTED)
a.set(xlabel='TORCS pack power [kW]  (− = regeneration)', ylabel='Requested cell current [A]  (+ charge / − discharge)',
      xlim=(-65, 245), ylim=(-11, 2))
a.set_title('Pack power to cell current (all runs)')
a.legend(frameon=False, loc='upper right', bbox_to_anchor=(1.0, 0.9), fontsize=8.5, markerscale=3)
style(a)
L0 = next(L for L in launches if L['run'] == '12-04 R1')
prof, rows, cyc, _ = data['12-04 R1']
t0 = L0['host_s'] - 5
rw = [r for r in rows if num(r.get('received_qpc_s')) and t0 <= r['received_qpc_s'] <= t0 + 100]
cw = window(cyc, t0, t0 + 100)
b1, b2, b3 = (fig.add_subplot(gs[i, 1]) for i in range(3))
b1.plot([r['received_qpc_s'] - t0 for r in rw], [r['pack_power_W'] / 1e3 for r in rw], color=INK, linewidth=1.3)
b1.set(ylabel='Pack power [kW]')
b1.set_title(f"12-04 R1 (10A), 100 s from a standing start at SOC {L0['soc']:.0f} %")
tt = [c['host_s'] - t0 for c in cw]
b2.plot(tt, [c['request_A'] for c in cw], color=MUTED, linewidth=2.2, label='Requested')
b2.plot(tt, [c['i_cell'] for c in cw], color=COL['10A'], linewidth=1.2, label='Measured (ESP32)')
b2.axhline(-CEILING_A['10A'], color=COL['10A'], linewidth=1, linestyle=':')
b2.set(ylabel='Cell current [A]', ylim=(-11, 1.5))
b2.legend(frameon=False, loc='lower right', bbox_to_anchor=(1.0, 0.97), ncol=2, fontsize=8.5, borderaxespad=0)
b3.plot(tt, [c['v_cell'] for c in cw], color=COL['10A'], linewidth=1.2)
for y, lab in ((V_MAX, 'bench maximum 4.18 V'), (V_MIN, 'bench minimum 3.0 V')):
    b3.axhline(y, color=MUTED, linewidth=1, linestyle=':')
    b3.text(99, y + (0.03 if y < 3.5 else -0.13), lab, fontsize=8.5, color=MUTED, ha='right')
b3.set(xlabel='Time [s]', ylabel='Cell voltage [V]', ylim=(2.9, 4.3))
for ax in (b1, b2, b3):
    ax.set_xlim(0, 100)
    style(ax)
for ax in (b1, b2):
    ax.tick_params(labelbottom=False)
fig.text(0.01, 0.012, 'Left: dashed lines are the scaling formula I = −P·k / 3.65 V (k = r·E_cell/E_pack; r = 0.39 for 6A, '
         '0.65 for 10A, 0.27 for regeneration). Every 9th logged sample is drawn.\nRight: the same conversion in time, '
         'with the cell current and voltage measured by the ESP32.', fontsize=8.5, color=MUTED)
figs.append(('r1_power_profile_scaling.png', fig))
tables['scaling_check.csv'] = [dict(profile=p, power_ratio=RATIO[p], k_cell_per_pack=f'{K[p]:.6e}',
                                    amps_per_100kW_pack=round(1e5 * K[p] / V_NOM, 3),
                                    max_abs_deviation_from_formula_A=f'{dev[p]:.2e}') for p in ('6A', '10A')]

# ---------------------------------------------------------------- R2: requested vs measured current
fig = plt.figure(figsize=(12, 4.8), dpi=130)
a = fig.add_axes([0.06, 0.17, 0.55, 0.73])
b = fig.add_axes([0.72, 0.17, 0.26, 0.73])
ev = max((e for e in full_regen if e['run'] == '12-04 R4'), key=lambda e: e['full_request_s'])
prof, rows, cyc, _ = data['12-04 R4']
t0 = ev['host_s'] - 55
win = window(cyc, t0, t0 + 90)
tt = [c['host_s'] - t0 for c in win]
a.plot(tt, [c['request_A'] for c in win], color=MUTED, linewidth=2.2, label='Requested')
a.plot(tt, [c['i_cell'] for c in win], color=COL['6A'], linewidth=1.3, label='Measured (ESP32, cell)')
a.axhline(0, color='#bdbdbd', linewidth=0.8)
a.set(xlabel='Time [s]', ylabel='Cell current [A]  (+ charge / − discharge)', xlim=(0, 90))
a.set_title('Requested vs measured cell current')
a.legend(frameon=False, loc='lower right', bbox_to_anchor=(1.0, 1.0), ncol=2, fontsize=9, borderaxespad=0.2)
style(a)
# "Steady" cycles: the request moved by at most 0.2 A during the previous 2 s. All other cycles are "changing".
rmse = lambda v: round(math.sqrt(sum(x * x for x in v) / len(v)), 4) if v else ''
track = []
for name, (p, _, cy, _) in data.items():
    err = [c['i_cell'] - c['request_A'] for c in cy]
    req = [c['request_A'] for c in cy]
    steady = [i >= 20 and max(req[i - 20:i + 1]) - min(req[i - 20:i + 1]) <= 0.2 for i in range(len(cy))]
    st = [e for e, s in zip(err, steady) if s]
    ch = [e for e, s in zip(err, steady) if not s]
    track.append(dict(run=name, profile=p, cycles=len(cy), rmse_A=rmse(err), mae_A=round(sum(abs(x) for x in err) / len(err), 4),
                      steady_share=round(len(st) / len(cy), 2), steady_rmse_A=rmse(st),
                      steady_bias_A=round(sum(st) / len(st), 4) if st else '', changing_rmse_A=rmse(ch),
                      max_abs_request_A=round(max(abs(x) for x in req), 2)))
y = range(len(track))
b.barh(list(y), [r['rmse_A'] for r in track], color=[COL[r['profile']] for r in track], height=0.6)
b.set_yticks(list(y), [f"{r['run']} · {r['profile']}" for r in track])
b.invert_yaxis()
for i, r in enumerate(track):
    b.text(r['rmse_A'] + 0.02, i, f"{1000 * r['rmse_A']:.0f} mA  (steady {1000 * r['steady_rmse_A']:.0f} mA)",
           va='center', fontsize=8.5, color=INK)
b.set(xlabel='Tracking RMSE, all cycles [A]', xlim=(0, max(r['rmse_A'] for r in track) * 1.95))
b.set_title('Tracking RMSE per run')
style(b)
b.grid(False, axis='y')
fig.text(0.01, 0.012, f"Left: 12-04 R4 (6A, SOC {ev['soc_pct']:.0f} %): propulsion (negative), zero current and "
         'regeneration (positive) in one 90 s stretch.\nRight: RMSE over all RUNNING control cycles (10 Hz). Steady = the '
         'request moved by at most 0.2 A in the previous 2 s. The rest is the e-load following steps at 5 A/s.',
         fontsize=8.5, color=MUTED)
figs.append(('r2_requested_vs_measured_current.png', fig))
tables['tracking_error.csv'] = track

# ---------------------------------------------------------------- R3: SOP limit vs SOC
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.7), dpi=130)
for name, (prof, rows, _, _) in data.items():
    act = [r for r in rows if r.get('vehicle_limit_state') == 'ACTIVE' and soc(r) is not None
           and num(r.get('sop_motor_allowable_W')) and num(r.get('sop_max_discharge_A'))][::10]
    a.plot([soc(r) for r in act], [r['sop_motor_allowable_W'] / 1e3 for r in act], color=COL[prof], linewidth=1.4)
    b.plot([soc(r) for r in act], [r['sop_max_discharge_A'] for r in act], color=COL[prof], linewidth=1.4)
a.axhline(202, color=MUTED, linewidth=1, linestyle=':')
a.text(40, 206, 'motor rating 202 kW', fontsize=8.5, color=MUTED)
for p in ('6A', '10A'):
    b.axhline(CEILING_A[p], color=COL[p], linewidth=1, linestyle=':')
    b.text(40, CEILING_A[p] + 0.15, f'{p} ceiling {CEILING_A[p]:g} A', fontsize=8.5, color=MUTED)
a.set(xlabel='Cell SOC [%]', ylabel='SOP allowed motor power [kW]', xlim=(90, 12), ylim=(0, 225))
b.set(xlabel='Cell SOC [%]', ylabel='SOP allowed cell discharge current [A]', xlim=(90, 12), ylim=(0, 11))
a.set_title('Vehicle side: allowed motor power vs SOC')
b.set_title('Battery side: SOP cell current limit vs SOC')
for p in COL:
    a.plot([], [], color=COL[p], linewidth=2, label=p)
a.legend(frameon=False, loc='lower left')
b.legend(*a.get_legend_handles_labels(), frameon=False, loc='lower left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.01, 'Logged SOP output while driving, 12-04 (87-55 %) and 12-02 (58-15 %). The downward spikes are the '
         'measured-voltage guard acting under load.\nThe 6A profile keeps full motor power down to 48 % SOC (no 6A data '
         'from 48 to 33 %); the 10A profile asks for more cell current per kW and is limited over the whole range.',
         fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.07, 1, 1))
figs.append(('r3_sop_limit_vs_soc.png', fig))

# ---------------------------------------------------------------- R4: acceleration
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.7), dpi=130)
fast = [L for L in launches if L['t0_100'] < 8]
for L in launches:
    t, v = zip(*L['trace'])
    a.plot(t, v, color=COL[L['profile']], linewidth=1.8 if L not in fast else 1.2, alpha=1 if L not in fast else 0.75)
    if L not in fast:
        a.annotate(f"{L['profile']} · SOC {L['soc']:.0f} %", xy=(t[-1], v[-1]), xytext=(4, 0),
                   textcoords='offset points', va='center', fontsize=9, color=INK)
if fast:
    a.text(17, 152, f"upper group: SOC {min(L['soc'] for L in fast):.0f}–{max(L['soc'] for L in fast):.0f} %\n"
           f"({len(fast)} launches, 6A and 10A)", fontsize=9, color=INK, va='top')
a.axhline(100, color=MUTED, linewidth=1, linestyle=':')
a.set(xlabel='Time from standing start [s]', ylabel='Speed [km/h]', xlim=(0, 33), ylim=(0, 205))
a.set_title('Standing-start launches (full pedal)')
for n_, L in enumerate(sorted(launches, key=lambda q: -q['soc'])):
    b.scatter(L['soc'], L['t0_100'], s=70, color=COL[L['profile']], marker=MRK[L['profile']], zorder=3,
              edgecolor='white', linewidth=1.5)
    if L not in fast:
        b.annotate(f"{L['t0_100']:.1f} s\n(fraction {L['fraction']:.2f})", xy=(L['soc'], L['t0_100']), xytext=(8, -4),
                   textcoords='offset points', fontsize=9, color=INK)
if fast:
    b.text(max(L['soc'] for L in fast) + 2, 8.3, f"{min(L['t0_100'] for L in fast):.1f}–{max(L['t0_100'] for L in fast):.1f} s "
           f"from SOC {max(L['soc'] for L in fast):.0f} % down to {min(L['soc'] for L in fast):.0f} % "
           f"({len(fast)} launches)", fontsize=9, color=INK)
b.set(xlabel='Cell SOC [%]', ylabel='0–100 km/h time [s]', xlim=(90, 12), ylim=(0, 22))
b.set_title('Acceleration time vs SOC')
for p in COL:
    b.scatter([], [], color=COL[p], marker=MRK[p], label=p)
b.legend(frameon=False, loc='upper left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.005, f'{len(launches)} standing starts in 8 runs, G29 human driver, one or two launches per SOC level. '
         'Fraction = propulsion fraction allowed by SOP at the start of the launch.', fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.04, 1, 1))
figs.append(('r4_acceleration_vs_soc.png', fig))
tables['launches.csv'] = [dict(run=L['run'], profile=L['profile'], soc_pct=round(L['soc'], 1),
                               t0_100_s=round(L['t0_100'], 2), sop_fraction=round(L['fraction'], 3)) for L in launches]

# ---------------------------------------------------------------- R5: max power / torque vs SOC
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.7), dpi=130)
pt_rows = []
for prof in ('6A', '10A'):
    bins = {}
    for name, (p, rows, _, _) in data.items():
        if p != prof:
            continue
        for r in rows:
            s = soc(r)
            if s is None or (r.get('throttle') or 0) <= 0.95 or r.get('vehicle_limit_state') != 'ACTIVE' \
                    or r['speed_mps'] < 15:
                continue
            bins.setdefault(2 * math.floor(s / 2) + 1, []).append(r)
    xs = sorted(bins)
    pmax, allow = [], []
    for x in xs:
        seg = bins[x]
        if len(seg) < 25:
            pmax.append(None); allow.append(None)
            continue
        pw = sorted(r['motor_power_W'] / 1e3 for r in seg if num(r.get('motor_power_W')))
        tq = sorted(r['motor_torque_Nm'] for r in seg if num(r.get('motor_torque_Nm')))
        al = sorted(r['sop_motor_allowable_W'] / 1e3 for r in seg if num(r.get('sop_motor_allowable_W')))
        pmax.append(pw[int(0.98 * (len(pw) - 1))])
        allow.append(al[int(0.98 * (len(al) - 1))])     # same percentile as delivered: allowed falls within a bin
        pt_rows.append(dict(profile=prof, soc_bin_pct=x, n=len(seg), max_motor_power_kW=round(pmax[-1], 1),
                            max_motor_torque_Nm=round(tq[int(0.98 * (len(tq) - 1))], 1),
                            allowed_motor_power_kW=round(allow[-1], 1)))
    keep = [i for i, v in enumerate(pmax) if v is not None]
    X, P, A = [], [], []
    for n_, i in enumerate(keep):
        if n_ and xs[i] - xs[keep[n_ - 1]] > 2:          # break the line across SOC ranges without data
            X.append(float('nan')); P.append(float('nan')); A.append(float('nan'))
        X.append(xs[i]); P.append(pmax[i]); A.append(allow[i])
    a.plot(X, P, color=COL[prof], marker=MRK[prof], markersize=5, linewidth=2, label=f'{prof} delivered (p98)')
    a.plot(X, A, color=COL[prof], linewidth=1.2, linestyle='--', label=f'{prof} SOP allowed')
tq_pts = []
for name, (p, rows, _, _) in data.items():
    ep = []
    for r in rows + [{'speed_mps': 99.0, 'throttle': 0.0}]:
        # forward motion only (rolling back in D applies torque without the fraction, aps380_ev.h), no brake
        if ((r.get('throttle') or 0) > 0.95 and r['speed_mps'] < 60 / 3.6 and r.get('vehicle_limit_state') == 'ACTIVE'
                and (r.get('longitudinal_mps') or 0) > 0.5 and (r.get('brake') or 0) < 0.05
                and num(r.get('motor_torque_Nm')) and soc(r) is not None):
            ep.append(r)
        elif ep:
            if len(ep) >= 25:
                pk = max(ep, key=lambda q: q['motor_torque_Nm'])
                tq_pts.append(dict(run=name, profile=p, soc=round(soc(pk), 2), torque=round(pk['motor_torque_Nm'], 1),
                                   allowed=round(404 * (pk.get('vehicle_limit_requested_fraction') or 1.0), 1)))
            ep = []
for prof in ('6A', '10A'):
    pts = [q for q in tq_pts if q['profile'] == prof]
    b.scatter([q['soc'] for q in pts], [q['torque'] for q in pts], s=60, color=COL[prof], marker=MRK[prof], zorder=3,
              edgecolor='white', linewidth=1.5, label=f'{prof} measured peak')
    b.scatter([q['soc'] for q in pts], [q['allowed'] for q in pts], s=160, color=COL[prof], marker='_',
              linewidth=2.5, zorder=2, label=f'{prof} allowed (404 Nm x fraction)')
a.axhline(202, color=MUTED, linewidth=1, linestyle=':')
a.text(40, 206, 'motor rating 202 kW', fontsize=8.5, color=MUTED)
b.axhline(404, color=MUTED, linewidth=1, linestyle=':')
b.text(40, 411, 'motor rating 404 Nm', fontsize=8.5, color=MUTED)
a.set(xlabel='Cell SOC [%]', ylabel='Motor power at full pedal [kW]', xlim=(90, 12), ylim=(0, 225))
b.set(xlabel='Cell SOC [%]', ylabel='Motor torque at full pedal [Nm]', xlim=(90, 12), ylim=(0, 440))
a.set_title('Maximum motor power vs SOC')
b.set_title('Peak motor torque vs SOC (low-speed launches)')
a.legend(frameon=False, fontsize=8.5, loc='lower left')
b.legend(frameon=False, fontsize=8.5, loc='lower left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.01, 'Left: 98th percentile of full-pedal samples above 54 km/h per 2 % SOC bin; lines break where a '
         'profile has no data.\nRight: peak torque is only reachable below base speed, so only full-pedal launches '
         'under 60 km/h are shown.', fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.07, 1, 1))
figs.append(('r5_max_power_torque_vs_soc.png', fig))
tables['max_power_by_soc.csv'] = pt_rows
tables['launch_torque_peaks.csv'] = tq_pts

# ---------------------------------------------------------------- R6: estimated lap time vs SOC
laps = []
for name, (prof, rows, _, _) in data.items():
    dist, start, k, bad, socs, ftt = 0.0, rows[0]['time_s'], 1, 0.0, [], 0.0
    for r0, r1 in zip(rows, rows[1:]):
        dt = r1['time_s'] - r0['time_s']
        if dt < 0:                                        # TORCS session restarted: start counting again
            dist, start, k, bad, socs, ftt = 0.0, r1['time_s'], 1, 0.0, [], 0.0
            continue
        if dt == 0 or dt > 1.0:
            continue
        dist += r1['speed_mps'] * dt
        if r1.get('vehicle_limit_state') != 'ACTIVE' or r1['speed_mps'] < 5:
            bad += dt
        if soc(r1) is not None:
            socs.append(soc(r1))
        if (r1.get('throttle') or 0) > 0.95:
            ftt += dt
        if dist >= k * TRACK_M:
            lt = r1['time_s'] - start
            laps.append(dict(run=name, profile=prof, lap=k, lap_time_s=round(lt, 1),
                             soc_mean_pct=round(sum(socs) / len(socs), 1) if socs else None,
                             avg_speed_kmh=round(3.6 * TRACK_M / lt, 1), full_pedal_share=round(ftt / lt, 2),
                             excluded=k == 1 or bad > 1.0))
            start, k, bad, socs, ftt = r1['time_s'], k + 1, 0.0, [], 0.0
fig, ax = plt.subplots(figsize=(8.8, 4.9), dpi=130)
for prof in ('6A', '10A'):
    use = [L for L in laps if L['profile'] == prof and not L['excluded']]
    ok = [L for L in use if L['full_pedal_share'] >= 0.9]
    part = [L for L in use if L['full_pedal_share'] < 0.9]
    ax.scatter([L['soc_mean_pct'] for L in ok], [L['lap_time_s'] for L in ok], s=60, color=COL[prof], marker=MRK[prof],
               edgecolor='white', linewidth=1.5, zorder=3, label=f'{prof} flat-out laps (n = {len(ok)})')
    if part:
        ax.scatter([L['soc_mean_pct'] for L in part], [L['lap_time_s'] for L in part], s=60, facecolor='none',
                   edgecolor=COL[prof], marker=MRK[prof], linewidth=1.5, zorder=3,
                   label=f'{prof} part-throttle laps, not comparable (n = {len(part)})')
ax.set(xlabel='Cell SOC, lap mean [%]', ylabel='Estimated lap time [s]', xlim=(90, 12))
ax.set_title('Lap time vs SOC (e-speedway, 4.10 km)')
ax.legend(frameon=False, loc='upper left', fontsize=9)
style(ax)
fig.text(0.01, 0.01, 'Estimated from integrated speed and the 4,104 m track length (no lap data in the logs).\n'
         'First lap and laps with a feedback fault or stop excluded. Flat-out = full pedal for at least 90 % of the lap.',
         fontsize=8, color=MUTED)
fig.tight_layout(rect=(0, 0.08, 1, 1))
figs.append(('r6_lap_time_vs_soc.png', fig))
tables['laps_estimated.csv'] = laps

# ---------------------------------------------------------------- R7: regeneration limit vs SOC
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.8), dpi=130)
zs = [z / 1000 for z in range(440, 901, 2)]
model = [CHG.estimate(z, 25.0)['charge_sop_max_charge_A'] for z in zs]
full_A = max((r['cell_current_unclamped_A'] for _, rows, _, _ in data.values() for r in rows
              if num(r.get('cell_current_unclamped_A'))), default=float('nan'))
a.plot([100 * z for z in zs], model, color=LIMIT, linewidth=2, label='Charge SOP limit')
a.axhline(full_A, color=MUTED, linewidth=1, linestyle=':')
a.text(89, 1.06, f'full regeneration request {full_A:.2f} A (60 kW at the motor)', fontsize=8.5, color=MUTED)
envelope = {}
for name, (prof, rows, _, _) in data.items():
    for r in rows:
        if r.get('vehicle_limit_state') == 'ACTIVE' and soc(r) is not None and num(r.get('charge_regen_shaft_allowable_W')):
            x = math.floor(soc(r)) + 0.5
            envelope[x] = max(envelope.get(x, 0.0), r['charge_regen_shaft_allowable_W'] / 1e3)
ex = sorted(envelope)
b.plot(ex, [envelope[x] for x in ex], color=LIMIT, linewidth=2)
b.axhline(60, color=MUTED, linewidth=1, linestyle=':')
b.text(89, 63.5, 'vehicle regeneration cap 60 kW', fontsize=8.5, color=MUTED)
other = [e for e in regen if e not in full_regen]
a.scatter([e['soc_pct'] for e in other], [max(e['measured_peak_charge_A'], 0) for e in other], s=14, facecolor='none',
          edgecolor='#b5b5b5', linewidth=0.9, zorder=2, label='Other events (part pedal, low speed or too short)')
b.scatter([e['soc_pct'] for e in other], [e['peak_regen_motor_kW'] for e in other], s=14, facecolor='none',
          edgecolor='#b5b5b5', linewidth=0.9, zorder=2)
for prof in ('6A', '10A'):
    pts = [e for e in full_regen if e['profile'] == prof]
    a.scatter([e['soc_pct'] for e in pts], [e['measured_peak_charge_A'] for e in pts], s=46, color=COL[prof],
              marker=MRK[prof], edgecolor='white', linewidth=1.2, zorder=3, label=f'{prof}, full regeneration request')
    b.scatter([e['soc_pct'] for e in pts], [e['peak_regen_motor_kW'] for e in pts], s=46, color=COL[prof],
              marker=MRK[prof], edgecolor='white', linewidth=1.2, zorder=3)
a.set(xlabel='Cell SOC [%]', ylabel='Measured cell charge current [A]', xlim=(90, 44), ylim=(0, 1.25))
b.set(xlabel='Cell SOC [%]', ylabel='Delivered motor regeneration power [kW]', xlim=(90, 44), ylim=(0, 75))
a.set_title('Battery side: regeneration current vs SOC')
b.set_title('Vehicle side: regeneration power vs SOC')
fig.legend(*a.get_legend_handles_labels(), frameon=False, fontsize=9, loc='lower center', ncol=4,
           bbox_to_anchor=(0.5, 0.075))
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.01, 'Each point is one regeneration event. Full request = accelerator fully released above motor base '
         'speed for at least 1 s, where the vehicle asks for its 60 kW cap.\nThe limit keeps the cell below 4.18 V: '
         '(4.18 V − OCV(SOC + 2 %) − 0.05 V) / 0.11 Ω, at most 1 A. Below about 70 % SOC the limit no longer binds.',
         fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.125, 1, 1))
figs.append(('r7_regen_limit_vs_soc.png', fig))
tables['regen_events.csv'] = [{k: v for k, v in e.items() if k != 'host_s'} for e in regen]
by = {}
for e in full_regen:
    by.setdefault(2.5 * math.floor(e['soc_pct'] / 2.5), []).append(e)
tables['regen_by_soc.csv'] = [dict(soc_bin_pct=f'{x:g}-{x + 2.5:g}', full_request_events=len(v),
                                   model_limit_A_at_bin_centre=round(CHG.estimate((x + 1.25) / 100, 25.0)['charge_sop_max_charge_A'], 2),
                                   measured_peak_charge_A=f"{min(e['measured_peak_charge_A'] for e in v):.2f}-{max(e['measured_peak_charge_A'] for e in v):.2f}",
                                   regen_motor_kW=f"{min(e['peak_regen_motor_kW'] for e in v):.0f}-{max(e['peak_regen_motor_kW'] for e in v):.0f}",
                                   binding='/'.join(sorted({q for e in v for q in e['binding'].split('+')})))
                              for x, v in sorted(by.items(), reverse=True)]

# ---------------------------------------------------------------- R8: the same manoeuvre at five SOC levels
picks = []
for target in (86, 81, 75, 71, 63):     # per level: an event that starts from propulsion, then the longest one
    near = [e for e in full_regen if abs(e['soc_pct'] - target) <= 1.6 and e['run'].startswith('12-04')]
    if near:
        picks.append(max(near, key=lambda e: (e['clean_start'], e['duration_s'])))
fig, axes = plt.subplots(3, len(picks), figsize=(13.5, 7.2), dpi=130, sharex=True, sharey='row')
for col, e in enumerate(picks):
    prof, rows, cyc, _ = data[e['run']]
    t0 = e['host_s']
    rw = [r for r in rows if num(r.get('received_qpc_s')) and t0 - 2 <= r['received_qpc_s'] <= t0 + 6]
    cw = window(cyc, t0 - 2, t0 + 6)
    tr, tc = [r['received_qpc_s'] - t0 for r in rw], [c['host_s'] - t0 for c in cw]
    p_, i_, v_ = axes[0][col], axes[1][col], axes[2][col]
    p_.plot(tr, [-r['motor_power_W'] / 1e3 if num(r.get('motor_power_W')) and r['motor_power_W'] < 0 else 0 for r in rw],
            color=COL[prof], linewidth=1.6)
    p_.axhline(60, color=MUTED, linewidth=1, linestyle=':')
    p_.set_title(f"SOC {e['soc_pct']:.0f} % · {prof}\nlift-off at {e['start_speed_kmh']} km/h", fontsize=10)
    i_.plot(tc, [c['request_A'] for c in cw], color=MUTED, linewidth=2.2, label='Requested')
    i_.plot(tc, [c['i_cell'] for c in cw], color=COL[prof], linewidth=1.3, label='Measured')
    i_.plot(tr, [r['charge_sop_max_charge_A'] for r in rw], color=LIMIT, linewidth=1.2, linestyle='--',
            label='Charge SOP limit')
    i_.axhline(0, color='#bdbdbd', linewidth=0.8)
    v_.plot(tc, [c['v_cell'] for c in cw], color=COL[prof], linewidth=1.4)
    v_.axhline(V_MAX, color=MUTED, linewidth=1, linestyle=':')
    v_.set_xlabel('Time from lift-off [s]')
    for ax in (p_, i_, v_):
        style(ax)
        ax.axvline(0, color='#bdbdbd', linewidth=0.8)
axes[0][0].set(ylabel='Motor regeneration\npower [kW]', ylim=(0, 70))
axes[1][0].set(ylabel='Cell current [A]\n(+ charge)', ylim=(-1.5, 1.25))
axes[2][0].set(ylabel='Cell voltage [V]', ylim=(3.5, 4.25))
axes[0][0].text(-1.9, 62, 'cap 60 kW', fontsize=8.5, color=MUTED)
axes[2][0].text(-1.9, 4.195, 'bench maximum 4.18 V', fontsize=8.5, color=MUTED)
axes[1][-1].legend(frameon=False, fontsize=8.5, loc='lower right')
fig.suptitle('The same manoeuvre (accelerator released at speed) at five SOC levels, 2026-12-04', x=0.01, ha='left',
             fontsize=11.5, fontweight='bold')
fig.text(0.01, 0.01, 'Cell current axis is cut at −1.5 A: before lift-off the cell is discharging at several amps. '
         'At 86 % SOC the cell accepts about 0.1 A (5 kW at the motor); from about 70 % down it accepts the full 0.96 A '
         '(60 kW).', fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.035, 1, 0.985))
figs.append(('r8_regen_events_by_soc.png', fig))

# ---------------------------------------------------------------- tables: datasets, limits, SOC check
datasets, limits = [], []
for name, (prof, rows, cyc, final) in data.items():
    ic, vc = [c['i_cell'] for c in cyc], [c['v_cell'] for c in cyc]
    datasets.append(dict(run=name, run_id=next(r[2] for r in RUNS if r[0] == name), profile=prof,
                         soc_start_pct=round(100 * final['initial_soc'], 1), soc_end_pct=round(100 * final['soc'], 1),
                         running_min=round(len(cyc) / 600, 1), max_speed_kmh=round(3.6 * max(r['speed_mps'] for r in rows)),
                         max_motor_kW=round(max(r['motor_power_W'] for r in rows if num(r.get('motor_power_W'))) / 1e3),
                         exit_state=final['bench_state_at_exit'], exit_clean=final['exit_clean'], notes=NOTES.get(name, '')))
    limits.append(dict(run=name, profile=prof, max_discharge_A=round(-min(ic), 2), discharge_ceiling_A=CEILING_A[prof],
                       max_charge_A=round(max(ic), 2), charge_limit_A=CHARGE_MAX_A, min_cell_V=round(min(vc), 3),
                       bench_min_V=V_MIN, max_cell_V=round(max(vc), 3), bench_max_V=V_MAX,
                       within_limits=-min(ic) <= CEILING_A[prof] and max(ic) <= CHARGE_MAX_A + 0.05
                       and min(vc) >= V_MIN and max(vc) <= V_MAX))
tables['datasets.csv'] = datasets
tables['limits.csv'] = limits
cc = 100 * data['12-04 R4'][3]['soc']
tables['soc_check.csv'] = [dict(session='2026-12-04', check=f'rested cell voltage about {m} min after the last run',
                                rested_V=v, soc_from_ocv_curve_pct=round(100 * ref.soc_from_ocv(v), 1),
                                coulomb_count_soc_pct=round(cc, 1),
                                difference_pct_points=round(cc - 100 * ref.soc_from_ocv(v), 1)) for m, v in RESTED_1204]

# ---------------------------------------------------------------- save
with PdfPages(out / 'APS380_final_results_figures.pdf') as pdf:
    for fname, f in figs:
        f.savefig(out / fname, facecolor='white')
        pdf.savefig(f, facecolor='white')
for fname, rows_ in tables.items():
    with open(out / fname, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows_[0]))
        w.writeheader()
        w.writerows(rows_)
for fname in ('datasets.csv', 'limits.csv', 'soc_check.csv', 'scaling_check.csv', 'regen_by_soc.csv', 'launches.csv'):
    print('--', fname)
    for r in tables[fname]:
        print('  ', r)
for r in track:
    print('-- tracking', r)
print('-- laps', [(L['run'], L['lap'], L['lap_time_s'], L['soc_mean_pct'], L['full_pedal_share'], L['excluded']) for L in laps])
print('-- R8 picks', [(e['run'], e['soc_pct'], e['full_request_s'], e['start_speed_kmh']) for e in picks])
