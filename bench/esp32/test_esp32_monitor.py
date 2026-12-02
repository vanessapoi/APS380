"""Offline tests for the ESP32 listen-only monitor; no serial port is opened."""
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import esp32_monitor as m

HDR = ('HDR,t_ms,state,temp_C,rtd_ohm,rtd_fault,i1_A,i2_A,i3_A,vbus1_V,vbus2_V,vbus3_V,'
       'vest1_V,vest2_V,vest3_V,ina_mask,src')


def data(t_ms, state='OK', temp='25.00', i=('0.5000', '0.3000', '0.2000'), src='HW', mask='3'):
    return (f'DATA,{t_ms},{state},{temp},47.000,0,{i[0]},{i[1]},{i[2]},'
            f'0.000,0.000,0.000,nan,nan,nan,{mask},{src}')


class ParseLineTests(unittest.TestCase):
    def test_header_matches_firmware_default(self):
        kind, columns = m.parse_line(HDR)
        self.assertEqual(kind, 'HDR')
        self.assertEqual(columns, m.BASE_COLUMNS)

    def test_layout_inferred_from_field_count_before_hdr(self):
        _, row16 = m.parse_line(data(500))
        self.assertNotIn('cell_chg_Ah', row16)
        _, row18 = m.parse_line(data(500) + ',0.01070,0.00000')
        self.assertAlmostEqual(row18['cell_chg_Ah'], 0.0107)
        self.assertEqual(m.DEFAULT_COLUMNS, m.AH_COLUMNS)
        with self.assertRaises(m.ParseError):
            m.parse_line(data(500) + ',1')  # 17 fields: unknown layout without HDR

    def test_data_row_types_and_units(self):
        kind, row = m.parse_line(data(1500) + '\r\n')
        self.assertEqual(kind, 'DATA')
        self.assertEqual(row['t_ms'], 1500)
        self.assertEqual(row['state'], 'OK')
        self.assertAlmostEqual(row['i1_A'], 0.5)
        self.assertAlmostEqual(row['temp_C'], 25.0)
        self.assertEqual(row['ina_mask'], 3)
        self.assertEqual(row['src'], 'HW')
        self.assertTrue(math.isnan(row['vest1_V']))

    def test_firmware_nan_is_missing_not_malformed(self):
        _, row = m.parse_line(data(10, state='CRIT', temp='nan', i=('nan', 'nan', 'nan')))
        self.assertTrue(all(math.isnan(row[k]) for k in ('temp_C', 'i1_A', 'i2_A', 'i3_A')))

    def test_infinite_and_garbage_values_are_rejected(self):
        for bad in ('inf', '-inf', '1e999', 'abc', ''):
            with self.subTest(bad=bad), self.assertRaises(m.ParseError):
                m.parse_line(data(10, temp=bad))

    def test_wrong_field_count_state_or_source_rejected(self):
        with self.assertRaises(m.ParseError):
            m.parse_line('DATA,1,OK,25.0')
        with self.assertRaises(m.ParseError):
            m.parse_line(data(1, state='BAD'))
        with self.assertRaises(m.ParseError):
            m.parse_line(data(1, src='REAL'))

    def test_negative_t_ms_rejected(self):
        with self.assertRaises(m.ParseError):
            m.parse_line(data(-5))

    def test_event_with_nan_value(self):
        kind, event = m.parse_line('EVENT,2000,CRIT,INA_NOT_RESPONDING,SET,nan')
        self.assertEqual(kind, 'EVENT')
        self.assertEqual((event['level'], event['code'], event['action']), ('CRIT', 'INA_NOT_RESPONDING', 'SET'))
        self.assertTrue(math.isnan(event['value']))

    def test_malformed_event_rejected(self):
        for line in ('EVENT,1,CRIT,X,SET', 'EVENT,1,BAD,X,SET,1', 'EVENT,1,CRIT,X,MAYBE,1',
                     'EVENT,1,CRIT,bad code,SET,1'):
            with self.subTest(line=line), self.assertRaises(m.ParseError):
                m.parse_line(line)

    def test_info_and_boot_noise(self):
        kind, info = m.parse_line('INFO,300,APS380 battery monitor starting')
        self.assertEqual((kind, info['t_ms']), ('INFO', 300))
        self.assertEqual(m.parse_line('ets Jun  8 2016 00:22:57')[0], 'OTHER')
        self.assertEqual(m.parse_line('rst:0x1 (POWERON_RESET),boot:0x13')[0], 'OTHER')
        self.assertEqual(m.parse_line('\r\n')[0], 'EMPTY')

    def test_header_with_new_column_maps_by_name(self):
        _, columns = m.parse_line(HDR + ',seq')
        _, row = m.parse_line(data(5) + ',42', columns)
        self.assertEqual(row['seq'], '42')
        self.assertAlmostEqual(row['i3_A'], 0.2)

    def test_header_missing_required_column_rejected(self):
        _, columns = m.parse_line(HDR.replace(',temp_C', ''))
        fields = data(5).split(',')
        del fields[3]
        with self.assertRaises(m.ParseError):
            m.parse_line(','.join(fields), columns)


