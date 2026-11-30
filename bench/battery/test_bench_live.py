"""Tests for bench_live.py with a mock log producer (and a read-only 11/25 replay when available).

No ports, no instruments, no TORCS. Every file is written to a temporary folder.
"""
import hashlib
import json
import math
import tempfile
import unittest
from pathlib import Path

import bench_live as bl
from analyze_bench_run import limit_breakdown, SETTINGS

T0 = 5000.0
HDR = ('t_ms,state,temp_C,rtd_ohm,rtd_fault,i1_A,i2_A,i3_A,vbus1_V,vbus2_V,vbus3_V,vest1_V,vest2_V,vest3_V,'
       'ina_mask,src,cell_chg_Ah,cell_dis_Ah')
ORIGINAL_1125 = Path(__file__).resolve().parents[2] / '.local' / 'battery-bench' / '20261125_145051'


class Producer:
    """Writes bench-style logs the way the bench does: appended lines, flushed, optionally split mid-line."""

    def __init__(self, run, device='hardware', gain=2.0, started='2099-01-01T00:00:00'):
        self.run = Path(run)
        (self.run / 'esp32').mkdir(parents=True)
        (self.run / 'telemetry').mkdir()
        self.config = {'device': device, 'demand': 'torcs', 'demand_gain': gain, 'propulsion_feedback': True,
                       'started_wall_time': started,
                       'limits': {'esp32_stale_s': 0.5, 'charge_max_A': 1.0, 'discharge_max_A': 5.0},
                       'feedback': {'soc_init': {'method': 'operator_asserted_soc', 'initial_soc': 0.8,
                                                 'qualification': 'asserted'}}}
        (self.run / 'config.json').write_text(json.dumps(self.config), encoding='utf-8')
        self.paths = {'esp32': self.run / 'esp32' / 'raw.log', 'control': self.run / 'control.jsonl',
                      'telemetry': self.run / 'telemetry' / 'received.jsonl'}
        for p in self.paths.values():
            p.write_text('', encoding='utf-8')
        if device == 'hardware':
            self.write('esp32', f'{T0 - 1:.6f}\t2099-01-01T00:00:00\tHDR,{HDR}\n')
        self.write('telemetry', json.dumps({'kind': 'state', 'state': 'RECEIVING', 'host_qpc_s': T0}) + '\n')
        self.t_ms = 100000
        self.row_extra = lambda host: {}          # extra TORCS fields per telemetry row (default: none)

    def write(self, stream, text):
        with open(self.paths[stream], 'a', encoding='utf-8', newline='') as fh:
            fh.write(text)

    def data(self, host, i_cell, v=3.7, state='OK', temp='nan', i_psu=1.0, offset=0.004):
        self.t_ms += 100
        i_eload = i_psu - i_cell - offset
        self.write('esp32', f'{host:.6f}\t2099-01-01T00:00:00\tDATA,{self.t_ms},{state},{temp},nan,0,{i_eload:.4f},'
                            f'{i_psu:.4f},{i_cell:.4f},{v:.3f},{v:.3f},{v:.3f},nan,nan,nan,3,HW,0.00000,0.00000\n')
        return self.t_ms, i_eload

    def cycle(self, host, t_ms, i_cell, i_eload, state='RUNNING', request=0.0, faults=(), v=3.7, i_psu=1.0):
        rec = {'host_s': host, 'event': 'cycle', 'state': state, 't_ms': t_ms, 'i_eload': i_eload, 'i_psu': i_psu,
               'i_cell': i_cell, 'v_cell': v, 'esp32_state': 'OK', 'request_A': request,
               'setpoint_A': i_psu - request, 'kcl_error_A': -0.004, 'faults': list(faults)}
        self.write('control', json.dumps(rec) + '\n')

    def cmd(self, host, request, raw, psu=1.0):
        self.write('control', json.dumps({'host_s': host, 'event': 'cmd', 'request_A': request, 'demand_raw_A': raw,
                                          'setpoint_A': psu - request, 'psu_meas_A': psu}) + '\n')

    def event(self, host, name, **fields):
        self.write('control', json.dumps({'host_s': host, 'event': name, **fields}) + '\n')

    def telemetry(self, host, pre_gain, state='ACTIVE', requested=1.0, applied=1.0, soc=0.75, speed=20.0, **extra):
        row = {'received_qpc_s': host, 'time_s': host - T0, 'speed_mps': speed, 'throttle': 0.5, 'brake': 0.0,
               'motor_power_W': -pre_gain * 1e5, 'motor_torque_Nm': 50.0, 'motor_radps': 100.0,
               'pack_power_W': 1e4, 'soc': 0.6, 'cell_current_unclamped_A': pre_gain,
               'cell_current_command_A': pre_gain, 'measured_soc': soc, 'sop_max_discharge_W': 15.2,
               'sop_max_discharge_A': 5.0, 'vehicle_limit_requested_fraction': requested,
               'vehicle_limit_applied_fraction': applied, 'vehicle_limit_state': state, 'vehicle_limit_error': '',
               'bench_state': 'RUNNING', 'demand_gain': self.config['demand_gain']}
        row.update(extra)
        self.write('telemetry', json.dumps({'kind': 'sample', 'row': row}) + '\n')

    def drive(self, start, seconds, pre_gain=-0.5, gain=2.0, cycle_offset=0.003):
        """ESP32 at 10 Hz, commands at 20 Hz, telemetry at 50 Hz; measured current lags the request by 0.1 s."""
        request = pre_gain * gain
        for k in range(int(seconds * 50)):
            self.telemetry(start + k * 0.02, pre_gain, **self.row_extra(start + k * 0.02))
        for k in range(int(seconds * 20)):
            self.cmd(start + k * 0.05 + 0.01, request, request)
        for k in range(1, int(seconds * 10)):
            host = start + k * 0.1
            measured = request if k >= 2 else 0.0
            t_ms, i_eload = self.data(host, measured)
            self.cycle(host + cycle_offset, t_ms, measured, i_eload, request=request)
        return start + seconds


