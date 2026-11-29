"""SOC_FINAL and --continue-from: mock multi-run chains and error handling; no ports, no TORCS, no real logs."""
import dataclasses
import datetime as dt
import hashlib
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import analyze_bench_run as an
import battery_bench as b
import battery_feedback as f
import soc_continuity as sc

REFERENCE_ID = f.load_reference().reference_id
CAPACITY_AH = 0.001          # tiny mock capacity so a ~1 s drive moves the SOC by several %p
DEMAND_A = -0.4              # constant discharge request (stage default limit is 0.5 A)


def write_sop(path, capacity=CAPACITY_AH, r0=0.1):
    params = json.loads(f.DEFAULT_SOP_CONFIG.read_text(encoding='utf-8'))
    params['parameters'].update(capacity_Ah=capacity, r0_ohm=r0)
    path.write_text(json.dumps(params), encoding='utf-8')
    return path


def sop_params(path):
    return dataclasses.asdict(f.load_sop_parameters(path))


class FakeReceiver:
    def begin_shutdown(self):
        pass

    def close(self):
        return {}


def operator(commands):
    script = iter(commands)

    def answer(_prompt=''):
        try:
            delay, command = next(script)
        except StopIteration:
            delay, command = 0.2, 'QUIT'
        time.sleep(delay)
        return command
    return answer


