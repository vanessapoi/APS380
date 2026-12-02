"""Offline SOC x temperature x cell-resistance sweep of the literature-based temperature SOP candidate.

LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V. Simulation only: no ports, no hardware.

Every point goes through the same code as the bench: battery_feedback.MeasuredRintPolicy.evaluate_row with the
candidate model (temperature_sop.py), on the receiver's own cell/profile (torcs_live.LiveProcessor built from
power_scaling.for_ratio(r) and the bench limits). Outputs (CSV, JSON, PNG) go to --output-dir.

usage: temperature_sop_sweep.py --output-dir <dir> [--power-ratio 0.27] [--cell-ohm 0.02 0.03 0.045 0.07]
"""
import argparse
import csv
import json
import math
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
for extra in (HERE, ROOT / 'aps380_torcs_starter'):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

import battery_bench as bench          # noqa: E402  BenchLimits (the bench defaults used on 2026-11-25)
import battery_feedback as bf          # noqa: E402
import power_scaling                   # noqa: E402
import temperature_sop as ts           # noqa: E402
from torcs_live import BASE, LiveProcessor   # noqa: E402

TEMPS = (5.0, 25.0, 40.0)
REPORT_SOCS = (0.20, 0.25, 0.30, 0.35, 0.40, 0.50, 0.80)
LIMITED = 0.999                         # the analysis "limited" threshold (analyze_bench_run SETTINGS)
COLORS = {5.0: '#257de0', 25.0: '#666666', 40.0: '#ec4647'}   # diverging around the 25 C reference
STYLES = {5.0: '-', 25.0: '--', 40.0: '-'}


def receiver_cell(ratio):
    limits = bench.BenchLimits(eload_max_A=6.0, charge_max_A=1.0, discharge_max_A=5.0)
    scaling, current, summary = power_scaling.for_ratio(ratio, limits)
    profile_bytes = (BASE / 'profiles' / 'tesla_model3_rwd.json').read_bytes()
    proc = LiveProcessor(profile_bytes, scaling, current_config=current)
    return proc.cell, proc.profile, summary


class _Observer:
    def __init__(self):
        self.soc = 0.5

    def snapshot(self):
        return {'soc': self.soc, 'age_s': 0.0, 'gaps': 0, 'fresh': True}


def make_policy(cell, profile, cell_ohm, horizon_s):
    params = bf.load_sop_parameters()
    model = ts.TemperatureCandidate.load(horizon_s or params.soc_budget_horizon_s, cell_resistance_ohm=cell_ohm)
    sample = SimpleNamespace(host_s=0.0, temp_C=25.0, rtd_fault=0)
    obs = _Observer()
    pol = bf.MeasuredRintPolicy(params, obs, 1.0, lambda: 'RUNNING', temperature_model=model,
                                temperature_source=lambda: sample, clock=lambda: 0.0)
    pol.configure(cell, profile)
    return pol, obs, sample, model, params


def point(pol, obs, sample, soc, temp_C):
    obs.soc, sample.temp_C = soc, temp_C
    row = dict(throttle=1.0, brake=0.0, speed_mps=20.0, soc=soc, motor_power_W=0.0, motor_radps=600.0)
    _soc, fraction, r = pol.evaluate_row(row)
    return {'temp_C': temp_C, 'soc': soc, 'k': r['sop_temperature_k'], 'r_cell_ohm': r['sop_r_cell_ohm'],
            'r_fixed_ohm': r['sop_r_fixed_ohm'], 'r_effective_ohm': r['sop_r_effective_ohm'],
            'r_guarded_ohm': r['sop_r0_guarded_ohm'], 'sop_A': r['sop_max_discharge_A'],
            'sop_W': r['sop_max_discharge_W'], 'voltage_constraint_A': r['sop_voltage_constraint_A'],
            'pack_allowable_W': r['sop_pack_allowable_W'], 'motor_allowable_W': r['sop_motor_allowable_W'],
            'motor_request_full_pedal_W': r['sop_motor_requested_unlimited_W'], 'fraction': fraction,
            'binding': r['sop_binding'], 'reason': r['sop_reason']}


