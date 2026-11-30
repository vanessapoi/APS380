"""Offline tests for the battery bench controller; no serial port is opened."""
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


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t

    def advance(self, dt=0.5):
        self.t += dt


class RecordingLoad(b.MockBench):
    def __init__(self, clock, **kw):
        super().__init__(clock=clock, **kw)
        self.commands = []

    def set_current(self, amps):
        self.commands.append(('set', amps))
        super().set_current(amps)

    def input(self, on):
        self.commands.append(('input', on))
        super().input(on)


class Rig:
    # Tests step at 0.5 s; these short counts keep the scenarios compact. The 10 Hz
    # defaults are checked separately in LimitTests.test_ten_hz_defaults.
    SHORT = dict(kcl_cycles=3, esp32_stale_s=1.5, neutral_samples=2, psu_off_samples=2,
                 disconnect_probe_samples=2)

    def __init__(self, **limits):
        self.clock = FakeClock()
        self.bench = RecordingLoad(self.clock)
        self.log = []
        self.ctrl = b.BenchController(self.bench, b.BenchLimits(**{**self.SHORT, **limits}),
                                      clock=self.clock, log=self.log.append)

    def tick(self, n=1):
        """One ESP32 sample (safety path) followed by one e-load command (fast path)."""
        for _ in range(n):
            self.clock.advance()
            self.ctrl.step(self.bench.sample())
            self.ctrl.command_tick()

    def armed(self):
        """PSU on with the cell disconnected, then ARM."""
        self.bench.psu_on = True
        self.tick()
        msg = self.ctrl.arm()
        assert self.ctrl.state == 'STARTING', msg
        self.tick()

    def running(self):
        self.armed()
        self.bench.cell_connected = True
        self.ctrl.connected()
        self.tick(4)
        assert self.ctrl.state == 'RUNNING', self.ctrl.state


class LimitTests(unittest.TestCase):
    def test_defaults_valid(self):
        b.BenchLimits().validate()

    def test_absolute_ceilings_enforced(self):
        for kw in ({'eload_max_A': 6.5}, {'charge_max_A': 1.1}, {'discharge_max_A': 5.5},
                   {'v_min': 2.5}, {'v_max': 4.25}, {'psu_max_A': 1.5}, {'eload_max_A': 0.9},
                   {'pre_connect_fraction': 1.0}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                b.BenchLimits(**kw).validate()

    def test_ten_hz_defaults(self):
        lim = b.BenchLimits()
        self.assertEqual((lim.esp32_stale_s, lim.kcl_cycles, lim.neutral_samples, lim.psu_off_samples,
                          lim.disconnect_probe_samples), (0.5, 5, 5, 5, 5))
        with self.assertRaises(ValueError):
            b.BenchLimits(neutral_samples=0).validate()

    def test_plan_maximum_is_allowed(self):
        b.BenchLimits(eload_max_A=6.0, charge_max_A=1.0, discharge_max_A=5.0, v_min=2.8, v_max=4.2).validate()


class PureFunctionTests(unittest.TestCase):
    def test_eload_target_equation_and_saturation(self):
        lim = b.BenchLimits(eload_max_A=1.2)
        setpoint, achievable, sat = b.eload_target(1.0, -0.1, lim)
        self.assertAlmostEqual(setpoint, 1.1)
        self.assertAlmostEqual(achievable, -0.1)
        self.assertFalse(sat)
        setpoint, achievable, sat = b.eload_target(1.0, -0.5, lim)
        self.assertEqual(setpoint, 1.2)
        self.assertAlmostEqual(achievable, -0.2)
        self.assertTrue(sat)
        self.assertEqual(b.eload_target(1.0, 1.5, lim)[0], 0.0)

    def test_idle_point_is_eload_equal_to_psu(self):
        self.assertAlmostEqual(b.eload_target(1.0, 0.0, b.BenchLimits())[0], 1.0)

    def test_slew(self):
        self.assertAlmostEqual(b.slew(1.0, 2.0, 0.5, 0.5), 1.25)
        self.assertAlmostEqual(b.slew(1.0, 0.9, 0.5, 0.5), 0.9)


class StartupTests(unittest.TestCase):
    def test_disarmed_sends_nothing(self):
        rig = Rig()
        rig.bench.psu_on = True
        rig.tick(3)
        self.assertEqual(rig.bench.commands, [])
        self.assertEqual(rig.ctrl.state, 'DISARMED')

    def test_arm_rejected_without_node_voltage(self):
        rig = Rig()
        self.assertIn('no fresh ESP32 sample', rig.ctrl.arm())
        rig.tick()  # PSU off, no cell: 0 V
        self.assertIn('Switch the PSU output ON', rig.ctrl.arm())
        self.assertEqual(rig.ctrl.state, 'DISARMED')
        self.assertEqual(rig.bench.commands, [])

    def test_psu_first_cell_last_sequence(self):
        rig = Rig()
        rig.bench.psu_on = True
        rig.tick()
        self.assertIn('connect the cell', rig.ctrl.arm())
        self.assertEqual(rig.bench.commands[:2], [('set', 0.95), ('input', True)])
        rig.tick(3)  # cell still disconnected: PSU feeds only the e-load
        self.assertEqual(rig.ctrl.state, 'STARTING')
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 0.95)
        s = rig.bench.sample()
        self.assertAlmostEqual(s.i_cell, 0.0)
        self.assertAlmostEqual(s.i_psu, 0.95)
        rig.bench.cell_connected = True  # small +0.05 A charge until balanced
        rig.ctrl.connected()
        rig.tick(4)
        self.assertEqual(rig.ctrl.state, 'RUNNING')
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)
        self.assertAlmostEqual(rig.bench.sample().i_cell, 0.0)

    def test_connected_only_in_starting(self):
        rig = Rig()
        self.assertIn('ignored', rig.ctrl.connected())

    def test_startup_timeout_without_cell(self):
        rig = Rig(startup_timeout_s=5.0)
        rig.armed()
        rig.tick(12)
        self.assertIn('STARTUP_TIMEOUT', rig.ctrl.fault)
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertTrue(rig.bench.load_on)


