"""Profile v3 brake-pedal regeneration: configuration audit and the AI blending gates."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE.parent/'scripts'))
from run_ev import verify_configuration  # noqa: E402
from run_tesla_ai import brake_blending_checks, brake_blending_model  # noqa: E402

V3 = json.loads((BASE/'profiles/tesla_model3_rwd.json').read_text())
V2 = json.loads((BASE/'profiles/tesla_model3_rwd_v2.json').read_text())


def car_xml(profile, brake_regen=None):
    """Minimal effective car XML with the audited values of a profile, plus the brake system."""
    p, r, u = profile['published'], profile['reference_choices'], profile['unvalidated']
    root = ET.Element('params')

    def section(parent, name):
        return ET.SubElement(parent, 'section', name=name)

    def num(parent, name, val, unit=None):
        attrs = {'name': name, 'val': str(val)}
        if unit:
            attrs['unit'] = unit
        ET.SubElement(parent, 'attnum', attrs)
    num(section(root, 'Car'), 'mass', r['curb_mass_kg']+r['driver_mass_kg']-.001, 'kg')
    num(section(root, 'Rear Differential'), 'ratio', p['reduction_ratio'])
    gears = section(section(root, 'Gearbox'), 'gears')
    num(section(gears, '1'), 'ratio', 1)
    system = section(root, 'Brake System')
    num(system, 'front-rear brake repartition', .6)
    num(system, 'max pressure', 6000, 'kPa')
    for side in ('Right', 'Left'):
        brake = section(root, f'Rear {side} Brake')
        num(brake, 'disk diameter', .335, 'm')
        num(brake, 'piston area', 25, 'cm2')
        num(brake, 'mu', .45)
    ev = section(root, 'Electric Powertrain')
    for name, val in (('max torque Nm', p['motor_max_torque_Nm']), ('max power W', p['motor_max_power_W']),
                      ('nominal voltage V', p['pack_nominal_voltage_V']), ('capacity Wh', u['capacity_Wh']),
                      ('drive efficiency', u['drive_efficiency']), ('regen efficiency', u['regen_efficiency']),
                      ('max regen shaft power W', u['max_regen_shaft_power_W']),
                      ('lift off torque Nm', u['lift_off_torque_Nm']), ('auxiliary power W', u['auxiliary_power_W']),
                      ('neutral pedal', u['neutral_pedal'])):
        num(ev, name, val)
    for name, val in (brake_regen or {}).items():
        num(ev, name, val)
    return ET.ElementTree(root)


V3_KEYS = {'brake regen max torque Nm': 100, 'brake regen soc taper start': .9, 'brake regen soc taper end': .98}
FULL_PEDAL_NM = 6000e3*.4*2*(.335*.5*25e-4*.45)/9      # rear friction at full pedal, at the motor


class ConfigurationAudit(unittest.TestCase):
    def check(self, profile, keys):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'drive.xml'
            car_xml(profile, keys).write(path)
            verify_configuration(path, profile)

    def test_v3_profile_defines_brake_regeneration(self):
        u = V3['unvalidated']
        self.assertTrue(V3['id'].endswith('-v3'))
        self.assertEqual((u['brake_regen_max_torque_Nm'], u['brake_regen_soc_taper_start'],
                          u['brake_regen_soc_taper_end']), (100, .9, .98))
        self.assertTrue(0 < u['brake_regen_soc_taper_start'] < u['brake_regen_soc_taper_end'] <= 1)

    def test_v2_archive_is_the_original_profile(self):
        self.assertTrue(V2['id'].endswith('-v2'))
        self.assertNotIn('brake_regen_max_torque_Nm', V2['unvalidated'])
        rest = copy.deepcopy(V3)
        for key in ('brake_regen_max_torque_Nm', 'brake_regen_soc_taper_start', 'brake_regen_soc_taper_end'):
            rest['unvalidated'].pop(key)
        rest['id'], rest['limitations'] = V2['id'], V2['limitations']
        self.assertEqual(rest, V2, 'v3 differs from v2 only by brake regeneration')

    def test_v3_xml_accepted_and_missing_keys_rejected(self):
        self.check(V3, V3_KEYS)
        with self.assertRaisesRegex(ValueError, 'brake regen max torque Nm'):
            self.check(V3, {})
        with self.assertRaisesRegex(ValueError, 'brake regen soc taper start'):
            self.check(V3, {**V3_KEYS, 'brake regen soc taper start': .8})

    def test_v2_xml_accepted_but_not_with_brake_regeneration(self):
        self.check(V2, {})
        self.check(V2, {'brake regen max torque Nm': 0})
        with self.assertRaisesRegex(ValueError, 'does not define'):
            self.check(V2, V3_KEYS)


def row(brake, torque, speed=5., omega=134.6, soc=.8, throttle=.05):
    return {'brake': brake, 'motor_torque_Nm': torque, 'longitudinal_mps': speed, 'motor_radps': omega,
            'soc': soc, 'throttle': throttle, 'pack_power_W': torque*omega*.85+300, 'interval_s': .02}


class BlendingGates(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.xml = Path(self.folder.name)/'drive.xml'
        car_xml(V3, V3_KEYS).write(self.xml)

    def tearDown(self):
        self.folder.cleanup()

    def test_request_matches_native_conversion(self):
        request = brake_blending_model(self.xml)
        self.assertAlmostEqual(request(1), FULL_PEDAL_NM, places=9)
        self.assertAlmostEqual(request(1), 100.5, delta=.1)
        self.assertAlmostEqual(request(.35), .35*FULL_PEDAL_NM, places=9)

    def test_regen_equal_to_request_passes(self):
        rows = [row(.35, -.35*FULL_PEDAL_NM) for _ in range(20)]
        r = brake_blending_checks(rows, V3, self.xml)
        self.assertLessEqual(r['max_regen_above_rear_request_Nm'], 1e-9)
        self.assertEqual((r['compared_samples'], r['applied_matches_expected_fraction']), (20, 1.))
        self.assertGreater(r['recovered_Wh'], 0)

    def test_regen_above_the_replaced_friction_is_detected(self):
        rows = [row(.35, -.35*FULL_PEDAL_NM-1) for _ in range(20)]
        self.assertGreater(brake_blending_checks(rows, V3, self.xml)['max_regen_above_rear_request_Nm'], .9)

    def test_missing_regeneration_is_detected(self):
        rows = [row(.35, 0.) for _ in range(20)]
        r = brake_blending_checks(rows, V3, self.xml)
        self.assertEqual(r['applied_matches_expected_fraction'], 0.)
        self.assertEqual(r['recovered_Wh'], 0.)

    def test_cap_power_limit_and_exclusions(self):
        # Full pedal: the 100 Nm cap applies; at 1000 rad/s the 60 kW limit (60 Nm) applies.
        r = brake_blending_checks([row(1., -100.), row(1., -60., speed=37.2, omega=1000.)], V3, self.xml)
        self.assertEqual(r['applied_matches_expected_fraction'], 1.)
        # Below 2.5 m/s (hand-over band) or with lift-off active: bounded but not compared.
        rows = [row(.35, -10., speed=1.), row(.35, -50., throttle=0.)]
        r = brake_blending_checks(rows, V3, self.xml)
        self.assertEqual(r['compared_samples'], 0)
        self.assertLessEqual(r['max_regen_above_rear_request_Nm'], 1e-9)

    def test_high_soc_taper_is_part_of_the_expectation(self):
        half = row(.35, -.35*FULL_PEDAL_NM*.375, soc=.95)        # (0.98 - 0.95) / 0.08 = 0.375
        r = brake_blending_checks([half]*12, V3, self.xml)
        self.assertEqual((r['compared_samples'], r['applied_matches_expected_fraction']), (12, 1.))
        self.assertTrue(r['regeneration_expected'])
        full = row(.35, 0., soc=.99)                                 # at or above 98 %: none expected
        r = brake_blending_checks([full]*12, V3, self.xml)
        self.assertEqual(r['applied_matches_expected_fraction'], 1.)
        self.assertFalse(r['regeneration_expected'])
        r = brake_blending_checks([row(.35, -.35*FULL_PEDAL_NM, soc=.99)]*12, V3, self.xml)
        self.assertEqual(r['applied_matches_expected_fraction'], 0., 'regeneration above 98 % SOC is a failure')


if __name__ == '__main__':
    unittest.main()
