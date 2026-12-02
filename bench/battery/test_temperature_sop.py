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
            self.assertIsNone(self.m.k(t), t)                              # literature data: no extrapolation
        for t in (-20.01, 60.01, float('nan')):
            self.assertIsNone(self.m.resistance(t, 0.1), t)                # outside the operating range
        cold, hot = self.m.resistance(-10.0, 0.1), self.m.resistance(55.0, 0.1)
        self.assertEqual((cold['k'], cold['k_held']), (self.m.k(5.0), True))      # k held at the table edge
        self.assertEqual((hot['k'], hot['k_held']), (self.m.k(40.0), True))

    def test_derating_envelope(self):
        d = self.m.derate
        self.assertEqual([d(t) for t in (-20.0, 5.0, 25.0, 45.0, 60.0)], [0.0, 1.0, 1.0, 1.0, 0.0])
        self.assertAlmostEqual(d(-7.5), 0.5)
        self.assertAlmostEqual(d(52.5), 0.5)
        self.assertIsNone(d(-20.5))
        self.assertIsNone(d(61.0))
        temps = [t / 2 for t in range(-40, 121)]
        vals = [d(t) for t in temps]
        peak = vals.index(1.0)
        self.assertTrue(all(a <= b for a, b in zip(vals[:peak], vals[1:peak + 1])))   # rises to full current
        self.assertTrue(all(a >= b for a, b in zip(vals[peak:], vals[peak + 1:])))   # then falls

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
        self.assertEqual(ts.temperature_input(s(temp_C=-242.0), 11.0, 2.0), ('TEMPERATURE_IMPLAUSIBLE', None))
        self.assertEqual(ts.temperature_input(s(temp_C=100.5), 11.0, 2.0), ('TEMPERATURE_IMPLAUSIBLE', None))
        self.assertEqual(ts.temperature_input(s(temp_C=-40.5), 11.0, 2.0), ('TEMPERATURE_IMPLAUSIBLE', None))
        self.assertEqual(ts.temperature_input(s(temp_C=-20.0), 11.0, 2.0), ('VALID', -20.0))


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
                 (dict(now=5.0), 'TEMPERATURE_STALE'), (dict(temp=-25.0), 'TEMPERATURE_OUTSIDE_OPERATING_RANGE'),
                 (dict(temp=61.0), 'TEMPERATURE_OUTSIDE_OPERATING_RANGE')]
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
        self.assertTrue(all(v.startswith('TEMPERATURE_OUTSIDE_OPERATING_RANGE') for v in res['outside_range_checks'].values()))


# ---------------------------------------------------------------- measured (ESP32 RTD) temperature -> SOP
HDR = 'HDR,' + ','.join(('t_ms', 'state', 'temp_C', 'rtd_ohm', 'rtd_fault', 'i1_A', 'i2_A', 'i3_A', 'vbus1_V',
                         'vbus2_V', 'vbus3_V', 'vest1_V', 'vest2_V', 'vest3_V', 'ina_mask', 'src', 'cell_chg_Ah',
                         'cell_dis_Ah'))


def esp32_sample(temp, fault=0, host=100.0):
    """A Sample from simulated ESP32 serial lines, through the real line parser and Sample.from_row."""
    import esp32_monitor
    state = esp32_monitor.MonitorState()
    state.feed(HDR, host - 0.1)
    state.feed(f'DATA,1000,OK,{temp},108.2,{fault},2.5,1.0,-1.5,3.6,3.6,3.55,3.6,3.6,3.55,7,HW,0.0,0.01', host)
    return b.Sample.from_row(state.latest(), 'charging')


def feedback_packet_fraction(policy, soc):
    """Propulsion fraction of the APS380POWER2 packet that PowerFeedback sends to TORCS for one telemetry row."""
    ack = json.dumps({'power_limit': dict(enabled=True, commanded=1, applied=1, state='ACTIVE', sequence=1)})
    packets = []
    fb = PowerFeedback(policy, clock=lambda: 1.0, send_soc=True)
    fb.handle({'session_id': 'race-1', 'target_available': True, 'soc': soc, 'throttle': 1.0, 'brake': 0.0,
               'speed_mps': 20.0, 'motor_power_W': 0.0, 'motor_radps': 600.0}, ack, None,
              SimpleNamespace(sendto=lambda d, a: packets.append(d.decode('ascii'))))
    return fb, (float(packets[-1].split()[4]) if packets else None)


