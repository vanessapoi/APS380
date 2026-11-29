"""Offline tests for rest tracking, OCV CHECK and SOC-observer bookkeeping; no ports, no TORCS."""
import io
import json
import math
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import battery_bench as b
import battery_feedback as f
import cell_soc   # importable after battery_feedback (it puts aps380_torcs_starter on sys.path)
import ocv_check as oc

REFERENCE = f.load_reference()


def sample(t_ms, i_cell=0.0, v=3.70, host_s=None, temp=math.nan):
    return b.Sample(host_s=t_ms / 1000.0 if host_s is None else host_s, t_ms=t_ms, i_eload=1.0 - i_cell,
                    i_psu=1.0, i_cell=i_cell, v_cell=v, state='OK', src='HW', temp_C=temp)


def rest_for(seconds, tracker, start_ms=0, period_ms=100, **kw):
    t = start_ms
    for t in range(start_ms, start_ms + int(seconds * 1000) + 1, period_ms):
        tracker.update(sample(t, **kw))
    return t


def check(tracker, last, connected=True, cc=None, now_offset=0.05, state='RUNNING'):
    return oc.ocv_check(REFERENCE, tracker, last, last.host_s + now_offset, 0.5, connected, state, cc=cc)


class PolicyTests(unittest.TestCase):
    def test_policy_comes_from_the_ocv_reference(self):
        p = oc.OcvCheckPolicy.from_reference(REFERENCE)
        self.assertEqual((p.rest_current_A, p.reference_rest_s), (0.01, 3600.0))
        self.assertEqual((p.reference_temperature_C, p.temperature_tolerance_C), (25.0, 2.0))
        self.assertEqual(p.min_rest_s, 60.0)

    def test_invalid_policy_rejected(self):
        for bad in (dict(min_rest_s=7200.0), dict(settle_window_s=90.0), dict(rest_current_A=0.0),
                    dict(settle_max_dv_V=math.nan)):
            with self.subTest(**bad), self.assertRaises(ValueError):
                oc.OcvCheckPolicy(**bad).validate()


class RestTrackerTests(unittest.TestCase):
    def setUp(self):
        self.tracker = oc.RestTracker(oc.OcvCheckPolicy())

    def test_rest_time_grows_on_the_esp32_clock(self):
        rest_for(90, self.tracker)
        snap = self.tracker.snapshot()
        self.assertTrue(snap['at_rest'])
        self.assertAlmostEqual(snap['rest_s'], 90.0)
        self.assertEqual(snap['settle_window_dv_V'], 0.0)
        self.assertTrue(snap['temperature_missing'])

    def test_current_above_limit_gap_reboot_and_missing_value_restart_the_rest(self):
        cases = (('CURRENT_ABOVE_REST_LIMIT', lambda t: sample(t, i_cell=-0.02)),
                 ('GAP_OR_REBOOT', lambda t: sample(t + 5000)),
                 ('GAP_OR_REBOOT', lambda t: sample(10)),
                 ('MISSING_VALUE', lambda t: sample(t + 100, v=math.nan)))
        for reason, bad in cases:
            with self.subTest(reason=reason):
                tracker = oc.RestTracker(oc.OcvCheckPolicy())
                t = rest_for(70, tracker)
                tracker.update(bad(t))
                snap = tracker.snapshot()
                if reason == 'GAP_OR_REBOOT':   # the new sample itself is at rest: a new period starts
                    self.assertAlmostEqual(snap['rest_s'], 0.0)
                    self.assertEqual(dict(tracker.breaks), {'GAP_OR_REBOOT': 1})
                else:
                    self.assertFalse(snap['at_rest'])
                    self.assertEqual(snap['last_break'], reason)

    def test_small_currents_within_the_limit_keep_the_rest(self):
        t = rest_for(30, self.tracker, i_cell=0.008)
        rest_for(30, self.tracker, start_ms=t + 100, i_cell=-0.008)
        snap = self.tracker.snapshot()
        self.assertAlmostEqual(snap['rest_s'], 60.1)
        self.assertAlmostEqual(snap['rest_max_abs_current_A'], 0.008)


