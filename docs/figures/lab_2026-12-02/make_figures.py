"""Five summary figures from the 2026-12-02 6A/10A lab runs (read-only on the archived copies).

usage: python make_figures.py <archive 2026-12-02_lab> <out_dir>
Outputs fig1..fig5 PNG, all_figures.pdf, and summary CSVs. Track: TORCS e-speedway, centre-line length 4,103.8 m
(straights 1,800 m + 4 turns x 3 arcs (400/300/400 m radius, 30 deg each)), from tracks/oval/e-speedway.xml.
"""
import csv
import json
import math
import sys
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages

arch, out = Path(sys.argv[1]), Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
TRACK_M = 1800 + 4 * (400 + 300 + 400) * math.pi / 6
RUNS = [('Run 1', '20261202_140036', '6A'), ('Run 2', '20261202_141411', '10A'),
        ('Run 3', '20261202_143010', '6A'), ('Run 4', '20261202_144226', '10A')]
COL = {'6A': '#257de0', '10A': '#f47230'}
MRK = {'6A': 'o', '10A': 's'}
INK, MUTED, GRID = '#1f1f1f', '#6b6b6b', '#e6e6e6'
plt.rcParams.update({'font.size': 10, 'axes.edgecolor': '#bdbdbd', 'axes.labelcolor': INK, 'xtick.color': MUTED,
                     'ytick.color': MUTED, 'axes.titleweight': 'bold', 'axes.titlesize': 11, 'axes.titlelocation': 'left'})


def style(ax):
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for s in ('top', 'right'):
        ax.spines[s].set_visible(False)


def load(rid):
    d = arch / 'battery-bench' / rid
    rows = []
    for line in (d / 'telemetry/received.jsonl').read_text(encoding='utf-8').splitlines():
        try:
            r = json.loads(line).get('row')
        except ValueError:
            continue
        if r and isinstance(r.get('speed_mps'), (int, float)) and isinstance(r.get('time_s'), (int, float)):
            rows.append(r)
    ctl = [json.loads(l) for l in (d / 'control.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
    cyc = [c for c in ctl if c.get('event') == 'cycle' and c.get('state') == 'RUNNING'
           and isinstance(c.get('i_cell'), (int, float)) and isinstance(c.get('request_A'), (int, float))]
    return rows, cyc


data = {name: (prof,) + load(rid) for name, rid, prof in RUNS}
soc = lambda r: 100 * r['measured_soc'] if isinstance(r.get('measured_soc'), (int, float)) else None
figs = []

# ---------------------------------------------------------------- Fig 1: acceleration
launches = []
for name, (prof, rows, _) in data.items():
    i = 0
    while i < len(rows) - 1:
        if rows[i]['speed_mps'] < 3 and (rows[i].get('throttle') or 0) > 0.95:
            j = i
            while j < len(rows) - 1 and (rows[j].get('throttle') or 0) > 0.9 and rows[j]['speed_mps'] < 27.78:
                j += 1
            if rows[j]['speed_mps'] >= 27.78:
                k = j
                while k < len(rows) - 1 and rows[k]['time_s'] - rows[i]['time_s'] < 25:
                    k += 1
                launches.append(dict(run=name, profile=prof, soc=soc(rows[i]),
                                     fraction=rows[i].get('vehicle_limit_requested_fraction') or 1.0,
                                     t0_100=rows[j]['time_s'] - rows[i]['time_s'],
                                     trace=[(r['time_s'] - rows[i]['time_s'], 3.6 * r['speed_mps']) for r in rows[i:k]]))
            i = j + 1
        else:
            i += 1
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.6), dpi=130)
for L in launches:
    t, v = zip(*L['trace'])
    a.plot(t, v, color=COL[L['profile']], linewidth=2)
    a.annotate(f"{L['run']} · {L['profile']} · SOC {L['soc']:.0f} %", xy=(t[-1], v[-1]), xytext=(4, 0),
               textcoords='offset points', va='center', fontsize=9, color=INK)
a.axhline(100, color=MUTED, linewidth=1, linestyle=':')
a.set(xlabel='Time from standing start [s]', ylabel='Speed [km/h]', xlim=(0, 33))
a.set_title('Standing-start launches (full pedal)')
for L in launches:
    b.scatter(L['soc'], L['t0_100'], s=70, color=COL[L['profile']], marker=MRK[L['profile']], zorder=3,
              edgecolor='white', linewidth=1.5)
    b.annotate(f"{L['t0_100']:.1f} s\n(fraction {L['fraction']:.2f})", xy=(L['soc'], L['t0_100']), xytext=(8, -4),
               textcoords='offset points', fontsize=9, color=INK)
