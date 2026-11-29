"""Offline tests for measured-SOC propulsion feedback; no ports, no TORCS."""
import json
import unittest

import battery_bench as b
import battery_feedback as f
from cell_scaling import CellParameters

PROFILE = json.loads((f.HERE.parents[1] / 'aps380_torcs_starter' / 'profiles' / 'tesla_model3_rwd.json')
                     .read_text(encoding='utf-8'))
CELL = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                      experiment_scale=0.06)
ROW = dict(throttle=1.0, brake=0.0, speed_mps=20.0, soc=0.8, motor_power_W=100000.0, motor_radps=600.0)


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def sample(t_ms, i_cell, host_s, v=3.6):
    return b.Sample(host_s=host_s, t_ms=t_ms, i_eload=1.0 - i_cell, i_psu=1.0, i_cell=i_cell, v_cell=v,
                    state='OK', src='HW')


class ObserverTests(unittest.TestCase):
    def test_charging_raises_soc_by_coulomb_count(self):
        clock = Clock()
        obs = f.MeasuredSocObserver(3.5, 0.5, clock=clock)
        for k in range(0, 36001):               # 1 A for 3600 s at 10 Hz
            obs.update(sample(100 * k, 1.0, clock.t))
        self.assertAlmostEqual(obs.snapshot()['soc'], 0.5 + 1 / 3.5, places=4)

    def test_discharge_lowers_soc(self):
        obs = f.MeasuredSocObserver(3.5, 0.5)
        for k in range(0, 3601):                # -3.5 A for 360 s
            obs.update(sample(100 * k, -3.5, 0.0))
        self.assertAlmostEqual(obs.snapshot()['soc'], 0.4, places=4)

    def test_gap_and_reboot_not_integrated(self):
        obs = f.MeasuredSocObserver(3.5, 0.5)
        obs.update(sample(1000, -3.5, 0.0))
        obs.update(sample(61000, -3.5, 0.0))     # 60 s unobserved
        obs.update(sample(500, -3.5, 0.0))       # reboot: t_ms restarted
        snap = obs.snapshot()
        self.assertEqual(snap['gaps'], 2)
        self.assertAlmostEqual(snap['soc'], 0.5)

    def test_staleness(self):
        clock = Clock()
        obs = f.MeasuredSocObserver(3.5, 0.5, stale_s=0.5, clock=clock)
        self.assertFalse(obs.snapshot()['fresh'])
        obs.update(sample(100, 0.0, 0.0))
        self.assertTrue(obs.snapshot()['fresh'])
        clock.t = 1.0
        self.assertFalse(obs.snapshot()['fresh'])


class PolicyTests(unittest.TestCase):
    def policy(self, soc, gain=4.5, state='RUNNING'):
        clock = Clock()
        obs = f.MeasuredSocObserver(3.5, soc, clock=clock)
        obs.update(sample(100, 0.0, 0.0))
        holder = {'state': state}
        pol = f.MeasuredRintPolicy(f.load_sop_parameters(), obs, gain, lambda: holder['state'])
        pol.configure(CELL, PROFILE)
        return pol, holder, clock

    def test_full_availability_at_healthy_soc(self):
        pol, _, _ = self.policy(0.6)
        soc, fraction, details = pol.evaluate_row(dict(ROW))
        self.assertAlmostEqual(soc, 0.6)
        self.assertGreater(fraction, 0.95)
        self.assertNotIn('sop_waiting_for_measurement', {k: v for k, v in details.items() if v is True})

    def test_availability_drops_near_reserve_and_zero_below(self):
        near, _, _ = self.policy(0.1205)
        below, _, _ = self.policy(0.115)
        f_near = near.evaluate_row(dict(ROW))[1]
        f_below = below.evaluate_row(dict(ROW))[1]
        self.assertTrue(0 < f_near < 1, f_near)
        self.assertEqual(f_below, 0.0)

    def test_gain_is_applied_to_inverse_mapping(self):
        g1 = self.policy(0.1205, gain=1.0)[0].evaluate_row(dict(ROW))[1]
        g45 = self.policy(0.1205, gain=4.5)[0].evaluate_row(dict(ROW))[1]
        self.assertGreater(g1, g45)  # the same SOP covers less vehicle power at a higher gain

    def test_zero_unless_running(self):
        pol, holder, _ = self.policy(0.6, state='STARTING')
        _, fraction, details = pol.evaluate_row(dict(ROW))
        self.assertEqual(fraction, 0.0)
        self.assertTrue(details['sop_waiting_for_measurement'])   # no PowerFeedback error before first RUN
        holder['state'] = 'RUNNING'
        self.assertGreater(pol.evaluate_row(dict(ROW))[1], 0.9)
        holder['state'] = 'SAFE_HOLD'
        _, fraction, details = pol.evaluate_row(dict(ROW))
        self.assertEqual(fraction, 0.0)
        self.assertFalse(details['sop_waiting_for_measurement'])  # latched: explicit RESET POWER needed
        self.assertFalse(details['sop_model_valid'])

    def test_stale_measurement_zero(self):
        pol, _, clock = self.policy(0.6)
        clock.t = 2.0
        _, fraction, details = pol.evaluate_row(dict(ROW))
        self.assertEqual(fraction, 0.0)
        self.assertIn('ESP32_MEASUREMENT_STALE', details['sop_reason'])

    def test_bench_sop_config_matches_envelope(self):
        p = f.load_sop_parameters()
        self.assertEqual(p.maximum_discharge_A, b.ABS_DISCHARGE_MAX_A)
        self.assertEqual(p.minimum_voltage_V, b.BenchLimits().v_min)


class CliTests(unittest.TestCase):
    def test_feedback_options(self):
        import io
        from contextlib import redirect_stderr
        args = b.parse_args(['--demand', 'torcs', '--propulsion-feedback', '--initial-ocv-V', '3.58'])
        self.assertTrue(args.propulsion_feedback)
        for bad in (['--propulsion-feedback', '--initial-soc', '0.5'],
                    ['--demand', 'torcs', '--propulsion-feedback'],
                    ['--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '1.5'],
                    ['--initial-soc', '0.5']):
            with self.subTest(argv=bad), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                b.parse_args(bad)


if __name__ == '__main__':
    unittest.main()