def digest(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob('*')) if p.is_file()}


class LiveTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'runs'
        self.root.mkdir()

    def live(self, run, **kw):
        return bl.BenchLive(run_dir=run, clock=lambda: T0, **kw)


class ReadingTests(LiveTestCase):
    def test_incremental_reading_and_partial_json_lines(self):
        p = Producer(self.root / 'run')
        live = self.live(p.run)
        p.event(T0, 'ARMED', setpoint_A=0.95)
        line = json.dumps({'host_s': T0 + 0.1, 'event': 'CELL_CONNECTED'}) + '\n'
        p.write('control', line[:15])                                     # the bench is mid-write
        live.poll()
        self.assertIn('ARMED', live.markers)
        self.assertNotIn('CELL_CONNECTED', live.markers)
        self.assertEqual(live.invalid['control'], 0)                       # a partial line is not an error
        p.write('control', line[15:])
        live.poll()
        self.assertIn('CELL_CONNECTED', live.markers)
        p.write('control', '{"host_s": 1, "event": \n')                   # a complete but broken line
        p.write('esp32', 'not a raw line\n')
        p.write('telemetry', '{"kind": "sample", "row": {"speed_mps": 1}}\n')   # no receive time
        live.poll()
        self.assertEqual((live.invalid['control'], live.invalid['esp32'], live.invalid['telemetry']), (1, 1, 1))

    def test_alignment_and_value_kinds(self):
        p = Producer(self.root / 'run', gain=2.0)
        end = p.drive(T0, 2.0, pre_gain=-0.5, gain=2.0)
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=end)
        cur = snap['currents']
        self.assertAlmostEqual(cur['requested_A']['value'], -1.0)          # gain-applied, after the clamp
        self.assertAlmostEqual(cur['pre_gain_torcs_A']['value'], -0.5)     # TORCS value before the gain
        self.assertEqual(cur['requested_A']['kind'], 'commanded')
        self.assertEqual(cur['pre_gain_torcs_A']['kind'], 'simulated')
        self.assertEqual(cur['applied_A']['kind'], 'computed')
        self.assertAlmostEqual(cur['applied_A']['value'], -1.0)
        self.assertEqual(snap['cell']['current_A']['kind'], 'measured')
        self.assertEqual(snap['cell']['current_A']['source'], 'esp32_raw_log')
        self.assertAlmostEqual(snap['cell']['power_W']['value'], 3.7 * -1.0)
        self.assertEqual(snap['cell']['power_W']['kind'], 'computed')
        self.assertAlmostEqual(snap['derived']['kcl_residual_A']['value'], 0.004, places=6)
        self.assertAlmostEqual(snap['derived']['tracking_error_A']['value'], 0.0)
        self.assertEqual(snap['soc']['cc_soc']['kind'], 'estimate')
        self.assertEqual(snap['propulsion']['applied_fraction']['kind'], 'commanded')
        self.assertEqual(snap['vehicle']['speed_kmh']['kind'], 'simulated')
        self.assertAlmostEqual(snap['vehicle']['speed_kmh']['value'], 72.0)
        self.assertEqual(snap['health']['status'], 'LIVE')
        # Histories keep each stream's own rate; tracking error aligns cycles with commands "as of".
        self.assertEqual(len(live.history('speed_kmh', 10, now=end)), 100)
        self.assertEqual(len(live.history('requested_A', 10, now=end)), 40)
        self.assertEqual(len(live.history('cell_current_A', 10, now=end)), 19)
        errors = live.history('tracking_error_A', 10, now=end)
        self.assertEqual(len(errors), 19)
        self.assertAlmostEqual(errors[0][1], 1.0)                          # first sample before the cell followed
        self.assertTrue(all(abs(e) < 1e-12 for _h, e in errors[1:]))
        for name in bl.BenchLive.SERIES:
            live.history(name, 10, now=end)

    def test_missing_stale_and_not_available_values(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        t_ms, _ = p.data(end, float('nan'))                                 # ESP32 value missing
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=end + 0.05)
        self.assertEqual(snap['cell']['current_A']['display'], bl.NOT_AVAILABLE)
        self.assertEqual(snap['cell']['power_W']['kind'], 'not_available')
        self.assertEqual(snap['cell']['temperature_C']['kind'], 'not_available')
        self.assertIn('RTD', snap['cell']['temperature_C']['note'])
        self.assertEqual(snap['readback']['bk8500_current_A']['kind'], 'not_available')
        self.assertEqual(snap['readback']['psu_current_A']['kind'], 'not_available')
        self.assertEqual(snap['vehicle']['gear']['kind'], 'not_available')
        later = live.snapshot(now=end + 5.0)
        self.assertTrue(later['cell']['voltage_V']['stale'])
        self.assertTrue(later['vehicle']['speed_kmh']['stale'])
        self.assertTrue(later['health']['streams']['telemetry']['stale'])
        self.assertEqual(later['health']['status'], 'STALE')
        p.event(end + 1, 'SOC_FINAL', soc=0.79, exit_clean=True)
        live.poll()
        self.assertEqual(live.snapshot(now=end + 5.0)['health']['status'], 'ENDED')

    def test_timestamps_from_another_clock_are_never_fresh(self):
        # A run recorded before a reboot: perf_counter restarted, so the log times lie in the "future".
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=T0 - 500.0)
        self.assertTrue(snap['cell']['voltage_V']['stale'])
        self.assertTrue(snap['vehicle']['speed_kmh']['stale'])
        self.assertTrue(snap['health']['clock_mismatch'])
        self.assertEqual(snap['health']['status'], 'STALE')
        self.assertFalse(live.snapshot(now=end)['health']['clock_mismatch'])

    def test_no_telemetry_is_not_available_not_zero(self):
        p = Producer(self.root / 'run')
        t_ms, i_eload = p.data(T0 + 0.1, -0.25)
        p.cycle(T0 + 0.103, t_ms, -0.25, i_eload)
        p.paths['telemetry'].unlink()
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=T0 + 0.2)
        for key in ('speed_kmh', 'motor_power_kW', 'motor_torque_Nm', 'throttle', 'brake'):
            self.assertIsNone(snap['vehicle'][key]['value'], key)
            self.assertIn('no TORCS telemetry', snap['vehicle'][key]['note'])
        self.assertIsNone(snap['soc']['cc_soc']['value'])
        self.assertAlmostEqual(snap['cell']['current_A']['value'], -0.25)

    def test_fault_and_limiter_states_are_kept_apart(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 0.5)
        p.write('esp32', f'{end:.6f}\tw\tEVENT,{p.t_ms},WARN,CH2_PSU_CURRENT_HIGH,SET,1.094\n')
        p.write('esp32', f'{end:.6f}\tw\tEVENT,{p.t_ms},CRIT,CELL_UNDERVOLTAGE,SET,2.95\n')
        p.write('esp32', f'{end + 0.1:.6f}\tw\tEVENT,{p.t_ms},WARN,CH2_PSU_CURRENT_HIGH,CLEAR,0.85\n')
        t_ms, i_eload = p.data(end + 0.1, 0.0)
        p.cycle(end + 0.103, t_ms, 0.0, i_eload, state='SAFE_HOLD', faults=['CELL_UNDERVOLTAGE'])
        p.event(end + 0.102, 'SAFE_HOLD', reason='fault', faults=['CELL_UNDERVOLTAGE'])
        p.telemetry(end + 0.1, -0.5, state='FAULT_STALE', requested=1.0, applied=0.0)
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=end + 0.15)
        self.assertEqual(snap['bench']['state']['value'], 'SAFE_HOLD')
        self.assertEqual(snap['bench']['faults']['value'], 'CELL_UNDERVOLTAGE')
        self.assertEqual(snap['bench']['last_safe_hold']['reason'], 'fault')
        self.assertEqual(list(snap['bench']['esp32_active_alarms']), ['CELL_UNDERVOLTAGE'])
        self.assertEqual(snap['propulsion']['limiter_state']['value'], 'FAULT_STALE')
        self.assertEqual(snap['propulsion']['limited_by']['value'], 'LIMITER_STATE')
        cause = bl.BenchLive.limit_cause
        self.assertEqual(cause({'vehicle_limit_state': 'ACTIVE', 'vehicle_limit_requested_fraction': 0.9,
                                'vehicle_limit_applied_fraction': 0.9}, 0.999), 'SOP')
        self.assertEqual(cause({'vehicle_limit_state': 'ACTIVE', 'vehicle_limit_requested_fraction': 1.0,
                                'vehicle_limit_applied_fraction': 1.0}, 0.999), 'NONE')
        self.assertEqual(cause({'vehicle_limit_state': 'WAITING', 'vehicle_limit_applied_fraction': 0.0}, 0.999),
                         'LIMITER_STATE')

    def test_mock_device_values_are_labelled_mock(self):
        p = Producer(self.root / 'run', device='mock')
        p.paths['esp32'].unlink()                                            # MockBench writes no raw.log
        t_ms = 1
        p.cycle(T0 + 0.1, t_ms, -0.3, 1.3)
        live = self.live(p.run)
        live.poll()
        snap = live.snapshot(now=T0 + 0.15)
        self.assertEqual(snap['cell']['current_A']['kind'], 'mock')
        self.assertEqual(snap['cell']['current_A']['source'], 'bench_control_log')


