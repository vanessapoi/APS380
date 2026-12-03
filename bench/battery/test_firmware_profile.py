"""10A hardware preparation: ESP32 PROFILE 10A handshake (simulated firmware), the ARM gate and the CLI gate."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import battery_bench as b
import firmware_profile as fp
from test_battery_bench import Rig

GOOD = ('PROFILE 10A selected: PSU 2.0 A | warn/crit e-load 12.40/13.20 A, PSU 2.10/2.40 A, '
        'cell discharge 10.40/11.20 A, cell charge 2.10/2.40 A')
FIVE = ('PROFILE 5A selected: PSU 1.0 A | warn/crit e-load 6.20/6.60 A, PSU 1.05/1.20 A, '
        'cell discharge 5.20/5.60 A, cell charge 1.05/1.20 A')
BOOT5 = ('PROFILE 5A active at boot (default; PROFILE 10A selects 10A): PSU 1.0 A | warn/crit e-load 6.20/6.60 A, '
         'PSU 1.05/1.20 A, cell discharge 5.20/5.60 A, cell charge 1.05/1.20 A')
# Bench firmware v2 (APS380FW_bench_v2.ino) printProfile() for PROFILE 6A, and the reply of the build flashed on
# 2026-11-30, which has no 6A row.
SIX = ('PROFILE 6A selected: PSU 1.0 A | warn/crit e-load 7.70/8.10 A, PSU 1.05/1.20 A, '
       'cell discharge 6.70/7.10 A, cell charge 1.05/1.20 A')
SIX_OLD_FIRMWARE = "PROFILE: unknown '6A' (use PROFILE 5A or PROFILE 10A); still 5A"


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def info(message):
    return 'INFO', {'t_ms': 1000, 'message': message}, f'INFO,1000,{message}\n'


class HandshakeTests(unittest.TestCase):
    def check(self, timeout=3.0):
        self.clock = Clock()
        self.changes = []
        c = fp.FirmwareProfileCheck('10A', timeout_s=timeout, clock=self.clock,
                                    on_change=lambda s, r: self.changes.append((s, r)))
        c.start()
        return c

    def test_success(self):
        c = self.check()
        self.assertIn('pending', c.arm_error())
        c.on_line(*info(GOOD))
        self.assertIsNone(c.arm_error())
        self.assertEqual(c.snapshot()['state'], 'VERIFIED')
        self.assertEqual(self.changes[-1][0], 'VERIFIED')
        c.on_line(*info(GOOD.replace('selected', 'active')))       # a later PROFILE query keeps it verified
        self.assertIsNone(c.arm_error())

    def test_timeout(self):
        c = self.check(timeout=3.0)
        self.clock.t += 2.9
        self.assertIn('pending', c.arm_error())
        self.clock.t += 0.2
        self.assertIn('no firmware reply', c.arm_error())
        c.on_line(*info(GOOD))                                       # a late reply cannot undo a failure
        self.assertIsNotNone(c.arm_error())

    def test_malformed_lines_are_not_a_reply(self):
        c = self.check()
        c.on_line('MALFORMED', None, 'PROFILE 10A sel\x00ected garbage\n')
        c.on_line('OTHER', None, 'ets Jun  8 2016 00:22:57\n')
        self.assertIn('pending', c.arm_error())
        self.clock.t += 5
        self.assertIn('FAILED', c.arm_error())

    def test_failure_replies(self):
        cases = {
            'old firmware': "Unknown command 'PROFILE 10A' (use RESET, STATUS, HDR, AH RESET, SIM)",
            'unknown profile': "PROFILE: unknown '10A' (use PROFILE 5A or PROFILE 10A); still 5A",
            'mismatch': FIVE,
            'INA write failed': GOOD.replace('selected', 'selected (INA limit write FAILED)'),
            'limits differ': GOOD.replace('cell discharge 10.40/11.20', 'cell discharge 10.40/12.20'),
            'garbled profile line': 'PROFILE 10A selected: PSU 2.0 A | warn/crit e-load 12.40/13.',
            'status reports 5A': 'PROFILE 5A (PSU 1.0 A; crit e-load 6.6 A, PSU 1.20 A, cell discharge 5.6 A, '
                                 'cell charge 1.20 A)',
        }
        for name, message in cases.items():
            with self.subTest(name):
                c = self.check()
                c.on_line(*info(message))
                problem = c.arm_error()
                self.assertIsNotNone(problem)
                self.assertIn('FAILED', problem)

    def test_link_lost(self):
        c = self.check()
        self.assertIn('link lost', c.arm_error('serial_error: device unplugged'))
        c = self.check()
        c.on_line(*info(GOOD))
        self.assertIn('link lost', c.arm_error('serial_error: device unplugged'))   # also after verification

    def test_reboot_after_verification_blocks_arm(self):
        c = self.check()
        c.on_line('DATA', {'t_ms': 5000}, '')
        c.on_line(*info(GOOD))
        c.on_line('DATA', {'t_ms': 5100}, '')
        self.assertIsNone(c.arm_error())
        c.on_line('DATA', {'t_ms': 100}, '')                       # ESP32 restarted (back in 5A)
        self.assertIn('rebooted', c.arm_error())
        c = self.check()
        c.on_line(*info(GOOD))
        c.on_line(*info(BOOT5))
        self.assertIn('rebooted', c.arm_error())

    def test_unknown_profile_has_no_handshake(self):
        with self.assertRaises(ValueError):
            fp.FirmwareProfileCheck('5A')


class FirmwareLink:
    """Simulated ESP32 serial link: DATA every read; answers PROFILE with `reply` (None = never answers)."""

    def __init__(self, reply=GOOD, fail_after=None):
        self.reply, self.fail_after = reply, fail_after
        self.pending, self.written, self.reads, self.is_open = [], [], 0, True

    def write(self, payload):
        self.written.append(payload.decode('ascii'))
        if payload.strip().upper().startswith(b'PROFILE') and self.reply is not None:
            self.pending.append(f'INFO,{100 * (self.reads + 1)},{self.reply}\n')
        return len(payload)

    def flush(self):
        pass

    def close(self):
        self.is_open = False

    def readline(self):
        self.reads += 1
        time.sleep(0.002)
        if self.fail_after is not None and self.reads > self.fail_after:
            raise OSError('device unplugged')
        if self.pending:
            return self.pending.pop(0).encode('ascii')
        return (f'DATA,{100 * self.reads},OK,25.00,47.000,0,0.5000,0.3000,0.2000,0.000,0.000,0.000,nan,nan,nan,3,HW'
                '\n').encode('ascii')


class SessionHandshakeTests(unittest.TestCase):
    """The bench's ESP32 session sends PROFILE 10A and the reader thread feeds the check."""

    def run_session(self, link, wait_s=0.3, timeout=0.2):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        check = fp.FirmwareProfileCheck('10A', timeout_s=timeout)
        session = b.esp32_session('COM98', Path(tmp.name), link_factory=lambda port: link, log=lambda msg: None,
                                  send=(check.command,))
        check.start()
        thread = threading.Thread(target=session.read_loop, kwargs={'on_line': check.on_line}, daemon=True)
        thread.start()
        time.sleep(wait_s)
        result = check.arm_error(session.meta['stop_reason'])
        session.stop_event.set()
        thread.join(5)
        return check, result, link

    def test_session_sends_the_command_and_verifies(self):
        check, result, link = self.run_session(FirmwareLink())
        self.assertIn('PROFILE 10A\n', link.written)
        self.assertIn('HDR\n', link.written)
        self.assertIsNone(result)
        self.assertEqual(check.snapshot()['state'], 'VERIFIED')

    def test_session_without_reply_times_out(self):
        _check, result, _link = self.run_session(FirmwareLink(reply=None))
        self.assertIn('no firmware reply', result)

    def test_session_with_old_firmware_fails(self):
        _check, result, _link = self.run_session(FirmwareLink(reply="Unknown command 'PROFILE 10A' (use RESET)"))
        self.assertIn('does not support', result)

    def test_session_disconnect_fails(self):
        _check, result, _link = self.run_session(FirmwareLink(reply=None, fail_after=3))
        self.assertIn('link lost', result)

    def test_5a_session_sends_only_hdr(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        session = b.esp32_session('COM98', Path(tmp.name), link_factory=lambda port: None, log=lambda msg: None)
        self.assertEqual(session.args.send, ['HDR'])


class ArmGateTests(unittest.TestCase):
    def test_arm_blocked_until_the_firmware_is_verified(self):
        rig = Rig()
        rig.bench.psu_on = True
        rig.tick()
        clock = Clock()
        check = fp.FirmwareProfileCheck('10A', clock=clock)
        check.start()
        rig.ctrl.arm_guard = lambda: check.arm_error(None)
        msg = rig.ctrl.arm()
        self.assertIn('Rejected: firmware profile check pending', msg)
        self.assertEqual((rig.ctrl.state, rig.bench.commands), ('DISARMED', []))       # the e-load was not touched
        self.assertEqual(rig.ctrl.events[-1]['event'], 'ARM_REJECTED')
        check.on_line(*info(FIVE))
        self.assertIn('profile mismatch', rig.ctrl.arm())
        self.assertEqual(rig.ctrl.state, 'DISARMED')

    def test_arm_proceeds_after_verification(self):
        rig = Rig()
        rig.bench.psu_on = True
        rig.tick()
        check = fp.FirmwareProfileCheck('10A', clock=Clock())
        check.start()
        check.on_line(*info(GOOD))
        rig.ctrl.arm_guard = lambda: check.arm_error(None)
        self.assertIn('connect the cell', rig.ctrl.arm())
        self.assertEqual(rig.ctrl.state, 'STARTING')

    def test_default_controller_has_no_guard(self):
        rig = Rig()
        self.assertIsNone(rig.ctrl.arm_guard)
        rig.bench.psu_on = True
        rig.tick()
        self.assertIn('connect the cell', rig.ctrl.arm())


HW = ['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13', '--confirm-psu-1A-vlimit',
      '--confirm-fuse-and-operator']
TEN = ['--current-profile', '10A', '--discharge-max-A', '10', '--eload-max-A', '12', '--charge-max-A', '1']
FEEDBACK = ['--demand', 'torcs', '--power-ratio', '0.65', '--charge-power-ratio', '0.27', '--propulsion-feedback',
            '--initial-soc', '0.9']


class HardwareGateTests(unittest.TestCase):
    def test_10a_hardware_switch(self):
        self.assertTrue(b.TEN_AMP_HARDWARE_ENABLED)                       # enabled 2026-12-02 (TA approval)
        with self.assertRaises(SystemExit):
            b.parse_args(HW + TEN)                                         # still needs --confirm-10A-hardware
        with mock.patch.object(b, 'TEN_AMP_HARDWARE_ENABLED', False):     # the switch still blocks when off
            for extra in ([], ['--confirm-10A-hardware']):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    b.parse_args(HW + TEN + extra)

    def test_enabled_path_needs_the_operator_confirmation(self):
        with mock.patch.object(b, 'TEN_AMP_HARDWARE_ENABLED', True):
            with self.assertRaises(SystemExit):
                b.parse_args(HW + TEN)
            args = b.parse_args(HW + TEN + FEEDBACK + ['--confirm-10A-hardware'])
            self.assertEqual((args.limits.profile, args.limits.discharge_max_A, args.limits.eload_max_A,
                              args.limits.charge_max_A, args.limits.psu_max_A), ('10A', 10, 12, 1, 1.1))
            self.assertEqual((args.sop_current_basis, args.sop_voltage_guard, args.charge_sop), ('nominal', True, True))
            with self.assertRaises(SystemExit):                     # mock-only options stay mock-only
                b.parse_args(HW + TEN + ['--confirm-10A-hardware', '--mock-cell-model', 'ocv-rc', '--mock-cell-soc', '0.9'])

    def test_confirmation_flag_is_only_for_10a_hardware(self):
        for argv in (HW + ['--confirm-10A-hardware'], ['--device', 'mock', '--confirm-10A-hardware'] + TEN):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                b.parse_args(argv)

    def test_5a_hardware_is_unchanged(self):
        five = HW + ['--demand', 'torcs', '--power-ratio', '0.27', '--propulsion-feedback', '--initial-soc', '0.5',
                     '--discharge-max-A', '5', '--eload-max-A', '6', '--charge-max-A', '1']
        args = b.parse_args(five)
        self.assertEqual((args.limits.profile, args.sop_current_basis, args.sop_voltage_guard, bool(args.charge_sop)),
                         ('5A', 'terminal', False, False))
        for extra in (['--sop-voltage-guard'], ['--sop-current-basis', 'nominal'], ['--charge-sop'],
                      ['--discharge-max-A', '5.5']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                b.parse_args(five + extra)
        with mock.patch.object(b, 'TEN_AMP_HARDWARE_ENABLED', True):          # enabling 10A changes nothing for 5A
            again = b.parse_args(five)
            self.assertEqual((again.sop_current_basis, again.sop_voltage_guard, bool(again.charge_sop)),
                             ('terminal', False, False))
            with self.assertRaises(SystemExit):
                b.parse_args(five + ['--sop-voltage-guard'])


class SixAmpHandshakeTests(unittest.TestCase):
    def check(self):
        self.clock = Clock()
        c = fp.FirmwareProfileCheck('6A', clock=self.clock)
        c.start()
        return c

    def test_v2_firmware_reply_verifies(self):
        c = self.check()
        self.assertEqual(c.command, 'PROFILE 6A')
        c.on_line(*info(SIX))
        self.assertIsNone(c.arm_error())

    def test_flashed_firmware_without_6a_blocks_arm(self):
        c = self.check()
        c.on_line(*info(SIX_OLD_FIRMWARE))
        self.assertIn('rejected', c.arm_error())

    def test_wrong_limits_or_profile_block_arm(self):
        for reply in (SIX.replace('7.10', '7.60'), SIX.replace('6A', '5A', 1), FIVE, GOOD):
            c = self.check()
            c.on_line(*info(reply))
            self.assertIsNotNone(c.arm_error(), reply)

    def test_session_sends_profile_6a(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        link = FirmwareLink(reply=SIX)
        check = fp.FirmwareProfileCheck('6A', timeout_s=0.5)
        session = b.esp32_session('COM98', Path(tmp.name), link_factory=lambda port: link, log=lambda msg: None,
                                  send=(check.command,))
        check.start()
        thread = threading.Thread(target=session.read_loop, kwargs={'on_line': check.on_line}, daemon=True)
        thread.start()
        time.sleep(0.3)
        result = check.arm_error(session.meta['stop_reason'])
        session.stop_event.set()
        thread.join(5)
        self.assertIn('PROFILE 6A' + chr(10), link.written)
        self.assertIsNone(result)


class SixAmpHardwareGateTests(unittest.TestCase):
    SIX6 = ['--current-profile', '6A', '--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.5']

    def test_6a_hardware_needs_the_operator_confirmation(self):
        with self.assertRaises(SystemExit):
            b.parse_args(HW + self.SIX6)
        args = b.parse_args(HW + self.SIX6 + ['--confirm-6A-hardware'])
        self.assertEqual((args.limits.profile, args.limits.discharge_max_A, args.limits.eload_max_A,
                          args.limits.charge_max_A, args.limits.psu_max_A, args.limits.v_min, args.limits.v_max),
                         ('6A', 6.5, 7.5, 1.0, 1.1, 3.0, 4.18))
        self.assertEqual((args.power_ratio, args.charge_power_ratio), (0.39, 0.27))
        self.assertEqual((args.sop_current_basis, args.sop_voltage_guard, args.charge_sop), ('nominal', True, True))
        self.assertIn('6A', b.FIRMWARE_HANDSHAKE_PROFILES)
        for extra in (['--discharge-max-A', '6.6'], ['--eload-max-A', '7.6'], ['--charge-max-A', '1.1']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                b.parse_args(HW + self.SIX6 + ['--confirm-6A-hardware'] + extra)

    def test_6a_confirmation_only_with_6a_hardware(self):
        for argv in (HW + ['--confirm-6A-hardware'], ['--device', 'mock', '--confirm-6A-hardware'] + self.SIX6,
                     HW + TEN + ['--confirm-6A-hardware']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                b.parse_args(argv)

    def test_10a_hardware_needs_confirmation_and_handshake(self):
        with self.assertRaises(SystemExit):
            b.parse_args(HW + TEN + FEEDBACK)
        args = b.parse_args(HW + TEN + FEEDBACK + ['--confirm-10A-hardware'])
        self.assertEqual((args.limits.profile, args.limits.discharge_max_A, args.limits.eload_max_A,
                          args.limits.charge_max_A, args.limits.v_min), ('10A', 10, 12, 1, 3.0))
        self.assertIn('10A', b.FIRMWARE_HANDSHAKE_PROFILES)


if __name__ == '__main__':
    unittest.main()
