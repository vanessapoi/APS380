"""Charge-side SOP (regeneration headroom), its TORCS mapping and packets, and the SOP/bench-limit
alignment (M-4). Offline: no ports, no TORCS process, no hardware."""
import contextlib
import dataclasses
import io
import json
import math
import unittest

import battery_bench as b
import battery_feedback as bf
import power_scaling
from cell_scaling import scale_to_cell
from cell_soc import load_reference
from charge_sop import ChargeEstimator, ChargeParameters, load_charge_parameters, regen_vehicle_mapping
from torcs_live import LiveProcessor
from vehicle_power_limit import PowerFeedback

PROFILE = json.loads(power_scaling.VEHICLE_PROFILE.read_text(encoding='utf-8'))
REF = load_reference()
RINT = bf.load_sop_parameters()
CHARGE = load_charge_parameters(bf.DEFAULT_CHARGE_SOP_CONFIG)
GRID = [k / 100 for k in range(0, 101)]


def parse(*argv):
    with contextlib.redirect_stderr(io.StringIO()):
        return b.parse_args(list(argv))


def receiver_cell(ratio=0.27, charge_max_A=1.0, discharge_max_A=5.0):
    limits = b.BenchLimits(eload_max_A=6.0, charge_max_A=charge_max_A, discharge_max_A=discharge_max_A).validate()
    scaling, current, _ = power_scaling.for_ratio(ratio, limits)
    proc = LiveProcessor(power_scaling.VEHICLE_PROFILE.read_bytes(), scaling, current_config=current)
    return proc.cell, proc.profile


def native_cell_current(fraction, cell, profile):
    """Cell charge request when native regeneration recovers its full capped shaft power (aps380_ev.h)."""
    u = profile['unvalidated']
    shaft = fraction * u['max_regen_shaft_power_W']
    pack_W = -shaft * u['regen_efficiency'] + u['auxiliary_power_W']
    return scale_to_cell(pack_W, cell)['cell_current_unclamped_A']


class ChargeEstimatorTests(unittest.TestCase):
    def setUp(self):
        self.est = ChargeEstimator(CHARGE, RINT, REF)

    def test_config_values(self):
        self.assertEqual((CHARGE.maximum_charge_A, CHARGE.maximum_voltage_V, CHARGE.soc_ceiling_fraction), (1.0, 4.18, 1.0))

    def test_formula_and_binding(self):
        r = RINT.r0_ohm + RINT.r0_margin_ohm
        for soc in GRID:
            e = self.est.estimate(soc, 25.0)
            hi = min(1.0, soc + RINT.soc_margin_fraction)
            iv = max(0.0, (4.18 - REF.voltage(hi) - RINT.ocv_margin_V) / r)
            isoc = max(0.0, 3600 * 3.5 * (1.0 - hi) / RINT.soc_budget_horizon_s)
            self.assertAlmostEqual(e['charge_sop_max_charge_A'], min(1.0, iv, isoc), places=12)
            self.assertAlmostEqual(e['charge_sop_voltage_constraint_A'], iv, places=12)
        self.assertEqual(self.est.estimate(0.5, 25)['charge_sop_binding'], 'CURRENT_LIMIT')
        self.assertEqual(self.est.estimate(0.8, 25)['charge_sop_binding'], 'VOLTAGE_CEILING')
        self.assertEqual(self.est.estimate(0.95, 25)['charge_sop_max_charge_A'], 0.0)

    def test_terminal_voltage_never_exceeds_ceiling(self):
        """At the allowed current the real Rint terminal voltage OCV(z) + I*R0 stays below V_max by at least
        the OCV margin (the guard is applied on top)."""
        for soc in GRID:
            i = self.est.estimate(soc, 25.0)['charge_sop_max_charge_A']
            if i > 0:   # with no allowed current the OCV itself may already be above the ceiling (nothing flows)
                self.assertLessEqual(REF.voltage(soc) + i * RINT.r0_ohm, 4.18 - RINT.ocv_margin_V + 1e-12)
                self.assertLessEqual(self.est.estimate(soc, 25.0)['charge_sop_terminal_V'], 4.18 + 1e-12)

    def test_monotonic_and_onset(self):
        values = [self.est.estimate(s, 25.0)['charge_sop_max_charge_A'] for s in GRID]
        self.assertTrue(all(a >= b_ - 1e-12 for a, b_ in zip(values, values[1:])))
        onset = next(s for s, v in zip(GRID, values) if v < 1.0)
        zero = next(s for s, v in zip(GRID, values) if v == 0.0)
        self.assertTrue(0.70 <= onset <= 0.75, onset)       # limiting starts in the low 70s (4.18 V, 0.11 ohm)
        self.assertTrue(0.85 <= zero <= 0.90, zero)        # no charging left by the high 80s

    def test_unvalidated_and_temperature_range(self):
        e = self.est.estimate(0.5, 40.0)
        self.assertEqual((e['charge_sop_max_charge_A'], e['charge_sop_binding']), (0.0, 'INVALID'))
        self.assertFalse(self.est.estimate(0.5, 25.0)['charge_sop_physically_validated'])
        with self.assertRaises(ValueError):
            ChargeParameters(1.0, 4.18, 1.0, 'validated')
        with self.assertRaises(ValueError):
            ChargeParameters(-1.0, 4.18, 1.0, 'unvalidated_mock_assumptions')
        with self.assertRaises(ValueError):
            self.est.estimate(1.2, 25.0)