b.set(xlabel='Cell SOC [%]', ylabel='0–100 km/h time [s]', xlim=(62, 12), ylim=(0, 22))
b.set_title('Acceleration time vs SOC')
for p in COL:
    b.scatter([], [], color=COL[p], marker=MRK[p], label=p)
b.legend(frameon=False, loc='upper left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.005, 'One standing start per run (run 2 began with a FAULT_STALE latch, no launch). n = 1 per point, '
         'G29 human driver; profiles differ (6A at 58 % and 33 %, 10A at 21 %).', fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.04, 1, 1))
figs.append(('fig1_acceleration_vs_soc.png', fig))

# ---------------------------------------------------------------- Fig 2: max power / torque vs SOC
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.6), dpi=130)
pt_rows = []
for prof in ('6A', '10A'):
    bins = {}
    for name, (p, rows, _) in data.items():
        if p != prof:
            continue
        for r in rows:
            s = soc(r)
            if s is None or (r.get('throttle') or 0) <= 0.95 or r.get('vehicle_limit_state') != 'ACTIVE' \
                    or r['speed_mps'] < 15:
                continue
            bins.setdefault(2 * math.floor(s / 2) + 1, []).append(r)
    xs = sorted(bins)
    pmax, tmax, allow = [], [], []
    for x in xs:
        seg = bins[x]
        if len(seg) < 25:
            pmax.append(None); tmax.append(None); allow.append(None)
            continue
        pw = sorted(r['motor_power_W'] / 1e3 for r in seg if isinstance(r.get('motor_power_W'), (int, float)))
        tq = sorted(r['motor_torque_Nm'] for r in seg if isinstance(r.get('motor_torque_Nm'), (int, float)))
        al = sorted(r['sop_motor_allowable_W'] / 1e3 for r in seg if isinstance(r.get('sop_motor_allowable_W'), (int, float)))
        pmax.append(pw[int(0.98 * (len(pw) - 1))]); tmax.append(tq[int(0.98 * (len(tq) - 1))])
        allow.append(al[int(0.98 * (len(al) - 1))])     # same percentile as delivered: allowed falls within a bin
        pt_rows.append(dict(profile=prof, soc_bin_pct=x, n=len(seg), max_motor_power_kW=round(pmax[-1], 1),
                            max_motor_torque_Nm=round(tmax[-1], 1), allowed_motor_power_kW=round(allow[-1], 1)))
    keep = [i for i, v in enumerate(pmax) if v is not None]
    X, P, A = [], [], []
    for n_, i in enumerate(keep):
        if n_ and xs[i] - xs[keep[n_ - 1]] > 2:          # break the line across SOC ranges without data
            X.append(float('nan')); P.append(float('nan')); A.append(float('nan'))
        X.append(xs[i]); P.append(pmax[i]); A.append(allow[i])
    a.plot(X, P, color=COL[prof], marker=MRK[prof], markersize=5, linewidth=2, label=f'{prof} delivered (p98)')
    a.plot(X, A, color=COL[prof], linewidth=1.2, linestyle='--', label=f'{prof} SOP allowed')
# Peak torque is only reachable below base speed: one point per low-speed full-pedal episode, vs 404 Nm x fraction
tq_pts = []
for name, (p, rows, _) in data.items():
    ep = []
    for r in rows + [{'speed_mps': 99.0, 'throttle': 0.0}]:
        # forward motion only (rolling back in D applies torque without the fraction, aps380_ev.h), no brake
        if ((r.get('throttle') or 0) > 0.95 and r['speed_mps'] < 60 / 3.6 and r.get('vehicle_limit_state') == 'ACTIVE'
                and (r.get('longitudinal_mps') or 0) > 0.5 and (r.get('brake') or 0) < 0.05
                and isinstance(r.get('motor_torque_Nm'), (int, float)) and soc(r) is not None):
            ep.append(r)
        elif ep:
            if len(ep) >= 25:
                pk = max(ep, key=lambda q: q['motor_torque_Nm'])
                tq_pts.append(dict(run=name, profile=p, soc=round(soc(pk), 2), torque=round(pk['motor_torque_Nm'], 1),
                                   allowed=round(404 * (pk.get('vehicle_limit_requested_fraction') or 1.0), 1)))
            ep = []
for prof in ('6A', '10A'):
    pts = [q for q in tq_pts if q['profile'] == prof]
    b.scatter([q['soc'] for q in pts], [q['torque'] for q in pts], s=70, color=COL[prof], marker=MRK[prof], zorder=3,
              edgecolor='white', linewidth=1.5, label=f'{prof} measured peak')
    b.scatter([q['soc'] for q in pts], [q['allowed'] for q in pts], s=160, color=COL[prof], marker='_',
              linewidth=2.5, zorder=2, label=f'{prof} allowed (404 Nm x fraction)')
    done = []
    for q in pts:                     # label one point per run and SOC cluster
        if any(d['run'] == q['run'] and abs(d['soc'] - q['soc']) < 3 for d in done):
            continue
        done.append(q)
        b.annotate(f"{q['torque']:.0f} Nm", xy=(q['soc'], q['torque']), xytext=(8, -14), textcoords='offset points',
                   fontsize=9, color=INK)