class RunningTests(unittest.TestCase):
    def test_discharge_and_charge_setpoints_follow_equation_with_slew(self):
        rig = Rig()
        rig.running()
        rig.ctrl.set_cell(-0.4)
        rig.tick()
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.25)  # 0.5 A/s * 0.5 s
        rig.tick(2)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.4)
        self.assertAlmostEqual(rig.bench.sample().i_cell, -0.4)
        rig.ctrl.set_cell(0.3)
        rig.tick(4)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 0.7)
        self.assertAlmostEqual(rig.bench.sample().i_cell, 0.3)
        self.assertEqual(rig.ctrl.state, 'RUNNING')

    def test_set_rejected_before_running_and_outside_limits(self):
        rig = Rig()
        self.assertIn('only accepted in RUNNING', rig.ctrl.set_cell(-0.2))
        rig.armed()
        self.assertIn('only accepted in RUNNING', rig.ctrl.set_cell(-0.2))
        rig.bench.cell_connected = True
        rig.ctrl.connected()
        rig.tick(4)
        self.assertIn('Rejected', rig.ctrl.set_cell(-0.6))
        self.assertIn('Rejected', rig.ctrl.set_cell(0.6))
        self.assertIn('Rejected', rig.ctrl.set_cell(float('nan')))
        self.assertEqual(rig.ctrl.request_A, 0.0)

    def test_saturation_reported(self):
        rig = Rig(eload_max_A=1.2)
        rig.running()
        rig.ctrl.set_cell(-0.5)
        rig.tick(4)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.2)
        last = [e for e in rig.ctrl.events if e['event'] == 'cycle'][-1]
        self.assertTrue(last['saturated'])
        self.assertEqual(rig.ctrl.state, 'RUNNING')