class RegenMappingTests(unittest.TestCase):
    def test_inverse_keeps_request_at_or_below_allowed_current(self):
        """Through the real receiver scaling (r = 0.27, 50 kWh): the native capped regeneration requests
        exactly the allowed charge current (quantization only rounds down)."""
        cell, profile = receiver_cell()
        for amps in (0.0, 0.1, 0.37, 0.5, 0.9):
            m = regen_vehicle_mapping(amps, cell, profile)
            if m['charge_unquantized_vehicle_fraction'] < 1.0:
                request = native_cell_current(m['charge_vehicle_fraction'], cell, profile)
                self.assertLessEqual(request, amps + 1e-9)
                self.assertAlmostEqual(request, amps, delta=1e-6)

    def test_full_cap_and_zero(self):
        cell, profile = receiver_cell()
        # 60 kW shaft -> 50.7 kW into the pack -> about 0.958 A: 1 A leaves the full regen cap.
        self.assertEqual(regen_vehicle_mapping(1.0, cell, profile)['charge_vehicle_fraction'], 1.0)
        z = regen_vehicle_mapping(0.0, cell, profile)
        self.assertAlmostEqual(native_cell_current(z['charge_vehicle_fraction'], cell, profile), 0.0, places=6)
        self.assertLess(z['charge_vehicle_fraction'], 0.01)   # only the auxiliary load is regenerated

    def test_gain_path_divides_by_gain(self):
        from cell_scaling import CellParameters
        cell = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                              experiment_scale=0.06, discharge_limit_A=5, charge_limit_A=1)
        _, profile = receiver_cell()
        m = regen_vehicle_mapping(0.4 / 4.5, cell, profile)
        self.assertAlmostEqual(native_cell_current(m['charge_vehicle_fraction'], cell, profile) * 4.5, 0.4, places=5)

    def test_negative_rejected(self):
        cell, profile = receiver_cell()
        with self.assertRaises(ValueError):
            regen_vehicle_mapping(-0.1, cell, profile)


class _Observer:
    def __init__(self, soc=0.8, fresh=True):
        self.soc, self.fresh = soc, fresh

    def snapshot(self):
        return {'soc': self.soc, 'age_s': 0.0, 'gaps': 0, 'fresh': self.fresh}


ROW = dict(throttle=0.0, brake=0.3, speed_mps=20.0, soc=0.8, motor_power_W=-30000.0, motor_radps=600.0)


def policy(state='RUNNING', soc=0.8, fresh=True, charge=True, params=RINT, charge_params=CHARGE):
    pol = bf.MeasuredRintPolicy(params, _Observer(soc, fresh), 1.0, lambda: state,
                                charge_parameters=charge_params if charge else None)
    pol.configure(*receiver_cell())
    return pol


class PolicyTests(unittest.TestCase):
    def test_charge_fields_and_gating(self):
        _, frac, d = policy().evaluate_row(dict(ROW))
        self.assertGreater(d['charge_vehicle_fraction'], 0.0)
        self.assertLess(d['charge_vehicle_fraction'], 1.0)            # SOC 0.8: voltage ceiling binds
        self.assertEqual(d['charge_sop_binding'], 'VOLTAGE_CEILING')
        for state, fresh in (('STARTING', True), ('SAFE_HOLD', True), ('RUNNING', False)):
            _, _, d = policy(state=state, fresh=fresh).evaluate_row(dict(ROW))
            self.assertEqual(d['charge_vehicle_fraction'], 0.0, (state, fresh))

    def test_off_is_unchanged(self):
        on = policy().evaluate_row(dict(ROW))
        off = policy(charge=False).evaluate_row(dict(ROW))
        self.assertEqual(on[1], off[1])                               # discharge fraction unaffected
        self.assertFalse(any(k.startswith('charge_') for k in off[2]))
        for k, v in off[2].items():
            self.assertEqual(on[2][k], v, k)
        self.assertNotIn('charge_sop', policy(charge=False).describe())
        self.assertIn('charge_sop', policy().describe())