class OcvCheckTests(unittest.TestCase):
    def test_typical_bench_rest_is_approximate_and_difference_in_percentage_points(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = rest_for(120, tracker, v=3.70)
        rec = check(tracker, sample(t, v=3.70), cc={'soc': 0.36, 'fresh': True, 'gaps': 0})
        ocv_soc = REFERENCE.soc_from_ocv(3.70)
        self.assertEqual(rec['qualification'], 'approximate')
        self.assertEqual(rec['reasons'], ['REST_SHORTER_THAN_REFERENCE', 'TEMPERATURE_NOT_MEASURED'])
        self.assertAlmostEqual(rec['ocv_soc'], ocv_soc)
        self.assertAlmostEqual(rec['soc_difference_pp'], round(100 * (0.36 - ocv_soc), 3))
        self.assertIs(rec['correction_applied'], False)
        json.dumps(rec)

    def test_reference_rest_with_measured_temperature_is_qualified(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = rest_for(3600, tracker, period_ms=1000, temp=25.4)
        rec = check(tracker, sample(t, temp=25.4))
        self.assertEqual((rec['qualification'], rec['reasons']), ('qualified', []))

    def test_unqualified_cases(self):
        cases = {
            'NOT_AT_REST': dict(seconds=120, kw=dict(i_cell=-0.03)),          # e.g. TORCS car stopped, aux load
            'REST_TOO_SHORT': dict(seconds=20, kw={}),
            'TEMPERATURE_OUTSIDE_REFERENCE': dict(seconds=120, kw=dict(temp=35.0)),
            'VOLTAGE_OUTSIDE_OCV_TABLE': dict(seconds=120, kw=dict(v=3.05)),
        }
        for reason, case in cases.items():
            with self.subTest(reason=reason):
                tracker = oc.RestTracker(oc.OcvCheckPolicy())
                t = rest_for(case['seconds'], tracker, **case['kw'])
                rec = check(tracker, sample(t, **case['kw']), cc={'soc': 0.4})
                self.assertEqual(rec['qualification'], 'unqualified')
                self.assertIn(reason, rec['reasons'])
        # the OCV curve is not extrapolated: no OCV-SOC, no difference
        self.assertIsNone(rec['ocv_soc'])
        self.assertIsNone(rec['soc_difference_pp'])

    def test_relaxing_voltage_is_not_settled(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = 0
        for t in range(0, 120001, 100):       # still rising 20 mV per minute
            tracker.update(sample(t, v=3.60 + 0.02 * t / 60000))
        rec = check(tracker, sample(t, v=3.64))
        self.assertIn('VOLTAGE_NOT_SETTLED', rec['reasons'])
        self.assertEqual(rec['qualification'], 'unqualified')

    def test_one_lsb_voltage_toggle_counts_as_settled(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = 0
        for t in range(0, 120001, 100):       # INA3221 bus LSB is 8 mV: 3.696 <-> 3.704 V
            tracker.update(sample(t, v=3.704 if (t // 100) % 2 else 3.696))
        rec = check(tracker, sample(t, v=3.704))
        self.assertNotIn('VOLTAGE_NOT_SETTLED', rec['reasons'])
        self.assertEqual(rec['qualification'], 'approximate')

    def test_stale_sample_and_unconfirmed_cell_connection(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = rest_for(120, tracker)
        stale = check(tracker, sample(t), now_offset=2.0)
        self.assertIn('ESP32_SAMPLE_STALE', stale['reasons'])
        unconnected = check(tracker, sample(t), connected=False, state='DISARMED')
        self.assertIn('CELL_CONNECTION_NOT_CONFIRMED', unconnected['reasons'])
        self.assertEqual(unconnected['qualification'], 'unqualified')
        none = oc.ocv_check(REFERENCE, tracker, None, 0.0, 0.5, True, 'RUNNING')
        self.assertIn('NO_SAMPLE', none['reasons'])

    def test_check_never_changes_the_soc_estimate(self):
        obs = f.MeasuredSocObserver(3.5, 0.40)
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        for t in range(0, 120001, 100):
            s = sample(t, v=3.70)
            obs.update(s)
            tracker.update(s)
        before = obs.snapshot()['soc']
        rec = check(tracker, sample(120000, v=3.70), cc=obs.snapshot())
        self.assertNotAlmostEqual(rec['ocv_soc'], before, places=2)   # they disagree ...
        self.assertEqual(obs.snapshot()['soc'], before)               # ... and nothing is corrected

    def test_describe_line(self):
        tracker = oc.RestTracker(oc.OcvCheckPolicy())
        t = rest_for(120, tracker)
        line = oc.describe(check(tracker, sample(t), cc={'soc': 0.36}))
        self.assertIn('[APPROXIMATE]', line)
        self.assertIn('%p', line)
        self.assertIn('SOC not corrected', line)


class ObserverBookkeepingTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.obs = f.MeasuredSocObserver(3.5, 0.5, on_event=lambda name, **kw: self.events.append((name, kw)))

    def names(self):
        return [n for n, _ in self.events]

    def test_missing_values_counted_once_per_episode(self):
        self.obs.update(sample(0))
        for t in (100, 200, 300):
            self.obs.update(sample(t, v=math.nan))
        self.obs.update(sample(400))
        self.obs.update(sample(500, i_cell=math.nan))
        self.assertEqual(self.obs.snapshot()['missing_samples'], 4)
        self.assertEqual(self.names(), ['SOC_SAMPLE_MISSING', 'SOC_SAMPLE_MISSING'])

    def test_gap_and_reboot_reanchors_are_distinguished(self):
        self.obs.update(sample(1000))
        self.obs.update(sample(5000))   # gap
        self.obs.update(sample(100))    # reboot
        snap = self.obs.snapshot()
        self.assertEqual((snap['gaps'], snap['reanchors']), (2, {'gap': 1, 'reboot': 1}))
        self.assertEqual([kw['kind'] for n, kw in self.events if n == 'SOC_REANCHOR'], ['gap', 'reboot'])

    def test_clamp_at_full_is_reported(self):
        obs = f.MeasuredSocObserver(0.001, 0.999, on_event=lambda name, **kw: self.events.append((name, kw)))
        for t in range(0, 3001, 100):
            obs.update(sample(t, i_cell=1.0))
        snap = obs.snapshot()
        self.assertEqual(snap['soc'], 1.0)
        self.assertGreater(snap['clamped_samples'], 0)
        self.assertEqual(self.names().count('SOC_CLAMPED'), 1)

    def test_soc_values_unchanged_by_bookkeeping(self):
        plain = f.MeasuredSocObserver(3.5, 0.5)
        for t in range(0, 60001, 100):
            s = sample(t, i_cell=-2.0)
            plain.update(s)
            self.obs.update(s)
        self.assertEqual(plain.snapshot()['soc'], self.obs.snapshot()['soc'])
        self.assertAlmostEqual(plain.snapshot()['soc'], 0.5 - 2.0 * 60 / 3600 / 3.5)


class SocInitRecordTests(unittest.TestCase):
    def record(self, argv, initial):
        return b.soc_init_record(b.parse_args(['--demand', 'torcs', '--propulsion-feedback'] + argv),
                                 initial, Path('eve_35v_ocv_candidate.json'))

    def test_qualification_of_the_initial_soc(self):
        self.assertEqual(self.record(['--initial-soc', '0.13'], 0.13)['qualification'], 'asserted')
        bare = self.record(['--initial-ocv-V', '3.70'], 0.386)
        self.assertEqual(bare['qualification'], 'unqualified')
        self.assertEqual(bare['rest_evidence']['rest_time_source'], 'not_provided')
        self.assertEqual(bare['rest_evidence']['temperature'], 'not_measured')
        short = self.record(['--initial-ocv-V', '3.70', '--initial-rest-s', '30'], 0.386)
        self.assertEqual(short['qualification'], 'unqualified')
        rested = self.record(['--initial-ocv-V', '3.70', '--initial-rest-s', '3600'], 0.386)
        self.assertEqual(rested['qualification'], 'approximate')   # declared, never verified by the bench
        self.assertEqual(rested['rest_evidence']['rest_time_source'], 'operator_declared')
        self.assertIs(rested['rest_qualified'], False)

    def test_cli_rules(self):
        for bad in (['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.5', '--initial-rest-s', '60'],
                    ['--ocv-min-rest-s', '5'], ['--ocv-min-rest-s', '7200']):
            with self.subTest(argv=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                b.parse_args(bad)
        self.assertEqual(b.parse_args([]).ocv_min_rest_s, 60.0)

    def test_sample_carries_temperature_without_affecting_control_fields(self):
        row = dict(host_s=1.0, t_ms=100, i1_A=1.0, i2_A=1.0, i3_A=0.0, vbus3_V=3.7, state='OK', src='HW')
        self.assertTrue(math.isnan(b.Sample.from_row(row).temp_C))
        self.assertEqual(b.Sample.from_row(dict(row, temp_C=24.5)).temp_C, 24.5)


class FakeReceiver:
    def begin_shutdown(self):
        pass

    def close(self):
        return {}


class MockRunOcvCheckTests(unittest.TestCase):
    """run() in mock mode with propulsion feedback; TORCS replaced by a stub; no ports."""

    def test_ocv_check_is_logged_and_does_not_correct_soc(self):
        script = iter([(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'),
                       (1.5, 'OCV CHECK'), (0.1, 'STATUS'), (0.1, 'STOP'), (0.2, 'PSU OFF'), (1.0, 'QUIT')])

        def operator(_prompt=''):
            try:
                delay, command = next(script)
            except StopIteration:
                delay, command = 0.2, 'QUIT'
            time.sleep(delay)
            return command

        fake_torcs = lambda args, out, feedback=None: (FakeReceiver(), None, lambda: None)  # noqa: E731
        with tempfile.TemporaryDirectory() as out:
            with mock.patch('builtins.input', operator), mock.patch.object(b, 'start_torcs', fake_torcs), \
                    redirect_stdout(io.StringIO()) as console:
                self.assertEqual(b.main(['--demand', 'torcs', '--propulsion-feedback', '--initial-ocv-V', '3.62',
                                         '--initial-rest-s', '1800', '--output-dir', out]), 0)
            cfg = json.loads((Path(out) / 'config.json').read_text(encoding='utf-8'))
            events = [json.loads(line) for line in (Path(out) / 'control.jsonl').read_text().splitlines()]
        self.assertEqual(cfg['feedback']['soc_init']['qualification'], 'approximate')
        self.assertEqual(cfg['ocv_check_policy']['rest_current_A'], 0.01)
        checks = [e for e in events if e['event'] == 'OCV_CHECK']
        self.assertEqual(len(checks), 1)
        rec = checks[0]
        self.assertEqual(rec['bench_state'], 'RUNNING')
        self.assertTrue(rec['cell_connection_confirmed'])
        self.assertEqual(rec['qualification'], 'unqualified')        # mock rest is only ~1 s long
        self.assertIn('REST_TOO_SHORT', rec['reasons'])
        self.assertAlmostEqual(rec['ocv_soc'], REFERENCE.soc_from_ocv(3.6), places=6)  # mock cell OCV 3.6 V
        self.assertIsNotNone(rec['soc_difference_pp'])
        self.assertIs(rec['correction_applied'], False)
        later = [e for e in events if e['event'] == 'cycle' and e['host_s'] > rec['sample_host_s']]
        self.assertTrue(later)
        text = console.getvalue()
        self.assertIn('OCV CHECK [UNQUALIFIED]', text)
        self.assertIn('Rest:', text)
        self.assertIn('approximate; an estimate, not a measurement', text)


def scripted_operator(commands):
    script = iter(commands)

    def operator(_prompt=''):
        try:
            delay, command = next(script)
        except StopIteration:
            delay, command = 0.2, 'QUIT'
        time.sleep(delay)
        return command
    return operator


MANUAL_OCV_SCRIPT = [(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'),
                     (1.0, 'STATUS'), (0.1, 'OCV CHECK'), (0.5, 'STOP'), (0.2, 'PSU OFF'), (0.5, 'QUIT')]


class OcvReferenceLoadingTests(unittest.TestCase):
    """The OCV curve is loaded only by features that use it (feedback at startup, OCV CHECK on demand)."""

    def missing_reference(self):
        return mock.patch.object(cell_soc, 'DEFAULT_REFERENCE', Path(self.tmp.name) / 'missing_ocv.json')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def run_manual(self, argv=()):
        out = Path(self.tmp.name) / 'run'
        with mock.patch('builtins.input', scripted_operator(MANUAL_OCV_SCRIPT)), \
                redirect_stdout(io.StringIO()) as console:
            self.assertEqual(b.main(list(argv) + ['--output-dir', str(out)]), 0)
        cfg = json.loads((out / 'config.json').read_text(encoding='utf-8'))
        events = [json.loads(line) for line in (out / 'control.jsonl').read_text().splitlines()]
        return cfg, events, console.getvalue()

    def test_default_rest_criteria_equal_the_shipped_reference(self):
        # A plain run tracks rest with the defaults before the curve is loaded; they must be the same criteria.
        self.assertEqual(oc.OcvCheckPolicy(min_rest_s=60.0).validate(),
                         oc.OcvCheckPolicy.from_reference(REFERENCE, min_rest_s=60.0))

    def test_loader_reports_missing_and_invalid_files_clearly(self):
        with self.missing_reference():
            with self.assertRaises(b.OcvReferenceError) as missing:
                b.load_ocv_reference()
        self.assertIn('missing_ocv.json', str(missing.exception))
        self.assertIn('FileNotFoundError', str(missing.exception))
        for name, text in (('bad_json.json', '{not json'), ('no_keys.json', '{"id": "x"}'),
                           ('bad_curve.json', json.dumps({
                               'id': 'x', 'coefficients_descending': [-0.01, 4.0], 'paper_temperature_C': 25,
                               'paper_rest_duration_s': 3600, 'initialization_policy': {
                                   'temperature_tolerance_C': 2, 'max_abs_rest_current_A': 0.01}}))):
            path = Path(self.tmp.name) / name
            path.write_text(text, encoding='utf-8')
            with self.subTest(name), mock.patch.object(cell_soc, 'DEFAULT_REFERENCE', path), \
                    self.assertRaises(b.OcvReferenceError) as bad:
                b.load_ocv_reference()
            self.assertIn(name, str(bad.exception))
        path, reference = b.load_ocv_reference()
        self.assertEqual(reference, REFERENCE)
        self.assertEqual(path.name, 'eve_35v_ocv_candidate.json')

    def test_plain_run_works_without_the_ocv_file_and_ocv_check_fails_cleanly(self):
        with self.missing_reference():
            cfg, events, console = self.run_manual()
        self.assertEqual(cfg['ocv_check_policy']['source'], 'bench_defaults_until_first_ocv_check')
        self.assertIsNone(cfg['feedback'])
        names = [e['event'] for e in events]
        self.assertIn('CELL_CONNECTED', names)
        self.assertNotIn('OCV_CHECK', names)
        errors = [e for e in events if e['event'] == 'OCV_CHECK_ERROR']
        self.assertEqual(len(errors), 1)
        self.assertIn('missing_ocv.json', errors[0]['error'])
        self.assertIn('OCV CHECK unavailable', console)
        self.assertIn('Rest:', console)
        # The bench kept running after the failed check and shut down normally.
        self.assertTrue([e for e in events if e['event'] == 'cycle' and e['host_s'] > errors[0]['host_s']])

    def test_plain_run_loads_the_curve_on_ocv_check(self):
        cfg, events, console = self.run_manual()
        self.assertEqual(cfg['ocv_check_policy']['source'], 'bench_defaults_until_first_ocv_check')
        names = [e['event'] for e in events]
        self.assertNotIn('OCV_CHECK_ERROR', names)
        self.assertNotIn('OCV_REST_TRACKING_RESTARTED', names)   # defaults equal the reference criteria
        rec = [e for e in events if e['event'] == 'OCV_CHECK'][0]
        self.assertAlmostEqual(rec['ocv_soc'], REFERENCE.soc_from_ocv(3.6), places=6)
        self.assertIsNone(rec['cc_soc'])
        self.assertIsNone(rec['soc_difference_pp'])
        self.assertIs(rec['correction_applied'], False)
        self.assertIn('OCV CHECK [', console)

    def test_feedback_run_refuses_to_start_without_a_valid_reference(self):
        out = Path(self.tmp.name) / 'feedback_run'
        with self.missing_reference(), mock.patch('builtins.input', side_effect=AssertionError('no prompt')):
            with self.assertRaises(SystemExit) as stop:
                b.main(['--demand', 'torcs', '--propulsion-feedback', '--initial-ocv-V', '3.70',
                        '--output-dir', str(out)])
        message = str(stop.exception.code)
        self.assertIn('missing_ocv.json', message)
        self.assertIn('--propulsion-feedback needs a valid OCV reference', message)
        self.assertFalse(out.exists())                            # nothing opened or written


if __name__ == '__main__':
    unittest.main()