class MeasuredTemperatureTests(unittest.TestCase):
    """Temperature-dependent SOP fed by (simulated) ESP32 RTD telemetry, active (mock) and shadow (logged only)."""
    TEMPS = (5.0, 25.0, 35.0, 40.0)

    @classmethod
    def setUpClass(cls):
        cls.cell, cls.profile = receiver()
        cls.params = bf.load_sop_parameters()

    def policy(self, sample, soc=0.25, mode='active', now=100.0, params=None, model=True, state='RUNNING'):
        params = params or self.params
        m = ts.TemperatureCandidate.load(params.soc_budget_horizon_s) if model else None
        pol = bf.MeasuredRintPolicy(params, Obs(soc), 1.0, lambda: state, temperature_model=m,
                                    temperature_source=(lambda: sample) if model else None, clock=lambda: now,
                                    temperature_mode=mode, temperature_source_label=ts.SOURCE_RTD)
        pol.configure(self.cell, self.profile)
        return pol

    def test_parser_carries_the_rtd_temperature(self):
        s = esp32_sample(31.25, fault=0)
        self.assertEqual((s.temp_C, s.rtd_fault, s.host_s), (31.25, 0, 100.0))
        self.assertTrue(math.isnan(esp32_sample('nan').temp_C))           # RTD disabled in the firmware

    def test_active_resistance_current_and_fraction_follow_the_measured_temperature(self):
        out = {t: self.policy(esp32_sample(t)).evaluate_row(row())[2] for t in self.TEMPS}
        r = [out[t]['sop_r_effective_ohm'] for t in self.TEMPS]
        amps = [out[t]['sop_max_discharge_A'] for t in self.TEMPS]
        frac = [out[t]['sop_vehicle_fraction'] for t in self.TEMPS]
        self.assertEqual(r, sorted(r, reverse=True))                         # colder -> higher resistance
        self.assertEqual(len(set(r)), 4)
        self.assertAlmostEqual(out[25.0]['sop_r_effective_ohm'], self.params.r0_ohm, places=12)
        self.assertEqual(amps, sorted(amps))                                 # colder -> less discharge current
        self.assertEqual(frac, sorted(frac))
        self.assertLess(frac[0], frac[1])                                    # 5 C really derates at 25 % SOC
        for t in self.TEMPS:
            self.assertEqual((out[t]['sop_temperature_input_C'], out[t]['sop_temperature_status']), (t, 'VALID'))
            self.assertEqual(out[t]['sop_temperature_source'], ts.SOURCE_RTD)
        _s, off, _r = self.policy(esp32_sample(25.0), model=False).evaluate_row(row())
        self.assertEqual(frac[1], off)                                       # 25 C equals the existing SOP

    def test_torcs_packet_carries_the_temperature_dependent_fraction(self):
        sent = {t: feedback_packet_fraction(self.policy(esp32_sample(t)), 0.25)[1] for t in self.TEMPS}
        self.assertEqual([sent[t] for t in self.TEMPS], sorted(sent[t] for t in self.TEMPS))
        self.assertLess(sent[5.0], sent[25.0])

    def test_shadow_logs_the_same_values_and_never_changes_propulsion(self):
        _s, off, r_off = self.policy(esp32_sample(25.0), model=False).evaluate_row(row())
        for t in self.TEMPS:
            _s, active, r_act = self.policy(esp32_sample(t)).evaluate_row(row())
            _s, applied, r = self.policy(esp32_sample(t), mode='shadow').evaluate_row(row())
            self.assertEqual(applied, off, t)
            self.assertEqual(r['sop_max_discharge_A'], r_off['sop_max_discharge_A'])
            self.assertNotIn('sop_temperature_model', r)                     # not reported as the active model
            self.assertEqual(r['sop_temperature_mode'], 'shadow')
            self.assertEqual(r['sop_temperature_shadow_input_C'], t)
            self.assertEqual(r['sop_temperature_shadow_status'], 'VALID')
            self.assertEqual(r['sop_temperature_shadow_source'], ts.SOURCE_RTD)
            self.assertEqual(r['sop_temperature_shadow_vehicle_fraction'], active)
            self.assertEqual(r['sop_temperature_shadow_max_discharge_A'], r_act['sop_max_discharge_A'])
            self.assertEqual(r['sop_temperature_shadow_r_effective_ohm'], r_act['sop_r_effective_ohm'])
            self.assertEqual(feedback_packet_fraction(self.policy(esp32_sample(t), mode='shadow'), 0.25)[1], off)
        idle = self.policy(esp32_sample(5.0), mode='shadow', state='ARMED').evaluate_row(row())[2]
        self.assertEqual(idle['sop_temperature_shadow_vehicle_fraction'], 0.0)   # same gating as the applied SOP

    def bad_cases(self):
        return [(esp32_sample('nan'), 100.0, 'TEMPERATURE_NAN'),
                (esp32_sample(24.0, fault=1), 100.0, 'TEMPERATURE_SENSOR_FAULT'),
                (esp32_sample(-242.02), 100.0, 'TEMPERATURE_IMPLAUSIBLE'),        # open RTD
                (esp32_sample(150.0), 100.0, 'TEMPERATURE_IMPLAUSIBLE'),
                (esp32_sample(25.0), 103.0, 'TEMPERATURE_STALE'),
                (None, 100.0, 'NO_SAMPLE'),
                (esp32_sample(-25.0), 100.0, 'TEMPERATURE_OUTSIDE_OPERATING_RANGE'),
                (esp32_sample(65.0), 100.0, 'TEMPERATURE_OUTSIDE_OPERATING_RANGE')]

    @staticmethod
    def logged_input(sample, status):
        """A valid reading outside the model range is logged as measured; unusable readings as None."""
        return sample.temp_C if status == 'TEMPERATURE_OUTSIDE_OPERATING_RANGE' else None

    def test_unusable_readings_never_fall_back_to_25c(self):
        for sample, now, status in self.bad_cases():
            _s, f, r = self.policy(sample, soc=0.5, now=now).evaluate_row(row(soc=0.5))
            self.assertEqual((f, r['sop_model_valid'], r['sop_temperature_status']), (0.0, False, status), status)
            self.assertIn('no substitute temperature', r['sop_reason'])
            self.assertEqual(r['sop_temperature_input_C'], self.logged_input(sample, status))   # never 25 C
            self.assertIsNone(r['sop_r_effective_ohm'])

    def test_unusable_readings_in_shadow_are_logged_and_do_not_stop_propulsion(self):
        _s, off, _r = self.policy(esp32_sample(25.0), soc=0.5, model=False).evaluate_row(row(soc=0.5))
        for sample, now, status in self.bad_cases():
            _s, f, r = self.policy(sample, soc=0.5, now=now, mode='shadow').evaluate_row(row(soc=0.5))
            self.assertEqual(f, off, status)
            self.assertNotEqual(r.get('sop_model_valid'), False)
            self.assertEqual(r['sop_temperature_shadow_status'], status)
            self.assertEqual(r['sop_temperature_shadow_input_C'], self.logged_input(sample, status))
            self.assertEqual(r['sop_temperature_shadow_vehicle_fraction'], 0.0)
        fb, fraction = feedback_packet_fraction(self.policy(esp32_sample('nan'), soc=0.5, mode='shadow'), 0.5)
        self.assertEqual((fb.error, fraction), ('', off))                    # no limiter fault from the shadow

    def test_shadow_survives_a_broken_source(self):
        def boom():
            raise RuntimeError('serial thread gone')
        pol = self.policy(None, mode='shadow')
        pol.temperature_source = boom
        _s, f, r = pol.evaluate_row(row())
        _s, off, _r = self.policy(None, model=False).evaluate_row(row())
        self.assertEqual(f, off)
        self.assertEqual(r['sop_temperature_shadow_status'], 'SHADOW_ERROR')

    def test_5a_6a_10a_profiles_unchanged_by_the_shadow(self):
        for name in ('rint_sop_bench.json', 'rint_sop_bench_6a.json', 'rint_sop_bench_10a.json'):
            params = bf.load_sop_parameters(HERE / name)
            for basis in ('terminal', 'nominal'):
                for soc in (0.15, 0.3, 0.5, 0.8):
                    results = []
                    for mode, model in (('active', False), ('shadow', True)):
                        pol = bf.MeasuredRintPolicy(params, Obs(soc), 1.0, lambda: 'RUNNING',
                                                    temperature_model=ts.TemperatureCandidate.load(10.0) if model
                                                    else None, temperature_source=lambda: esp32_sample(5.0),
                                                    clock=lambda: 100.0, current_basis=basis, temperature_mode=mode)
                        pol.configure(self.cell, self.profile)
                        _s, f, r = pol.evaluate_row(row(soc=soc))
                        results.append((f, r['sop_max_discharge_A'], r['sop_max_discharge_W']))
                    self.assertEqual(results[0], results[1], (name, basis, soc))

    def test_describe_marks_the_shadow_as_not_applied(self):
        d = self.policy(esp32_sample(25.0), mode='shadow').describe()
        self.assertNotIn('temperature_sop_candidate', d)
        self.assertEqual((d['temperature_sop_shadow']['mode'], d['temperature_sop_shadow']['applied_to_propulsion']),
                         ('shadow', False))
        with self.assertRaises(ValueError):
            self.policy(esp32_sample(25.0), mode='on')