class MonitorStateTests(unittest.TestCase):
    def feed(self, state, lines, start=0.0, step=0.5):
        for k, line in enumerate(lines):
            state.feed(line, start + k * step)

    def test_regular_stream_has_no_gaps(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [HDR] + [data(500 * k) for k in range(1, 11)])
        s = state.summary()
        self.assertTrue(s['header_seen'])
        self.assertEqual(s['line_counts']['DATA'], 10)
        self.assertEqual(s['t_ms_gap_count'], 0)
        self.assertEqual(s['reboots_detected'], 0)
        self.assertAlmostEqual(s['esp32_t_ms_interval']['mean_s'], 0.5)

    def test_default_period_is_ten_hz(self):
        state = m.MonitorState()
        self.assertEqual(state.period_s, 0.1)
        self.feed(state, [data(100 * k) for k in range(1, 21)], step=0.1)
        self.assertEqual(state.summary()['t_ms_gap_count'], 0)
        state.feed(data(2300), 3.0)  # 200 ms missing at 10 Hz
        self.assertEqual(state.summary()['t_ms_gap_count'], 1)

    def test_gap_detected(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [data(500), data(1000), data(2500), data(3000)])
        s = state.summary()
        self.assertEqual(s['t_ms_gap_count'], 1)
        self.assertEqual(s['t_ms_gaps'][0]['interval_s'], 1.5)

    def test_reboot_detected_when_t_ms_restarts(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [data(60000), data(60500), 'INFO,300,APS380 battery monitor starting',
                          HDR, data(800), data(1300)])
        s = state.summary()
        self.assertEqual(s['reboots_detected'], 1)
        self.assertEqual(s['header_changes'], 0)

    def test_header_change_counted(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [HDR, HDR + ',seq'])
        self.assertEqual(state.summary()['header_changes'], 1)

    def test_malformed_lines_counted_not_fatal(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [data(500), 'DATA,garbage', data(1000)])
        s = state.summary()
        self.assertEqual(s['line_counts']['MALFORMED'], 1)
        self.assertEqual(s['line_counts']['DATA'], 2)
        self.assertEqual(len(s['parse_errors']), 1)

    def test_missing_columns_and_state_counts(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [data(500 * k, state='CRIT', i=('nan', 'nan', 'nan')) for k in range(1, 5)])
        s = state.summary()
        self.assertEqual(s['missing_value_counts']['i1_A'], 4)
        self.assertIn('i2_A', s['all_missing_columns'])
        self.assertEqual(s['state_counts']['CRIT'], 4)

    def test_alarm_latch_tracking(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, ['EVENT,1000,WARN,TEMP_HIGH,SET,46.0',
                          'EVENT,1500,CRIT,TEMP_OVER_LIMIT,SET,61.0',
                          'EVENT,2000,WARN,TEMP_HIGH,CLEAR,42.0',
                          'EVENT,2500,CRIT,TEMP_OVER_LIMIT,STILL_ACTIVE,61.0'])
        self.assertEqual(state.summary()['active_alarms_at_end'], {'TEMP_OVER_LIMIT': 'CRIT'})
        state.feed('EVENT,3000,CRIT,TEMP_OVER_LIMIT,RESET,25.0', 2.0)
        self.assertEqual(state.summary()['active_alarms_at_end'], {})
        self.assertEqual(state.summary()['event_codes_seen'], ['TEMP_HIGH', 'TEMP_OVER_LIMIT'])

    def test_sim_rows_are_counted_separately(self):
        state = m.MonitorState(period_s=0.5)
        self.feed(state, [data(500), data(1000, src='SIM'), data(1500, src='SIM')])
        self.assertEqual(state.summary()['source_counts'], {'HW': 1, 'SIM': 2})

    def test_status_line(self):
        state = m.MonitorState(period_s=0.5)
        self.assertIn('waiting for DATA', m.format_status(state, 0.0))
        state.feed(data(500, i=('nan', '0.3000', '0.2000')), 0.0)
        status = m.format_status(state, 1.0)
        self.assertIn('I=[nan,0.3000,0.2000]A', status)

    def test_write_outputs(self):
        state = m.MonitorState(period_s=0.5)
        for k, line in enumerate([HDR, data(500), 'EVENT,600,CRIT,RTD_SENSOR_FAULT,SET,-100.0', data(1000)]):
            state.feed(line, k * 0.5, 'wall')
        with tempfile.TemporaryDirectory() as tmp:
            summary = m.write_outputs(state, Path(tmp), {'port': 'TEST'})
            self.assertEqual(summary['session']['port'], 'TEST')
            on_disk = json.loads((Path(tmp) / 'summary.json').read_text(encoding='utf-8'))
            self.assertEqual(on_disk['line_counts']['DATA'], 2)
            self.assertEqual(len((Path(tmp) / 'data.csv').read_text(encoding='utf-8').splitlines()), 3)
            self.assertIn('RTD_SENSOR_FAULT', (Path(tmp) / 'events.csv').read_text(encoding='utf-8'))