class BenchLimitAlignmentTests(unittest.TestCase):
    """M-4: the SOP never assumes more than the run's stage limits."""

    def test_low_current_stage_tightens_discharge(self):
        limits = b.BenchLimits()                                     # defaults: 0.5 A discharge, 3.0 V
        eff, rec = bf.constrain_to_bench(RINT, limits)
        self.assertEqual(eff.maximum_discharge_A, 0.5)
        self.assertEqual(rec['tightened'], ['maximum_discharge_A'])
        self.assertEqual(RINT.maximum_discharge_A, 5.0)              # the configuration itself is unchanged
        eff2, rec2 = bf.constrain_to_bench(RINT, b.BenchLimits(eload_max_A=6, discharge_max_A=5, charge_max_A=1, v_min=3.2))
        self.assertEqual((eff2.maximum_discharge_A, eff2.minimum_voltage_V), (5.0, 3.2))
        self.assertEqual(rec2['tightened'], ['minimum_voltage_V'])

    def test_lab_settings_unchanged(self):
        eff, rec = bf.constrain_to_bench(RINT, b.BenchLimits(eload_max_A=6, discharge_max_A=5, charge_max_A=1))
        self.assertEqual(eff, RINT)
        self.assertEqual(rec['tightened'], [])

    def test_low_current_vehicle_fraction_matches_cell_current(self):
        """With a 0.5 A stage the TORCS availability maps back to about 0.5 A (not the 5 A SOP)."""
        low, _ = bf.constrain_to_bench(RINT, b.BenchLimits())
        cell, profile = receiver_cell(discharge_max_A=0.5)
        full = dict(throttle=1.0, brake=0.0, speed_mps=30.0, soc=0.6, motor_power_W=100000.0, motor_radps=900.0)
        pol = bf.MeasuredRintPolicy(low, _Observer(0.6), 1.0, lambda: 'RUNNING')
        pol.configure(cell, profile)
        _, frac, d = pol.evaluate_row(dict(full))
        motor_W = frac * PROFILE['published']['motor_max_power_W']
        u = PROFILE['unvalidated']
        request = -scale_to_cell(motor_W / u['drive_efficiency'] + u['auxiliary_power_W'], cell)['cell_current_unclamped_A']
        self.assertEqual(d['sop_max_discharge_A'], 0.5)
        # Forward demand uses the 3.65 V nominal voltage, the SOP the terminal voltage (~3.75 V here):
        # the request is within a few percent of the 0.5 A limit and the bench clamps the rest.
        self.assertAlmostEqual(request, 0.5, delta=0.05)
        pol5 = bf.MeasuredRintPolicy(RINT, _Observer(0.6), 1.0, lambda: 'RUNNING')
        pol5.configure(*receiver_cell())
        self.assertGreater(pol5.evaluate_row(dict(full))[1], 5 * frac)

    def test_charge_constrained_by_stage(self):
        eff, rec = bf.constrain_charge_to_bench(CHARGE, b.BenchLimits())       # 0.5 A charge stage, 4.18 V
        self.assertEqual((eff.maximum_charge_A, eff.maximum_voltage_V), (0.5, 4.18))
        self.assertEqual(rec['tightened'], ['maximum_charge_A'])
        eff2, _ = bf.constrain_charge_to_bench(CHARGE, b.BenchLimits(v_max=4.1))
        self.assertEqual(eff2.maximum_voltage_V, 4.1)


class FakeSock:
    def __init__(self):
        self.sent = []

    def sendto(self, data, address):
        self.sent.append(data.decode('ascii'))


class _Fixed:
    label = 'TEST'

    def __init__(self, details):
        self.details = details

    def evaluate_row(self, row):
        return 0.6, 0.7, dict(self.details)


def ack(**extra):
    limit = dict(enabled=True, state='ACTIVE', commanded=0.7, applied=0.7, sequence=0, cell_soc_mode=False,
                 battery_soc=None)
    limit.update(extra)
    return json.dumps({'power_limit': limit})


