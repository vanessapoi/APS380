"""Tests for the literature-based temperature SOP candidate (temperature_sop.py) and its opt-in use by the
battery-bench SOP policy, the bench CLI, the live data layer, the three-page dashboard and the offline sweep.

LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V. Simulation only: no ports or hardware."""
import contextlib
import io
import json
import math
import statistics
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import battery_bench as b
import battery_feedback as bf
import bench_dashboard3 as d3
import bench_live as bl
import temperature_sop as ts
import temperature_sop_sweep as sweep
from vehicle_power_limit import PowerFeedback

HERE = Path(__file__).resolve().parent


def data():
    return json.loads((HERE / 'zatta2024_ecm_discharge.json').read_text(encoding='utf-8'))


class LiteratureDataTests(unittest.TestCase):
    def test_transcription_rows_spot_values_and_trend(self):
        d = data()
        rows = {(r[0], r[1], r[2]): r[3:] for r in d['rows']}
        self.assertEqual(len(rows), 4 * 3 * 9)
        # Spot values as printed in Zatta et al. 2024, Tables A1-A4 (discharge: Rs, R1, C1, R2, C2).
        self.assertEqual(rows[('P28A', 5, 0.5)], [0.0272, 0.0178, 819.0, 0.0130, 33119.0])
        self.assertEqual(rows[('P28A', 25, 0.5)], [0.0173, 0.0077, 1408.0, 0.0063, 30551.0])
        self.assertEqual(rows[('P30B', 25, 0.9)], [0.0127, 0.0125, 1652.0, 0.0069, 95862.0])
        self.assertEqual(rows[('VTC5D', 5, 0.2)], [0.0249, 0.0188, 1367.0, 0.0154, 15964.0])
        self.assertEqual(rows[('VTC5D', 40, 0.9)], [0.0141, 0.0058, 2081.0, 0.0039, 10820.0])
        for cell in ('P28A', 'P28B', 'P30B', 'VTC5D'):
            for k in range(1, 10):
                s = k / 10
                self.assertTrue(rows[(cell, 5, s)][0] > rows[(cell, 25, s)][0] > rows[(cell, 40, s)][0], (cell, s))
        self.assertEqual(d['flags'][0]['cell'], 'P28B')
        self.assertIn('10.3390/batteries10070248', d['source']['doi'])

    def test_effective_resistance_horizon(self):
        p = {'Rs': 0.02, 'R1': 0.01, 'C1': 1000.0, 'R2': 0.01, 'C2': 30000.0}      # tau1 10 s, tau2 300 s
        self.assertAlmostEqual(ts.effective_resistance(p, 0.0), 0.02)
        self.assertAlmostEqual(ts.effective_resistance(p, 10.0),
                               0.02 + 0.01 * (1 - math.exp(-1)) + 0.01 * (1 - math.exp(-10 / 300)))
        self.assertAlmostEqual(ts.effective_resistance(p, 1e6), 0.04)


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.m = ts.TemperatureCandidate.load(10.0)

    def test_k_points_are_the_median_literature_ratios(self):
        d = data()
        rows = {(r[0], r[1], r[2]): dict(zip(d['columns'], r)) for r in d['rows']}
        ratios = []
        for cell in ('P28A', 'P28B', 'P30B', 'VTC5D'):
            for s in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8):
                if (cell, s) == ('P28B', 0.3):                  # flagged C1 ("12,08"), left out
                    continue
                ratios.append(ts.effective_resistance(rows[(cell, 5, s)], 10.0) /
                              ts.effective_resistance(rows[(cell, 25, s)], 10.0))
        self.assertAlmostEqual(self.m.k(5.0), statistics.median(ratios), places=12)
        self.assertEqual(self.m.k(25.0), 1.0)
        self.assertTrue(1.5 < self.m.k(5.0) < 1.7 and 0.7 < self.m.k(40.0) < 0.8)
        self.assertEqual(self.m.points_C, (5, 25, 40))

    def test_interpolation_monotonic_and_no_extrapolation(self):
        ks = [self.m.k(t / 2) for t in range(10, 81)]
        self.assertTrue(all(a > b for a, b in zip(ks, ks[1:])))
        for t in (4.99, 40.01, -10.0, 60.0, float('nan'), None):
            self.assertIsNone(self.m.k(t), t)
            self.assertIsNone(self.m.resistance(t, 0.1) if t is not None else self.m.k(t))

    def test_k_barely_depends_on_the_horizon(self):
        k = [ts.TemperatureCandidate.load(h).k(5.0) for h in (1.0, 10.0, 60.0)]
        self.assertLess(max(k) - min(k), 0.1)

    def test_split_fixed_part_independent_of_temperature(self):
        r5, r25, r40 = (self.m.resistance(t, 0.1) for t in (5.0, 25.0, 40.0))
        self.assertEqual(r5['r_fixed_ohm'], r25['r_fixed_ohm'])
        self.assertEqual(r5['r_fixed_ohm'], r40['r_fixed_ohm'])
        self.assertAlmostEqual(r25['r_effective_ohm'], 0.1)
        self.assertAlmostEqual(r5['r_cell_ohm'], 0.03 * self.m.k(5.0))
        with self.assertRaises(ts.CandidateConfigError):
            ts.TemperatureCandidate.load(10.0, cell_resistance_ohm=0.1).resistance(25.0, 0.1)

    def test_bad_configurations_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = json.loads(ts.DEFAULT_CONFIG.read_text(encoding='utf-8'))
            (Path(tmp) / cfg['data_file']).write_text((HERE / cfg['data_file']).read_text(encoding='utf-8'),
                                                       encoding='utf-8')
            cases = [dict(cfg, label='validated'), dict(cfg, cell_resistance_25C_ohm=-0.01),
                     {k: v for k, v in cfg.items() if k != 'soc_rows_used'}, dict(cfg, data_file='missing.json'),
                     dict(cfg, temperature_stale_s=0)]
            for i, bad in enumerate(cases):
                path = Path(tmp) / f'bad{i}.json'
                path.write_text(json.dumps(bad), encoding='utf-8')
                with self.assertRaises(ts.CandidateConfigError, msg=i):
                    ts.TemperatureCandidate.load(10.0, path)
            with self.assertRaises(ts.CandidateConfigError):
                ts.TemperatureCandidate.load(0.0)
            with self.assertRaises(ts.CandidateConfigError):
                ts.TemperatureCandidate.load(10.0, Path(tmp) / 'nope.json')

    def test_temperature_input_never_substitutes(self):
        s = lambda **kw: SimpleNamespace(**dict(dict(host_s=10.0, temp_C=5.0, rtd_fault=0), **kw))  # noqa: E731
        self.assertEqual(ts.temperature_input(s(), 11.0, 2.0), ('VALID', 5.0))
        self.assertEqual(ts.temperature_input(s(rtd_fault=None), 11.0, 2.0), ('VALID', 5.0))
        self.assertEqual(ts.temperature_input(s(temp_C=float('nan')), 11.0, 2.0), ('TEMPERATURE_NAN', None))
        self.assertEqual(ts.temperature_input(s(rtd_fault=4), 11.0, 2.0), ('TEMPERATURE_SENSOR_FAULT', None))
        self.assertEqual(ts.temperature_input(s(), 12.5, 2.0), ('TEMPERATURE_STALE', None))
        self.assertEqual(ts.temperature_input(None, 12.5, 2.0), ('NO_SAMPLE', None))