class TorcsDemandTests(unittest.TestCase):
    def rig(self, demand, **limits):
        rig = Rig(slew_A_per_s=5.0, **limits)
        rig.demand = [demand]
        rig.ctrl.demand_fn = lambda: rig.demand[0]
        rig.running()
        return rig

    def test_follows_torcs_demand_fast(self):
        rig = self.rig(0.0)
        rig.demand[0] = -0.3
        rig.tick()   # 5 A/s * 0.5 s allows the full 0.3 A step at once
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.3)
        self.assertAlmostEqual(rig.bench.sample().i_cell, -0.3)
        rig.demand[0] = 0.2
        rig.tick()
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 0.8)

    def test_commands_between_esp32_samples(self):
        rig = self.rig(0.0)
        rig.demand[0] = -0.4
        for _ in range(5):            # 10 Hz commands, no new ESP32 sample in between
            rig.clock.advance(0.1)
            rig.ctrl.command_tick()
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.4)
        cmds = [e for e in rig.ctrl.events if e['event'] == 'cmd']
        self.assertGreaterEqual(len(cmds), 5)

    def test_demand_clamped_to_stage_limits(self):
        rig = self.rig(-3.0)
        rig.tick(2)
        self.assertAlmostEqual(rig.ctrl.request_A, -0.5)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.5)
        self.assertEqual(rig.ctrl.state, 'RUNNING')

    def test_stale_or_missing_demand_goes_to_zero(self):
        rig = self.rig(-0.4)
        rig.tick(2)
        rig.demand[0] = None
        rig.tick()
        self.assertEqual(rig.ctrl.request_A, 0.0)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)

    def test_neutral_hold_and_manual_set_rejected(self):
        rig = self.rig(-0.4)
        self.assertIn('TORCS sets the cell target', rig.ctrl.set_cell(-0.1))
        self.assertIn('hold ON', rig.ctrl.toggle_hold())
        rig.tick(2)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)
        self.assertIn('Following TORCS', rig.ctrl.toggle_hold())
        rig.tick(2)
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.4)

    def test_faults_still_apply_in_torcs_mode(self):
        rig = self.rig(-0.4)
        rig.tick(2)
        rig.bench.overrides['state'] = 'CRIT'
        rig.tick()
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)
        rig.ctrl.command_tick()          # the fast path must not act outside RUNNING
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)


class FaultTests(unittest.TestCase):
    def test_undervoltage_goes_to_safe_hold_not_load_off(self):
        rig = Rig()
        rig.running()
        rig.ctrl.set_cell(-0.4)
        rig.tick(3)
        rig.bench.overrides['vbus3_V'] = 2.95
        rig.tick()
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertIn('CELL_UNDERVOLTAGE', rig.ctrl.fault)
        self.assertTrue(rig.bench.load_on)                  # never switched off with the PSU on
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)    # follows PSU -> cell ~0 A
        self.assertTrue(any('DISCONNECT THE CELL' in m for m in rig.log))

    def test_firmware_crit_and_not_hw_fault(self):
        for override, code in (({'state': 'CRIT'}, 'ESP32_CRIT'), ({'src': 'SIM'}, 'ESP32_NOT_HW')):
            with self.subTest(code=code):
                rig = Rig()
                rig.running()
                rig.bench.overrides.update(override)
                rig.tick()
                self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
                self.assertIn(code, rig.ctrl.fault)

    def test_missing_value_faults(self):
        rig = Rig()
        rig.running()
        rig.bench.overrides['i2_A'] = math.nan
        rig.tick()
        self.assertIn('ESP32_MISSING_VALUE', rig.ctrl.fault)

    def test_stale_stream_faults(self):
        rig = Rig()
        rig.running()
        rig.clock.advance(2.0)
        rig.ctrl.check_stale()
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertIn('ESP32_STALE', rig.ctrl.fault)

    def test_wrong_cell_sign_caught(self):
        """Old firmware (discharge-positive) must not be mistaken for charging-positive."""
        rig = Rig()
        rig.running()
        rig.ctrl.set_cell(-0.4)
        rig.tick(3)
        rig.clock.advance()
        s = rig.bench.sample()
        flipped = b.Sample(s.host_s, s.t_ms, s.i_eload, s.i_psu, -s.i_cell, s.v_cell, s.state, s.src)
        for _ in range(3):
            rig.ctrl.step(flipped)
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertIn('KCL_MISMATCH', rig.ctrl.fault)

    def test_kcl_mismatch_after_consecutive_cycles(self):
        rig = Rig()
        rig.running()
        rig.bench.overrides['i1_A'] = 1.3  # e-load reading disagrees with PSU - cell
        rig.tick(2)
        self.assertEqual(rig.ctrl.state, 'RUNNING')
        rig.tick()
        self.assertIn('KCL_MISMATCH', rig.ctrl.fault)

    def test_eload_dropout_detected(self):
        """Firmware cannot tell a dropout from +1 A; the bench catches it (stage limit / KCL)."""
        rig = Rig()
        rig.running()
        rig.bench.load_on = False  # whole 1 A PSU current goes into the cell
        rig.tick()
        self.assertIn('CELL_CHARGE_OVERCURRENT', rig.ctrl.fault)

    def test_eload_dropout_detected_at_full_charge_stage(self):
        rig = Rig(charge_max_A=1.0)
        rig.running()
        rig.ctrl.set_cell(-0.3)
        rig.tick(4)
        rig.bench.overrides['i1_A'] = 1.3   # e-load reports its setpoint ...
        rig.bench.load_on = False            # ... but sinks nothing: cell +1 A
        rig.tick(3)
        self.assertIn('KCL_MISMATCH', rig.ctrl.fault)


