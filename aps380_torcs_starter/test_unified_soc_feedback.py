"""Unified battery SOC on the Python side: APS380POWER2 packets, the native echo, and the receiver's
energy closure (pack model only). No sockets to TORCS, no hardware."""
import json
import unittest

from torcs_live import LiveProcessor
from vehicle_power_limit import PowerFeedback
from test_torcs_live import CONFIG, PROFILE, accept, packet


class FakeSocket:
    def __init__(self):
        self.sent = []

    def sendto(self, data, address):
        self.sent.append(data.decode('ascii'))


class CellPolicy:
    """Stands in for MeasuredRintPolicy: returns (cell SOC, fraction, details)."""
    label = 'TEST CELL POLICY'

    def __init__(self, soc, fraction=.8):
        self.soc, self.fraction = soc, fraction

    def evaluate_row(self, row):
        return self.soc, self.fraction, {'sop_model_valid': True}


def ack_payload(**extra):
    limit = dict(enabled=True, commanded=.8, applied=.8, state='ACTIVE', sequence=3, **extra)
    return json.dumps({'power_limit': limit})


def row():
    return {'session_id': 'race-1', 'target_available': True, 'soc': .8}


class PowerFeedbackSocTest(unittest.TestCase):
    def test_v1_by_default_and_v2_with_send_soc(self):
        sock = FakeSocket()
        PowerFeedback(CellPolicy(.4321), clock=lambda: 12.5).handle(row(), ack_payload(), None, sock)
        self.assertTrue(sock.sent[-1].startswith('APS380POWER1 race-1 0 12.500000000 0.800000000 1'))
        sock = FakeSocket()
        r = row()
        PowerFeedback(CellPolicy(.4321), clock=lambda: 12.5, send_soc=True).handle(r, ack_payload(), None, sock)
        self.assertEqual(sock.sent[-1], 'APS380POWER2 race-1 0 12.500000000 0.800000000 1 0.432100000')
        self.assertEqual(r['vehicle_limit_soc_sent'], .4321)

    def test_invalid_soc_falls_back_to_v1(self):
        for bad in (float('nan'), -0.01, 1.01, None, True):
            sock = FakeSocket()
            r = row()
            PowerFeedback(CellPolicy(bad), clock=lambda: 1.0, send_soc=True).handle(r, ack_payload(), None, sock)
            self.assertTrue(sock.sent[-1].startswith('APS380POWER1 '), bad)
            self.assertIsNone(r['vehicle_limit_soc_sent'])

    def test_native_echo_is_recorded(self):
        r = row()
        PowerFeedback(CellPolicy(.3), send_soc=True).handle(r, ack_payload(cell_soc_mode=True, battery_soc=.29),
                                                              None, FakeSocket())
        self.assertEqual((r['vehicle_limit_cell_soc_mode'], r['vehicle_limit_battery_soc']), (True, .29))
        r = row()
        PowerFeedback(CellPolicy(.3)).handle(r, ack_payload(), None, FakeSocket())          # older simulator
        self.assertEqual((r['vehicle_limit_cell_soc_mode'], r['vehicle_limit_battery_soc']), (False, None))
        r = row()
        PowerFeedback(CellPolicy(.3)).handle(r, ack_payload(cell_soc_mode=True, battery_soc=None), None, FakeSocket())
        self.assertIsNone(r['vehicle_limit_battery_soc'])                                   # before the first SOC


class ReceiverCellModeTest(unittest.TestCase):
    def test_energy_closure_applies_to_the_pack_model_only(self):
        # A battery energy that jumps (a new cell SOC) breaks the pack-power energy closure.
        jump = dict(pack_energy_Wh=20000, soc=.4)
        model = LiveProcessor(PROFILE, CONFIG, True)
        accept(model, packet(model, .02))
        with self.assertRaises(ValueError):
            accept(model, packet(model, .04, 1, **jump))
        cell = LiveProcessor(PROFILE, CONFIG, True)
        first = packet(cell, .02)
        first['power_limit'] = {'enabled': True, 'cell_soc_mode': True, 'battery_soc': None}
        self.assertEqual(accept(cell, first)['battery_state_source'], 'cell')
        second = packet(cell, .04, 1, **jump)
        second['power_limit'] = {'enabled': True, 'cell_soc_mode': True, 'battery_soc': .4}
        result = accept(cell, second)
        self.assertEqual((result['soc'], result['battery_state_source']), (.4, 'cell'))
        # The other checks remain in cell mode: counters may not reset, soc must equal energy / capacity.
        third = packet(cell, .06, 2, pack_energy_Wh=20000, soc=.4, discharge_Wh=0)
        third['power_limit'] = {'enabled': True, 'cell_soc_mode': True, 'battery_soc': .4}
        with self.assertRaises(ValueError):
            accept(cell, third)
        fourth = packet(cell, .08, 3, pack_energy_Wh=20000, soc=.5)
        fourth['power_limit'] = {'enabled': True, 'cell_soc_mode': True, 'battery_soc': .5}
        with self.assertRaises(ValueError):
            accept(cell, fourth)
        self.assertEqual(accept(model, packet(model, .04, 1))['battery_state_source'], 'pack_model')


if __name__ == '__main__':
    unittest.main()
