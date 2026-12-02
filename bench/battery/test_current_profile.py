"""Current profiles (5A default, 10A mock-only development), the separate regen ratio and the OCV-RC mock cell."""
import math
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / 'aps380_torcs_starter'))

import battery_bench as b  # noqa: E402
import battery_feedback as bf  # noqa: E402
import power_scaling  # noqa: E402
from cell_scaling import CellParameters, scale_to_cell  # noqa: E402

MOCK_10A = ['--device', 'mock', '--demand', 'torcs', '--current-profile', '10A', '--discharge-max-A', '10',
            '--eload-max-A', '12', '--charge-max-A', '1']


def parse(argv):
    return b.parse_args(argv)


class ProfileLimitTests(unittest.TestCase):
    def test_default_profile_keeps_the_5a_ceilings(self):
        self.assertEqual(b.BenchLimits().profile, '5A')
        b.BenchLimits(discharge_max_A=5, eload_max_A=6, charge_max_A=1).validate()
        for kwargs in ({'discharge_max_A': 5.1}, {'eload_max_A': 6.1}, {'charge_max_A': 1.1}, {'psu_max_A': 1.2}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                b.BenchLimits(**kwargs).validate()

    def test_10a_profile_raises_only_the_discharge_path(self):
        b.BenchLimits(discharge_max_A=10, eload_max_A=12, charge_max_A=1, profile='10A').validate()
        for kwargs in ({'discharge_max_A': 10.1}, {'eload_max_A': 12.1}, {'charge_max_A': 1.1}, {'psu_max_A': 1.2}):
            with self.subTest(**kwargs), self.assertRaises(ValueError):
                b.BenchLimits(profile='10A', **kwargs).validate()
        p = b.CURRENT_PROFILES
        self.assertEqual((p['10A']['charge_max_A'], p['10A']['psu_max_A']), (p['5A']['charge_max_A'], p['5A']['psu_max_A']))

    def test_unknown_profile_is_rejected(self):
        with self.assertRaises(ValueError):
            b.BenchLimits(profile='20A').validate()

    def test_10a_profile_is_refused_in_hardware_mode(self):
        with self.assertRaises(SystemExit):
            parse(['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13',
                   '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator', '--current-profile', '10A'])

    def test_10a_stage_needs_the_10a_profile(self):
        with self.assertRaises(SystemExit):
            parse(['--device', 'mock', '--discharge-max-A', '10', '--eload-max-A', '12'])
        args = parse(MOCK_10A)
        self.assertEqual((args.limits.profile, args.limits.discharge_max_A, args.limits.eload_max_A), ('10A', 10, 12))

    def test_mock_e_load_ceiling_follows_the_profile(self):
        m = b.MockBench(clock=lambda: 1.0)
        with self.assertRaises(ValueError):
            m.set_current(7.0)
        m = b.MockBench(clock=lambda: 1.0, eload_max_A=b.CURRENT_PROFILES['10A']['eload_max_A'])
        m.set_current(11.0)
        with self.assertRaises(ValueError):
            m.set_current(12.5)


class ChargeRatioTests(unittest.TestCase):
    def test_cli_charge_ratio_rules(self):
        base = ['--device', 'mock', '--demand', 'torcs', '--power-ratio', '0.60']     # 5A: no ratio defaults
        self.assertAlmostEqual(parse(base + ['--charge-power-ratio', '0.27']).charge_power_ratio, 0.27)
        self.assertIsNone(parse(base).charge_power_ratio)
        for extra in (['--charge-power-ratio', '0.7'], ['--charge-power-ratio', '0']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                parse(base + extra)
        with self.assertRaises(SystemExit):
            parse(['--device', 'mock', '--demand', 'torcs', '--charge-power-ratio', '0.27'])
        # 10A: 0.65 / 0.27 by default; an explicit ratio wins and keeps the 0.27 regen default
        self.assertEqual((parse(MOCK_10A).power_ratio, parse(MOCK_10A).charge_power_ratio), (0.65, 0.27))
        self.assertEqual(parse(MOCK_10A + ['--power-ratio', '0.60']).charge_power_ratio, 0.27)
        with self.assertRaises(SystemExit):
            parse(MOCK_10A + ['--charge-power-ratio', '0.7'])

    def test_separate_regen_ratio_keeps_the_5a_regen_current(self):
        s5 = power_scaling.summary_for(0.27, 3.65, 3.5, 50000)
        s10 = power_scaling.summary_for(0.60, 3.65, 3.5, 50000, charge_ratio=0.27)
        self.assertAlmostEqual(s10['examples_A']['pack_-51kW'], s5['examples_A']['pack_-51kW'], places=12)
        self.assertAlmostEqual(s5['examples_A']['pack_+220kW'], -4.158, places=3)
        self.assertAlmostEqual(s10['examples_A']['pack_+220kW'], -9.240, places=3)
        self.assertGreater(s10['examples_A']['pack_+220kW'], -10.0)
        self.assertEqual(power_scaling.PROFILE_RATIOS['10A'], (0.65, 0.27))
        self.assertEqual(power_scaling.PROFILE_RATIOS['6A'], (0.39, 0.27))

    def test_symmetric_scaling_is_unchanged_without_a_charge_scale(self):
        cell = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                              discharge_limit_A=5, charge_limit_A=1, experiment_scale=0.27)
        for power in (220e3, 10e3, -51e3, -5e3):
            self.assertAlmostEqual(scale_to_cell(power, cell)['cell_current_unclamped_A'],
                                   -power * 0.27 * 12.775 / 50000 / 3.65, places=12)

    def test_charge_scale_applies_only_to_regeneration(self):
        cell = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                              discharge_limit_A=10, charge_limit_A=1, experiment_scale=0.60,
                              charge_experiment_scale=0.27)
        self.assertAlmostEqual(scale_to_cell(220e3, cell)['cell_current_unclamped_A'], -220e3 * 0.60 * 12.775 / 50000 / 3.65)
        self.assertAlmostEqual(scale_to_cell(-51e3, cell)['cell_current_unclamped_A'], 51e3 * 0.27 * 12.775 / 50000 / 3.65)

    def test_for_ratio_writes_the_charge_scale_into_the_receiver_config(self):
        limits = b.BenchLimits(discharge_max_A=10, eload_max_A=12, charge_max_A=1, profile='10A').validate()
        scaling, current, summary = power_scaling.for_ratio(0.60, limits, charge_ratio=0.27)
        self.assertEqual(scaling['cell']['experiment_scale'], 0.60)
        self.assertEqual(scaling['cell']['charge_experiment_scale'], 0.27)
        self.assertEqual(current.battery_current_min_A, -10)
        self.assertEqual(summary['charge_power_ratio'], 0.27)
        scaling5, _c, _s = power_scaling.for_ratio(0.27, b.BenchLimits(discharge_max_A=5, eload_max_A=6, charge_max_A=1))
        self.assertNotIn('charge_experiment_scale', scaling5['cell'])

    def test_charge_sop_mapping_uses_the_regen_scale(self):
        import json
        import charge_sop
        profile = json.loads(power_scaling.VEHICLE_PROFILE.read_text(encoding='utf-8'))
        sym = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                             discharge_limit_A=5, charge_limit_A=1, experiment_scale=0.27)
        asym = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                              discharge_limit_A=10, charge_limit_A=1, experiment_scale=0.60,
                              charge_experiment_scale=0.27)
        a = charge_sop.regen_vehicle_mapping(0.5, sym, profile)
        c = charge_sop.regen_vehicle_mapping(0.5, asym, profile)
        self.assertAlmostEqual(a['charge_vehicle_fraction'], c['charge_vehicle_fraction'], places=9)
        self.assertAlmostEqual(c['charge_cell_per_pack_scale'], 0.27 * 12.775 / 50000)

    def test_discharge_sop_mapping_uses_the_discharge_scale(self):
        import json
        from cell_sop import vehicle_mapping
        profile = json.loads(power_scaling.VEHICLE_PROFILE.read_text(encoding='utf-8'))
        asym = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                              discharge_limit_A=10, charge_limit_A=1, experiment_scale=0.60,
                              charge_experiment_scale=0.27)
        sym = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                             discharge_limit_A=10, charge_limit_A=1, experiment_scale=0.60)
        row = {'motor_radps': 1000.0, 'throttle': 1.0, 'brake': 0.0, 'speed_mps': 37.0, 'soc': 0.5,
               'motor_power_W': 202000.0}
        self.assertEqual(vehicle_mapping(20.0, asym, profile, row), vehicle_mapping(20.0, sym, profile, row))