class FileLifecycleTests(LiveTestCase):
    def test_truncation_and_replacement_restart_the_stream(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        live = self.live(p.run)
        live.poll()
        self.assertGreater(len(live.buf.cycles), 0)
        p.paths['control'].write_text('', encoding='utf-8')                  # truncated (e.g. a rewrite)
        p.event(end, 'ARMED', setpoint_A=0.95)
        live.poll()
        self.assertEqual(live.tails['control'].stats['restarts'], 1)
        self.assertEqual(len(live.buf.cycles), 0)
        self.assertIn('ARMED', live.markers)
        self.assertTrue(any(e['event'] == 'FILE_RESTARTED' for e in live.buf.events))
        p.paths['telemetry'].unlink()                                        # replaced by a new file
        live.poll()
        p.paths['telemetry'].write_text(json.dumps({'kind': 'state', 'state': 'WAITING', 'host_qpc_s': end + 1})
                                        + '\n', encoding='utf-8')
        live.poll()
        self.assertEqual(live.tails['telemetry'].stats['restarts'], 1)
        self.assertEqual(live.receiver_state, 'WAITING')

    def test_follows_the_newest_run(self):
        a = Producer(self.root / '20990101_000000', started='2099-01-01T00:00:00')
        a.drive(T0, 0.5)
        live = bl.BenchLive(root=self.root, clock=lambda: T0)
        live.poll()
        self.assertEqual(live.run_dir.name, '20990101_000000')
        b = Producer(self.root / '20990101_010000', started='2099-01-01T01:00:00')
        b.event(T0 + 10, 'ARMED', setpoint_A=0.95)
        live.poll()
        self.assertEqual(live.run_dir.name, '20990101_010000')
        self.assertEqual(live.run_changes, 1)
        self.assertEqual(len(live.buf.cycles), 0)                            # nothing carried over from run A
        self.assertIn('ARMED', live.markers)
        self.assertTrue(any(e['event'] == 'RUN_CHANGED' for e in live.buf.events))

    def test_buffers_stay_bounded_and_reading_is_chunked(self):
        p = Producer(self.root / 'run')
        live = self.live(p.run, max_read_bytes=20_000,
                         buffer_sizes={'esp32': 50, 'cycles': 50, 'commands': 80, 'telemetry': 100, 'events': 20})
        start = T0
        for _ in range(6):                                                   # 6 x 5 s of data
            start = p.drive(start, 5.0)
            for _ in range(5):
                live.poll()
                sizes = live.buf.sizes()
                self.assertLessEqual(sizes['cycles'], 50)
                self.assertLessEqual(sizes['telemetry'], 100)
                self.assertLessEqual(sizes['commands'], 80)
        while any(live.poll().values()):
            pass
        stats = live.tails['control'].stats
        self.assertEqual(stats['lines'], len(p.paths['control'].read_text(encoding='utf-8').splitlines()))
        self.assertEqual(live.invalid['control'], 0)
        self.assertEqual(len(live.buf.cycles), 50)
        self.assertAlmostEqual(live.buf.cycles[-1]['host_s'], start - 0.1 + 0.003)

    def test_first_attach_to_a_long_run_reads_only_recent_history(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 30.0)
        live = self.live(p.run, backfill_bytes=50_000)
        while any(live.poll().values()):
            pass
        self.assertGreater(live.tails['telemetry'].stats['skipped_bytes'], 0)
        self.assertEqual(live.invalid['telemetry'], 0)                       # the cut line was dropped, not parsed
        self.assertAlmostEqual(live.buf.telemetry[-1]['received_qpc_s'], end - 0.02)

    def test_reader_never_writes_to_the_run_folder(self):
        p = Producer(self.root / 'run')
        p.drive(T0, 2.0)
        before = digest(p.run)
        live = self.live(p.run)
        for _ in range(3):
            live.poll()
            live.snapshot(now=T0 + 3)
        self.assertEqual(digest(p.run), before)


@unittest.skipUnless((ORIGINAL_1125 / 'control.jsonl').exists(), '2026-11-25 logs not present')
class Replay1125Tests(LiveTestCase):
    """Replays part of the 2026-11-25 14:50 run (read only) into a temporary folder in uneven chunks."""

    def test_replay_matches_the_original_log(self):
        out = self.root / '20261125_145051'
        (out / 'esp32').mkdir(parents=True)
        (out / 'telemetry').mkdir()
        (out / 'config.json').write_bytes((ORIGINAL_1125 / 'config.json').read_bytes())
        sources = {'esp32/raw.log': 1200, 'control.jsonl': 4000, 'telemetry/received.jsonl': 5000}
        data = {}
        for rel, n in sources.items():
            with (ORIGINAL_1125 / rel).open('rb') as fh:
                data[rel] = b''.join(fh.readline() for _ in range(n))
        live = bl.BenchLive(run_dir=out, clock=lambda: T0, max_read_bytes=300_000,
                            buffer_sizes={'telemetry': 6000})
        positions = dict.fromkeys(sources, 0)
        step = 7919                                                          # cuts lines at arbitrary bytes
        while any(positions[r] < len(data[r]) for r in sources):
            for rel in sources:
                chunk = data[rel][positions[rel]:positions[rel] + step * (3 if 'telemetry' in rel else 1)]
                positions[rel] += len(chunk)
                with (out / rel).open('ab') as fh:
                    fh.write(chunk)
            live.poll()
        while any(live.poll().values()):
            pass
        self.assertEqual(dict(live.invalid), {})
        rows = [json.loads(line)['row'] for line in data['telemetry/received.jsonl'].splitlines()
                if b'"sample"' in line[:20]]
        self.assertEqual(len(live.buf.telemetry), len(rows))
        self.assertEqual(live.buf.telemetry[-1]['measured_soc'], rows[-1]['measured_soc'])
        # The SOP-vs-limiter split agrees with the P0-3 analysis rule on the same samples.
        running = [r for r in rows if r.get('bench_state') in (None, 'RUNNING')]
        expected = limit_breakdown(running, SETTINGS)
        causes = [bl.BenchLive.limit_cause(r, SETTINGS['limited_fraction']) for r in live.buf.telemetry
                  if r.get('bench_state') in (None, 'RUNNING')]
        causes = [c for c in causes if c is not None]
        self.assertAlmostEqual(causes.count('LIMITER_STATE') / len(causes),
                               expected['state_limited_fraction_of_samples'])
        self.assertAlmostEqual(causes.count('SOP') / len(causes), expected['sop_limited_fraction_of_samples'])
        self.assertGreater(causes.count('LIMITER_STATE'), 1000)              # the 93 s FAULT_STALE latch
        last_data = [line for line in data['esp32/raw.log'].decode().splitlines() if '\tDATA,' in line][-1]
        self.assertAlmostEqual(live.buf.esp32[-1]['vbus3_V'], float(last_data.split(',')[11]))  # 'DATA,t_ms,...'
        cycles = [json.loads(line) for line in data['control.jsonl'].splitlines() if b'"cycle"' in line]
        self.assertEqual(live.buf.cycles[-1]['t_ms'], cycles[-1]['t_ms'])
        self.assertTrue(math.isfinite(live.snapshot(now=cycles[-1]['host_s'])['cell']['voltage_V']['value']))


if __name__ == '__main__':
    unittest.main()