class StopTests(unittest.TestCase):
    def test_stop_disconnect_confirmed_then_off(self):
        rig = Rig()
        rig.running()
        self.assertIn('DISCONNECTED', rig.ctrl.stop())
        rig.tick()
        self.assertTrue(rig.bench.load_on)
        rig.bench.cell_connected = False
        rig.tick()
        self.assertIn('Checking', rig.ctrl.disconnected())
        rig.tick(2)
        self.assertEqual(rig.ctrl.state, 'OFF')
        self.assertFalse(rig.bench.load_on)
        self.assertIsNone(rig.ctrl.fault)

    def test_disconnect_claim_rejected_if_cell_still_connected(self):
        rig = Rig()
        rig.running()
        rig.ctrl.stop()
        rig.tick()
        rig.ctrl.disconnected()      # operator says so, but the cell is still connected
        rig.tick()
        self.assertEqual(rig.ctrl.state, 'SAFE_HOLD')
        self.assertTrue(rig.bench.load_on)
        self.assertTrue(any('Cell still connected' in m for m in rig.log))
        rig.tick()
        self.assertAlmostEqual(rig.ctrl.setpoint_A, 1.0)   # back to neutral

    def test_psu_off_also_ends_safely(self):
        rig = Rig()
        rig.running()
        rig.ctrl.stop()
        rig.tick()
        rig.bench.psu_on = False
        rig.tick(2)
        self.assertEqual(rig.ctrl.state, 'OFF')
        self.assertFalse(rig.bench.load_on)

    def test_disconnected_needs_stop_first(self):
        rig = Rig()
        rig.running()
        self.assertIn('after STOP', rig.ctrl.disconnected())


class CliTests(unittest.TestCase):
    def bad(self, argv):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            b.parse_args(argv)

    def test_mock_default_and_rejects_ports(self):
        self.assertEqual(b.parse_args([]).device, 'mock')
        self.bad(['--esp32-port', 'COM11'])

    def test_hardware_needs_ports_and_confirmations(self):
        self.bad(['--device', 'hardware'])
        self.bad(['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10'])
        self.bad(['--device', 'hardware', '--esp32-port', 'COM10', '--eload-port', 'COM10',
                  '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator'])
        args = b.parse_args(['--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10',
                             '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator'])
        self.assertEqual(args.limits.discharge_max_A, 0.5)

    def test_speed_and_demand_options(self):
        args = b.parse_args(['--demand', 'torcs', '--eload-baud', '38400', '--command-hz', '20', '--demand-gain', '4'])
        self.assertEqual((args.eload_baud, args.command_hz, args.demand_gain), (38400, 20.0, 4.0))
        self.assertEqual(args.limits.slew_A_per_s, 5.0)
        for bad in (['--command-hz', '50'], ['--command-hz', '0.5'], ['--eload-baud', '14400'],
                    ['--demand-gain', '0'], ['--demand-gain', '20'], ['--demand-stale-s', '5']):
            with self.subTest(argv=bad):
                self.bad(bad)

    def test_esp32_session_has_no_time_limit(self):
        """C-1: the bench's ESP32 reader runs until the bench stops it, not for a fixed 3600 s."""
        sys_path = str(Path(b.__file__).resolve().parents[1] / 'esp32')
        self.assertIn(sys_path, __import__('sys').path)
        with tempfile.TemporaryDirectory() as tmp:
            session = b.esp32_session('COM11', Path(tmp) / 'esp32', link_factory=lambda port: None,
                                      log=lambda msg: None)
        self.assertTrue(session.until_stopped)
        self.assertIsNone(session.meta['duration_s'])
        self.assertEqual(session.args.send, ['HDR'])

    def test_stage_limits_capped(self):
        self.bad(['--discharge-max-A', '5.5'])
        self.bad(['--charge-max-A', '1.1'])
        self.bad(['--v-min', '2.5'])
        self.assertEqual(b.parse_args(['--discharge-max-A', '5', '--eload-max-A', '6']).limits.eload_max_A, 6.0)