class SopConfigTests(unittest.TestCase):
    def test_10a_sop_config_differs_only_in_the_current_ceiling(self):
        p5 = bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG)
        p10 = bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_10A)
        self.assertEqual(p10.maximum_discharge_A, 10.0)
        import dataclasses
        d5, d10 = dataclasses.asdict(p5), dataclasses.asdict(p10)
        d5.pop('maximum_discharge_A'), d10.pop('maximum_discharge_A')
        self.assertEqual(d5, d10)

    def test_the_stage_still_caps_the_sop(self):
        p10 = bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_10A)
        eff, _ = bf.constrain_to_bench(p10, b.BenchLimits(discharge_max_A=5, eload_max_A=6, charge_max_A=1))
        self.assertEqual(eff.maximum_discharge_A, 5)
        eff, _ = bf.constrain_to_bench(p10, b.BenchLimits(discharge_max_A=10, eload_max_A=12, charge_max_A=1,
                                                         profile='10A').validate())
        self.assertEqual(eff.maximum_discharge_A, 10)


class MockCellTests(unittest.TestCase):
    def test_cli_rules(self):
        with self.assertRaises(SystemExit):
            parse(['--device', 'mock', '--mock-cell-model', 'ocv-rc'])     # needs --initial-soc
        self.assertEqual(parse(['--device', 'mock', '--mock-cell-model', 'ocv-rc', '--mock-cell-soc', '0.9']).mock_cell_soc, 0.9)
        with self.assertRaises(SystemExit):
            parse(['--device', 'mock', '--mock-cell-soc', '0.9'])        # needs --mock-cell-model
        with self.assertRaises(SystemExit):
            parse(['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13',
                   '--confirm-psu-1A-vlimit', '--confirm-fuse-and-operator', '--mock-cell-model', 'ocv-rc'])

    def test_voltage_sag_and_soc(self):
        cell = b.MockCell(lambda soc: 3.0 + soc, 0.5)
        v0 = cell.terminal_V(-4.0)
        self.assertAlmostEqual(v0, 3.5 - 4.0 * 0.085)
        for _ in range(600):                   # 60 s at -4 A
            cell.step(-4.0, 0.1)
        soc = 0.5 - 4.0 * 60 / 3600 / 3.5
        self.assertAlmostEqual(cell.soc, soc, places=9)
        expected = 3.0 + soc - 4.0 * 0.085 - 4.0 * 0.05 * (1 - math.exp(-60 / 40))
        self.assertAlmostEqual(cell.terminal_V(-4.0), expected, places=6)

    def test_mock_bench_uses_the_cell_model(self):
        cell = b.MockCell(lambda soc: 3.6, 0.5)
        m = b.MockBench(clock=lambda: 1.0, cell_model=cell, eload_max_A=12)
        m.psu_on = m.cell_connected = m.load_on = True
        m.set_current(11.0)                    # 1 A PSU - 11 A e-load = -10 A cell
        s = m.sample()
        self.assertAlmostEqual(s.i_cell, -10.0)
        self.assertLess(s.v_cell, 3.6 - 10 * 0.085 + 1e-9)