class MeasuredTemperatureCliTests(unittest.TestCase):
    HW = ['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM12', '--confirm-psu-1A-vlimit',
          '--confirm-fuse-and-operator']

    def parse(self, argv):
        with contextlib.redirect_stderr(io.StringIO()):
            return b.parse_args(argv)

    def test_shadow_allowed_on_hardware_active_still_mock_only(self):
        fb = ['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3']
        self.assertTrue(self.parse(fb + ['--temperature-sop-shadow'] + self.HW).temperature_sop_shadow)
        self.assertTrue(self.parse(fb + ['--temperature-sop-shadow']).temperature_sop_shadow)          # mock
        for bad in (fb + ['--temperature-sop-candidate', '--mock-temperature-C', '5'] + self.HW,
                    fb + ['--temperature-sop-shadow', '--temperature-sop-candidate', '--mock-temperature-C', '5'],
                    ['--demand', 'torcs', '--temperature-sop-shadow']):
            with self.assertRaises(SystemExit, msg=bad):
                self.parse(bad)

    def test_config_record(self):
        args = self.parse(['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3',
                           '--temperature-sop-shadow'])
        args.temperature_candidate_info = dict(ts.TemperatureCandidate.load(10.0).describe(), mode='shadow',
                                               source=ts.SOURCE_RTD, applied_to_propulsion=False)
        cfg = b.bench_config(args)
        self.assertNotIn('temperature_sop_candidate', cfg)
        self.assertFalse(cfg['temperature_sop_shadow']['applied_to_propulsion'])
        json.dumps(cfg)


