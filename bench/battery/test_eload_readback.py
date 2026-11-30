"""Tests for the optional BK8500 measured-current readback (eload_readback.py) and its use by the bench,
the live data layer, the Page 2/3 metrics, the offline analysis and the three-page dashboard.

No port, instrument or hardware is used: the BK8500 is a fake or the MockBench."""
import contextlib
import io
import json
import math
import tempfile
import time
import unittest
from pathlib import Path

import analyze_bench_run as ab
import battery_bench as b
import bench_dashboard3 as d3
import bench_live as bl
import bench_validation as bv
import eload_readback as er
from test_bench_dashboard import tk_available


class FakeClock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


class FakeRead:
    """read_fn(timeout): advances the fake clock by `duration`, then returns a reading or raises."""

    def __init__(self, clock, duration=0.01, measured=1.0, error=None):
        self.clock, self.duration, self.measured, self.error = clock, duration, measured, error
        self.timeouts = []

    def __call__(self, timeout):
        self.timeouts.append(timeout)
        self.clock.t += timeout if self.error == 'timeout' else self.duration   # a lost reply waits the timeout
        if self.error == 'timeout':
            raise b_protocol_error('Invalid response length, header, address or checksum')
        if self.error:
            raise RuntimeError(self.error)
        return {'voltage_V': 3.7, 'measured_A': self.measured, 'power_W': 3.7 * self.measured, 'input_on': True}


def b_protocol_error(message):
    import instrument
    return instrument.ProtocolError(message)