class _Obs:
    def __init__(self, soc, fresh=True):
        self.soc, self.fresh = soc, fresh

    def snapshot(self):
        return {'soc': self.soc, 'age_s': 0.0, 'gaps': 0, 'fresh': self.fresh}


class _Sample:
    def __init__(self, v_cell, i_cell):
        self.v_cell, self.i_cell = v_cell, i_cell


def _cell_and_profile(ratio=0.60, charge_ratio=0.27):
    import json
    profile = json.loads(power_scaling.VEHICLE_PROFILE.read_text(encoding='utf-8'))
    cell = CellParameters(nominal_voltage_V=3.65, capacity_Ah=3.5, equivalent_pack_energy_Wh=50000,
                          discharge_limit_A=10, charge_limit_A=1, experiment_scale=ratio,
                          charge_experiment_scale=charge_ratio)
    return cell, profile


FULL = dict(throttle=1.0, brake=0.0, speed_mps=30.0, soc=0.9, motor_power_W=150000.0, motor_radps=900.0)
REGEN = dict(throttle=0.0, brake=0.3, speed_mps=20.0, soc=0.8, motor_power_W=-30000.0, motor_radps=600.0)
GUARD = {'margin_V': 0.05}


def _policy(soc, basis='terminal', guard=None, sample=None, charge=False, fresh=True):
    import charge_sop
    p10 = bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_10A)
    chg = charge_sop.load_charge_parameters(bf.DEFAULT_CHARGE_SOP_CONFIG) if charge else None
    pol = bf.MeasuredRintPolicy(p10, _Obs(soc, fresh), 1.0, lambda: 'RUNNING', charge_parameters=chg,
                                current_basis=basis, voltage_guard=guard,
                                measurement_source=(lambda: sample) if guard else None)
    pol.configure(*_cell_and_profile())
    return pol