def onset(pol, obs, sample, temp_C, step=0.0025):
    """Highest SOC (grid) at which the fraction is below LIMITED, and the lowest SOC with a nonzero fraction."""
    socs = [round(0.10 + i * step, 6) for i in range(int(0.85 / step))]
    vals = [(s, point(pol, obs, sample, s, temp_C)['fraction']) for s in socs]
    limited = [s for s, f in vals if f < LIMITED]
    zero = [s for s, f in vals if f <= 0.0]
    return (max(limited) + step if limited else None), (max(zero) if zero else None)


def plot(out, curves, model, cell_ohm, label):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    plt.rcParams.update({'font.size': 9, 'axes.grid': True, 'grid.color': '#e6e6e6', 'axes.edgecolor': '#999999',
                         'axes.spines.top': False, 'axes.spines.right': False, 'legend.frameon': False,
                         'text.color': '#191919', 'axes.labelcolor': '#191919'})
    files = []
    for key, ylabel, scale, name, title in (
            ('fraction', 'available propulsion fraction [%]', 100.0, 'fraction_vs_soc.png',
             'Available propulsion vs SOC (full pedal)'),
            ('sop_W', 'cell discharge SOP [W]', 1.0, 'sop_vs_soc.png', 'Cell discharge SOP vs SOC')):
        fig, ax = plt.subplots(figsize=(7.6, 4.4), layout='constrained')
        for t in TEMPS:
            pts = curves[t]
            xs, ys = [p['soc'] * 100 for p in pts], [p[key] * scale for p in pts]
            ax.plot(xs, ys, color=COLORS[t], ls=STYLES[t], lw=2, label=f'{t:g} °C  (k {model.k(t):.2f})')
            i = min(range(len(xs)), key=lambda j: abs(xs[j] - 18.0))      # the curves separate at low SOC
            ax.annotate(f'{t:g} °C', (xs[i], ys[i]), xytext=(-6, 6 if t != 5.0 else -12), textcoords='offset points',
                        ha='right', fontsize=8, color='#191919')
        ax.set_xlabel('cell SOC [%]')
        ax.set_ylabel(ylabel)
        ax.set_xlim(10, 92)
        ax.legend(loc='lower right', fontsize=8)
        ax.set_title(f'{title}\n{label}\nassumed R_cell,25 = {cell_ohm * 1000:g} mΩ of R0 100 mΩ; r = 0.27',
                     fontsize=9, loc='left')
        fig.savefig(out / name, dpi=140)
        plt.close(fig)
        files.append(name)
    return files


def plot_sensitivity(out, sens, label):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(7.6, 4.0), layout='constrained')
    shares = sorted({s['cell_ohm'] for s in sens})
    for t in TEMPS:
        ys = [next(s['onset_soc'] for s in sens if s['cell_ohm'] == c and s['temp_C'] == t) for c in shares]
        ax.plot([c * 1000 for c in shares], [y * 100 if y else float('nan') for y in ys], color=COLORS[t],
                ls=STYLES[t], lw=2, marker='o', ms=4, label=f'{t:g} °C')
    ax.set_xlabel('assumed 25 °C cell share of R0 [mΩ] (rest = fixed wiring/shunt/contacts)')
    ax.set_ylabel('SOC where limiting begins [%]')
    ax.legend(loc='upper left', fontsize=8)
    ax.set_title(f'Onset of propulsion limiting vs assumed cell resistance\n{label}', fontsize=9, loc='left')
    fig.savefig(out / 'onset_vs_cell_share.png', dpi=140)
    plt.close(fig)
    return ['onset_vs_cell_share.png']