class SafetyGuardTests(unittest.TestCase):
    def parse(self, argv):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            m.parse_args(argv)

    def test_port_required_and_com10_refused(self):
        self.parse([])
        for port in ('COM10', 'com10', ' COM10 ', r'\\.\COM10'):
            with self.subTest(port=port):
                self.parse(['--port', port])

    def test_default_is_listen_only(self):
        args = m.parse_args(['--port', 'COM4'])
        self.assertEqual((args.send, args.send_at_end), ([], []))

    def test_info_commands_allowed(self):
        args = m.parse_args(['--port', 'COM4', '--send', 'hdr', '--send', ' status '])
        self.assertEqual(args.send, ['HDR', 'STATUS'])

    def test_state_commands_need_explicit_flag(self):
        self.parse(['--port', 'COM4', '--send', 'SIM ON'])
        self.parse(['--port', 'COM4', '--send-at-end', 'RESET'])
        args = m.parse_args(['--port', 'COM4', '--allow-state-commands',
                             '--send', 'sim  on', '--send-at-end', 'SIM OFF'])
        self.assertEqual((args.send, args.send_at_end), (['SIM ON'], ['SIM OFF']))

    def test_profile_commands(self):
        self.assertEqual(m.parse_args(['--port', 'COM4', '--send', 'profile']).send, ['PROFILE'])
        self.parse(['--port', 'COM4', '--send', 'PROFILE 10A'])          # changes firmware state
        args = m.parse_args(['--port', 'COM4', '--allow-state-commands', '--send', 'profile 10a'])
        self.assertEqual(args.send, ['PROFILE 10A'])
        self.parse(['--port', 'COM4', '--send', 'PROFILE 6A'])           # 6A (bench build v2): also a state change
        args = m.parse_args(['--port', 'COM4', '--allow-state-commands', '--send', 'profile 6a'])
        self.assertEqual(args.send, ['PROFILE 6A'])
        for command in ('PROFILE 20A', 'PROFILE 10', 'PROFILE10A', 'PROFILE 7A'):
            with self.subTest(command=command):
                self.parse(['--port', 'COM4', '--allow-state-commands', '--send', command])

    def test_unknown_commands_rejected_even_with_flag(self):
        for command in ('SIM I 1 1.3', 'SIM TEMP 55', 'ARM', 'ENABLE', ''):
            with self.subTest(command=command):
                self.parse(['--port', 'COM4', '--allow-state-commands', '--send', command])

    def test_duration_bounds(self):
        for value in ('0', '-1', '3601', 'nan', 'inf'):
            with self.subTest(value=value):
                self.parse(['--port', 'COM4', '--duration', value])

    def test_parse_args_never_opens_serial(self):
        with patch.dict('sys.modules', {'serial': None}):
            args = m.parse_args(['--port', 'COM4'])
        self.assertEqual(args.port, 'COM4')