def _full_pedal_current(fraction, cell, profile):
    """Cell current the bench requests at full pedal above base speed for a propulsion fraction."""
    u = profile['unvalidated']
    pack = fraction * profile['published']['motor_max_power_W'] / u['drive_efficiency'] + u['auxiliary_power_W']
    return -scale_to_cell(pack, cell)['cell_current_unclamped_A']


class SopBasisAndGuardTests(unittest.TestCase):
    def test_nominal_basis_requests_the_sop_current(self):
        cell, profile = _cell_and_profile()
        # SOC 0.9: the SOP current (~9.7 A) exceeds the full-power demand (9.24 A) -> no limiting
        _, f_n, d_n = _policy(0.9, 'nominal').evaluate_row(dict(FULL))
        self.assertEqual(f_n, 1.0)
        self.assertLess(_full_pedal_current(1.0, cell, profile), d_n['sop_max_discharge_A'])
        for soc in (0.7, 0.6, 0.4):
            _, f_t, d_t = _policy(soc, 'terminal').evaluate_row(dict(FULL, soc=soc))
            _, f_n, d_n = _policy(soc, 'nominal').evaluate_row(dict(FULL, soc=soc))
            i_sop = d_n['sop_max_discharge_A']
            self.assertEqual(i_sop, d_t['sop_max_discharge_A'])          # the voltage-floor current is unchanged
            self.assertLess(f_n, 1.0)
            self.assertAlmostEqual(_full_pedal_current(f_n, cell, profile), i_sop, delta=1e-6)
            self.assertAlmostEqual(_full_pedal_current(f_t, cell, profile),
                                   i_sop * d_t['sop_terminal_at_max_power_V'] / 3.65, delta=1e-6)

    def test_guard_only_lowers_the_discharge_limit(self):
        model = _policy(0.9).evaluate_row(dict(FULL))[2]['sop_max_discharge_A']
        # 3.20 V at -8 A: 3.20 - (I - 8) * 0.11 = 3.05 -> I = 9.36 A
        d = _policy(0.9, 'nominal', GUARD, _Sample(3.20, -8.0)).evaluate_row(dict(FULL))[2]
        self.assertAlmostEqual(d['sop_measured_guard_A'], 8.0 + 0.15 / 0.11)
        self.assertAlmostEqual(d['sop_max_discharge_A'], min(model, 8.0 + 0.15 / 0.11))
        # sagging cell: 3.10 V at -8 A -> 8.45 A, below the model
        d = _policy(0.9, 'nominal', GUARD, _Sample(3.10, -8.0)).evaluate_row(dict(FULL))[2]
        self.assertAlmostEqual(d['sop_max_discharge_A'], 8.0 + 0.05 / 0.11)
        self.assertEqual(d['sop_reason'], 'MEASURED_VOLTAGE_GUARD')
        # healthy rested cell: the model binds
        d = _policy(0.9, 'nominal', GUARD, _Sample(4.13, 0.0)).evaluate_row(dict(FULL))[2]
        self.assertEqual(d['sop_max_discharge_A'], model)
        # already below the target: the limit falls under the present current
        d = _policy(0.9, 'nominal', GUARD, _Sample(3.02, -9.0)).evaluate_row(dict(FULL))[2]
        self.assertAlmostEqual(d['sop_max_discharge_A'], 9.0 - 0.03 / 0.11)

    def test_guard_limits_regen_near_the_voltage_ceiling(self):
        model = _policy(0.8, charge=True).evaluate_row(dict(REGEN))[2]['charge_sop_max_charge_A']
        d = _policy(0.8, 'nominal', GUARD, _Sample(4.12, 0.5), charge=True).evaluate_row(dict(REGEN))[2]
        self.assertAlmostEqual(d['charge_sop_measured_guard_A'], 0.5 + 0.01 / 0.11)
        self.assertAlmostEqual(d['charge_sop_max_charge_A'], min(model, 0.5 + 0.01 / 0.11))
        d = _policy(0.8, 'nominal', GUARD, _Sample(4.14, 0.0), charge=True).evaluate_row(dict(REGEN))[2]
        self.assertEqual(d['charge_sop_max_charge_A'], 0.0)
        self.assertEqual(d['charge_sop_binding'], 'MEASURED_VOLTAGE_GUARD')

    def test_guard_needs_fresh_measurements(self):
        for pol in (_policy(0.9, 'nominal', GUARD, None), _policy(0.9, 'nominal', GUARD, _Sample(3.0, -9), fresh=False)):
            self.assertNotIn('sop_measured_guard_A', pol.evaluate_row(dict(FULL))[2])
        with self.assertRaises(ValueError):
            bf.MeasuredRintPolicy(bf.load_sop_parameters(), _Obs(0.5), 1.0, lambda: 'RUNNING', voltage_guard=GUARD)
        with self.assertRaises(ValueError):
            bf.MeasuredRintPolicy(bf.load_sop_parameters(), _Obs(0.5), 1.0, lambda: 'RUNNING', current_basis='x')

    def _sustained(self, guard, soc=0.55, seconds=120.0):
        """Closed loop at 10 Hz: full pedal, SOP availability -> cell current -> MockCell (R0 + RC) -> guard."""
        import battery_bench as bb
        ref = bb.load_ocv_reference()[1]
        cell_model = bb.MockCell(ref.voltage, soc)
        cell, profile = _cell_and_profile()
        state = {'sample': _Sample(ref.voltage(soc), 0.0)}
        obs = _Obs(soc)
        pol = bf.MeasuredRintPolicy(bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_10A), obs, 1.0, lambda: 'RUNNING',
                                    current_basis='nominal', voltage_guard=GUARD if guard else None,
                                    measurement_source=lambda: state['sample'])
        pol.configure(cell, profile)
        current, v_min, currents = 0.0, 9.9, []
        for _ in range(int(seconds * 10)):
            obs.soc = cell_model.soc
            _, fraction, _d = pol.evaluate_row(dict(FULL, soc=cell_model.soc))
            target = _full_pedal_current(fraction, cell, profile)
            current += max(-1.0, min(1.0, target - current))          # 10 A/s e-load slew
            cell_model.step(-current, 0.1)
            v = cell_model.terminal_V(-current)
            state['sample'] = _Sample(v, -current)
            v_min = min(v_min, v)
            currents.append(current)
        return v_min, currents

    def test_guard_holds_the_floor_under_sustained_polarisation(self):
        v_off, i_off = self._sustained(guard=False)
        v_on, i_on = self._sustained(guard=True)
        self.assertLess(v_off, 3.0)               # model alone (R 0.11 < mock R0 + RC) sags below the 3.0 V floor
        self.assertGreater(v_on, 3.02)            # guard keeps the cell near V_min + 0.05
        self.assertLess(i_on[-1], i_off[-1])      # by lowering the current as the RC branch charges
        self.assertGreater(max(i_on), 6.0)        # without limiting the initial transient

    def test_default_policy_is_unchanged(self):
        pol = bf.MeasuredRintPolicy(bf.load_sop_parameters(), _Obs(0.3), 1.0, lambda: 'RUNNING')
        pol.configure(*_cell_and_profile(0.27, 0.0))
        d = pol.evaluate_row(dict(FULL, soc=0.3))[2]
        self.assertEqual(d['sop_current_basis'], 'terminal')
        self.assertEqual(d['sop_request_basis_W'], d['sop_max_discharge_W'])
        self.assertNotIn('sop_measured_guard_A', d)

    def test_cli_defaults_per_profile(self):
        fb = ['--propulsion-feedback', '--initial-soc', '0.8']
        a10 = parse(MOCK_10A + fb + ['--power-ratio', '0.6'])
        self.assertEqual((a10.sop_current_basis, a10.sop_voltage_guard, a10.charge_sop), ('nominal', True, True))
        a10off = parse(MOCK_10A + fb + ['--power-ratio', '0.6', '--no-charge-sop', '--no-sop-voltage-guard',
                                        '--sop-current-basis', 'terminal'])
        self.assertEqual((a10off.sop_current_basis, a10off.sop_voltage_guard, bool(a10off.charge_sop)),
                         ('terminal', False, False))
        a5 = parse(['--device', 'mock', '--demand', 'torcs', '--power-ratio', '0.27'] + fb)
        self.assertEqual((a5.sop_current_basis, a5.sop_voltage_guard, bool(a5.charge_sop)), ('terminal', False, False))
        self.assertTrue(parse(['--device', 'mock', '--demand', 'torcs', '--power-ratio', '0.27', '--sop-voltage-guard']
                              + fb).sop_voltage_guard)
        hw = ['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13', '--confirm-psu-1A-vlimit',
              '--confirm-fuse-and-operator', '--demand', 'torcs', '--power-ratio', '0.27'] + fb
        self.assertEqual(parse(hw).sop_current_basis, 'terminal')
        for extra in (['--sop-voltage-guard'], ['--sop-current-basis', 'nominal']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                parse(hw + extra)
        with self.assertRaises(SystemExit):
            parse(['--device', 'mock', '--sop-voltage-guard'])         # needs propulsion feedback


SIX = ['--device', 'mock', '--current-profile', '6A']
SIX_DRIVE = SIX + ['--demand', 'torcs', '--propulsion-feedback', '--unified-soc', '--initial-soc', '0.5']


class SixAmpProfileTests(unittest.TestCase):
    def test_one_flag_selects_the_ev_driving_configuration(self):
        a = parse(SIX_DRIVE)
        self.assertEqual((a.limits.profile, a.limits.discharge_max_A, a.limits.eload_max_A, a.limits.charge_max_A,
                          a.limits.psu_max_A), ('6A', 6.5, 7.5, 1.0, 1.1))
        self.assertEqual((a.power_ratio, a.charge_power_ratio), (0.39, 0.27))
        self.assertEqual((a.sop_current_basis, a.sop_voltage_guard, a.charge_sop), ('nominal', True, True))
        s = power_scaling.summary_for(0.39, 3.65, 3.5, 50000, charge_ratio=0.27)
        self.assertAlmostEqual(s['examples_A']['pack_+220kW'], -6.006, places=3)
        self.assertAlmostEqual(s['examples_A']['pack_-51kW'],
                               power_scaling.summary_for(0.27, 3.65, 3.5, 50000)['examples_A']['pack_-51kW'])

    def test_explicit_values_win_and_ceilings_hold(self):
        a = parse(SIX_DRIVE + ['--power-ratio', '0.35', '--discharge-max-A', '6'])
        self.assertEqual((a.power_ratio, a.charge_power_ratio, a.limits.discharge_max_A), (0.35, 0.27, 6.0))
        for extra in (['--discharge-max-A', '6.6'], ['--eload-max-A', '7.6'], ['--charge-max-A', '1.1']):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                parse(SIX + extra)
        self.assertIsNone(parse(SIX).power_ratio)                   # manual demand: no TORCS scaling

    def test_6a_hardware_needs_its_confirmation(self):
        hw = ['--device', 'hardware', '--esp32-port', 'COM7', '--eload-port', 'COM13', '--confirm-psu-1A-vlimit',
              '--confirm-fuse-and-operator', '--current-profile', '6A']
        with self.assertRaises(SystemExit):
            parse(hw)                                                # no --confirm-6A-hardware
        from unittest import mock
        with mock.patch.object(b, 'TEN_AMP_HARDWARE_ENABLED', True), self.assertRaises(SystemExit):
            parse(hw)                                                # the 10A switch does not unlock 6A
        self.assertEqual(parse(hw + ['--confirm-6A-hardware']).limits.discharge_max_A, 6.5)

    def test_5a_and_10a_defaults_are_unchanged(self):
        a5 = parse(['--device', 'mock'])
        self.assertEqual((a5.limits.profile, a5.limits.discharge_max_A, a5.limits.eload_max_A, a5.limits.charge_max_A,
                          a5.power_ratio), ('5A', 0.5, 2.0, 0.5, None))
        a5t = parse(['--device', 'mock', '--demand', 'torcs'])
        self.assertIsNone(a5t.power_ratio)
        a10 = parse(['--device', 'mock', '--current-profile', '10A', '--demand', 'torcs'])
        self.assertEqual((a10.limits.discharge_max_A, a10.limits.eload_max_A, a10.limits.charge_max_A,
                          a10.power_ratio, a10.charge_power_ratio), (10.0, 12.0, 1.0, 0.65, 0.27))
        self.assertEqual(power_scaling.PROFILE_RATIOS['10A'], b.RATIO_DEFAULTS['10A'])
        self.assertEqual(power_scaling.PROFILE_RATIOS['6A'], b.RATIO_DEFAULTS['6A'])

    def test_sop_config_and_derating_shape(self):
        p6 = bf.load_sop_parameters(bf.DEFAULT_SOP_CONFIG_6A)
        self.assertEqual(p6.maximum_discharge_A, 6.5)
        import dataclasses
        d5, d6 = dataclasses.asdict(bf.load_sop_parameters()), dataclasses.asdict(p6)
        d5.pop('maximum_discharge_A'), d6.pop('maximum_discharge_A')
        self.assertEqual(d5, d6)
        cell, profile = _cell_and_profile(0.39, 0.27)
        pol = bf.MeasuredRintPolicy(p6, _Obs(0.5), 1.0, lambda: 'RUNNING', current_basis='nominal')
        pol.configure(cell, profile)

        def fraction(soc):
            pol.observer.soc = soc
            return pol.evaluate_row(dict(FULL, soc=soc))[1]
        self.assertEqual(fraction(0.80), 1.0)
        self.assertEqual(fraction(0.50), 1.0)
        self.assertEqual(fraction(0.43), 1.0)
        self.assertLess(fraction(0.41), 1.0)                       # onset ~41.8 % (model)
        f = [fraction(z) for z in (0.40, 0.30, 0.20)]
        self.assertTrue(f[0] > f[1] > f[2] > 0.5)                  # progressive derating
        self.assertAlmostEqual(_full_pedal_current(fraction(0.50), cell, profile), 6.006, places=2)


if __name__ == '__main__':
    unittest.main()
