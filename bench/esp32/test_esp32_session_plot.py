"""Offline tests for the shared Session and the plot helpers.

A fake link stands in for the serial port; no port, Tk window or matplotlib
figure is opened.
"""
import io
import math
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path

import esp32_monitor as m
import esp32_plot as p

HDR = ('HDR,t_ms,state,temp_C,rtd_ohm,rtd_fault,i1_A,i2_A,i3_A,vbus1_V,vbus2_V,vbus3_V,'
       'vest1_V,vest2_V,vest3_V,ina_mask,src,cell_chg_Ah,cell_dis_Ah')


def data(t_ms, i=('0.0080', '0.7300', '-0.7200'), v='3.552', state='CRIT', ah=('0.00830', '0.00000')):
    return (f'DATA,{t_ms},{state},-100.08,0.000,0,{i[0]},{i[1]},{i[2]},{v},{v},{v},'
            f'nan,nan,nan,3,HW,{ah[0]},{ah[1]}')


class FakeLink:
    def __init__(self, lines, on_read=None):
        self.lines = [(line + '\n').encode('ascii') for line in lines]
        self.written = []
        self.is_open = True
        self.on_read = on_read

    def readline(self):
        if self.on_read:
            self.on_read()
        if self.lines:
            return self.lines.pop(0)
        time.sleep(0.005)
        return b''

    def write(self, data):
        self.written.append(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.is_open = False


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def args(self, *extra):
        return m.parse_args(['--port', 'COM11', '--duration', '0.2', '--output-dir', self.tmp.name, *extra])

    def test_listen_only_sends_nothing_and_saves_outputs(self):
        link = FakeLink([HDR, data(500), 'EVENT,600,WARN,CH3_CELL_CURRENT_HIGH,SET,-0.7200', data(1000)])
        session = m.Session(self.args(), lambda port: link, log=lambda *a: None)
        session.read_loop()
        summary = session.finish()
        self.assertEqual(link.written, [])
        self.assertFalse(link.is_open)
        self.assertEqual(session.meta['stop_reason'], 'duration_elapsed')
        self.assertTrue(session.succeeded())
        self.assertEqual(summary['line_counts']['DATA'], 2)
        self.assertEqual(summary['active_alarms_at_end'], {'CH3_CELL_CURRENT_HIGH': 'WARN'})
        for name in ('raw.log', 'data.csv', 'events.csv', 'summary.json'):
            self.assertTrue((Path(self.tmp.name) / name).exists(), name)

    def test_only_allowed_commands_are_written(self):
        link = FakeLink([data(500)])
        session = m.Session(self.args('--send', 'HDR'), lambda port: link, log=lambda *a: None)
        session.read_loop()
        self.assertEqual(link.written, [b'HDR\n'])

    def test_raw_log_is_written_line_by_line(self):
        raw_path = Path(self.tmp.name) / 'raw.log'
        sizes = []
        link = FakeLink([data(500), data(1000)], on_read=lambda: sizes.append(raw_path.stat().st_size))
        session = m.Session(self.args(), lambda port: link, log=lambda *a: None)
        session.read_loop()
        self.assertGreater(max(sizes), 0)  # data visible on disk before the file is closed

    def test_stop_event_ends_loop(self):
        link = FakeLink([data(500)])
        args = m.parse_args(['--port', 'COM11', '--duration', '30', '--output-dir', self.tmp.name])
        session = m.Session(args, lambda port: link, log=lambda *a: None)
        session.stop_event.set()
        session.read_loop()
        self.assertEqual(session.meta['stop_reason'], 'operator_stop')
        self.assertTrue(session.succeeded())

    def test_open_failure_is_reported_not_raised(self):
        def refuse(port):
            raise OSError('port busy')
        session = m.Session(self.args(), refuse, log=lambda *a: None)
        session.read_loop()
        self.assertTrue(session.meta['stop_reason'].startswith('serial_error'))
        self.assertFalse(session.succeeded())

    def test_monitor_run_with_fake_link(self):
        link = FakeLink([HDR, data(500)])
        with redirect_stderr(io.StringIO()):
            import contextlib
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = m.run(self.args(), link_factory=lambda port: link)
        self.assertEqual(code, 0)
        self.assertIn('Saved raw.log', out.getvalue())


class PlotHelperTests(unittest.TestCase):
    def state_with(self, lines):
        state = m.MonitorState(period_s=0.5)
        for k, line in enumerate(lines):
            state.feed(line, 100.0 + 0.5 * k)
        return state

    def test_series_window_and_values(self):
        state = self.state_with([HDR] + [data(500 * k) for k in range(1, 11)])
        out = p.series(state.rows, start_s=100.0, now_s=5.0, window_s=2.0)
        self.assertEqual(len(out['t']), 5)
        self.assertAlmostEqual(out['i3_A'][0], -0.72)
        self.assertAlmostEqual(out['cell_chg_Ah'][0], 0.0083)

    def test_series_handles_nan_and_missing_columns(self):
        state = self.state_with([data(500, i=('nan', 'nan', 'nan'))])
        out = p.series(state.rows, start_s=100.0, now_s=1.0, window_s=10.0)
        self.assertTrue(math.isnan(out['i1_A'][0]))
        row_without_ah = {'host_s': 100.0, 'i1_A': 0.1}
        out = p.series([row_without_ah], start_s=100.0, now_s=1.0, window_s=10.0)
        self.assertTrue(math.isnan(out['cell_chg_Ah'][0]))

    def test_latest_lines_labels_and_sign_note(self):
        state = self.state_with([HDR, data(500)])
        text = '\n'.join(p.latest_lines(state.latest(), ['ELOAD', 'PSU', 'CELL'], 'discharging'))
        self.assertIn('CELL (CH3)  -0.7200 A', text)
        self.assertIn('+ = discharging', text)
        self.assertIn('0.00830 Ah', text)
        self.assertEqual(p.latest_lines(None, ['A', 'B', 'C'], 'unknown'), ['Waiting for DATA...'])

    def test_counters_and_event_line(self):
        state = self.state_with([data(500), data(2000)])
        self.assertIn('gaps=1', p.counters_text(state, 3.0))
        self.assertIn('STOPPED: duration_elapsed', p.counters_text(state, 3.0, 'duration_elapsed'))
        _, event = m.parse_line('EVENT,600,WARN,CH3_CELL_CURRENT_HIGH,CLEAR,-0.0880')
        self.assertIn('CH3_CELL_CURRENT_HIGH CLEAR (-0.0880)', p.event_line(event))

    def test_plot_args(self):
        args = p.parse_args(['--port', 'COM11', '--cell-positive', 'charging'])
        self.assertEqual(args.names, ['ELOAD', 'PSU', 'CELL'])
        self.assertEqual(args.duration, 600.0)
        self.assertEqual(args.send, [])
        for bad in (['--port', 'COM10'], ['--port', 'COM11', '--window-s', '5'],
                    ['--port', 'COM11', '--channel-names', 'A,B'],
                    ['--port', 'COM11', '--send', 'SIM ON'],
                    ['--port', 'COM11', '--cell-positive', 'maybe']):
            with self.subTest(argv=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                p.parse_args(bad)


if __name__ == '__main__':
    unittest.main()
