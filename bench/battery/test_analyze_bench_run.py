"""Offline tests for analyze_bench_run.py on synthetic run folders; no ports, no TORCS, no real logs."""
import bisect
import csv
import hashlib
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import analyze_bench_run as an

T0 = 1000.0
CYCLE_S = 0.1           # ESP32 rate
CMD_S = 0.05            # bench command rate
TEL_S = 0.02            # TORCS telemetry rate
ARM_K, CONNECT_K, RUN_K, HOLD_K, OFF_K, N = 15, 20, 25, 380, 390, 400
PATTERN = (-0.5, 0.0, 0.2, -0.3, 0.0)    # pre-gain TORCS cell current, 3 s per step
OFFSETS = dict(i_eload=0.008, i_psu=-0.006, i_cell=-0.016)   # pre-arm readings
HDR = ('t_ms,state,temp_C,rtd_ohm,rtd_fault,i1_A,i2_A,i3_A,vbus1_V,vbus2_V,vbus3_V,vest1_V,vest2_V,vest3_V,'
       'ina_mask,src,cell_chg_Ah,cell_dis_Ah')


def pre_gain(t):
    rel = t - (T0 + RUN_K * CYCLE_S)
    return PATTERN[int(rel // 3.0) % len(PATTERN)] if rel >= 0 else 0.0


def state_at(k):
    if k < ARM_K:
        return 'DISARMED'
    if k < RUN_K:
        return 'STARTING'
    if k < HOLD_K:
        return 'RUNNING'
    return 'SAFE_HOLD' if k < OFF_K else 'OFF'


def make_run(root, name='20990101_000000', gain=2.0, delay_s=0.2, kcl_offset=0.004, telemetry=True,
             tel_gap=None, nan_cycle=None, t_ms_jump_at=None, soc_init=0.5, measured_soc0=0.42,
             charge_max=1.0, cycles=True):
    """Write a consistent synthetic run: config, control.jsonl, esp32/raw.log, telemetry/received.jsonl."""
    run = Path(root) / name
    (run / 'esp32').mkdir(parents=True)
    feedback = None
    if soc_init is not None:
        feedback = {'soc_init': {'method': 'ocv_lookup_single_voltage', 'initial_soc': soc_init,
                                 'qualification': 'approximate'}, 'sop_parameters': {'capacity_Ah': 3.5}}
    config = {'device': 'mock', 'demand': 'torcs' if telemetry else 'manual', 'torcs': 'g29', 'demand_gain': gain,
              'command_hz': 20.0, 'propulsion_feedback': feedback is not None, 'feedback': feedback,
              'limits': {'charge_max_A': charge_max, 'discharge_max_A': 5.0, 'eload_max_A': 6.0, 'slew_A_per_s': 5.0,
                         'v_min': 3.0, 'v_max': 4.18, 'kcl_tolerance_A': 0.1, 'psu_nominal_A': 1.0,
                         'esp32_stale_s': 0.5}}
    (run / 'config.json').write_text(json.dumps(config), encoding='utf-8')
    tel_rows = []
    if telemetry:
        seq = 0
        t = T0 + RUN_K * CYCLE_S - 0.5
        while t < T0 + HOLD_K * CYCLE_S:
            if not (tel_gap and tel_gap[0] <= t < tel_gap[1]):
                p = pre_gain(t)
                tel_rows.append(dict(time_s=round(t - T0, 3), received_qpc_s=round(t, 4), sequence=seq,
                                     speed_mps=20.0, longitudinal_mps=20.0, throttle=0.5 if p < 0 else 0.0,
                                     brake=0.0, motor_power_W=-p * 1e5, motor_torque_Nm=-p * 100, motor_radps=500.0,
                                     pack_power_W=-p * 1.1e5, cell_power_requested_W=p * 3.7,
                                     cell_current_unclamped_A=p, cell_current_command_A=p, command_saturated=0,
                                     discharge_Wh=0.0, charge_Wh=0.0, measured_soc=measured_soc0,
                                     sop_max_discharge_W=15.0, vehicle_limit_requested_fraction=1.0,
                                     vehicle_limit_applied_fraction=1.0, vehicle_limit_state='ACTIVE',
                                     demand_gain=gain, bench_state='RUNNING', continuity_break=False))
            seq += 1
            t += TEL_S
        (run / 'telemetry').mkdir()
        lines = [json.dumps({'kind': 'state', 'state': 'RECEIVING', 'host_qpc_s': T0})]
        lines += [json.dumps({'kind': 'sample', 'row': r}) for r in tel_rows]
        (run / 'telemetry' / 'received.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    tel_t = [r['received_qpc_s'] for r in tel_rows]

    def tel_pre(t):
        j = bisect.bisect_right(tel_t, t) - 1
        return tel_rows[j]['cell_current_unclamped_A'] if j >= 0 and t - tel_t[j] <= 0.5 else None

    records, cmds = [], []
    t = T0 + RUN_K * CYCLE_S + 0.01
    while t < T0 + HOLD_K * CYCLE_S:
        pre = tel_pre(t) if telemetry else None
        raw = None if pre is None else round(pre * gain, 4)
        request = 0.0 if raw is None else max(-5.0, min(charge_max, raw))
        cmds.append((t, request))
        records.append({'host_s': round(t, 4), 'event': 'cmd', 'request_A': request, 'demand_raw_A': raw,
                        'setpoint_A': round(1.0 - request, 4), 'psu_meas_A': 1.0})
        t += CMD_S
    cmd_t = [c[0] for c in cmds]

    def request_at(t):
        j = bisect.bisect_right(cmd_t, t) - 1
        return cmds[j][1] if j >= 0 else 0.0

    raw_lines = [f'{T0 - 1:.6f}\t2099-01-01T00:00:00.000\tHDR,{HDR}']
    chg = dis = 0.0
    prev_cell = None
    t_ms = 500000
    for k in range(N if cycles else 0):
        t = T0 + k * CYCLE_S
        state = state_at(k)
        if k < CONNECT_K or state == 'OFF':
            i_cell, i_psu, i_eload = OFFSETS['i_cell'], OFFSETS['i_psu'], OFFSETS['i_eload']
        else:
            i_cell = request_at(t - delay_s) if state == 'RUNNING' else 0.0
            i_psu = 1.0
            i_eload = i_psu - i_cell - kcl_offset          # residual PSU - eload - cell = kcl_offset
        if prev_cell is not None:
            dq = (prev_cell + i_cell) / 2 * CYCLE_S / 3600
            chg, dis = (chg + dq, dis) if dq > 0 else (chg, dis - dq)
        prev_cell = i_cell
        t_ms += 100 if k != t_ms_jump_at else 2000
        rec = {'host_s': round(t, 4), 'event': 'cycle', 'state': state, 't_ms': t_ms, 'i_eload': i_eload,
               'i_psu': i_psu, 'i_cell': i_cell, 'v_cell': 3.7, 'esp32_state': 'OK',
               'request_A': request_at(t) if state == 'RUNNING' else 0.0, 'setpoint_A': 1.0 - request_at(t),
               'kcl_error_A': round(i_cell - (i_psu - i_eload), 4), 'faults': []}
        if state == 'RUNNING':
            rec.update(saturated=False, achievable_cell_A=request_at(t), target=1.0 - request_at(t))
        if k == nan_cycle:
            rec.update(i_cell=math.nan, kcl_error_A=None)
        records.append(rec)
        raw_lines.append(f'{t - 0.005:.6f}\t2099-01-01T00:00:00.000\tDATA,{t_ms},OK,nan,nan,0,{i_eload:.4f},'
                         f'{i_psu:.4f},{"nan" if k == nan_cycle else f"{i_cell:.4f}"},3.700,3.700,3.700,nan,nan,nan,3,HW,'
                         f'{chg:.5f},{dis:.5f}')
        for name, at, extra in (('ARMED', ARM_K, {'setpoint_A': 0.95}), ('CELL_CONNECTED', CONNECT_K, {}),
                                ('RUNNING', RUN_K, {'psu_A': 1.0}),
                                ('SAFE_HOLD', HOLD_K, {'reason': 'operator_stop', 'faults': None}),
                                ('OFF', OFF_K, {'why': 'PSU is off'})):
            if k == at:
                records.append({'host_s': round(t - 0.001, 4), 'event': name, **extra})
    records.sort(key=lambda r: r['host_s'])
    (run / 'control.jsonl').write_text('\n'.join(json.dumps(r) for r in records) + '\n', encoding='utf-8')
    (run / 'esp32' / 'raw.log').write_text('\n'.join(raw_lines) + '\n', encoding='utf-8')
    return run


def digest(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob('*')) if p.is_file()}


class AnalyzeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.out = self.root / 'analysis'

    def analyze(self, run, plots=False):
        return an.analyze_run(run, self.out, plots=plots)

    def timeline(self, run):
        with (self.out / run.name / 'timeline.csv').open(encoding='utf-8', newline='') as stream:
            return list(csv.DictReader(stream))


class SignGainTimeKclTests(AnalyzeTestCase):
    def test_kcl_residual_is_psu_minus_eload_minus_cell(self):
        s = self.analyze(make_run(self.root, kcl_offset=0.004))
        cb = s['current_balance']
        self.assertAlmostEqual(cb['residual_A_by_bench_state']['RUNNING']['median'], 0.004, places=6)
        # The bench logs kcl_error = I_cell - (I_PSU - I_eload), the negative of the residual.
        self.assertLess(cb['logged_kcl_error_consistency']['max_abs_residual_plus_logged_A'], 1e-4)
        off = cb['zero_current_offsets_pre_arm']
        self.assertAlmostEqual(off['ch1_eload_A']['median'], 0.008)
        self.assertAlmostEqual(off['ch2_psu_A']['median'], -0.006)
        self.assertAlmostEqual(off['ch3_cell_A']['median'], -0.016)
        self.assertEqual(cb['samples_above_kcl_tolerance'], 0)

    def test_gain_is_checked_and_pre_gain_current_is_kept_separate(self):
        run = make_run(self.root, gain=2.0)
        s = self.analyze(run)
        gain = s['power_profile']['gain_check']
        self.assertAlmostEqual(gain['median_ratio'], 2.0, places=6)
        self.assertEqual(gain['ratio_outside_tolerance'], 0)
        rows = self.timeline(run)
        driven = [r for r in rows if r['bench_state'] == 'RUNNING' and r['tel_cell_current_unclamped_A']
                  and abs(float(r['tel_cell_current_unclamped_A']) + 0.5) < 1e-9 and r['request_A']]
        self.assertTrue(driven)
        # Pre-gain telemetry stays -0.5 A while the bench request is the gain-applied -1.0 A.
        self.assertTrue(any(abs(float(r['request_A']) + 1.0) < 1e-9 for r in driven))
        self.assertEqual(s['settings']['demand_gain'], 2.0)

    def test_stage_clamp_is_counted(self):
        s = self.analyze(make_run(self.root, gain=6.0))        # +0.2 A pre-gain -> +1.2 A > charge_max 1 A
        clamp = s['power_profile']['stage_clamp']
        self.assertGreater(clamp['above_charge_max'], 0)
        self.assertEqual(clamp['below_minus_discharge_max'], 0)
        self.assertGreater(clamp['fraction_clamped'], 0)

    def test_cell_sign_and_raw_log_agree(self):
        s = self.analyze(make_run(self.root))
        raw = s['data_quality']['control_vs_raw_log']
        self.assertEqual(raw['cycles_matched_by_t_ms'], raw['cycles'])
        self.assertEqual(raw['i3_magnitude_mismatches'], 0)
        self.assertEqual(raw['cell_sign_vs_raw_i3'], 'same')

    def test_tracking_metrics_and_delay(self):
        s = self.analyze(make_run(self.root, delay_s=0.2))
        trk = s['current_tracking']
        steady = trk['metrics']['measured_minus_requested']['steady_request']
        self.assertLess(steady['MAE_A'], 1e-9)                 # steady state is exact in the synthetic run
        self.assertGreater(trk['metrics']['measured_minus_requested']['all']['max_abs_A'], 0.1)  # transients
        self.assertAlmostEqual(trk['delay']['best_lag_s'], 0.2, delta=0.06)
        self.assertFalse(trk['delay']['at_search_edge'])
        self.assertIn('propulsion', trk['metrics']['measured_minus_requested'])
        self.assertIn('regen', trk['metrics']['measured_minus_requested'])


class DataQualityTests(AnalyzeTestCase):
    def test_stale_telemetry_is_not_joined(self):
        run = make_run(self.root, tel_gap=(T0 + 10.0, T0 + 12.0))
        s = self.analyze(run)
        self.assertGreaterEqual(s['data_quality']['telemetry']['receive_steps_over_stale_s'], 1)
        rows = self.timeline(run)
        in_gap = [r for r in rows if T0 + 11.0 <= float(r['host_s']) < T0 + 12.0]
        self.assertTrue(in_gap)
        self.assertTrue(all(r['telemetry_fresh'] == 'False' and r['tel_motor_power_W'] == '' for r in in_gap))

    def test_missing_values_and_esp32_gaps_are_flagged(self):
        s = self.analyze(make_run(self.root, nan_cycle=100, t_ms_jump_at=200))
        esp = s['data_quality']['esp32']
        self.assertEqual(esp['samples_with_missing_values'], 1)
        self.assertGreaterEqual(esp['gaps'], 1)
        self.assertGreaterEqual(esp['max_step_s'], 1.9)

    def test_limit_breakdown_separates_sop_from_limiter_state(self):
        rows = ([{'vehicle_limit_state': 'ACTIVE', 'vehicle_limit_requested_fraction': 1.0,
                  'vehicle_limit_applied_fraction': 1.0}] * 6
                + [{'vehicle_limit_state': 'ACTIVE', 'vehicle_limit_requested_fraction': 0.8,
                    'vehicle_limit_applied_fraction': 0.8}] * 2
                + [{'vehicle_limit_state': 'FAULT_STALE', 'vehicle_limit_requested_fraction': 1.0,
                    'vehicle_limit_applied_fraction': 0.0}] * 2)
        out = an.limit_breakdown(rows, an.SETTINGS)
        self.assertAlmostEqual(out['sop_limited_fraction_of_samples'], 0.2)
        self.assertAlmostEqual(out['state_limited_fraction_of_samples'], 0.2)
        self.assertAlmostEqual(out['min_requested_fraction_active'], 0.8)
        self.assertEqual(an.limit_breakdown([], an.SETTINGS)['basis'], 'not_available')


class SocTests(AnalyzeTestCase):
    def test_recorded_initial_soc_and_net_charge(self):
        s = self.analyze(make_run(self.root, soc_init=0.5))
        soc = s['soc_sop']
        self.assertEqual(soc['initial_soc'], 0.5)
        self.assertIn('recorded', soc['initial_soc_basis'])
        self.assertAlmostEqual(soc['replay_soc']['start'], 0.5, places=4)
        expected = soc['net_cell_charge_connected_Ah'] / 3.5
        self.assertAlmostEqual(soc['replay_soc']['end'] - soc['replay_soc']['start'], expected, delta=2e-4)
        fw = soc['firmware_counter_cross_check']
        self.assertAlmostEqual(fw['firmware_net_Ah'], fw['bench_trapz_net_Ah'], delta=1e-4)

    def test_initial_soc_is_inferred_from_live_telemetry_when_not_recorded(self):
        s = self.analyze(make_run(self.root, soc_init=None, measured_soc0=0.42))
        soc = s['soc_sop']
        self.assertIn('inferred', soc['initial_soc_basis'])
        self.assertAlmostEqual(soc['initial_soc'], 0.42, delta=1e-4)   # only tiny pre-run offsets before it


class OutputTests(AnalyzeTestCase):
    def test_outputs_are_written_and_inputs_untouched(self):
        run = make_run(self.root)
        before = digest(run)
        s = self.analyze(run, plots=True)
        self.assertEqual(digest(run), before)
        out = self.out / run.name
        for name in ('timeline.csv', 'commands.csv', 'tracking_metrics.csv', 'rest_points.csv', 'events.csv',
                     'summary.json', 'report.md', 'power_profile.png', 'current_tracking.png',
                     'sensing_current_balance.png', 'soc_sop.png', 'vehicle.png'):
            self.assertTrue((out / name).exists(), name)
        summary = json.loads((out / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['schema'], an.SCHEMA)
        for section in ('power_profile', 'current_tracking', 'battery_sensing', 'current_balance', 'soc_sop', 'vehicle'):
            self.assertIn('basis', summary[section], section)
        self.assertFalse(summary['battery_sensing']['instrument_readback_recorded'])
        self.assertIn('not a measurement-accuracy result', summary['battery_sensing']['claim'])
        self.assertTrue(summary['inputs']['control']['sha256'])
        self.assertTrue(summary['assumptions'] and summary['limitations'])
        self.assertIn('| Item | Value | Basis |', (out / 'report.md').read_text(encoding='utf-8'))
        self.assertEqual(s['status'], 'OK')

    def test_output_inside_run_folder_is_refused(self):
        run = make_run(self.root)
        with self.assertRaises(ValueError):
            an.analyze_run(run, run / 'analysis', plots=False)
        with self.assertRaises(ValueError):
            an.analyze_run(run, run.parent, plots=False)        # would write into <root>/<run>/

    def test_manual_run_without_telemetry(self):
        s = self.analyze(make_run(self.root, telemetry=False, soc_init=None))
        self.assertEqual(s['status'], 'OK')
        self.assertEqual(s['power_profile']['basis'], 'not_available')
        self.assertEqual(s['vehicle']['basis'], 'not_available')
        self.assertEqual(s['data_quality']['telemetry']['basis'], 'not_available')
        self.assertIsNone(s['soc_sop']['initial_soc'])

    def test_run_without_cycles(self):
        s = self.analyze(make_run(self.root, cycles=False))
        self.assertEqual(s['status'], 'NO_CYCLES')
        self.assertTrue((self.out / s['run'] / 'summary.json').exists())

    def test_overview_flags_redeclared_initial_soc_and_config_groups(self):
        a = make_run(self.root, name='20990101_000000', soc_init=0.5)
        b = make_run(self.root, name='20990101_010000', soc_init=0.5)
        c = make_run(self.root, name='20990101_020000', soc_init=0.5, gain=3.0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(an.main([str(a), str(b), str(c), '--output-dir', str(self.out), '--no-plots']), 0)
        rows = json.loads((self.out / 'runs_overview.json').read_text(encoding='utf-8'))['runs']
        self.assertIsNone(rows[0]['same_initial_soc_as_previous_run'])
        self.assertTrue(rows[1]['same_initial_soc_as_previous_run'])
        self.assertGreater(rows[1]['initial_minus_previous_end_pp'], 0)     # the cell was discharged in run a
        self.assertEqual(rows[0]['config_group'], rows[1]['config_group'])
        self.assertNotEqual(rows[1]['config_group'], rows[2]['config_group'])
        self.assertTrue((self.out / 'runs_overview.csv').exists())


class DataSourceLabelTests(AnalyzeTestCase):
    """H-3: mock results can not be mistaken for physical measurements; candidate runs are marked."""

    def set_config(self, run, **fields):
        cfg = json.loads((run / 'config.json').read_text(encoding='utf-8'))
        cfg.update(fields)
        (run / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')

    def report(self, run):
        return (self.out / run.name / 'report.md').read_text(encoding='utf-8')

    def test_mock_run_is_labelled_simulated(self):
        run = make_run(self.root)
        s = self.analyze(run)
        text = self.report(run)
        self.assertTrue(text.splitlines()[2].startswith('**DEVICE: MOCK'))
        self.assertIn('NOT physical measurements', text)
        basis_cells = [line.rsplit('|', 2)[-2].strip() for line in text.splitlines() if line.startswith('| ')][1:]
        self.assertTrue(basis_cells)
        self.assertFalse([c for c in basis_cells if 'measured' in c and 'simulated' not in c], basis_cells)
        summary = json.loads((self.out / run.name / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['data_source']['device'], 'MOCK')
        self.assertFalse(summary['data_source']['physical_measurement'])
        self.assertTrue(summary['limitations'][0].startswith('DEVICE: MOCK'))
        self.assertEqual(summary['settings']['data_source'], 'MOCK')

        def bases(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k == 'basis' and isinstance(v, str):
                        yield v
                    else:
                        yield from bases(v)
            elif isinstance(obj, list):
                for v in obj:
                    yield from bases(v)
        self.assertFalse([b for b in bases(summary) if 'measured' in b and 'simulated' not in b])
        self.assertEqual(s['data_source']['device'], 'MOCK')

    def test_hardware_run_keeps_measured(self):
        run = make_run(self.root)
        self.set_config(run, device='hardware')
        self.analyze(run)
        text = self.report(run)
        self.assertTrue(text.splitlines()[2].startswith('**DEVICE: HARDWARE'))
        self.assertIn('| measured vs commanded |', text)
        self.assertNotIn('simulated', text)

    def test_missing_device_is_unknown(self):
        run = make_run(self.root)
        cfg = json.loads((run / 'config.json').read_text(encoding='utf-8'))
        del cfg['device']
        (run / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
        self.analyze(run)
        self.assertIn('DEVICE: UNKNOWN', self.report(run))

    def test_candidate_and_charge_runs_are_marked_and_grouped_apart(self):
        base = make_run(self.root, name='20990101_000000')
        cand = make_run(self.root, name='20990101_010000')
        self.set_config(cand, temperature_sop_candidate={'label': 'x'}, mock_temperature_C=5.0, charge_sop=True)
        self.analyze(base)
        s = self.analyze(cand)
        text = self.report(cand)
        self.assertIn('LITERATURE-BASED CANDIDATE - NOT VALIDATED ON EVE INR18650/35V', text)
        self.assertIn('injected mock temperature 5.0 C', text)
        self.assertIn('CHARGE-SIDE SOP', text)
        self.assertIn('temperature SOP candidate', text)
        self.assertTrue(s['settings']['temperature_sop_candidate'] and s['settings']['charge_sop'])
        an.main(['--root', str(self.root), '--output-dir', str(self.out), '--no-plots'])
        with (self.out / 'runs_overview.csv').open(encoding='utf-8', newline='') as stream:
            rows = {r['run']: r for r in csv.DictReader(stream)}
        self.assertNotEqual(rows[base.name]['config_group'], rows[cand.name]['config_group'])
        self.assertEqual(rows[cand.name]['temperature_sop_candidate'], 'True')

    def test_mock_plots_written_with_labels(self):
        run = make_run(self.root)
        s = self.analyze(run, plots=True)
        self.assertTrue(s['figures'])
        self.assertEqual(s['settings']['data_source'], 'MOCK')


if __name__ == '__main__':
    unittest.main()