a.axhline(202, color=MUTED, linewidth=1, linestyle=':')
a.text(60, 205, 'motor rating 202 kW', fontsize=8.5, color=MUTED)
b.axhline(404, color=MUTED, linewidth=1, linestyle=':')
b.text(45, 410, 'motor rating 404 Nm', fontsize=8.5, color=MUTED)
a.set(xlabel='Cell SOC [%]', ylabel='Motor power at full pedal [kW]', xlim=(62, 12), ylim=(0, 225))
b.set(xlabel='Cell SOC [%]', ylabel='Motor torque at full pedal [Nm]', xlim=(62, 12), ylim=(0, 440))
a.set_title('Maximum motor power vs SOC')
b.set_title('Peak motor torque vs SOC (low-speed launches)')
a.legend(frameon=False, fontsize=8.5, loc='lower left')
b.legend(frameon=False, fontsize=8.5, loc='lower left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.01, 'Left: 98th percentile of full-pedal samples above 54 km/h per 2 % SOC bin (no 6A data at 33-48 % SOC).\n'
         'Right: peak torque is only reachable below base speed, so only full-pedal launches under 60 km/h are shown.',
         fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.07, 1, 1))
figs.append(('fig2_max_power_torque_vs_soc.png', fig))

# ---------------------------------------------------------------- Fig 3: estimated lap time vs SOC
laps = []
for name, (prof, rows, _) in data.items():
    dist, start, k, bad, socs, ftt = 0.0, rows[0]['time_s'], 1, 0.0, [], 0.0
    for r0, r1 in zip(rows, rows[1:]):
        dt = r1['time_s'] - r0['time_s']
        if dt <= 0 or dt > 1.0:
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
fig, ax = plt.subplots(figsize=(8.5, 4.9), dpi=130)
for prof in ('6A', '10A'):
    use = [L for L in laps if L['profile'] == prof and not L['excluded']]
    ok = [L for L in use if L['full_pedal_share'] >= 0.5]
    part = [L for L in use if L['full_pedal_share'] < 0.5]
    ax.scatter([L['soc_mean_pct'] for L in ok], [L['lap_time_s'] for L in ok], s=60, color=COL[prof], marker=MRK[prof],
               edgecolor='white', linewidth=1.5, zorder=3, label=f'{prof} flat-out laps (n = {len(ok)})')
    if part:
        ax.scatter([L['soc_mean_pct'] for L in part], [L['lap_time_s'] for L in part], s=60, facecolor='none',
                   edgecolor=COL[prof], marker=MRK[prof], linewidth=1.5, zorder=3,
                   label=f'{prof} part-throttle laps, not comparable (n = {len(part)})')
ax.set(xlabel='Cell SOC, lap mean [%]', ylabel='Estimated lap time [s]', xlim=(62, 12))
ax.set_title('Lap time vs SOC (e-speedway, 4.10 km)')
ax.legend(frameon=False, loc='upper left')
style(ax)
fig.text(0.01, 0.01, 'Estimated from integrated speed and the 4,104 m track length (no lap data in the logs).\n'
         'First lap and laps with a feedback fault or stop excluded. Flat-out = full pedal for at least 50 % of the lap.',
         fontsize=8, color=MUTED)
fig.tight_layout(rect=(0, 0.08, 1, 1))
figs.append(('fig3_lap_time_vs_soc.png', fig))

# ---------------------------------------------------------------- Fig 4: SOP limit vs SOC
fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.6), dpi=130)
for name, (prof, rows, _) in data.items():
    act = [r for r in rows if r.get('vehicle_limit_state') == 'ACTIVE' and soc(r) is not None][::10]
    a.plot([soc(r) for r in act], [r['sop_motor_allowable_W'] / 1e3 for r in act], color=COL[prof], linewidth=1.6)
    b.plot([soc(r) for r in act], [r['sop_max_discharge_A'] for r in act], color=COL[prof], linewidth=1.6)
for ax, y, lab in ((a, 202, 'motor rating 202 kW'), ):
    ax.axhline(y, color=MUTED, linewidth=1, linestyle=':')
    ax.text(60, y + 3, lab, fontsize=8.5, color=MUTED)