class FakeLink:
    """Serial stand-in: returns DATA lines; can stop the session or fail after a number of reads."""

    def __init__(self, session_ref, lines_before_stop=None, fail_after=None, on_read=None):
        self.session_ref, self.lines_before_stop, self.fail_after, self.on_read = (
            session_ref, lines_before_stop, fail_after, on_read)
        self.reads, self.is_open, self.written = 0, True, []

    def write(self, data):
        self.written.append(data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def readline(self):
        self.reads += 1
        if self.on_read:
            self.on_read(self.reads)
        if self.fail_after is not None and self.reads > self.fail_after:
            raise OSError('device unplugged')
        if self.lines_before_stop is not None and self.reads >= self.lines_before_stop:
            self.session_ref[0].stop_event.set()
        return (data(100 * self.reads) + '\n').encode('ascii')


class SessionLifetimeTests(unittest.TestCase):
    """C-1: the battery bench session has no time limit; the standalone monitor keeps --duration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1000.0]

    def clock(self):
        return self.now[0]

    def advance_hours(self, reads):
        self.now[0] += 3600.0 if reads % 10 == 0 else 0.1   # every 10th read jumps one hour

    def session(self, until_stopped, duration='60', **link):
        args = m.parse_args(['--port', 'COM11', '--duration', duration, '--send', 'HDR', '--output-dir', self.tmp.name])
        ref = [None]
        fake = FakeLink(ref, on_read=self.advance_hours, **link)
        ref[0] = m.Session(args, link_factory=lambda port: fake, log=lambda msg: None,
                           until_stopped=until_stopped, clock=self.clock)
        return ref[0], fake

    def test_until_stopped_reads_beyond_3600_s_until_stop_event(self):
        session, fake = self.session(True, lines_before_stop=50)
        session.read_loop()
        self.assertGreater(session.elapsed(), 4 * 3600)          # five simulated hours
        self.assertEqual(session.state.counts['DATA'], 50)       # every line was read, none dropped
        self.assertEqual(session.meta['stop_reason'], 'operator_stop')
        self.assertTrue(session.succeeded())
        self.assertIsNone(session.meta['duration_s'])
        self.assertTrue(session.meta['until_stopped'])
        self.assertFalse(fake.is_open)                            # link closed on a normal stop

    def test_until_stopped_ignores_duration_argument(self):
        session, _ = self.session(True, duration='0.5', lines_before_stop=30)
        session.read_loop()
        self.assertEqual(session.state.counts['DATA'], 30)
        self.assertEqual(session.meta['stop_reason'], 'operator_stop')

    def test_until_stopped_still_ends_on_serial_error(self):
        session, fake = self.session(True, fail_after=25)
        session.read_loop()
        self.assertEqual(session.state.counts['DATA'], 25)
        self.assertTrue(session.meta['stop_reason'].startswith('serial_error'))
        self.assertFalse(session.succeeded())
        self.assertFalse(fake.is_open)

    def test_standalone_session_keeps_its_duration(self):
        session, _ = self.session(False, duration='3600', lines_before_stop=500)
        session.read_loop()
        self.assertEqual(session.meta['stop_reason'], 'duration_elapsed')
        self.assertEqual(session.state.counts['DATA'], 10)        # stopped at the first one-hour jump
        self.assertEqual(session.meta['duration_s'], 3600.0)
        self.assertFalse(session.meta['until_stopped'])

    def test_stop_event_ends_promptly_and_writes_outputs(self):
        session, _ = self.session(True, lines_before_stop=3)
        session.read_loop()
        session.finish()
        self.assertTrue((Path(self.tmp.name) / 'raw.log').exists())
        self.assertEqual(session.state.counts['DATA'], 3)


if __name__ == '__main__':
    unittest.main()