def handle(fb, payload, sock):
    row = dict(session_id='race-1', target_available=True)
    fb.handle(row, payload, ('127.0.0.1', 1), sock)
    return row


class PacketTests(unittest.TestCase):
    def test_v3_and_v4_packets(self):
        sock = FakeSock()
        fb = PowerFeedback(_Fixed({'charge_vehicle_fraction': 0.25}), clock=lambda: 12.5, send_charge=True)
        row = handle(fb, ack(charge_enabled=True, charge_commanded=0.0, charge_applied=0.0), sock)
        self.assertEqual(sock.sent[-1], 'APS380POWER3 race-1 0 12.500000000 0.700000000 1 0.250000000')
        self.assertEqual((row['vehicle_charge_requested_fraction'], row['vehicle_charge_sent_fraction']), (0.25, 0.25))
        fb2 = PowerFeedback(_Fixed({'charge_vehicle_fraction': 0.25}), clock=lambda: 12.5, send_soc=True, send_charge=True)
        handle(fb2, ack(charge_enabled=True, charge_commanded=0.0, charge_applied=0.0), sock)
        self.assertEqual(sock.sent[-1], 'APS380POWER4 race-1 0 12.500000000 0.700000000 1 0.600000000 0.250000000')

    def test_missing_or_invalid_charge_sends_zero(self):
        for bad in ({}, {'charge_vehicle_fraction': math.nan}, {'charge_vehicle_fraction': 1.5}):
            sock = FakeSock()
            fb = PowerFeedback(_Fixed(bad), clock=lambda: 1.0, send_charge=True)
            handle(fb, ack(charge_enabled=True, charge_commanded=0.0, charge_applied=0.0), sock)
            self.assertTrue(sock.sent[-1].endswith(' 0.000000000'), (bad, sock.sent))

    def test_native_without_charge_limit_is_fatal(self):
        sock = FakeSock()
        fb = PowerFeedback(_Fixed({'charge_vehicle_fraction': 0.5}), clock=lambda: 1.0, send_charge=True)
        row = handle(fb, ack(), sock)
        self.assertEqual(sock.sent, [])
        self.assertTrue(fb.fatal.is_set())
        self.assertEqual(row['vehicle_limit_state'], 'CHARGE_UNAVAILABLE')

    def test_stopping_sends_zero_charge(self):
        sock = FakeSock()
        fb = PowerFeedback(_Fixed({'charge_vehicle_fraction': 0.5}), clock=lambda: 1.0, send_charge=True)
        fb.request_stop()
        handle(fb, ack(charge_enabled=True, charge_commanded=0.5, charge_applied=0.5), sock)
        self.assertTrue(sock.sent[-1].startswith('APS380POWER3 race-1 0 1.000000000 0.000000000 0 0.000000000'))

    def test_off_keeps_v1_v2(self):
        sock = FakeSock()
        handle(PowerFeedback(_Fixed({'charge_vehicle_fraction': 0.5}), clock=lambda: 1.0), ack(), sock)
        self.assertEqual(sock.sent[-1], 'APS380POWER1 race-1 0 1.000000000 0.700000000 1')
        handle(PowerFeedback(_Fixed({}), clock=lambda: 1.0, send_soc=True), ack(), sock)
        self.assertEqual(sock.sent[-1], 'APS380POWER2 race-1 0 1.000000000 0.700000000 1 0.600000000')


class CliTests(unittest.TestCase):
    BASE = ('--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.9', '--power-ratio', '0.27')

    def bad(self, *argv):
        with self.assertRaises(SystemExit):
            parse(*argv)

    def test_mock_only_and_needs_feedback(self):
        self.assertTrue(parse(*self.BASE, '--charge-sop').charge_sop)
        self.bad('--charge-sop')
        self.bad('--charge-sop-config', 'x.json')
        self.bad('--device', 'hardware', '--esp32-port', 'COM11', '--eload-port', 'COM10', '--confirm-psu-1A-vlimit',
                 '--confirm-fuse-and-operator', *self.BASE, '--charge-sop')

    def test_config_flag_and_environment(self):
        args = parse(*self.BASE, '--charge-sop')
        self.assertTrue(b.bench_config(args)['charge_sop'])
        self.assertFalse(b.bench_config(parse(*self.BASE))['charge_sop'])


if __name__ == '__main__':
    unittest.main()