def run(args):
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    cell, profile, summary = receiver_cell(args.power_ratio)
    rows, sens, curves = [], [], {}
    central = None
    for cell_ohm in args.cell_ohm:
        pol, obs, sample, model, params = make_policy(cell, profile, cell_ohm, None)
        for t in TEMPS:
            start, zero = onset(pol, obs, sample, t)
            sens.append({'cell_ohm': cell_ohm, 'temp_C': t, 'k': model.k(t),
                         'r_effective_ohm': model.resistance(t, params.r0_ohm)['r_effective_ohm'],
                         'onset_soc': start, 'zero_fraction_at_or_below_soc': zero,
                         **{f'fraction_soc{int(s * 100)}': point(pol, obs, sample, s, t)['fraction']
                            for s in REPORT_SOCS}})
            for s in REPORT_SOCS:
                rows.append(dict(point(pol, obs, sample, s, t), cell_ohm=cell_ohm))
        if abs(cell_ohm - args.central_cell_ohm) < 1e-12:
            central = model
            curves = {t: [point(pol, obs, sample, round(0.11 + i * 0.005, 4), t) for i in range(160)] for t in TEMPS}
    # Outside the operating range (datasheet discharge -20..60 C): never a substitute value.
    pol, obs, sample, model, params = make_policy(cell, profile, args.central_cell_ohm, None)
    checks = {f'{t:g} C': point(pol, obs, sample, 0.5, t)['reason'] for t in (-20.1, 60.1)}
    with (out / 'sweep_points.csv').open('w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    with (out / 'sensitivity.csv').open('w', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=list(sens[0]))
        writer.writeheader()
        writer.writerows(sens)
    figures = []
    if central is not None and not args.no_plots:
        figures = plot(out, curves, central, args.central_cell_ohm, 'LITERATURE-BASED CANDIDATE, not validated on EVE')
        figures += plot_sensitivity(out, sens, 'LITERATURE-BASED CANDIDATE, not validated on EVE')
    result = {'label': ts.LABEL, 'power_ratio': args.power_ratio, 'scaling': summary,
              'model': central.describe() if central else None, 'sop_parameters': {
                  'r0_ohm': params.r0_ohm, 'r0_margin_ohm': params.r0_margin_ohm,
                  'minimum_voltage_V': params.minimum_voltage_V, 'maximum_discharge_A': params.maximum_discharge_A,
                  'soc_budget_horizon_s': params.soc_budget_horizon_s},
              'limited_threshold': LIMITED, 'sensitivity': sens, 'outside_range_checks': checks, 'figures': figures}
    (out / 'summary.json').write_text(json.dumps(result, indent=1, default=float), encoding='utf-8')
    return result


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--output-dir', required=True)
    ap.add_argument('--power-ratio', type=float, default=power_scaling.DEFAULT_POWER_RATIO)
    ap.add_argument('--cell-ohm', type=float, nargs='+', default=[0.020, 0.030, 0.045, 0.070],
                    help='assumed 25 C cell shares of R0 to compare (ohm)')
    ap.add_argument('--central-cell-ohm', type=float, default=0.030)
    ap.add_argument('--no-plots', action='store_true')
    args = ap.parse_args(argv)
    if args.central_cell_ohm not in args.cell_ohm:
        args.cell_ohm.append(args.central_cell_ohm)
    if not all(math.isfinite(c) and c > 0 for c in args.cell_ohm):
        ap.error('--cell-ohm values must be positive')
    return args


if __name__ == '__main__':
    res = run(parse_args())
    for s in res['sensitivity']:
        print(f"R_cell {s['cell_ohm'] * 1000:4.0f} mOhm  {s['temp_C']:4.0f} C  k {s['k']:.3f}  R {s['r_effective_ohm'] * 1000:6.1f} "
              f"mOhm  onset SOC {'-' if s['onset_soc'] is None else f'{100 * s['onset_soc']:.1f} %'}  "
              + ' '.join(f"{int(x * 100)}%:{s[f'fraction_soc{int(x * 100)}']:.3f}" for x in REPORT_SOCS))
    print(res['outside_range_checks'])