class BudgetTests(unittest.TestCase):
    def test_serial_budget(self):
        self.assertIsNone(er.budget_error(38400, 20, 5))
        self.assertIn('38400', er.budget_error(9600, 20, 5))          # 25 x 54 ms > 50 % of the line
        self.assertIn('half', er.budget_error(38400, 12, 8))
        self.assertIn('(0, 10]', er.budget_error(38400, 30, 12))
        self.assertIsNone(er.budget_error(None, 20, 10))               # mock: no serial line
        self.assertAlmostEqual(er.wire_roundtrip_s(38400), 52 * 10 / 38400)

    def test_cli_default_off_and_validation(self):
        args = b.parse_args(['--demand', 'torcs', '--command-hz', '20'])
        self.assertEqual(args.eload_readback_hz, 0.0)
        self.assertEqual(b.bench_config(args)['eload_readback'], {'enabled': False})
        args = b.parse_args(['--command-hz', '20', '--eload-readback-hz', '5'])
        cfg = b.bench_config(args)['eload_readback']
        self.assertEqual((cfg['enabled'], cfg['rate_hz'], cfg['baud']), (True, 5.0, None))
        self.assertIn('none', cfg['safety_role'])
        hw = ['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10', '--confirm-psu-1A-vlimit',
              '--confirm-fuse-and-operator', '--command-hz', '20', '--eload-readback-hz', '5']
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            b.parse_args(hw)                                           # default 9600 baud is too slow
        args = b.parse_args(hw + ['--eload-baud', '38400'])
        self.assertEqual(b.bench_config(args)['eload_readback']['baud'], 38400)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            b.parse_args(['--command-hz', '10', '--eload-readback-hz', '6'])


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.records = []

    def poller(self, read, rate=5.0, baud=38400):
        return er.EloadReadback(read, rate, self.records.append, self.clock, baud=baud)

    def test_states_slot_rate_and_record(self):
        read = FakeRead(self.clock, duration=0.012, measured=2.5)
        rb = self.poller(read)
        for state in ('STARTING', 'SAFE_HOLD'):                       # the e-load follows each sample there
            self.assertIsNone(rb.poll(state, self.clock.t + 1.0, 1.0))
        self.assertEqual(read.timeouts, [])
        self.assertIsNone(rb.poll('RUNNING', self.clock.t + 0.015, 1.0))   # slot shorter than the expected query
        self.assertEqual((read.timeouts, rb.counts['skipped_no_slot']), ([], 1))
        t0 = self.clock.t
        rec = rb.poll('RUNNING', t0 + 0.045, 1.25)
        self.assertEqual(rec['event'], 'eload_readback')
        self.assertAlmostEqual(rec['host_s'], round(t0 + 0.006, 4))   # query midpoint
        self.assertEqual((rec['measured_A'], rec['setpoint_A'], rec['state']), (2.5, 1.25, 'RUNNING'))
        self.assertAlmostEqual(read.timeouts[0], 0.045 - er.SLOT_MARGIN_S)   # serial timeout capped to the slot
        self.assertIsNone(rb.poll('RUNNING', self.clock.t + 0.045, 1.25))    # not due yet (5 Hz)
        self.clock.t = t0 + 0.2
        self.assertIsNotNone(rb.poll('DISARMED', self.clock.t + 10, 0.0))
        self.assertLessEqual(read.timeouts[-1], er.MAX_TIMEOUT_S)
        self.assertEqual(rb.stats()['ok'], 2)

    def test_timeout_disables_at_once(self):
        read = FakeRead(self.clock, error='timeout')
        rb = self.poller(read)
        self.assertIsNone(rb.poll('RUNNING', self.clock.t + 0.045, 1.0))
        names = [r['event'] for r in self.records]
        self.assertEqual(names, ['ELOAD_READBACK_ERROR', 'ELOAD_READBACK_DISABLED'])
        self.assertTrue(self.records[0]['timed_out'])
        self.clock.t += 1.0
        self.assertIsNone(rb.poll('RUNNING', self.clock.t + 0.045, 1.0))
        self.assertEqual(len(read.timeouts), 1)                       # never polled again

    def test_repeated_errors_and_late_commands_disable(self):
        rb = self.poller(FakeRead(self.clock, duration=0.001, error='checksum'))
        for _ in range(3):
            self.clock.t += 0.3
            rb.poll('DISARMED', self.clock.t + 1, 0.0)
        self.assertFalse(rb.enabled)
        self.assertIn('consecutive', rb.disabled_reason)
        self.records.clear()
        slow = FakeRead(self.clock, duration=0.06)                    # an instrument slower than the slot
        rb = self.poller(slow)
        polls = 0
        while rb.enabled and polls < 20:
            self.clock.t += 0.3
            rb.poll('RUNNING', self.clock.t + 0.045, 1.0)
            polls += 1
        self.assertFalse(rb.enabled)
        self.assertLessEqual(rb.counts['late_commands'], er.MAX_LATE)
        self.assertIn('delayed', rb.disabled_reason)

    def test_invalid_reading_is_not_logged_as_measurement(self):
        rb = self.poller(FakeRead(self.clock, measured=-0.2))
        self.assertIsNone(rb.poll('DISARMED', self.clock.t + 1, 0.0))
        self.assertEqual(rb.counts['invalid'], 1)
        self.assertEqual([r['event'] for r in self.records], ['ELOAD_READBACK_ERROR'])
        rb.finish()
        self.assertEqual(self.records[-1]['event'], 'ELOAD_READBACK_STATS')