class BrokenFile:
    """Stands in for a log file whose writes fail (disk full, file locked)."""

    def write(self, _text):
        raise OSError('disk full')

    def flush(self):
        pass

    def close(self):
        pass


def read_jsonl(path):
    with open(path, encoding='utf-8') as fh:
        return [json.loads(line) for line in fh]


class LiveControlLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'control.jsonl'

    def tearDown(self):
        self.tmp.cleanup()

    def test_events_are_on_disk_while_running(self):
        rig = Rig()
        sink = rig.ctrl.event_sink = b.JsonlEventSink(self.path, log=rig.log.append)
        rig.running()
        rig.ctrl.set_cell(-0.25)
        rig.tick(3)
        on_disk = read_jsonl(self.path)          # read before finish(): the file is followed live
        self.assertEqual(on_disk, rig.ctrl.events)
        self.assertEqual(sink.written, len(rig.ctrl.events))
        kinds = {e['event'] for e in on_disk}
        self.assertTrue({'cycle', 'cmd', 'ARMED', 'CELL_CONNECTED', 'RUNNING', 'REQUEST'} <= kinds)
        sink.finish(rig.ctrl.events)

    def test_finish_does_not_duplicate_events(self):
        rig = Rig()
        sink = rig.ctrl.event_sink = b.JsonlEventSink(self.path)
        rig.running()
        rig.ctrl.stop()
        rig.tick(2)
        self.assertEqual(sink.finish(rig.ctrl.events), 'live')
        self.assertEqual(read_jsonl(self.path), rig.ctrl.events)

    def test_write_failure_never_reaches_control_and_is_rewritten_at_exit(self):
        rig = Rig()
        sink = rig.ctrl.event_sink = b.JsonlEventSink(self.path, log=rig.log.append)
        rig.armed()
        sink.fh.close()
        sink.fh = BrokenFile()
        rig.bench.cell_connected = True
        rig.ctrl.connected()
        rig.tick(4)                               # control continues normally
        self.assertEqual(rig.ctrl.state, 'RUNNING')
        self.assertIn('disk full', sink.error)
        self.assertEqual(sum('live control.jsonl write failed' in m for m in rig.log), 1)
        self.assertEqual(sink.finish(rig.ctrl.events), 'rewritten')
        self.assertEqual(read_jsonl(self.path), rig.ctrl.events)

    def test_logging_does_not_change_commands(self):
        def scenario(with_sink):
            rig = Rig()
            if with_sink:
                rig.ctrl.event_sink = b.JsonlEventSink(self.path)
            rig.running()
            rig.ctrl.set_cell(0.25)
            rig.tick(4)
            rig.ctrl.stop()
            rig.tick(3)
            if with_sink:
                rig.ctrl.event_sink.finish(rig.ctrl.events)
            return rig.bench.commands, rig.ctrl.state, rig.ctrl.events

        self.assertEqual(scenario(False), scenario(True))


class ConfigRecordTests(unittest.TestCase):
    def test_config_without_feedback(self):
        args = b.parse_args(['--demand', 'torcs', '--demand-gain', '4.5', '--command-hz', '20'])
        cfg = b.bench_config(args)
        self.assertEqual((cfg['demand_gain'], cfg['demand_stale_s'], cfg['command_hz']), (4.5, 0.5, 20.0))
        self.assertIs(cfg['propulsion_feedback'], False)
        self.assertIsNone(cfg['feedback'])
        self.assertEqual(cfg['control_log']['mode'], 'live_append_flush_per_event')
        self.assertEqual(cfg['limits']['discharge_max_A'], 0.5)
        json.dumps(cfg)  # serializable

    def test_soc_init_from_ocv_is_marked_unqualified(self):
        args = b.parse_args(['--demand', 'torcs', '--propulsion-feedback', '--initial-ocv-V', '3.70'])
        rec = b.soc_init_record(args, 0.386, Path('profiles/eve_35v_ocv_candidate.json'))
        self.assertEqual(rec['method'], 'ocv_lookup_single_voltage')
        self.assertEqual((rec['initial_ocv_V'], rec['initial_soc']), (3.70, 0.386))
        self.assertIn('eve_35v_ocv_candidate.json', rec['ocv_reference'])
        self.assertIs(rec['rest_qualified'], False)
        self.assertIn('no rest time', rec['note'])

    def test_soc_init_operator_asserted(self):
        args = b.parse_args(['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.13'])
        rec = b.soc_init_record(args, 0.13, Path('unused.json'))
        self.assertEqual((rec['method'], rec['initial_soc_argument']), ('operator_asserted_soc', 0.13))
        self.assertNotIn('initial_ocv_V', rec)
        self.assertIs(rec['rest_qualified'], False)