b.axhline(6.5, color=COL['6A'], linewidth=1, linestyle=':')
b.text(60, 6.65, '6A safety ceiling 6.5 A', fontsize=8.5, color=MUTED)
a.set(xlabel='Cell SOC [%]', ylabel='SOP allowed motor power [kW]', xlim=(62, 12), ylim=(0, 225))
b.set(xlabel='Cell SOC [%]', ylabel='SOP allowed cell discharge current [A]', xlim=(62, 12), ylim=(0, 7.5))
a.set_title('Vehicle side: allowed motor power vs SOC')
b.set_title('Battery side: SOP cell current limit vs SOC')
for p in COL:
    a.plot([], [], color=COL[p], linewidth=2, label=p)
a.legend(frameon=False, loc='lower left')
b.legend(*a.get_legend_handles_labels(), frameon=False, loc='lower left')
for ax in (a, b):
    style(ax)
fig.text(0.01, 0.01, 'Both profiles share one cell limit in amps (right). 10A asks for more cell current per kW, so the same '
         'cell limit leaves a smaller share of motor power (left).\nAbove ~48 % the 6A safety ceiling binds while '
         'propulsion stays at 100 %; below ~45 % the measured-voltage guard sets the limit.', fontsize=8.5, color=MUTED)
fig.tight_layout(rect=(0, 0.07, 1, 1))
figs.append(('fig4_sop_limit_vs_soc.png', fig))

# ---------------------------------------------------------------- Fig 5: requested vs measured current
fig = plt.figure(figsize=(12, 4.8), dpi=130)
a = fig.add_axes([0.06, 0.16, 0.56, 0.74])
b = fig.add_axes([0.70, 0.16, 0.28, 0.74])
prof, rows, cyc = data['Run 1']
t0 = None
win = []
for c in cyc:
    if t0 is None and c['request_A'] > 0.5:
        t0 = c['host_s'] - 20
    if t0 is not None and t0 <= c['host_s'] <= t0 + 90:
        win.append(c)
tt = [c['host_s'] - t0 for c in win]
a.plot(tt, [c['request_A'] for c in win], color=MUTED, linewidth=2.2, label='Requested')
a.plot(tt, [c['i_cell'] for c in win], color=COL['6A'], linewidth=1.3, label='Measured (ESP32, cell)')
a.axhline(0, color='#bdbdbd', linewidth=0.8)
a.set(xlabel='Time [s]', ylabel='Cell current [A]  (+ charge / − discharge)')
a.set_title('Requested vs measured cell current (Run 1, 6A, 90 s with regeneration)')
a.legend(frameon=False, loc='lower left', ncol=2)
style(a)
rm = []
for name, (p, _, cy) in data.items():
    e = [c['i_cell'] - c['request_A'] for c in cy]
    rm.append((name, p, math.sqrt(sum(x * x for x in e) / len(e)), sum(abs(x) for x in e) / len(e)))
y = range(len(rm))
b.barh(list(y), [r[2] for r in rm], color=[COL[r[1]] for r in rm], height=0.55)
b.set_yticks(list(y), [f'{r[0]} · {r[1]}' for r in rm])
b.invert_yaxis()
for i, r in enumerate(rm):
    b.text(r[2] + 0.005, i, f'{1000*r[2]:.0f} mA', va='center', fontsize=9, color=INK)
b.set(xlabel='Tracking RMSE [A]', xlim=(0, max(r[2] for r in rm) * 1.35))
b.set_title('Tracking RMSE per run')
style(b)
b.grid(False, axis='y')
fig.text(0.01, 0.01, 'RMSE over all RUNNING control cycles (10 Hz). Most error comes from transients: the e-load slews '
         'at 5 A/s.', fontsize=8.5, color=MUTED)
figs.append(('fig5_requested_vs_measured_current.png', fig))

# ---------------------------------------------------------------- save
with PdfPages(out / 'APS380_2026-12-02_key_figures.pdf') as pdf:
    for fname, f in figs:
        f.savefig(out / fname, facecolor='white')
        pdf.savefig(f, facecolor='white')
for fname, rows_ in (('launches.csv', [{k: v for k, v in L.items() if k != 'trace'} for L in launches]),
                     ('laps_estimated.csv', laps), ('max_power_by_soc.csv', pt_rows), ('launch_torque_peaks.csv', tq_pts),
                     ('tracking_rmse.csv', [dict(run=r[0], profile=r[1], rmse_A=round(r[2], 4), mae_A=round(r[3], 4)) for r in rm])):
    with open(out / fname, 'w', newline='', encoding='utf-8') as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows_[0]))
        w.writeheader(); w.writerows(rows_)
print('launches', [(L['run'], round(L['soc'], 1), round(L['t0_100'], 2), round(L['fraction'], 2)) for L in launches])
print('laps', [(L['run'], L['lap'], L['lap_time_s'], L['soc_mean_pct'], L['excluded']) for L in laps])
print('rmse', [(r[0], round(r[2], 3)) for r in rm])