class MeasuredTemperaturePanelTests(unittest.TestCase):
    """Page 1 SOP LIMIT: TEMPERATURE LIMITED only when the applied temperature SOP really lowers propulsion."""

    @classmethod
    def setUpClass(cls):
        cls.cell, cls.profile = receiver()
        cls.params = bf.load_sop_parameters()

    def view(self, temp, soc, mode='active', now=100.0):
        from test_bench_live import Producer, T0
        from test_bench_dashboard import snap_of
        sample = esp32_sample(temp) if temp is not None else None
        pol = bf.MeasuredRintPolicy(self.params, Obs(soc), 1.0, lambda: 'RUNNING',
                                    temperature_model=ts.TemperatureCandidate.load(10.0),
                                    temperature_source=lambda: sample, clock=lambda: now, temperature_mode=mode,
                                    temperature_source_label=ts.SOURCE_RTD if mode == 'shadow' else ts.SOURCE_MOCK)
        pol.configure(self.cell, self.profile)
        _s, fraction, result = pol.evaluate_row(row(soc=soc))
        with tempfile.TemporaryDirectory() as tmp:
            p = Producer(Path(tmp) / 'run', device='mock')
            fields = {k: v for k, v in result.items() if not isinstance(v, (dict, list))}
            p.row_extra = lambda host: dict(fields, vehicle_limit_requested_fraction=fraction,
                                            vehicle_limit_applied_fraction=fraction)
            end = p.drive(T0, 1.0)
            snap = snap_of(p.run, end)
        return d3.sop_limit_view(snap, {'maximum_discharge_A': self.params.maximum_discharge_A}), fraction

    def test_temperature_limited_only_when_it_lowers_propulsion(self):
        v, f = self.view(5.0, 0.25)
        self.assertLess(f, 0.999)
        self.assertEqual(v['kind'], 'TEMPERATURE')
        self.assertIn('R(T) ×', v['detail'])
        self.assertEqual(self.view(5.0, 0.80)[0]['kind'], 'NONE')             # cold but not limiting
        for t in (25.0, 35.0, 40.0):                                          # limited, but not by temperature
            v, f = self.view(t, 0.25)
            self.assertNotEqual(v['kind'], 'TEMPERATURE', t)
        self.assertEqual(self.view(45.0, 0.5)[0]['kind'], 'NONE')             # warm, full current
        hot, f_hot = self.view(52.0, 0.5)                                     # above 45 C: hot derating
        self.assertEqual(hot['kind'], 'TEMPERATURE')
        self.assertIn('hot derating', hot['detail'])
        self.assertLess(f_hot, 0.999)
        cold, f_cold = self.view(-5.0, 0.5)                                   # below 5 C: cold derating
        self.assertEqual(cold['kind'], 'TEMPERATURE')
        self.assertIn('cold derating', cold['detail'])
        self.assertLess(f_cold, 0.999)
        self.assertEqual(self.view(65.0, 0.5)[0]['kind'], 'TEMPERATURE')      # outside -20..60 C: SOP 0
        v, _f = self.view(-242.0, 0.5)                                        # open RTD: a sensor problem
        self.assertEqual(v['kind'], 'UNAVAILABLE')
        self.assertIn('TEMPERATURE_IMPLAUSIBLE', v['detail'])

    def test_demo_range_edges_are_marked_as_held(self):
        for temp, held in ((0.0, True), (5.0, False), (40.0, False), (45.0, True), (50.0, True)):
            v, _f = self.view(temp, 0.25)
            self.assertEqual('(held)' in v['temperature'], held, temp)        # k outside 5-40 C: held, labelled
        self.assertIn('cold derating', self.view(0.0, 0.25)[0]['detail'])
        self.assertIn('hot derating', self.view(50.0, 0.25)[0]['detail'])

    def test_shadow_is_never_a_limiting_reason(self):
        v, _f = self.view(5.0, 0.25, mode='shadow')
        self.assertNotEqual(v['kind'], 'TEMPERATURE')
        self.assertIn('SHADOW (not applied)', v['temperature'])
        self.assertIn('5.0 °C', v['temperature'])
        v, _f = self.view(None, 0.25, mode='shadow')
        self.assertNotEqual(v['kind'], 'UNAVAILABLE')
        self.assertIn('NO_SAMPLE', v['temperature'])