class Obs:
    def __init__(self, soc):
        self.soc = soc

    def snapshot(self):
        return {'soc': self.soc, 'age_s': 0.0, 'gaps': 0, 'fresh': True}


def receiver():
    cell, profile, _summary = sweep.receiver_cell(0.27)
    return cell, profile


def row(throttle=1.0, soc=0.25):
    return dict(throttle=throttle, brake=0.0, speed_mps=20.0, soc=soc, motor_power_W=0.0, motor_radps=600.0)


class PolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cell, cls.profile = receiver()
        cls.params = bf.load_sop_parameters()

    def policy(self, soc, temp=25.0, model=True, fault=0, host=0.0, now=0.0):
        sample = SimpleNamespace(host_s=host, temp_C=temp, rtd_fault=fault)
        m = ts.TemperatureCandidate.load(self.params.soc_budget_horizon_s) if model else None
        pol = bf.MeasuredRintPolicy(self.params, Obs(soc), 1.0, lambda: 'RUNNING', temperature_model=m,
                                    temperature_source=(lambda: sample) if model else None, clock=lambda: now)
        pol.configure(self.cell, self.profile)
        return pol

    def test_off_is_the_existing_policy(self):
        _s, f, r = self.policy(0.25, model=False).evaluate_row(row())
        self.assertFalse(any(k.startswith(('sop_temperature', 'sop_r_cell', 'sop_r_fixed', 'sop_r_effective',
                                           'sop_binding')) for k in r))
        self.assertAlmostEqual(f, 0.934, places=3)
        self.assertNotIn('temperature_sop_candidate', self.policy(0.25, model=False).describe())

    def test_candidate_at_25c_equals_off_and_temperature_orders_the_fraction(self):
        _s, off, r_off = self.policy(0.25, model=False).evaluate_row(row())
        _s, f25, r25 = self.policy(0.25, 25.0).evaluate_row(row())
        self.assertEqual(f25, off)
        self.assertEqual(r25['sop_max_discharge_W'], r_off['sop_max_discharge_W'])
        _s, f5, r5 = self.policy(0.25, 5.0).evaluate_row(row())
        _s, f40, r40 = self.policy(0.25, 40.0).evaluate_row(row())
        self.assertLess(f5, f25)
        self.assertGreater(f40, f25)
        self.assertGreater(r5['sop_r_effective_ohm'], 0.1)
        self.assertEqual((r5['sop_temperature_status'], r5['sop_binding']), ('VALID', 'VOLTAGE_FLOOR'))
        self.assertEqual(r5['sop_temperature_label'], ts.TELEMETRY_LABEL)
        _s, f80, _r = self.policy(0.80, 5.0).evaluate_row(row(soc=0.8))
        self.assertEqual(f80, 1.0)                           # high SOC: no temperature limitation at 5 C

    def test_full_pedal_does_not_change_the_limit(self):
        f = [self.policy(0.25, 5.0).evaluate_row(row(throttle=t))[1] for t in (0.3, 0.7, 1.0)]
        self.assertEqual(len(set(f)), 1)

    def test_unusable_temperature_gives_zero_and_a_reason(self):
        cases = [(dict(temp=float('nan')), 'TEMPERATURE_NAN'), (dict(fault=1), 'TEMPERATURE_SENSOR_FAULT'),
                 (dict(now=5.0), 'TEMPERATURE_STALE'), (dict(temp=4.0), 'TEMPERATURE_OUTSIDE_LITERATURE_RANGE'),
                 (dict(temp=41.0), 'TEMPERATURE_OUTSIDE_LITERATURE_RANGE')]
        for kw, status in cases:
            _s, f, r = self.policy(0.5, **kw).evaluate_row(row(soc=0.5))
            self.assertEqual(f, 0.0, status)
            self.assertIs(r['sop_model_valid'], False)
            self.assertTrue(r['sop_reason'].startswith(status))
            self.assertIn('no substitute temperature', r['sop_reason'])
            self.assertEqual(r['sop_temperature_status'], status)
            self.assertIsNone(r['sop_r_effective_ohm'])

    def test_invalid_temperature_stops_feedback_until_reset(self):
        pol = self.policy(0.5, temp=float('nan'))
        fb = PowerFeedback(pol, clock=lambda: 1.0, send_soc=True)
        sent = []
        sock = SimpleNamespace(sendto=lambda data, addr: sent.append(data.decode('ascii')))
        ack = json.dumps({'power_limit': dict(enabled=True, commanded=1, applied=1, state='ACTIVE', sequence=1)})
        base = {'session_id': 'race-1', 'target_available': True, 'soc': 0.5, 'throttle': 1.0, 'brake': 0.0,
                'speed_mps': 20.0, 'motor_power_W': 0.0, 'motor_radps': 600.0}
        fb.handle(dict(base), ack, None, sock)
        self.assertEqual(sent, [])                            # nothing sent: native FAULT_STALE follows
        self.assertIn('TEMPERATURE_NAN', fb.error)
        pol.temperature_source().temp_C = 25.0
        fb.handle(dict(base), ack, None, sock)
        self.assertEqual(sent, [])                            # still needs an explicit RESET POWER
        fb.request_reset()
        fb.handle(dict(base), ack, None, sock)
        self.assertTrue(sent and sent[-1].startswith('APS380POWER2 race-1'))
        self.assertTrue(sent[-1].split()[5] == '1')           # reset flag sent