class ShutdownErrorTests(unittest.TestCase):
    def test_error_is_logged_with_traceback(self):
        rig = Rig()
        try:
            raise ValueError("dict contains fields not in fieldnames: 'sop_waiting_for_measurement'")
        except ValueError as exc:
            b.shutdown_error(rig.ctrl, 'TORCS receiver close / telemetry report', exc, log=rig.log.append)
        event = rig.ctrl.events[-1]
        self.assertEqual(event['event'], 'SHUTDOWN_ERROR')
        self.assertEqual(event['stage'], 'TORCS receiver close / telemetry report')
        self.assertIn('sop_waiting_for_measurement', event['error'])
        self.assertIn('Traceback', event['traceback'])
        self.assertTrue(any('telemetry report error' in m for m in rig.log))


class FakeReceiver:
    """Replaces the TORCS receiver in run(); its close() fails like the real report writer did."""

    def begin_shutdown(self):
        pass

    def close(self):
        raise ValueError("dict contains fields not in fieldnames: 'sop_waiting_for_measurement'")


class MockRunOutputTests(unittest.TestCase):
    """End-to-end run() in mock mode (no ports, no TORCS process): output files only."""

    def run_bench(self, argv):
        def operator(_prompt=''):
            time.sleep(0.3)   # let a few mock samples arrive, then quit from DISARMED
            return 'QUIT'

        fake_torcs = lambda args, out, feedback=None: (FakeReceiver(), None, lambda: None)  # noqa: E731
        with mock.patch('builtins.input', operator), mock.patch.object(b, 'start_torcs', fake_torcs), \
                redirect_stdout(io.StringIO()) as console:
            self.assertEqual(b.main(argv + ['--output-dir', self.out]), 0)
        return console.getvalue()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_feedback_run_records_config_and_report_error(self):
        console = self.run_bench(['--demand', 'torcs', '--demand-gain', '4.5', '--propulsion-feedback',
                                  '--initial-ocv-V', '3.70'])
        cfg = json.loads((Path(self.out) / 'config.json').read_text(encoding='utf-8'))
        self.assertIs(cfg['propulsion_feedback'], True)
        self.assertEqual(cfg['demand_gain'], 4.5)
        fb = cfg['feedback']
        self.assertEqual(fb['soc_init']['method'], 'ocv_lookup_single_voltage')
        self.assertAlmostEqual(fb['soc_init']['initial_soc'], 0.386, places=2)
        self.assertIs(fb['soc_init']['rest_qualified'], False)
        self.assertTrue(fb['sop_config'].endswith('rint_sop_bench.json'))
        self.assertEqual(fb['sop_parameters']['minimum_voltage_V'], 3.0)
        self.assertEqual(fb['policy']['demand_gain'], 4.5)
        events = read_jsonl(Path(self.out) / 'control.jsonl')
        errors = [e for e in events if e['event'] == 'SHUTDOWN_ERROR']
        self.assertEqual(len(errors), 1)
        self.assertIn('sop_waiting_for_measurement', errors[0]['error'])
        self.assertIn('telemetry report error', console)
        self.assertIn('Saved control.jsonl', console)

    def test_manual_run_writes_live_log(self):
        self.run_bench([])
        cfg = json.loads((Path(self.out) / 'config.json').read_text(encoding='utf-8'))
        self.assertIs(cfg['propulsion_feedback'], False)
        self.assertIsNone(cfg['feedback'])
        events = read_jsonl(Path(self.out) / 'control.jsonl')
        self.assertTrue(events and all(e['event'] == 'cycle' for e in events))
        self.assertTrue(all(e['state'] == 'DISARMED' for e in events))


if __name__ == '__main__':
    unittest.main()