class MeasuredTemperatureMainTests(unittest.TestCase):
    """battery_bench.main wiring with --temperature-sop-shadow (mock device, fake TORCS, no ports)."""

    def test_shadow_run_records_mode_source_and_not_applied(self):
        import time
        from unittest import mock
        from test_battery_bench import FakeReceiver

        def operator(_prompt=''):
            time.sleep(0.3)
            return 'QUIT'

        fake_torcs = lambda args, out, feedback=None: (FakeReceiver(), None, lambda: None)  # noqa: E731
        with tempfile.TemporaryDirectory() as out:
            with mock.patch('builtins.input', operator), mock.patch.object(b, 'start_torcs', fake_torcs), \
                    contextlib.redirect_stdout(io.StringIO()) as console:
                self.assertEqual(b.main(['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3',
                                         '--temperature-sop-shadow', '--mock-temperature-C', '5',
                                         '--output-dir', out]), 0)
            cfg = json.loads((Path(out) / 'config.json').read_text(encoding='utf-8'))
        self.assertIn('TEMPERATURE SOP SHADOW', console.getvalue())
        self.assertIn('LOGGED ONLY', console.getvalue())
        shadow = cfg['temperature_sop_shadow']
        self.assertEqual((shadow['mode'], shadow['source'], shadow['applied_to_propulsion']),
                         ('shadow', ts.SOURCE_MOCK, False))
        self.assertNotIn('temperature_sop_candidate', cfg)
        self.assertNotIn('temperature_sop_candidate', cfg['feedback']['policy'])
        self.assertFalse(cfg['feedback']['policy']['temperature_sop_shadow']['applied_to_propulsion'])