class LoopTimingTests(unittest.TestCase):
    """The bench loop shape (command at command_hz, then a readback poll, 5 ms sleep) on the real clock."""

    @staticmethod
    def run_loop(read, seconds=2.0, command_s=0.008, readback_hz=5.0):
        period, records, late = 1 / 20, [], []
        rb = er.EloadReadback(read, readback_hz, records.append, time.perf_counter, baud=38400) if read else None
        start = time.perf_counter()
        next_cmd = start
        while time.perf_counter() - start < seconds:
            now = time.perf_counter()
            if now >= next_cmd:
                late.append(now - next_cmd)
                time.sleep(command_s)                                  # a set_current round trip
                next_cmd = max(next_cmd + period, now)
            if rb is not None:
                rb.poll('RUNNING', next_cmd, 1.0)
            time.sleep(0.005)
        return late, records, rb

    def test_readback_does_not_delay_commands(self):
        base, _r, _rb = self.run_loop(None)

        def read(timeout):
            time.sleep(min(0.012, timeout))
            return {'measured_A': 1.0, 'voltage_V': 3.7, 'power_W': 3.7, 'input_on': True}
        late, records, rb = self.run_loop(read)
        readings = [r for r in records if r['event'] == 'eload_readback']
        self.assertTrue(rb.enabled, rb.disabled_reason)
        self.assertGreaterEqual(len(readings), 7)                     # ~5 Hz over 2 s
        self.assertLessEqual(len(late), len(base) + 2)
        self.assertGreaterEqual(len(late), len(base) - 2)             # same number of commands
        self.assertLess(max(late), max(base) + 0.012)                 # no command pushed past its slot

    def test_slow_instrument_stops_readback(self):
        def read(timeout):                                            # never answers within the slot
            time.sleep(timeout)
            raise b_protocol_error('Invalid response length, header, address or checksum')
        late, records, rb = self.run_loop(read, seconds=1.0)
        self.assertFalse(rb.enabled)
        self.assertEqual(sum(r['event'] == 'ELOAD_READBACK_ERROR' for r in records), 1)


class AdapterTests(unittest.TestCase):
    def test_measure_once_caps_and_restores_timeout(self):
        class Link:
            timeout = 0.25

        class Device:
            def __init__(self, link, fail):
                self.link, self.fail, self.calls, self.seen = link, fail, 0, None

            def measure(self):
                self.calls += 1
                self.seen = self.link.timeout
                if self.fail:
                    raise RuntimeError('lost reply')
                return {'measured_A': 1.0}

        for fail in (False, True):
            load = b.Bk8500Load.__new__(b.Bk8500Load)
            load.link = Link()
            load.device = Device(load.link, fail)
            if fail:
                with self.assertRaises(RuntimeError):
                    load.measure_once(0.03)
            else:
                self.assertEqual(load.measure_once(0.03)['measured_A'], 1.0)
            self.assertEqual((load.device.seen, load.link.timeout, load.device.calls), (0.03, 0.25, 1))  # no retry

    def test_mock_bench_readback_and_unchanged_samples(self):
        m = b.MockBench(clock=lambda: 1.0)
        m.psu_on, m.cell_connected = True, True
        m.set_current(1.8)
        self.assertEqual(m.measure_once(0.05)['measured_A'], 0.0)     # input off: nothing sinks
        m.input(True)
        s = m.sample()
        self.assertEqual((s.i_eload, s.i_psu, s.i_cell, s.v_cell), (1.8, 1.0, 1.0 - 1.8, 3.6 + (1.0 - 1.8) * 0.1))
        reading = m.measure_once(0.05)
        self.assertEqual((reading['measured_A'], reading['input_on']), (1.8, True))
        m.readback_offset_A = 0.004
        self.assertAlmostEqual(m.measure_once(0.05)['measured_A'], 1.804)
        m.cell_connected = False
        s = m.sample()
        self.assertEqual((s.i_eload, s.i_psu, s.i_cell, s.v_cell), (1.0, 1.0, 0.0, m.psu_cv))