class BenchTests(unittest.TestCase):
    def parse(self, argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return b.parse_args(argv)

    def test_cli_is_mock_only_and_needs_an_injected_temperature(self):
        ok = ['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3', '--temperature-sop-candidate',
              '--mock-temperature-C', '5']
        args = self.parse(ok)
        self.assertTrue(args.temperature_sop_candidate)
        for bad in (ok[:-2], ok + ['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10',
                                   '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator'],
                    ['--demand', 'torcs', '--temperature-sop-candidate', '--mock-temperature-C', '5'],
                    ['--candidate-cell-resistance-ohm', '0.03'], ['--mock-temperature-C', 'nan'],
                    ['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10', '--confirm-psu-1A-vlimit',
                     '--confirm-fuse-and-operator', '--mock-temperature-C', '5']):
            with self.assertRaises(SystemExit, msg=bad):
                self.parse(bad)

    def test_config_record_only_when_enabled(self):
        self.assertNotIn('temperature_sop_candidate', b.bench_config(self.parse(['--demand', 'torcs'])))
        args = self.parse(['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3',
                           '--temperature-sop-candidate', '--mock-temperature-C', '40'])
        args.temperature_candidate_info = ts.TemperatureCandidate.load(10.0).describe()
        cfg = b.bench_config(args)
        self.assertEqual(cfg['mock_temperature_C'], 40.0)
        self.assertEqual(cfg['temperature_sop_candidate']['label'], ts.LABEL)
        json.dumps(cfg)

    def test_mock_bench_reports_the_injected_temperature_only(self):
        m = b.MockBench(clock=lambda: 1.0)
        self.assertTrue(math.isnan(m.sample().temp_C))      # default: no temperature, like the RTD disabled
        self.assertIsNone(m.sample().rtd_fault)
        m.temp_C, m.rtd_fault = 5.0, 1
        s = m.sample()
        self.assertEqual((s.temp_C, s.rtd_fault), (5.0, 1))
        hw = b.Sample.from_row({'host_s': 1.0, 't_ms': 1, 'state': 'OK', 'src': 'HW', 'temp_C': 24.0, 'rtd_fault': 0})
        self.assertEqual((hw.temp_C, hw.rtd_fault), (24.0, 0))


class DisplayAndSweepTests(unittest.TestCase):
    def test_live_layer_and_dashboard_labels(self):
        from test_bench_live import Producer, T0
        from test_bench_dashboard import snap_of
        with tempfile.TemporaryDirectory() as tmp:
            p = Producer(Path(tmp) / 'run', device='mock')
            p.row_extra = lambda host: {'sop_temperature_model': 'literature_candidate',
                                        'sop_temperature_label': ts.TELEMETRY_LABEL, 'sop_temperature_input_C': 5.0,
                                        'sop_temperature_status': 'VALID', 'sop_temperature_k': 1.58,
                                        'sop_r_cell_ohm': 0.0474, 'sop_r_fixed_ohm': 0.07, 'sop_r_effective_ohm': 0.1174,
                                        'sop_temperature_range_C': '5-40', 'sop_binding': 'VOLTAGE_FLOOR'}
            end = p.drive(T0, 1.0)
            snap = snap_of(p.run, end)
            cand = snap['sop']['temperature_candidate']
            self.assertEqual((cand['input_C']['value'], cand['input_C']['kind']), (5.0, 'mock'))
            line = d3.candidate_line(cand)
            self.assertIn('INJECTED (MOCK)', line)
            self.assertIn('NOT VALIDATED ON EVE', line)
            tile = d3.Page1Model.build(snap, {'mode': d3.run_mode(snap), 'config': None})['tiles']['temperature']
            self.assertEqual(tile['title'], 'CELL TEMP · INJECTED (MOCK)')
            rows = d3.Page2Model.variables({'sop': {'r0_ohm': 0.1}, 'policy': {}, 'limits': {}}, None, cand)
            self.assertTrue(any(r[0] == 'R(T)' and '117.4 mΩ' in r[2] for r in rows))
            p2 = Producer(Path(tmp) / 'run2', device='mock')
            end2 = p2.drive(T0, 1.0)
            self.assertIsNone(snap_of(p2.run, end2)['sop']['temperature_candidate'])

    def test_sweep_thresholds(self):
        with tempfile.TemporaryDirectory() as tmp:
            res = sweep.run(sweep.parse_args(['--output-dir', tmp, '--cell-ohm', '0.02', '0.05', '--central-cell-ohm',
                                              '0.03', '--no-plots']))
        onset = {(s['cell_ohm'], s['temp_C']): s['onset_soc'] for s in res['sensitivity']}
        for c in (0.02, 0.03, 0.05):
            self.assertGreater(onset[(c, 5.0)], onset[(c, 25.0)])
            self.assertGreater(onset[(c, 25.0)], onset[(c, 40.0)])
        self.assertEqual(onset[(0.02, 25.0)], onset[(0.05, 25.0)])        # 25 C does not depend on the split
        self.assertGreater(onset[(0.05, 5.0)], onset[(0.02, 5.0)])
        self.assertTrue(all(v.startswith('TEMPERATURE_OUTSIDE_LITERATURE_RANGE') for v in res['outside_range_checks'].values()))


if __name__ == '__main__':
    unittest.main()