class TemperatureCurveTests(unittest.TestCase):
    """Whole operating range from (simulated) ESP32 RTD rows: warmer -> more power, too hot / too cold -> less."""

    @classmethod
    def setUpClass(cls):
        cls.cell, cls.profile = receiver()
        cls.params = bf.load_sop_parameters()

    def run_at(self, temp, soc):
        sample = esp32_sample(temp)
        pol = bf.MeasuredRintPolicy(self.params, Obs(soc), 1.0, lambda: 'RUNNING',
                                    temperature_model=ts.TemperatureCandidate.load(10.0),
                                    temperature_source=lambda: sample, clock=lambda: 100.0,
                                    temperature_source_label=ts.SOURCE_RTD)
        pol.configure(self.cell, self.profile)
        return pol.evaluate_row(row(soc=soc))[1:]

    def test_power_rises_with_warmth_then_falls_when_hot_or_cold(self):
        temps = (-20.0, -10.0, 0.0, 5.0, 15.0, 25.0, 35.0, 40.0, 45.0, 50.0, 55.0, 60.0)
        amps = [self.run_at(t, 0.25)[1]['sop_max_discharge_A'] for t in temps]
        peak = amps.index(max(amps))
        self.assertTrue(all(a <= b for a, b in zip(amps[:peak], amps[1:peak + 1])), amps)
        self.assertTrue(all(a >= b for a, b in zip(amps[peak:], amps[peak + 1:])), amps)
        self.assertIn(temps[peak], (40.0, 45.0))
        self.assertEqual((amps[0], amps[-1]), (0.0, 0.0))                    # datasheet limits: no discharge
        at = dict(zip(temps, amps))
        self.assertLess(at[5.0], at[25.0])                                     # cold: higher R
        self.assertGreater(at[35.0], at[25.0])                                 # slightly warm: more power
        self.assertLess(at[55.0], at[45.0])                                    # hot: derating

    def test_derating_limits_are_a_limit_not_a_fault(self):
        for t in (-20.0, 60.0):
            fraction, r = self.run_at(t, 0.5)
            self.assertEqual(fraction, 0.0)
            self.assertIs(r['sop_model_valid'], True)                          # recovers by itself, no RESET
            self.assertEqual((r['sop_binding'], r['sop_reason']), ('TEMPERATURE_DERATING', 'TEMPERATURE_DERATING'))
        fraction, r = self.run_at(52.5, 0.5)
        self.assertAlmostEqual(r['sop_temperature_derate'], 0.5)
        self.assertAlmostEqual(r['sop_max_discharge_A'], 0.5 * self.params.maximum_discharge_A)
        self.assertLess(fraction, 1.0)
        fraction, r = self.run_at(61.0, 0.5)                                   # beyond the datasheet range
        self.assertEqual((fraction, r['sop_model_valid'], r['sop_temperature_status']),
                         (0.0, False, ts.OUTSIDE_OPERATING))

    def test_hardware_needs_the_explicit_confirmation(self):
        hw = ['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM12', '--confirm-psu-1A-vlimit',
              '--confirm-fuse-and-operator', '--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.3']

        def parse(argv):
            with contextlib.redirect_stderr(io.StringIO()):
                return b.parse_args(argv)
        args = parse(hw + ['--temperature-sop-candidate', '--confirm-temperature-sop-unvalidated'])
        self.assertTrue(args.temperature_sop_candidate and args.confirm_temperature_sop_unvalidated)
        for bad in (hw + ['--temperature-sop-candidate'], hw + ['--confirm-temperature-sop-unvalidated'],
                    hw + ['--temperature-sop-candidate', '--confirm-temperature-sop-unvalidated',
                          '--mock-temperature-C', '20']):
            with self.assertRaises(SystemExit, msg=bad):
                parse(bad)
        cfg = b.bench_config(args)
        self.assertIs(cfg['confirm_temperature_sop_unvalidated'], True)