def write_run(folder, readback=True, offset=0.010, ch1_offset=0.004, device='hardware', rb_cfg=True):
    """A time-ordered control.jsonl: 10 Hz cycles, 20 Hz commands, 5 Hz readbacks; setpoint steps every 3 s."""
    folder.mkdir(parents=True)
    cfg = {'device': device, 'demand': 'manual', 'demand_gain': 1.0, 'command_hz': 20,
           'limits': {'esp32_stale_s': 0.5, 'charge_max_A': 1.0, 'discharge_max_A': 5.0, 'psu_nominal_A': 1.0},
           'started_wall_time': '2099-01-01T00:00:00'}
    if rb_cfg:
        cfg['eload_readback'] = {'enabled': readback, 'rate_hz': 5.0} if readback else {'enabled': False}
    (folder / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
    records, t0 = [], 1000.0
    records.append({'host_s': t0 - 0.5, 'event': 'CELL_CONNECTED'})
    records.append({'host_s': t0 - 0.4, 'event': 'RUNNING', 'psu_A': 1.0})
    for k in range(240):                                              # 12 s at 20 Hz
        t = t0 + k * 0.05
        setpoint = (1.5, 3.0, 0.8, 2.2)[int((t - t0) // 3.0)]
        records.append({'host_s': round(t, 4), 'event': 'cmd', 'request_A': round(1.0 - setpoint, 4),
                        'demand_raw_A': None, 'setpoint_A': setpoint, 'psu_meas_A': 1.0})
        if k % 2 == 1:
            tc = round(t + 0.01, 4)
            records.append({'host_s': tc, 'event': 'cycle', 'state': 'RUNNING', 't_ms': 100000 + k * 50,
                            'i_eload': round(setpoint + ch1_offset, 4), 'i_psu': 1.0,
                            'i_cell': round(1.0 - setpoint - ch1_offset, 4), 'v_cell': 3.7, 'esp32_state': 'OK',
                            'request_A': round(1.0 - setpoint, 4), 'setpoint_A': setpoint, 'faults': []})
        if readback and k % 4 == 2:
            records.append({'host_s': round(t + 0.02, 4), 'event': 'eload_readback',
                            'measured_A': round(setpoint + offset, 5), 'voltage_V': 3.69, 'power_W': 1.0,
                            'input_on': True, 'query_s': 0.012, 'setpoint_A': setpoint, 'state': 'RUNNING'})
    records.append({'host_s': t0 + 12.1, 'event': 'SAFE_HOLD', 'reason': 'operator_stop', 'faults': None})
    if readback:
        records.append({'host_s': t0 + 12.2, 'event': 'ELOAD_READBACK_STATS', 'ok': 60, 'errors': 0})
    (folder / 'control.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')
    return t0 + 12.0


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_pairing_steady_rule_and_metrics(self):
        samples = [(10.0, 1.004), (10.1, 1.004), (10.2, 2.004), (10.3, 2.004)]
        changes = [(9.0, 1.0), (10.0, 1.0), (10.1, 1.0), (10.15, 2.0), (10.2, 2.0), (10.3, 2.0)]
        rows = er.pair_readbacks([{'host_s': 10.06, 'measured_A': 1.01, 'setpoint_A': 1.0},
                                  {'host_s': 10.16, 'measured_A': 2.01, 'setpoint_A': 2.0},
                                  {'host_s': 12.0, 'measured_A': 2.0, 'setpoint_A': 2.0}], samples, changes)
        self.assertEqual([r['paired'] for r in rows], [True, True, False])           # nothing within 75 ms of 12 s
        self.assertAlmostEqual(rows[0]['diff_A'], 0.006)
        self.assertAlmostEqual(rows[0]['dt_s'], 0.04)
        self.assertEqual([r['steady'] for r in rows[:2]], [True, False])            # 2nd: the setpoint just changed
        self.assertTrue(math.isnan(rows[2]['diff_A']))                               # never filled with a command
        m = er.comparison_metrics([0.006, -0.002, float('nan')])
        self.assertEqual(m['n'], 2)
        self.assertAlmostEqual(m['mean_offset_A'], 0.002)
        self.assertAlmostEqual(m['MAE_A'], 0.004)
        self.assertAlmostEqual(m['RMSE_A'], math.sqrt((0.006 ** 2 + 0.002 ** 2) / 2))

    def test_offline_live_and_page_metrics_agree(self):
        run = self.root / 'run'
        end = write_run(run)
        summary = ab.analyze_run(run, self.root / 'out', plots=False)
        rb = summary['instrument_readback']
        self.assertTrue(rb['recorded'])
        self.assertEqual((rb['readbacks'], rb['paired']), (60, 60))
        self.assertAlmostEqual(rb['steady']['mean_offset_A'], 0.006, places=9)       # 10 mA - 4 mA
        self.assertAlmostEqual(rb['steady']['RMSE_A'], 0.006, places=9)
        self.assertEqual(rb['sign_check']['status'], 'CONSISTENT')
        self.assertLess(rb['steady_pairs'], rb['paired'])                            # steps excluded from steady
        self.assertTrue((self.root / 'out' / 'run' / 'readback_pairs.csv').exists())
        self.assertNotIn('eload_readback', (self.root / 'out' / 'run' / 'events.csv').read_text(encoding='utf-8'))
        self.assertIn('BK8500 - ESP32 CH1', (self.root / 'out' / 'run' / 'report.md').read_text(encoding='utf-8'))
        live = bl.BenchLive(run_dir=run, clock=lambda: end)
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        while any(live.poll().values()):
            pass
        acc.finish()
        val = acc.summary()
        lv = val['sensing']['bk8500_vs_ch1']
        for key in ('n', 'mean_offset_A', 'MAE_A', 'RMSE_A', 'max_abs_A'):
            self.assertAlmostEqual(lv['steady'][key], rb['steady'][key], places=9, msg=key)
            self.assertAlmostEqual(lv['all'][key], rb['all_pairs'][key], places=9, msg=key)
        self.assertEqual(lv['sign_check']['status'], 'CONSISTENT')
        snap = live.snapshot(now=end)
        r = snap['readback']
        self.assertEqual((r['status'], r['bk8500_current_A']['kind']), ('FINISHED', 'measured'))
        self.assertAlmostEqual(r['bk8500_minus_ch1_A']['value'], 0.006)
        self.assertEqual(r['psu_current_A']['kind'], 'not_available')
        hist = live.history('bk8500_minus_ch1_steady_A', 60.0, now=end)
        self.assertEqual(len(hist), rb['steady_pairs'])
        self.assertEqual(len(live.history('bk8500_A', 60.0, now=end)), 60)
        view = d3.Page3Model.build(snap, val, {'mode': d3.run_mode(snap), 'config': live.config})
        inst = {x['label']: x for x in view['instruments']}
        self.assertEqual(inst['BK8500 readback']['text'], '+2.210 A')
        self.assertEqual(inst['BK8500 − CH1 (steady)']['text'], '+6.0 mA (RMSE 6.0)')
        self.assertIn('sign CONSISTENT', view['readback']['note'])

    def test_runs_without_readback_say_so_and_never_show_the_command(self):
        for name, kw, why in (('off', {'readback': False}, 'not enabled'),
                              ('old', {'readback': False, 'rb_cfg': False}, 'not recorded')):
            run = self.root / name
            end = write_run(run, **kw)
            summary = ab.analyze_run(run, self.root / 'out', plots=False)
            self.assertFalse(summary['instrument_readback']['recorded'])
            self.assertIn(why, summary['instrument_readback']['reason'])
            self.assertTrue(any('No BK8500 readback' in x for x in summary['limitations']))
            live = bl.BenchLive(run_dir=run, clock=lambda: end)
            acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
            live.add_listener(acc)
            live.poll()
            snap = live.snapshot(now=end)
            self.assertEqual(snap['readback']['bk8500_current_A']['kind'], 'not_available')
            self.assertIn(why, snap['readback']['bk8500_current_A']['note'])
            self.assertEqual(snap['readback']['status'], 'NOT ENABLED')
            view = d3.Page3Model.build(snap, acc.summary(), {'mode': d3.run_mode(snap), 'config': live.config})
            inst = {x['label']: x for x in view['instruments']}
            self.assertEqual(inst['BK8500 readback']['text'], bl.NOT_AVAILABLE)
            self.assertEqual(inst['BK8500 − CH1 (steady)']['text'], bl.NOT_AVAILABLE)
            self.assertIn('--eload-readback-hz', view['readback']['plot_note'])

    def test_stopped_readback_is_reported(self):
        run = self.root / 'stopped'
        end = write_run(run)
        with open(run / 'control.jsonl', 'a', encoding='utf-8') as fh:
            fh.write(json.dumps({'host_s': end + 0.3, 'event': 'ELOAD_READBACK_DISABLED',
                                 'reason': 'query timed out: a late reply could reach the next e-load command'}) + '\n')
        live = bl.BenchLive(run_dir=run, clock=lambda: end)
        live.poll()
        r = live.snapshot(now=end + 0.4)['readback']
        self.assertEqual(r['status'], 'STOPPED')
        self.assertIn('timed out', r['status_note'])
        self.assertIn('timed out', ab.analyze_run(run, self.root / 'out', plots=False)['instrument_readback']['disabled'])


class TemperatureTests(unittest.TestCase):
    def test_only_valid_sensor_readings(self):
        self.assertTrue(bl.temperature_valid({'temp_C': 24.5, 'rtd_fault': 0}))
        self.assertTrue(bl.temperature_valid({'temp_C': 24.5}))
        for row in ({'temp_C': float('nan')}, {'temp_C': 24.5, 'rtd_fault': 4}, {'temp_C': -247.0},
                    {'temp_C': 150.0}, {'temp_C': None}):
            self.assertFalse(bl.temperature_valid(row), row)

    def test_temperature_history_and_tile(self):
        from test_bench_live import Producer, T0
        with tempfile.TemporaryDirectory() as tmp:
            p = Producer(Path(tmp) / 'run')
            for k, temp in enumerate(('24.50', '24.60', 'nan', '-247.0', '24.70')):
                t_ms, i_eload = p.data(T0 + k * 0.1, -1.0, temp=temp)
                p.cycle(T0 + k * 0.1 + 0.003, t_ms, -1.0, i_eload)
            live = bl.BenchLive(run_dir=p.run, clock=lambda: T0 + 0.45)
            live.poll()
            self.assertEqual([v for _h, v in live.history('temperature_C', 10.0, now=T0 + 0.45)], [24.5, 24.6, 24.7])
            self.assertEqual(live.snapshot(now=T0 + 0.45)['cell']['temperature_C']['value'], 24.7)
            p2 = Producer(Path(tmp) / 'run2')
            t_ms, i_eload = p2.data(T0, -1.0, temp='-247.0')
            p2.cycle(T0 + 0.003, t_ms, -1.0, i_eload)
            live2 = bl.BenchLive(run_dir=p2.run, clock=lambda: T0 + 0.01)
            live2.poll()
            self.assertEqual(live2.snapshot(now=T0 + 0.01)['cell']['temperature_C']['kind'], 'not_available')


@unittest.skipUnless(tk_available(), 'Tk display not available')
class DashboardWidgetTests(unittest.TestCase):
    def test_pages_show_readback_and_temperature(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / 'run'
            end = write_run(run)
            source = d3.build_source(SimpleNamespace(run=run, root=None, from_start=True, refresh_ms=150,
                                                     plot_ms=500, window_s=120.0), threaded=False)
            source.live.clock = lambda: end
            while any(source.live.poll().values()):
                pass
            app = d3.Dashboard3App(source, geometry='1600x900', refresh_ms=150, plot_ms=500, window_s=120.0)
            app.root.withdraw()
            try:
                app.notebook.select(2)
                app.last_plot = 0.0
                view = app.tick()
                page3 = app.pages[2]
                self.assertEqual(page3.inst_rows[1][1].cget('text'), '+2.210 A')
                self.assertIn('+6.0 mA', page3.inst_rows[2][1].cget('text'))
                x, _y = page3.lines['bk8500_minus_ch1_steady_A'].get_data()
                self.assertGreater(len(x), 10)
                self.assertEqual(page3.rb_text.get_text(), '')
                self.assertIn('readback', view['readback']['note'])
                app.notebook.select(0)
                app.last_plot = 0.0
                app.tick()
                page1 = app.pages[0]
                self.assertIn(bl.NOT_AVAILABLE, page1.temp_text.get_text())   # no ESP32 raw.log in this run
                self.assertEqual(len(page1.lines['temperature_C'].get_data()[0]), 0)
            finally:
                app.close()


if __name__ == '__main__':
    unittest.main()