DRIVE = [(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'), (1.6, 'STOP'),
         (0.2, 'PSU OFF'), (0.4, 'QUIT')]


def feedback_run(out, sop, *init_args, script=DRIVE):
    fake = lambda args, out_, feedback=None: (FakeReceiver(), None, lambda: DEMAND_A)  # noqa: E731
    with mock.patch('builtins.input', operator(script)), mock.patch.object(b, 'start_torcs', fake), \
            redirect_stdout(io.StringIO()) as console:
        rc = b.main(['--device', 'mock', '--demand', 'torcs', '--propulsion-feedback', '--sop-config', str(sop),
                     '--output-dir', str(out), *init_args])
    return rc, console.getvalue()


def manual_run(out):
    script = [(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'), (0.6, 'SET -0.25'),
              (1.0, 'STOP'), (0.2, 'PSU OFF'), (0.4, 'QUIT')]
    with mock.patch('builtins.input', operator(script)), redirect_stdout(io.StringIO()):
        return b.main(['--device', 'mock', '--output-dir', str(out)])


def events(run):
    return [json.loads(line) for line in (run / 'control.jsonl').read_text(encoding='utf-8').splitlines()]


def soc_final(run):
    finals = [e for e in events(run) if e['event'] == 'SOC_FINAL']
    return finals[-1] if finals else None


def cell_charge_Ah(run):
    """Independent trapezoid of the logged cell current (same 1 s gap rule; v <= 0 samples are missing)."""
    rows = [e for e in events(run) if e['event'] == 'cycle' and e['v_cell'] > 0]
    total = 0.0
    for a, c in zip(rows, rows[1:]):
        step = (c['t_ms'] - a['t_ms']) / 1000.0
        if 0 < step <= 1.0:
            total += (a['i_cell'] + c['i_cell']) / 2 * step / 3600.0
    return total


class MockChainTests(unittest.TestCase):
    """A -> B (carried) -> C (no feedback, uses the cell) -> D (typed value): saving, carrying and refusals."""

    def test_chain_of_mock_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'runs'
            root.mkdir()
            sop = write_sop(Path(tmp) / 'sop.json')
            a, bb, c, d, e = (root / n for n in ('run_a', 'run_b', 'run_c', 'run_d', 'run_e'))

            rc, text_a = feedback_run(a, sop, '--initial-soc', '0.8')
            self.assertEqual(rc, 0)
            fa = soc_final(a)
            self.assertIsNotNone(fa)
            # SOC change equals the integrated cell current (no rounding anywhere).
            self.assertLess(fa['soc'], 0.8 - 0.02)
            self.assertAlmostEqual(fa['soc'] - 0.8, cell_charge_Ah(a) / CAPACITY_AH, delta=1e-9)
            self.assertTrue(fa['exit_clean'])
            self.assertEqual(fa['soc_init_method'], 'operator_asserted_soc')
            self.assertEqual(fa['chain_origin']['run'], 'run_a')
            self.assertIn(f'--continue-from "{a}"', text_a)
            self.assertIn(repr(fa['soc']), text_a)                    # full-precision value for --initial-soc
            self.assertEqual(json.loads(json.dumps(fa['soc'])), fa['soc'])

            rc, text_b = feedback_run(bb, sop, '--continue-from', str(a))
            self.assertEqual(rc, 0)
            init_b = json.loads((bb / 'config.json').read_text(encoding='utf-8'))['feedback']['soc_init']
            self.assertEqual(init_b['method'], 'carried_from_previous_run')
            self.assertEqual(init_b['qualification'], 'carried')
            self.assertEqual(init_b['initial_soc'], fa['soc'])          # exact float equality
            self.assertEqual(init_b['previous_run'], 'run_a')
            self.assertEqual(Path(init_b['previous_control_log']), (a / 'control.jsonl').resolve())
            self.assertEqual(init_b['previous_control_log_sha256'],
                             hashlib.sha256((a / 'control.jsonl').read_bytes()).hexdigest())
            self.assertGreaterEqual(init_b['unobserved_interval_s'], 0)
            self.assertIn('WARNING: unobserved interval', text_b)
            fb = soc_final(bb)
            self.assertEqual(fb['chain_origin']['run'], 'run_a')       # the chain origin is inherited
            self.assertAlmostEqual(fb['soc'] - fa['soc'], cell_charge_Ah(bb) / CAPACITY_AH, delta=1e-9)
            # Over the chain, the SOC change is the total integrated charge.
            self.assertAlmostEqual(fb['soc'] - 0.8, (cell_charge_Ah(a) + cell_charge_Ah(bb)) / CAPACITY_AH, delta=1e-9)

            # Continuing from A again would skip B, which used the cell after A ended.
            with self.assertRaises(SystemExit) as branch:
                feedback_run(e, sop, '--continue-from', str(a))
            self.assertIn('run_b', str(branch.exception.code))
            self.assertIn('continue from run_b instead', str(branch.exception.code))
            self.assertFalse(e.exists())

            self.assertEqual(manual_run(c), 0)                          # no feedback: no SOC_FINAL at all
            self.assertFalse([x for x in events(c) if x['event'].startswith('SOC_FINAL')])
            with self.assertRaises(SystemExit) as skipped:
                feedback_run(d, sop, '--continue-from', str(bb))
            self.assertIn('run_c', str(skipped.exception.code))
            self.assertIn('--initial-ocv-V', str(skipped.exception.code))
            self.assertFalse(d.exists())
            rc, _ = feedback_run(d, sop, '--initial-soc', repr(fb['soc']))  # operator types B's value anyway
            self.assertEqual(rc, 0)

            out = Path(tmp) / 'analysis'
            with redirect_stdout(io.StringIO()):
                self.assertEqual(an.main([str(a), str(bb), str(c), str(d), '--output-dir', str(out), '--no-plots']), 0)
            rows = {r['run']: r for r in json.loads((out / 'runs_overview.json').read_text(encoding='utf-8'))['runs']}
            self.assertEqual([rows[n]['continuity'] for n in ('run_a', 'run_b', 'run_c', 'run_d')],
                             ['START', 'CHAINED', 'NO_SOC', 'BROKEN_CHAIN'])
            self.assertIn('run_c', rows['run_d']['continuity_note'])
            self.assertEqual(rows['run_b']['carried_from'], 'run_a')
            self.assertEqual(rows['run_b']['final_soc_source'], 'SOC_FINAL')
            self.assertGreaterEqual(rows['run_b']['unobserved_since_previous_run_s'], 0)
            self.assertEqual(rows['run_b']['start_wall_time_basis'], 'recorded (config.json started_wall_time)')
            for name in ('run_a', 'run_b', 'run_d'):
                summary = json.loads((out / name / 'summary.json').read_text(encoding='utf-8'))
                self.assertLess(abs(summary['soc_sop']['soc_final']['replay_end_minus_recorded_pp']), 1e-6)


def write_previous(root, name='prev', end=None, soc=0.6, capacity=CAPACITY_AH, sop=None, device='mock',
                   reference_id=REFERENCE_ID, exit_state='OFF', schema=sc.SCHEMA, extra=(), final=True,
                   lines_after=(), gaps=0, clamped=0, last_sample_before_end_s=0.1):
    run = root / name
    run.mkdir(parents=True)
    end = end or dt.datetime.now() - dt.timedelta(seconds=30)
    last_sample = end - dt.timedelta(seconds=last_sample_before_end_s)
    params = dict(sop or {}, capacity_Ah=capacity)
    record = {'host_s': 1.0, 'event': 'SOC_FINAL', 'schema': schema, 'soc': soc, 'last_t_ms': 1000,
              'last_sample_wall_time': last_sample.isoformat(), 'end_wall_time': end.isoformat(),
              'bench_state_at_exit': exit_state, 'exit_clean': exit_state in sc.CLEAN_EXIT_STATES,
              'initial_soc': 0.7, 'soc_init_method': 'operator_asserted_soc', 'soc_init_qualification': 'asserted',
              'chain_origin': {'run': name}, 'capacity_Ah': capacity, 'sop_parameters': params,
              'ocv_reference_id': reference_id, 'device': device, 'run_dir': str(run),
              'observer': {'samples': 10, 'gaps': gaps, 'clamped_samples': clamped}}
    lines = [json.dumps({'host_s': 0.5, 'event': 'cycle', 'state': 'OFF', 't_ms': 900}),
             json.dumps({'host_s': 0.6, 'event': 'CELL_CONNECTED'})]
    lines += list(extra) + ([json.dumps(record)] if final else []) + list(lines_after)
    (run / 'control.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    (run / 'config.json').write_text(json.dumps({'started_wall_time': (end - dt.timedelta(minutes=5)).isoformat()}),
                                     encoding='utf-8')
    return run


class ContinuationErrorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'runs'
        self.root.mkdir()
        self.params = sop_params(write_sop(Path(self.tmp.name) / 'sop.json'))
        self.out = self.root / 'current'

    def load(self, previous, **overrides):
        kwargs = dict(device='mock', sop_parameters=self.params, ocv_reference_id=REFERENCE_ID,
                      now_wall=dt.datetime.now())
        kwargs.update(overrides)
        return sc.load_continuation(previous, self.out, **kwargs)

    def refused(self, previous, fragment, **overrides):
        with self.assertRaises(sc.ContinuationError) as caught:
            self.load(previous, **overrides)
        self.assertIn(fragment, str(caught.exception))

    def test_valid_previous_run(self):
        prev = write_previous(self.root, sop=self.params, soc=0.123456789012345)
        cont = self.load(prev)
        self.assertEqual(cont['soc'], 0.123456789012345)
        self.assertEqual(cont['previous_run'], 'prev')
        self.assertGreater(cont['unobserved_interval_s'], 0)
        self.assertIn('unobserved interval', cont['warnings'][0])
        init = sc.carried_soc_init(cont)
        self.assertEqual((init['method'], init['qualification'], init['rest_qualified']),
                         ('carried_from_previous_run', 'carried', False))

    def test_missing_and_damaged_files(self):
        self.refused(self.root / 'nope', 'does not exist')
        (self.root / 'empty').mkdir()
        self.refused(self.root / 'empty', 'control.jsonl is missing')
        self.refused(write_previous(self.root, 'corrupt', sop=self.params, extra=['{"event": "cyc']),
                     'damaged at line 3')
        self.refused(write_previous(self.root, 'nofinal', final=False), 'has no SOC_FINAL record')
        self.refused(write_previous(self.root, 'unavail', final=False, extra=[json.dumps(
            {'host_s': 1, 'event': 'SOC_FINAL_UNAVAILABLE', 'reason': 'the SOC observer integrated no ESP32 sample'})]),
            'integrated no ESP32 sample')
        twice = write_previous(self.root, 'twice', sop=self.params)
        with (twice / 'control.jsonl').open('a', encoding='utf-8') as stream:
            stream.write((twice / 'control.jsonl').read_text(encoding='utf-8').splitlines()[-1] + '\n')
        self.refused(twice, '2 SOC_FINAL records')
        self.refused(write_previous(self.root, 'after', sop=self.params, lines_after=[json.dumps(
            {'host_s': 2, 'event': 'cycle', 't_ms': 2000})]), 'samples follow SOC_FINAL')
        self.refused(write_previous(self.root, 'range', sop=self.params, soc=1.2), 'not a fraction')
        self.refused(write_previous(self.root, 'schema', sop=self.params, schema=99), 'unsupported schema')
        self.refused(write_previous(self.root, 'dirty', sop=self.params, exit_state='RUNNING'), 'exited in RUNNING')

    def test_incompatible_settings(self):
        self.refused(write_previous(self.root, 'cap', sop=self.params, capacity=3.5), 'capacity_Ah differs')
        self.refused(write_previous(self.root, 'dev', sop=self.params, device='hardware'), 'device differs')
        self.refused(write_previous(self.root, 'ocv', sop=self.params, reference_id='other'), 'OCV reference differs')
        changed = dict(self.params, r0_ohm=0.2)
        cont = self.load(write_previous(self.root, 'r0', sop=changed))
        self.assertTrue(any('r0_ohm differs' in w for w in cont['warnings']))   # SOC carries, SOP differs

    def test_time_order_and_same_folder(self):
        future = dt.datetime.now() + dt.timedelta(hours=1)
        self.refused(write_previous(self.root, 'future', sop=self.params, end=future), 'after now')
        prev = write_previous(self.root, 'prev', sop=self.params)
        with self.assertRaises(sc.ContinuationError) as same:
            sc.load_continuation(prev, prev, device='mock', sop_parameters=self.params,
                                 ocv_reference_id=REFERENCE_ID, now_wall=dt.datetime.now())
        self.assertIn('output folder of the run being started', str(same.exception))
        old = write_previous(self.root, 'old', sop=self.params, end=dt.datetime.now() - dt.timedelta(days=2))
        later = self.root / 'later'          # a run that used the cell after `old` ended
        later.mkdir()
        (later / 'control.jsonl').write_text(json.dumps({'event': 'CELL_CONNECTED'}) + '\n', encoding='utf-8')
        (later / 'config.json').write_text(json.dumps(
            {'started_wall_time': (dt.datetime.now() - dt.timedelta(days=1)).isoformat()}), encoding='utf-8')
        self.refused(old, 'later')

    def test_warnings_for_long_gap_gaps_and_unordered_runs(self):
        prev = write_previous(self.root, 'prev', sop=self.params, end=dt.datetime.now() - dt.timedelta(days=2),
                              gaps=3)
        stray = self.root / 'stray'
        stray.mkdir()
        (stray / 'control.jsonl').write_text('', encoding='utf-8')
        warnings = self.load(prev)['warnings']
        self.assertTrue(any('more than 24 h' in w for w in warnings))
        self.assertTrue(any('3 ESP32 data gap' in w for w in warnings))
        self.assertTrue(any('stray' in w for w in warnings))

    def test_unobserved_interval_counts_from_the_last_valid_sample(self):
        # The ESP32 link died 10 min before the program ended: the SOC is only known up to that sample.
        end = dt.datetime.now() - dt.timedelta(seconds=60)
        prev = write_previous(self.root, 'lost', sop=self.params, end=end, last_sample_before_end_s=600)
        cont = self.load(prev)
        self.assertGreaterEqual(cont['unobserved_interval_s'], 660)
        self.assertEqual(cont['unobserved_interval_basis'], 'since the last valid ESP32 sample')
        self.assertTrue(any('600 s past its last valid ESP32 sample' in w for w in cont['warnings']))
        self.refused(write_previous(self.root, 'order', sop=self.params, last_sample_before_end_s=-5),
                     'last sample is later than the end')

    def test_clamped_soc_is_flagged(self):
        cont = self.load(write_previous(self.root, 'clamped', sop=self.params, soc=0.0, clamped=4))
        self.assertTrue(any('0/1 limit' in w for w in cont['warnings']))

    def test_cli_rules(self):
        bad = (['--demand', 'torcs', '--propulsion-feedback', '--continue-from', 'x', '--initial-soc', '0.5'],
               ['--demand', 'torcs', '--propulsion-feedback', '--continue-from', 'x', '--initial-ocv-V', '3.7'],
               ['--demand', 'torcs', '--continue-from', 'x'],
               ['--demand', 'torcs', '--propulsion-feedback', '--continue-from', 'x', '--initial-rest-s', '60'])
        for argv in bad:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                b.parse_args(argv)
        self.assertEqual(b.parse_args(['--demand', 'torcs', '--propulsion-feedback', '--continue-from', 'x'])
                         .continue_from, Path('x'))

    def test_bench_refuses_before_opening_anything(self):
        sop = write_sop(Path(self.tmp.name) / 'sop2.json')
        with mock.patch('builtins.input', side_effect=AssertionError('no prompt')):
            with self.assertRaises(SystemExit) as stop:
                feedback_run(self.out, sop, '--continue-from', str(self.root / 'missing'))
        self.assertIn('cannot continue from', str(stop.exception.code))
        self.assertIn('Nothing was started', str(stop.exception.code))
        self.assertFalse(self.out.exists())


class FaultingMockBench(b.MockBench):
    """MockBench whose ESP32 reports CRIT 1.5 s after the cell is connected (a fault stop, not STOP)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.connected_samples = 0

    def sample(self):
        if self.cell_connected and self.load_on:
            self.connected_samples += 1
            if self.connected_samples == 15:
                self.overrides['state'] = 'CRIT'
        return super().sample()


class NormalShutdownPathTests(unittest.TestCase):
    """Every normal way the bench reaches QUIT must leave a SOC_FINAL that --continue-from accepts."""

    def check_continuable(self, run, sop):
        final = soc_final(run)
        self.assertIsNotNone(final)
        self.assertTrue(final['exit_clean'], final['bench_state_at_exit'])
        cont = sc.load_continuation(run, run.parent / 'next', device='mock', sop_parameters=sop_params(sop),
                                    ocv_reference_id=REFERENCE_ID, now_wall=dt.datetime.now())
        self.assertEqual(cont['soc'], final['soc'])
        return final

    def test_fault_stop_then_psu_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            sop, run = write_sop(Path(tmp) / 'sop.json'), Path(tmp) / 'runs' / 'fault'
            script = [(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'), (2.2, 'STATUS'),
                      (0.2, 'PSU OFF'), (0.6, 'QUIT')]
            with mock.patch.object(b, 'MockBench', FaultingMockBench):
                rc, _ = feedback_run(run, sop, '--initial-soc', '0.7', script=script)
            self.assertEqual(rc, 0)
            holds = [e for e in events(run) if e['event'] == 'SAFE_HOLD']
            self.assertEqual(holds[0]['reason'], 'fault')
            self.assertIn('ESP32_CRIT', holds[0]['faults'])
            self.assertEqual(self.check_continuable(run, sop)['bench_state_at_exit'], 'OFF')

    def test_stop_then_disconnect_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            sop, run = write_sop(Path(tmp) / 'sop.json'), Path(tmp) / 'runs' / 'probe'
            script = [(0.3, 'PSU ON'), (0.3, 'ARM BATTERY'), (0.2, 'CELL ON'), (0.1, 'CONNECTED'), (1.6, 'STOP'),
                      (0.2, 'CELL OFF'), (0.2, 'DISCONNECTED'), (1.2, 'PSU OFF'), (0.4, 'QUIT')]
            rc, _ = feedback_run(run, sop, '--initial-soc', '0.7', script=script)
            self.assertEqual(rc, 0)
            offs = [e for e in events(run) if e['event'] == 'OFF']
            self.assertEqual(offs[0]['why'], 'Cell disconnect confirmed')
            self.check_continuable(run, sop)

    def test_never_armed(self):
        with tempfile.TemporaryDirectory() as tmp:
            sop, run = write_sop(Path(tmp) / 'sop.json'), Path(tmp) / 'runs' / 'idle'
            script = [(0.3, 'PSU ON'), (0.5, 'PSU OFF'), (0.3, 'QUIT')]
            rc, _ = feedback_run(run, sop, '--initial-soc', '0.7', script=script)
            self.assertEqual(rc, 0)
            final = self.check_continuable(run, sop)
            self.assertEqual(final['bench_state_at_exit'], 'DISARMED')
            self.assertEqual(final['soc'], 0.7)                  # no cell current: SOC unchanged, exactly

    def test_no_valid_sample_gives_unavailable_with_a_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            sop, run = write_sop(Path(tmp) / 'sop.json'), Path(tmp) / 'runs' / 'dark'
            rc, text = feedback_run(run, sop, '--initial-soc', '0.7', script=[(0.4, 'QUIT')])  # PSU off: 0 V only
            self.assertEqual(rc, 0)
            self.assertIsNone(soc_final(run))
            self.assertIn('No final SOC recorded', text)
            with self.assertRaises(sc.ContinuationError) as caught:
                sc.load_continuation(run, run.parent / 'next', device='mock', sop_parameters=sop_params(sop),
                                     ocv_reference_id=REFERENCE_ID, now_wall=dt.datetime.now())
            self.assertIn('continue from the run before it', str(caught.exception))


class Ctrl:
    state = 'OFF'

    def __init__(self):
        self.events = []

    def _event(self, name, **fields):
        self.events.append(dict(event=name, **fields))


class SocFinalRecordTests(unittest.TestCase):
    PARAMS = {'capacity_Ah': 3.5}

    def record(self, observer, state='OFF'):
        return sc.soc_final_record(observer, {'method': 'operator_asserted_soc', 'initial_soc': 0.5},
                                   run_dir=Path('r'), device='mock', sop_parameters=self.PARAMS,
                                   ocv_reference_id=REFERENCE_ID, bench_state=state, now_wall=dt.datetime.now(),
                                   now_perf=time.perf_counter())

    def observer_with_samples(self, soc):
        obs = f.MeasuredSocObserver(3.5, 0.5, clock=lambda: 0.0)
        for k in range(3):
            obs.update(b.Sample(host_s=time.perf_counter(), t_ms=100 * k, i_eload=0.0, i_psu=0.0, i_cell=0.0,
                                v_cell=3.7, state='OK', src='HW'))
        obs.soc = soc
        return obs

    def test_no_observer_or_no_samples_gives_no_value(self):
        self.assertEqual(self.record(None)[0], None)
        record, reason = self.record(f.MeasuredSocObserver(3.5, 0.5))
        self.assertIsNone(record)
        self.assertIn('no ESP32 sample', reason)
        ctrl = Ctrl()
        b.record_soc_final(ctrl, f.MeasuredSocObserver(3.5, 0.5), {}, Path('r'), 'mock', self.PARAMS, REFERENCE_ID,
                           log=lambda _m: None)
        self.assertEqual([e['event'] for e in ctrl.events], ['SOC_FINAL_UNAVAILABLE'])

    def test_full_precision_and_exit_state(self):
        record, _ = self.record(self.observer_with_samples(0.1 + 0.2))
        self.assertEqual(record['soc'], 0.30000000000000004)              # not rounded for display
        self.assertEqual(json.loads(json.dumps(record))['soc'], record['soc'])
        self.assertTrue(record['exit_clean'])
        self.assertEqual(record['observer']['samples'], 3)
        record, _ = self.record(self.observer_with_samples(0.3), state='RUNNING')
        self.assertFalse(record['exit_clean'])
        self.assertIsNone(self.record(self.observer_with_samples(float('nan')))[0])

    def test_soc_final_error_does_not_block_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            sop = write_sop(Path(tmp) / 'sop.json')
            out = Path(tmp) / 'run'
            with mock.patch.object(sc, 'soc_final_record', side_effect=RuntimeError('boom')):
                rc, _ = feedback_run(out, sop, '--initial-soc', '0.5')
            self.assertEqual(rc, 0)
            records = events(out)
            errors = [e for e in records if e['event'] == 'SHUTDOWN_ERROR']
            self.assertEqual([e['stage'] for e in errors], ['SOC_FINAL'])
            self.assertFalse([e for e in records if e['event'] == 'SOC_FINAL'])
            self.assertTrue([e for e in records if e['event'] == 'OFF'])  # the normal stop sequence still ran


if __name__ == '__main__':
    unittest.main()