class ScriptedEsp32Link:
    """Simulated ESP32 serial link for the physical-bench code path: HDR, then DATA at ~200 Hz with the RTD
    temperature / fault flag set by the test; a constant 4 A discharge (KCL-consistent: PSU 1 A, e-load 5 A)."""

    def __init__(self):
        self.temp, self.fault, self.silent = 25.0, 0, False
        self.n, self.is_open, self.written = 0, True, []

    def write(self, payload):
        self.written.append(payload.decode('ascii'))
        return len(payload)

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def readline(self):
        import time
        time.sleep(0.005)
        if self.silent:
            return b''
        self.n += 1
        if self.n == 1:
            return (HDR + '\n').encode('ascii')
        return (f'DATA,{100 * self.n},OK,{self.temp},108.2,{self.fault},5.0000,1.0000,-4.0000,3.400,3.400,3.400,'
                'nan,nan,nan,7,HW,0.0,0.01\n').encode('ascii')


class HardwarePathTests(unittest.TestCase):
    """Physical-bench code path offline (no ports): serial session -> esp32_sample_source -> controller sample ->
    SOC observer (current) + active temperature SOP (RTD temp_C) -> PowerFeedback packet to TORCS."""

    # The lab launch command (docs/APS380_Lab_Execution_Guide.md B-8/B-10) plus the temperature SOP flags.
    HW = ['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13', '--eload-baud', '38400',
          '--command-hz', '20', '--demand', 'torcs', '--torcs', 'g29', '--power-ratio', '0.27',
          '--discharge-max-A', '5', '--charge-max-A', '1', '--eload-max-A', '6',
          '--propulsion-feedback', '--unified-soc', '--initial-soc', '0.30', '--eload-readback-hz', '5',
          '--temperature-sop-candidate', '--confirm-temperature-sop-unvalidated',
          '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator']

    def setUp(self):
        import threading
        import time
        self.time = time
        with contextlib.redirect_stderr(io.StringIO()):
            self.args = b.parse_args(self.HW)
        self.params = bf.load_sop_parameters()
        with contextlib.redirect_stdout(io.StringIO()):
            self.model, self.mode, self.label = b.temperature_sop_setup(self.args, self.params)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.link = ScriptedEsp32Link()
        self.session = b.esp32_session('COM98', Path(self.tmp.name), link_factory=lambda port: self.link,
                                       log=lambda msg: None)
        self.thread = threading.Thread(target=self.session.read_loop, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop_session)
        self.next_sample = b.esp32_sample_source(self.session, self.args.cell_positive)
        self.observer = bf.MeasuredSocObserver(self.params.capacity_Ah, 0.30)
        self.last = {'sample': None}                                       # ctrl.last_sample
        cell, profile = receiver()
        # Constructed as run() does for the physical bench (default perf_counter clock, as the serial timestamps).
        self.policy = bf.MeasuredRintPolicy(self.params, self.observer, self.args.demand_gain, lambda: 'RUNNING',
                                            temperature_model=self.model,
                                            temperature_source=lambda: self.last['sample'],
                                            temperature_mode=self.mode, temperature_source_label=self.label)
        self.policy.configure(cell, profile)

    def stop_session(self):
        self.session.stop_event.set()
        self.thread.join(5)

    def pump(self, until, timeout=3.0):
        """Run the bench loop's sample handling until `until(sample)` is true for a fresh sample."""
        end = self.time.perf_counter() + timeout
        while self.time.perf_counter() < end:
            s = self.next_sample()
            if s is not None:
                self.last['sample'] = s
                self.observer.update(s)
                if until(s):
                    return s
            self.time.sleep(0.003)
        self.fail('no matching ESP32 sample')

    def evaluate(self):
        return self.policy.evaluate_row(row(soc=self.observer.snapshot()['soc']))

    def test_setup_selects_the_rtd_in_control(self):
        self.assertEqual((self.mode, self.label), ('active', ts.SOURCE_RTD))
        self.assertTrue(self.args.temperature_candidate_info['applied_to_propulsion'])
        lim = self.args.limits                                                  # 5A bench limits unchanged
        self.assertEqual((lim.profile, lim.discharge_max_A, lim.charge_max_A, lim.eload_max_A, lim.v_min, lim.v_max),
                         ('5A', 5.0, 1.0, 6.0, 3.0, 4.18))
        self.assertFalse(self.args.sop_voltage_guard)
        self.assertEqual(self.args.sop_current_basis, 'terminal')

    def test_rtd_rows_and_current_combine_every_cycle(self):
        out = []
        for temp in (25.0, 5.0, 50.0, 30.0):
            self.link.temp = temp
            self.pump(lambda s, t=temp: s.temp_C == t)
            self.pump(lambda s: True)                                           # a few more cycles
            soc, fraction, r = self.evaluate()
            out.append((temp, soc, fraction, r))
            self.assertEqual((r['sop_temperature_status'], r['sop_temperature_input_C']), ('VALID', temp))
            self.assertEqual(r['sop_temperature_source'], ts.SOURCE_RTD)
            self.assertAlmostEqual(r['sop_r_effective_ohm'],
                                   self.model.resistance(temp, self.params.r0_ohm)['r_effective_ohm'], places=12)
            self.assertEqual(r['measured_soc'], soc)
        socs = [o[1] for o in out]
        self.assertTrue(all(a > b for a, b in zip(socs, socs[1:])))           # 4 A discharge keeps integrating
        f = {o[0]: o[2] for o in out}
        self.assertLess(f[5.0], f[25.0])                                       # cold: R(T) voltage floor
        self.assertLess(f[50.0], f[25.0])                                      # hot: derating
        self.assertEqual(out[2][3]['sop_binding'], 'TEMPERATURE_DERATING')

    def test_rtd_fault_stops_propulsion_until_reset_power(self):
        ack = json.dumps({'power_limit': dict(enabled=True, commanded=1, applied=1, state='ACTIVE', sequence=1)})
        base = {'session_id': 'race-1', 'target_available': True, 'soc': 0.3, 'throttle': 1.0, 'brake': 0.0,
                'speed_mps': 20.0, 'motor_power_W': 0.0, 'motor_radps': 600.0}
        sent = []
        sock = SimpleNamespace(sendto=lambda data, addr: sent.append(data.decode('ascii')))
        fb = PowerFeedback(self.policy, send_soc=True)
        self.pump(lambda s: s.temp_C == 25.0)
        fb.handle(dict(base), ack, None, sock)
        self.assertTrue(sent and fb.error == '')
        self.link.fault = 1                                                    # MAX31865 fault flag
        self.pump(lambda s: s.rtd_fault == 1)
        n = len(sent)
        fb.handle(dict(base), ack, None, sock)
        self.assertEqual(len(sent), n)                                         # nothing sent: limiter goes stale
        self.assertIn('TEMPERATURE_SENSOR_FAULT', fb.error)
        self.link.fault = 0
        self.pump(lambda s: s.rtd_fault == 0)
        fb.handle(dict(base), ack, None, sock)
        self.assertEqual(len(sent), n)                                         # still blocked: needs RESET POWER
        fb.request_reset()
        fb.handle(dict(base), ack, None, sock)
        self.assertEqual(len(sent), n + 1)
        self.assertEqual(sent[-1].split()[5], '1')                             # reset flag

    def test_open_rtd_and_lost_esp32_give_zero_not_25c(self):
        self.link.temp = -242.02                                               # open RTD reads about -242 C
        self.pump(lambda s: s.temp_C == -242.02)
        _soc, fraction, r = self.evaluate()
        self.assertEqual((fraction, r['sop_temperature_status']), (0.0, 'TEMPERATURE_IMPLAUSIBLE'))
        self.link.temp = 'nan'                                                 # RTD disabled in the firmware
        self.pump(lambda s: math.isnan(s.temp_C))
        self.assertEqual(self.evaluate()[2]['sop_temperature_status'], 'TEMPERATURE_NAN')
        self.link.temp, self.link.silent = 25.0, True                          # ESP32 stream stops
        self.time.sleep(self.model.temperature_stale_s + 0.2)
        _soc, fraction, r = self.evaluate()
        self.assertEqual(fraction, 0.0)
        self.assertIn(r['sop_temperature_status'], ('TEMPERATURE_STALE', 'TEMPERATURE_NAN'))
        self.assertIsNone(r['sop_r_effective_ohm'])


if __name__ == '__main__':
    unittest.main()
