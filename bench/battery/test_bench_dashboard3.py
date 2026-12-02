"""Tests for the three-page dashboard (bench_dashboard3.py), the --layout switch, the OCV display rule of the
two-page layout and replay_run.py. Display models are tested without Tk; the Tk app with hidden windows."""
import contextlib
import gc
import io
import json
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import bench_dashboard as bd
import bench_dashboard3 as d3
import bench_live as bl
import bench_validation as bv
import replay_run
from test_bench_dashboard import Clock, digest, memory_bytes, snap_of, tk_available
from test_bench_live import Producer, T0

SOP_PARAMETERS = {'r0_ohm': 0.1, 'minimum_voltage_V': 3.0, 'maximum_discharge_A': 5.0, 'capacity_Ah': 3.5,
                  'soc_reserve_fraction': 0.10, 'soc_budget_horizon_s': 10.0, 'temperature_min_C': 23.0,
                  'temperature_max_C': 27.0, 'ocv_margin_V': 0.05, 'r0_margin_ohm': 0.01, 'soc_margin_fraction': 0.02,
                  'parameter_status': 'unvalidated_mock_assumptions'}


def with_feedback_config(p):
    """The config.json shape of runs since --propulsion-feedback recorded its SOP parameters."""
    cfg = dict(p.config, feedback={'soc_init': p.config['feedback']['soc_init'], 'sop_parameters': SOP_PARAMETERS,
                                   'policy': {'sop_temperature_C': 25.0}})
    cfg['limits'] = dict(cfg['limits'], kcl_tolerance_A=0.1, psu_nominal_A=1.0, v_min=3.0)
    (p.run / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
    return cfg


def reading(value):
    return {'value': value}


class ModeAndLabelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_run_mode_hardware_mock_replay_and_unknown(self):
        hw = Producer(self.root / 'hw')
        end = hw.drive(T0, 1.0)
        self.assertEqual(d3.run_mode(snap_of(hw.run, end))['mode'], 'HARDWARE')
        mk = Producer(self.root / 'mock', device='mock')
        end = mk.drive(T0, 1.0)
        self.assertEqual(d3.run_mode(snap_of(mk.run, end))['text'], 'MOCK BENCH')
        (mk.run / d3.REPLAY_MARKER).write_text(json.dumps({'source_run': '20261125_151302'}), encoding='utf-8')
        mode = d3.run_mode(snap_of(mk.run, end))
        self.assertEqual((mode['mode'], mode['text']), ('REPLAY', 'REPLAY · RECORDED'))
        self.assertIn('20261125_151302', mode['detail'])
        (mk.run / d3.REPLAY_MARKER).write_text('not json', encoding='utf-8')
        self.assertEqual(d3.run_mode(snap_of(mk.run, end))['mode'], 'REPLAY')     # a broken marker still means replay
        self.assertEqual(d3.run_mode({'run': {'folder': None, 'device': None}})['mode'], 'UNKNOWN')

    def test_replay_data_chip_and_recorded_labels(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        live_snap = snap_of(p.run, end)
        hw = {'mode': 'HARDWARE'}
        rp = {'mode': 'REPLAY'}
        self.assertEqual(d3.data_chip(live_snap, hw)['text'], 'LIVE')
        self.assertEqual(d3.data_chip(live_snap, rp)['text'], 'PLAYBACK')          # never LIVE in a replay
        stale = snap_of(p.run, end + 30)
        self.assertEqual(d3.data_chip(stale, rp)['text'], 'PAUSED')
        p.event(end + 0.1, 'SOC_FINAL', soc=0.7)
        self.assertEqual(d3.data_chip(snap_of(p.run, end + 0.2), rp)['text'], 'ENDED')
        self.assertEqual(d3.recorded('MEASURED', rp), 'MEASURED (RECORDED)')
        self.assertEqual(d3.recorded('MOCK', rp), 'MOCK (RECORDED)')
        self.assertEqual(d3.recorded('COMMANDED', rp), 'COMMANDED')
        self.assertEqual(d3.recorded('MEASURED', hw), 'MEASURED')

    def test_direction_words_are_display_only(self):
        pack = {'value': -12.5, 'unit': 'kW', 'kind': 'simulated', 'source': 'torcs_telemetry'}
        before = dict(pack)
        v = d3.directed(pack, True, 0.05, '.1f', 1.0, 'kW', 'LIVE')
        self.assertEqual((v['text'], v['direction']), ('12.5', 'CHARGING'))           # pack + = discharging
        self.assertEqual(pack, before)                                                 # the reading is not changed
        cell = {'value': -2.65, 'unit': 'A', 'kind': 'measured', 'source': 'esp32_raw_log'}
        v = d3.directed(cell, False, 0.02, '.2f', 1.0, 'A', 'LIVE')
        self.assertEqual((v['text'], v['direction']), ('2.65', 'DISCHARGING'))        # cell + = charging
        v = d3.directed({'value': 0.01, 'kind': 'measured'}, False, 0.02, '.2f', 1.0, 'A', 'LIVE')
        self.assertEqual(v['direction'], 'IDLE')
        v = d3.directed({'value': None}, False, 0.02, '.2f', 1.0, 'A', 'LIVE')
        self.assertEqual((v['text'], v['direction']), (bl.NOT_AVAILABLE, ''))


class Page1Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_main_page_values_and_labels(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 2.0, pre_gain=-0.5, gain=2.0)
        snap = snap_of(p.run, end)
        view = d3.Page1Model.build(snap, {'mode': d3.run_mode(snap)})
        t = view['tiles']
        self.assertEqual(t['soc']['title'], 'CELL SOC (CC ESTIMATE)')               # the cell CC-SOC, not the pack
        self.assertEqual((t['soc']['text'], t['soc']['unit']), ('75.0', '%'))
        self.assertEqual(t['soc']['bar'], 0.75)
        self.assertEqual(t['propulsion']['text'], '100')
        self.assertIn('SOP 15.2 W', t['propulsion']['sub'])
        self.assertEqual(t['temperature']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(t['pedals']['throttle']['text'], '50')
        self.assertEqual(view['cards']['cell']['kind'], 'MEASURED')
        self.assertEqual(view['cards']['pack']['kind'], 'SIMULATED · SOC = PACK MODEL')
        self.assertEqual(view['cards']['pack']['direction'], 'DISCHARGING')        # Producer: pack +10 kW
        self.assertEqual(view['cards']['cell']['direction'], 'DISCHARGING')        # cell -1 A
        self.assertEqual(view['cards']['cell']['current']['text'], '1.00')
        self.assertIn('run energy', view['cards']['pack']['energy'])
        self.assertEqual([c['title'] for c in view['chips']], ['ESP32', 'TORCS', 'BENCH', 'PROPULSION', 'METRICS'])
        self.assertEqual(view['alert']['role'], 'none')

    def test_replay_cell_kind_and_alert(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        (p.run / d3.REPLAY_MARKER).write_text('{}', encoding='utf-8')
        snap = snap_of(p.run, end)
        view = d3.Page1Model.build(snap, {'mode': d3.run_mode(snap)})
        self.assertEqual(view['cards']['cell']['kind'], 'MEASURED (RECORDED)')
        self.assertEqual(view['alert']['role'], 'replay')

    def test_alert_takes_the_most_severe_chip(self):
        chips = [bd.status_chip('good', 'ESP32', 'OK'), bd.status_chip('warning', 'TORCS', 'WAITING'),
                 bd.status_chip('critical', 'BENCH', 'RUNNING', 'faults: CELL_UNDERVOLTAGE')]
        alert = d3.alert_of(chips, {'mode': 'REPLAY'})
        self.assertEqual((alert['role'], alert['text']), ('critical', 'BENCH: RUNNING'))   # a warning beats replay
        self.assertEqual(d3.alert_of(chips[:1], {'mode': 'HARDWARE'})['role'], 'none')


def limit_snap(state='ACTIVE', requested=1.0, allowed=6.5, iv=8.0, isoc=300.0, valid=True, reason='CONSTRAINED_RINT_ESTIMATE',
               guard=None, charge=None, cand=None, rtd=None, stale=False, basis='nominal', watts=None):
    def r(v):
        return {'value': v, 'stale': stale}
    c = charge or {}
    return {'sop': {'max_discharge_A': r(allowed), 'voltage_constraint_A': r(iv), 'soc_budget_constraint_A': r(isoc),
                    'model_valid': r(valid), 'reason': r(reason), 'measured_guard_A': r(guard),
                    'current_basis': r(basis), 'max_discharge_W': r(watts),
                    'temperature_candidate': cand,
                    'charge': {'requested_fraction': r(c.get('requested')), 'binding': r(c.get('binding')),
                               'max_charge_A': r(c.get('max_A')), 'applied_fraction': r(c.get('requested'))}},
            'propulsion': {'limiter_state': r(state), 'requested_fraction': r(requested)},
            'cell': {'temperature_C': r(rtd)}}


class SopLimitPanelTests(unittest.TestCase):
    P = {'maximum_discharge_A': 6.5}

    def view(self, **kw):
        return d3.sop_limit_view(limit_snap(**kw), self.P)

    def test_no_limitation(self):
        v = self.view()
        self.assertEqual((v['kind'], v['title']), ('NONE', 'NO LIMITATION'))
        self.assertIn('6.50 A', v['detail'])

    def test_discharge_voltage_model_and_guard(self):
        v = self.view(requested=0.85, allowed=5.1, iv=5.1)
        self.assertEqual(v['kind'], 'DISCHARGE_VOLTAGE')
        self.assertIn('voltage floor (model) 5.10 A', v['detail'])
        v = self.view(requested=0.80, allowed=4.9, iv=5.1, guard=4.9, reason='MEASURED_VOLTAGE_GUARD')
        self.assertEqual(v['kind'], 'DISCHARGE_VOLTAGE')
        self.assertIn('measured-voltage guard', v['detail'])

    def test_current_and_soc_reserve(self):
        self.assertEqual(self.view(requested=0.95, allowed=6.5, iv=8.0)['kind'], 'CURRENT')
        self.assertEqual(self.view(requested=0.5, allowed=2.0, iv=5.0, isoc=2.0)['kind'], 'SOC_RESERVE')

    def test_charge_and_multiple(self):
        chg = {'requested': 0.43, 'binding': 'VOLTAGE_CEILING', 'max_A': 0.41}
        v = self.view(charge=chg)
        self.assertEqual(v['kind'], 'CHARGE')
        self.assertIn('regen capped 43 %', v['detail'])
        v = self.view(requested=0.85, allowed=5.1, iv=5.1, charge=chg)
        self.assertEqual(v['kind'], 'MULTIPLE')
        self.assertEqual([k for k, _ in v['items']], ['DISCHARGE_VOLTAGE', 'CHARGE'])
        self.assertEqual(self.view(charge={'requested': 1.0, 'binding': 'CURRENT_LIMIT'})['kind'], 'NONE')

    def test_unavailable_states(self):
        self.assertEqual(self.view(state=None)['kind'], 'UNAVAILABLE')
        v = self.view(state='FAULT_STALE')
        self.assertEqual(v['kind'], 'UNAVAILABLE')
        self.assertIn('RESET POWER', v['detail'])
        v = self.view(valid=False, reason='BENCH_SAFE_HOLD; propulsion unavailable')
        self.assertEqual(v['kind'], 'UNAVAILABLE')
        self.assertIn('BENCH_SAFE_HOLD', v['detail'])

    def test_temperature_is_monitoring_only_without_the_model(self):
        v = self.view(requested=0.85, allowed=5.1, iv=5.1, rtd=31.3)
        self.assertEqual(v['kind'], 'DISCHARGE_VOLTAGE')               # never 'temperature' from the RTD alone
        self.assertIn('31.3 °C (RTD, uncalibrated): monitoring only, not used by the SOP', v['temperature'])
        self.assertIn('no reading', self.view()['temperature'])

    def test_temperature_limited_only_when_the_model_lowers_the_current(self):
        def cand(k, status='VALID', t=10.0):
            return {'input_C': {'value': t}, 'status': {'value': status}, 'k': {'value': k}}
        v = self.view(requested=0.7, allowed=4.0, iv=4.0, cand=cand(1.4))
        self.assertEqual(v['kind'], 'TEMPERATURE')
        self.assertIn('R(T) ×1.40', v['detail'])
        self.assertIn('MOCK literature candidate', v['temperature'])
        self.assertIn('injected, not measured', v['temperature'])
        warm = self.view(requested=0.9, allowed=5.8, iv=5.8, cand=cand(0.9, t=35.0))
        self.assertEqual(warm['kind'], 'DISCHARGE_VOLTAGE')             # warm cell: R(T) lower, not a derating
        self.assertEqual(self.view(cand=cand(1.4))['kind'], 'NONE')     # model active but nothing reduced
        out = self.view(valid=False, reason='TEMPERATURE_OUTSIDE_LITERATURE_RANGE: ...',
                        cand=cand(None, 'TEMPERATURE_OUTSIDE_LITERATURE_RANGE', 50.0))
        self.assertEqual(out['kind'], 'TEMPERATURE')
        missing = self.view(valid=False, reason='TEMPERATURE_NAN: ...', cand=cand(None, 'TEMPERATURE_NAN'))
        self.assertEqual(missing['kind'], 'UNAVAILABLE')                # a missing reading is not a derating

    def test_stale_values_are_marked(self):
        v = self.view(stale=True)
        self.assertTrue(v['stale'])
        self.assertIn('(last value)', v['detail'])

    def test_soc_axis_is_not_magnified(self):
        low, high = d3.soc_axis_limits([30.2, 30.4])                  # 0.2 %p change: shown on at least 2 %p
        self.assertGreaterEqual(high - low, d3.SOC_MIN_SPAN_PCT)
        self.assertLess(low, 30.2)
        self.assertGreater(high, 30.4)
        low, high = d3.soc_axis_limits([33.0, 30.2])                  # larger change: the data range, padded
        self.assertLess(low, 30.2)
        self.assertGreater(high, 33.0)
        self.assertLess(high - low, 4.0)
        self.assertEqual(d3.soc_axis_limits([0.3, 0.5])[0], 0.0)      # kept within 0-100 %
        self.assertEqual(d3.soc_axis_limits([99.6, 99.9])[1], 100.0)
        self.assertGreaterEqual(d3.soc_axis_limits([99.6, 99.9])[1] - d3.soc_axis_limits([99.6, 99.9])[0], 2.0)

    def test_terminal_basis_reports_sop_power(self):
        # 11/30 R4 (5A, no basis logged): 5.00 A ceiling x 3.03 V predicted = 15.15 W, just below the demand
        v = self.view(requested=0.998, allowed=5.0, iv=5.28, watts=15.15, basis=None)
        self.assertEqual((v['kind'], v['title']), ('POWER', 'SOP POWER LIMITED · MINOR'))
        self.assertIn('15.2 W = 5.00 A × 3.03 V · current ceiling · 99.8 % propulsion', v['detail'])
        self.assertEqual(v['role'], 'neutral')
        v = self.view(requested=0.93, allowed=4.6, iv=4.6, watts=13.8, basis='terminal')
        self.assertEqual((v['kind'], v['title']), ('POWER', 'SOP POWER LIMITED'))
        self.assertIn('× 3.00 V · voltage floor (model) ·', v['detail'])
        self.assertEqual(v['role'], 'warning')
        # nominal basis: the same numbers are a genuine current ceiling
        self.assertEqual(self.view(requested=0.95, allowed=5.0, iv=5.28, watts=15.15)['kind'], 'CURRENT')

    def test_minor_and_strong_reductions(self):
        minor = self.view(requested=0.996, allowed=5.1, iv=5.1)
        self.assertTrue(minor['minor'])
        self.assertIn('MINOR', minor['title'])
        self.assertIn('99.6 % propulsion', minor['detail'])
        strong = self.view(requested=0.70, allowed=4.0, iv=4.0)
        self.assertFalse(strong['minor'])
        self.assertEqual((strong['title'], strong['role']), ('DISCHARGE VOLTAGE LIMITED', 'warning'))

    def test_percent_text_and_banner_agree(self):
        self.assertEqual([d3.propulsion_pct(f) for f in (1.0, 0.9997, 0.998, 0.99, 0.952, 0.85, 0.0)],
                         ['100', '100', '99.8', '99.0', '95.2', '85', '0'])
        chip = bd.status_chip('warning', 'PROPULSION', 'LIMITED BY SOP', '99.8 % available - ...')
        snap = {'propulsion': {'applied_fraction': {'value': 0.998}}}
        minor = d3.minor_propulsion_chip(chip, snap)
        self.assertEqual((minor['role'], minor['text']), ('good', 'MINOR SOP TRIM'))
        self.assertIn('99.8 %', minor['detail'])
        self.assertEqual(d3.alert_of([minor], {'mode': 'HARDWARE'})['role'], 'none')      # no warning banner
        strong = {'propulsion': {'applied_fraction': {'value': 0.85}}}
        strong_chip = d3.minor_propulsion_chip(chip, strong)
        self.assertEqual(strong_chip['role'], 'warning')
        self.assertTrue(strong_chip['detail'].startswith('85 % available'))    # same text as the tile
        other = bd.status_chip('critical', 'PROPULSION', 'BLOCKED BY LIMITER (FAULT_STALE)')
        self.assertIs(d3.minor_propulsion_chip(other, snap), other)

    def test_limit_kind_separates_start_up_and_faults_from_sop(self):
        def row(state='ACTIVE', applied=0.8, requested=0.8, valid=True, **kw):
            return dict(vehicle_limit_state=state, vehicle_limit_applied_fraction=applied,
                        vehicle_limit_requested_fraction=requested, sop_model_valid=valid, **kw)
        kind = d3.propulsion_limit_kind
        self.assertEqual(kind(row()), 'SOP')                                            # genuine derating
        self.assertEqual(kind(row(valid=None)), 'SOP')                                  # older runs: not logged
        self.assertIsNone(kind(row(applied=0.0, requested=0.0, valid=False)))           # bench hold before start
        self.assertIsNone(kind(row(state='WAITING', applied=0.0, requested=None)))
        self.assertIsNone(kind(row(state='OFF', applied=0.0, requested=None)))
        self.assertIsNone(kind(row(applied=1.0, requested=1.0)))
        self.assertIsNone(kind(row(applied=0.9, requested=1.0)))                        # SOP did not ask for it
        self.assertEqual(kind(row(state='FAULT_STALE', applied=0.0, requested=0.0, valid=False)), 'FAULT')
        self.assertEqual(kind(row(state='FAULT_INVALID', applied=0.0, requested=None)), 'FAULT')
        self.assertIsNone(kind(row(state='FAULT_STALE', applied=1.0)))
        self.assertEqual(kind(row(applied=0.0, requested=0.0, valid=False,
                                  sop_temperature_status='TEMPERATURE_OUTSIDE_LITERATURE_RANGE')), 'SOP')

    def test_shade_levels_cover_every_reduction(self):
        levels = d3.LIMIT_SHADE_LEVELS
        self.assertEqual(levels[0][0], 0.0)
        self.assertGreater(levels[-1][1], 1.0)
        for (a, b, alpha), (c, _d, beta) in zip(levels, levels[1:]):
            self.assertEqual(b, c)                                     # contiguous bins
            self.assertLess(alpha, beta)                               # larger cut -> darker

    def test_run_trends_collector(self):
        t = d3.RunTrends()
        t.on_control({'event': 'cycle', 'host_s': 99.0})
        t.on_control({'event': 'RUNNING', 'host_s': 100.0})
        for k in range(30):                                           # 20 Hz telemetry for 1.5 s
            host = 101.0 + 0.05 * k
            t.on_telemetry({'received_qpc_s': host, 'measured_soc': 0.40 - 0.0001 * k,
                            'vehicle_limit_state': 'ACTIVE',
                            'vehicle_limit_requested_fraction': 1.0 if k < 20 else 0.95})
        t.on_esp32({'host_s': 101.0, 'temp_C': 28.0, 'rtd_fault': 0})
        t.on_esp32({'host_s': 101.5, 'temp_C': 28.1, 'rtd_fault': 0})   # within STEP_S: not kept
        t.on_esp32({'host_s': 102.2, 'temp_C': float('nan'), 'rtd_fault': 0})   # invalid: skipped
        s = t.snapshot()
        self.assertEqual((s['start'], s['from_running']), (100.0, True))
        self.assertEqual(len(s['soc']), 2)                            # one point per second
        self.assertEqual(s['temp'], [(101.0, 28.0)])
        self.assertAlmostEqual(s['sop_onset'][0], 102.0)              # first limited sample (logged, not inferred)
        self.assertAlmostEqual(s['sop_onset'][1], 100.0 * (0.40 - 0.0020))
        t.on_reset('telemetry')
        self.assertEqual((t.snapshot()['soc'], t.snapshot()['sop_onset']), ([], None))
        u = d3.RunTrends()
        u.on_telemetry({'received_qpc_s': 50.0, 'measured_soc': 0.5})
        self.assertEqual((u.snapshot()['start'], u.snapshot()['from_running']), (50.0, False))

    def test_page1_view_and_snapshot_fields(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Producer(Path(tmp.name) / 'run')
        end = p.drive(T0, 1.0)
        snap = snap_of(p.run, end)
        view = d3.Page1Model.build(snap, {'mode': d3.run_mode(snap)})
        self.assertIn(view['limit']['kind'], d3.LIMIT_TITLES)
        self.assertIn('charge', snap['sop'])
        for key in ('sop_measured_guard_A', 'charge_sop_binding', 'vehicle_charge_requested_fraction'):
            self.assertIn(key, bl.TELEMETRY_FIELDS)


class Page2Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def sop(self, allowed, iv, isoc, reason='CONSTRAINED_RINT_ESTIMATE'):
        return {'max_discharge_A': reading(allowed), 'voltage_constraint_A': reading(iv),
                'soc_budget_constraint_A': reading(isoc), 'reason': reading(reason)}

    def test_binding_constraint_is_the_smallest_logged_current(self):
        b = d3.binding_constraint(self.sop(3.2, 3.2, 900.0))
        self.assertEqual((b['binding'], b['label']), ('VOLTAGE_FLOOR', 'VOLTAGE FLOOR'))
        self.assertEqual(d3.binding_constraint(self.sop(0.4, 3.0, 0.4))['binding'], 'SOC_RESERVE')
        b = d3.binding_constraint(self.sop(5.0, 5.7, 300.0), {'maximum_discharge_A': 5.0})
        self.assertEqual((b['binding'], b['inferred_imax']), ('MAX_DISCHARGE', False))
        b = d3.binding_constraint(self.sop(5.0, 5.7, 300.0))                      # 11/25 configs: no I_max
        self.assertEqual((b['binding'], b['inferred_imax']), ('MAX_DISCHARGE', True))
        self.assertEqual(b['bars'][0], ('I_max', 'I_max (= SOP current)', 5.0))
        b = d3.binding_constraint(self.sop(0.0, 3.0, 300.0, 'TEMPERATURE_OUTSIDE_ASSUMED_MODEL_RANGE'))
        self.assertEqual(b['binding'], 'TEMPERATURE')
        self.assertIsNone(d3.binding_constraint(self.sop(None, None, None))['binding'])
        # The model's own reason is a different thing: VOLTAGE_FLOOR there only when I_V is 0 A.
        self.assertEqual(d3.binding_constraint(self.sop(0.0, 0.0, 300.0, 'VOLTAGE_FLOOR'))['binding'], 'VOLTAGE_FLOOR')

    def test_ocv_display_rule(self):
        hidden = bd.ocv_display({'qualification': 'unqualified', 'ocv_soc': 0.4, 'soc_difference_pp': 5.0,
                                 'reasons': ['NOT_AT_REST']})
        self.assertEqual((hidden['show'], hidden['ocv_soc'], hidden['difference_pp']), (False, None, None))
        self.assertIn('not an SOC check', hidden['text'])
        self.assertIn('NOT_AT_REST', hidden['text'])
        shown = bd.ocv_display({'qualification': 'approximate', 'ocv_soc': 0.4, 'soc_difference_pp': 5.0})
        self.assertEqual((shown['show'], shown['text']), (True, '+5.00 %p (OCV 40.0 %)'))
        self.assertEqual(bd.ocv_display(None)['qualification'], 'NONE')
        self.assertFalse(bd.ocv_display({'qualification': 'qualified', 'ocv_soc': None})['show'])

    def run_with_checks(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 3.0)
        p.event(end - 2, 'OCV_CHECK', ocv_soc=0.41, cc_soc=0.45, soc_difference_pp=4.0, qualification='qualified')
        p.event(end - 1, 'OCV_CHECK', ocv_soc=0.42, cc_soc=0.45, soc_difference_pp=3.0, qualification='approximate')
        p.event(end, 'OCV_CHECK', ocv_soc=0.10, cc_soc=0.45, soc_difference_pp=35.0, qualification='unqualified',
                reasons=['NOT_AT_REST'])
        return p, end

    def test_unqualified_ocv_is_not_shown_on_either_layout(self):
        p, end = self.run_with_checks()
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        live.poll()
        snap, val = live.snapshot(now=end + 0.01), acc.summary()
        two = bd.MathPageModel.build(snap, val)                                     # the two-page fallback
        self.assertEqual([round(v, 1) for _h, v in two['ocv_points']], [41.0, 42.0])
        row = {r['label']: r for r in two['soc']}['Last OCV CHECK']
        self.assertEqual((row['kind'], row['text']), ('UNQUALIFIED', 'not an SOC check'))
        self.assertIn('NOT_AT_REST', row['detail'])
        self.assertNotIn('35', row['text'])                                         # no number of the unqualified check
        three = d3.Page2Model.build(snap, val, {'mode': {'mode': 'HARDWARE'}, 'config': live.config})
        self.assertEqual([(round(v, 1), q) for _h, v, q in three['ocv_points']], [(41.0, True), (42.0, False)])
        self.assertFalse(three['ocv']['show'])
        self.assertEqual(three['ocv']['qualification'], 'UNQUALIFIED')

    def test_config_values_and_their_absence(self):
        p = Producer(self.root / 'old')
        end = p.drive(T0, 1.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        live.poll()
        view = d3.Page2Model.build(live.snapshot(now=end), {}, {'mode': {'mode': 'HARDWARE'}, 'config': live.config})
        values = {sym: v for sym, _m, v in view['variables']}
        self.assertEqual(values['Q'], bl.NOT_AVAILABLE)                             # old config: not recorded
        self.assertEqual(values['gain'], '2')
        self.assertIn('not measured', view['temperature'])
        self.assertIsNone(view['vmin'])
        self.assertEqual({r['label']: r for r in view['table']}['Capacity Q']['text'], bl.NOT_AVAILABLE)
        q = Producer(self.root / 'new')
        with_feedback_config(q)
        end = q.drive(T0, 1.0)
        live = bl.BenchLive(run_dir=q.run, clock=Clock(end))
        live.poll()
        view = d3.Page2Model.build(live.snapshot(now=end), {}, {'mode': {'mode': 'HARDWARE'}, 'config': live.config,
                                                                'soc_events': {'reanchors': {'gap': 2, 'reboot': 1},
                                                                               'clamp_episodes': 0}})
        values = {sym: v for sym, _m, v in view['variables']}
        self.assertEqual((values['Q'], values['V_min'], values['I_max'], values['T']),
                         ('3.5 Ah', '3 V', '5 A', '25 °C'))
        self.assertEqual(view['temperature'], 'T assumed 25 °C (config, not measured)')
        self.assertEqual(view['vmin'], (3.0, 'V_min (SOP)'))
        self.assertEqual({r['label']: r for r in view['table']}['SOC re-anchors (gap / reboot)']['text'], '2 / 1')

    def test_soc_event_counter(self):
        c = d3.SocEventCounter()
        for kind in ('gap', 'gap', 'reboot', 'odd'):
            c.on_control({'event': 'SOC_REANCHOR', 'kind': kind})
        c.on_control({'event': 'SOC_CLAMPED'})
        c.on_control({'event': 'cycle'})
        self.assertEqual(c.summary(), {'reanchors': {'gap': 2, 'reboot': 1, 'other': 1}, 'clamp_episodes': 1,
                                       'missing_episodes': 0})
        c.on_reset('run')
        self.assertEqual(c.summary()['reanchors']['gap'], 0)


class Page3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_bench_page_rows_kinds_and_readbacks(self):
        p = Producer(self.root / 'run')
        with_feedback_config(p)
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 4.0, pre_gain=-0.5, gain=2.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        live.poll()
        snap = live.snapshot(now=end + 0.01)
        view = d3.Page3Model.build(snap, acc.summary(), {'mode': d3.run_mode(snap), 'config': live.config})
        inst = {r['label']: r for r in view['instruments']}
        self.assertEqual(inst['BK8500 readback']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(inst['PSU readback']['text'], bl.NOT_AVAILABLE)
        self.assertEqual((inst['PSU CC setting (manual)']['text'], inst['PSU CC setting (manual)']['kind']),
                         ('1 A', 'CONFIG'))
        self.assertEqual(inst['BK8500 setpoint']['kind'], 'COMMANDED')
        self.assertEqual(view['kcl_tolerance'], '100 mA')
        labels = [r['label'] for r in view['tracking']['rows']]
        self.assertIn('Discharge request', labels)
        self.assertIn('Charge request', labels)
        rows = {r['label']: r for r in view['tracking']['rows']}
        self.assertEqual(rows['Discharge request']['state'], 'live')                # Producer requests -1 A
        self.assertEqual(rows['Charge request']['state'], 'na')
        self.assertEqual([s['stage'] for s in view['chain']['stages']][-1], 'Measured (ESP32 CH3)')
        self.assertEqual(view['chain']['stages'][-1]['kind'], 'MEASURED')
        self.assertEqual(view['sensing']['CH3 cell']['kind'], 'MEASURED')
        self.assertEqual([s['text'] for s in view['sources']][:2], ['LIVE', 'LIVE'])
        (p.run / d3.REPLAY_MARKER).write_text('{}', encoding='utf-8')
        snap = live.snapshot(now=end + 0.01)
        view = d3.Page3Model.build(snap, acc.summary(), {'mode': d3.run_mode(snap), 'config': live.config})
        self.assertEqual(view['chain']['stages'][-1]['kind'], 'MEASURED (RECORDED)')
        self.assertEqual(view['sensing']['CH3 cell']['kind'], 'MEASURED (RECORDED)')
        self.assertEqual(view['sources'][0]['text'], 'PLAYBACK')


class LayoutSwitchTests(unittest.TestCase):
    def test_default_stays_two_page(self):
        self.assertEqual(bd.parse_args([]).layout, '2page')
        args = bd.parse_args(['--layout', '3page', '--from-start', '--geometry', '1920x1080+0+0'])
        self.assertEqual((args.layout, args.from_start, args.geometry), ('3page', True, '1920x1080+0+0'))
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            bd.parse_args(['--layout', '4page'])

    def test_main_dispatches_only_with_3page(self):
        with mock.patch.object(d3, 'run', return_value=0) as run3:
            self.assertEqual(bd.main(['--layout', '3page', '--run', 'x']), 0)
        run3.assert_called_once()
        self.assertEqual(run3.call_args[0][0].run, Path('x'))

    def test_ui_scale_follows_the_geometry(self):
        self.assertEqual(d3.parse_geometry('1920x1080+0+0'), (1920, 1080))
        self.assertEqual(d3.parse_geometry(''), (1600, 900))
        self.assertEqual(d3.UI(1.2).font(10, True), ('Segoe UI', -12, 'bold'))     # negative = pixels


class ReplayToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def fake_clock(self):
        state = {'t': 1000.0}

        def clock():
            state['t'] += 0.5
            return state['t']
        return clock

    def test_replay_marks_the_copy_and_changes_only_host_times(self):
        p = Producer(self.root / 'src')
        end = p.drive(T0, 2.0)
        p.event(end, 'SOC_FINAL', soc=0.7)
        (p.run / 'esp32' / 'summary.json').write_text('{}', encoding='utf-8')
        (p.run / 'telemetry' / 'scaling_config.json').write_text('{"cell": {}}', encoding='utf-8')
        before = digest(p.run)
        out = self.root / 'copy'
        n = replay_run.replay(p.run, out, start_s=0.5, clock=self.fake_clock(), sleep=lambda s: None, log=lambda m: None)
        self.assertEqual(digest(p.run), before)                                      # the source is only read
        marker = json.loads((out / replay_run.MARKER).read_text(encoding='utf-8'))
        self.assertEqual((marker['replay'], marker['source_run']), (True, 'src'))
        self.assertTrue((out / 'esp32' / 'summary.json').exists())                   # complete: end marker copied
        self.assertTrue((out / 'telemetry' / 'scaling_config.json').exists())       # scaling for the dashboard
        src = [json.loads(x) for x in (p.run / 'control.jsonl').read_text(encoding='utf-8').splitlines()]
        dst = [json.loads(x) for x in (out / 'control.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(src), len(dst))
        lines = {rel: (p.run / rel).read_text(encoding='utf-8').splitlines()
                 for rel in ('telemetry/received.jsonl', 'esp32/raw.log')}
        self.assertEqual(n, len(src) + len(lines['telemetry/received.jsonl']) + len(lines['esp32/raw.log']))
        self.assertEqual([d['event'] for d in src], [d['event'] for d in dst])      # file order kept
        shift = dst[0]['host_s'] - src[0]['host_s']
        for a, b in zip(src, dst):
            self.assertAlmostEqual(b['host_s'] - a['host_s'], shift, places=3)
            self.assertEqual({k: v for k, v in a.items() if k != 'host_s'}, {k: v for k, v in b.items() if k != 'host_s'})
        live = bl.BenchLive(run_dir=out, clock=Clock(dst[-1]['host_s']))
        live.poll()
        self.assertEqual(d3.run_mode(live.snapshot())['mode'], 'REPLAY')

    def test_refuses_unsafe_destinations_and_stops_early(self):
        p = Producer(self.root / 'src')
        p.drive(T0, 2.0)
        (p.run / 'esp32' / 'summary.json').write_text('{}', encoding='utf-8')
        quiet = {'clock': self.fake_clock(), 'sleep': lambda s: None, 'log': lambda m: None}
        with self.assertRaises(ValueError):
            replay_run.replay(p.run, p.run / 'inside', **quiet)
        with self.assertRaises(ValueError):
            replay_run.replay(p.run, p.run, **quiet)
        (self.root / 'exists').mkdir()
        with self.assertRaises(ValueError):
            replay_run.replay(p.run, self.root / 'exists', **quiet)
        with self.assertRaises(ValueError):
            replay_run.replay(self.root / 'exists', self.root / 'new', **quiet)   # not a run folder
        out = self.root / 'short'
        replay_run.replay(p.run, out, start_s=0.0, duration_s=0.5, **quiet)
        self.assertFalse((out / 'esp32' / 'summary.json').exists())                # stopped early: no end marker


@unittest.skipUnless(tk_available(), 'Tk display not available')
class App3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def source(self, live, threaded=False):
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        events = d3.SocEventCounter()
        live.add_listener(acc)
        live.add_listener(events)
        return d3.LiveSource3(live, period_s=0.05, threaded=threaded, validation=acc, soc_events=events)

    def app(self, source, **kw):
        app = d3.Dashboard3App(source, geometry='1600x900', **kw)
        app.root.withdraw()
        self.addCleanup(app.close)
        return app

    @unittest.skipUnless(tk_available(), 'no display for Tk')
    def test_page1_shading_only_for_sop_derating_and_faults(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 3.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        source = self.source(live)
        app = self.app(source)
        source.poll_now()
        app.last_plot = 0.0
        app.tick()
        page1 = app.pages[0]
        self.assertIn('propulsion_limit', page1.series)
        snap, histories, pend, _summary, ctx = source.read3(page1.series, app.window_s)
        hist = dict(histories)
        kinds = [(None, 0.0)] * 5 + [('SOP', 0.97)] * 5 + [('SOP', 0.6)] * 5 + [('FAULT', 0.0)] * 5
        hist['propulsion_limit'] = [(pend - 30 + i, k) for i, k in enumerate(kinds)]
        page1._redraw(snap, hist, pend, ctx)
        plain = [b for b in page1.limited if not b.get_hatch()]
        self.assertEqual(sorted(round(b.get_alpha(), 2) for b in plain), [0.12, 0.34])
        self.assertEqual(len([b for b in page1.limited if b.get_hatch()]), 1)
        hist['propulsion_limit'] = [(pend - 10 + i, (None, 0.0)) for i in range(10)]           # start-up only
        page1._redraw(snap, hist, pend, ctx)
        self.assertEqual(page1.limited, [])

    def test_three_tabs_refresh_only_the_visible_page(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 3.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        source = self.source(live)
        app = self.app(source)
        source.poll_now()
        self.assertEqual([type(x).__name__ for x in app.visible_pages()], ['Page1Main'])
        app.last_plot = 0.0
        view = app.tick()
        page1 = app.pages[0]
        self.assertEqual(page1.tiles['soc']['value'].cget('text'), '75.0 %')
        self.assertEqual(page1.tiles['soc']['title'].cget('text'), 'CELL SOC (CC ESTIMATE)')
        self.assertEqual(page1.cards['cell']['values']['voltage'].cget('text'), '3.700 V')
        self.assertEqual(page1.cards['cell']['badge'].cget('text'), 'DISCHARGING')
        self.assertIn('LIVE', app.header['data'].cget('text'))
        self.assertEqual(app.header['mode'].cget('text'), 'HARDWARE')
        x, _y = page1.lines['applied_fraction'].get_data()
        self.assertGreater(len(x), 5)
        self.assertLessEqual(max(x), 0.0)
        self.assertEqual(view['tiles']['soc']['state'], 'live')
        for index, name, key in ((1, 'Page2Modeling', 'constraints'), (2, 'Page3Bench', 'tracking')):
            app.notebook.select(index)
            self.assertEqual([type(x).__name__ for x in app.visible_pages()], [name])
            app.last_plot = 0.0
            view = app.tick()
            self.assertIn(key, view)
        page3 = app.pages[2]
        self.assertEqual(page3.track_cells[0][0].cget('text'), view['tracking']['rows'][0]['cells'][0])
        self.assertEqual(page3.inst_rows[1][1].cget('text'), bl.NOT_AVAILABLE)          # BK8500 readback
        app.close()
        self.assertIsNone(app.tick())

    def test_replay_header_and_run_change(self):
        a = Producer(self.root / 'runs' / '20990101_000000', started='2099-01-01T00:00:00')
        (a.run / d3.REPLAY_MARKER).write_text(json.dumps({'source_run': 'rec'}), encoding='utf-8')
        end = a.drive(T0, 2.0)
        live = bl.BenchLive(root=self.root / 'runs', clock=Clock(end))
        source = self.source(live, threaded=True)
        app = self.app(source)
        source.poll_now()
        app.tick()
        self.assertEqual(app.header['mode'].cget('text'), 'REPLAY · RECORDED')
        self.assertIn('PLAYBACK', app.header['data'].cget('text'))
        self.assertIn('replay of rec', app.header['run'].cget('text'))
        self.assertEqual(app.pages[0].cards['cell']['kind'].cget('text'), 'MEASURED (RECORDED)')
        before = digest(a.run)
        Producer(self.root / 'runs' / '20990101_010000', started='2099-01-01T01:00:00')   # a new hardware run
        source.poll_now()
        app.tick()
        self.assertEqual(app.header['mode'].cget('text'), 'HARDWARE')
        self.assertIn('WAITING', app.header['data'].cget('text'))
        self.assertEqual(app.pages[0].cards['cell']['values']['voltage'].cget('text'), '—')   # nothing from run A
        app.close()
        self.assertFalse(source.thread.is_alive())
        self.assertEqual(digest(a.run), before)                                    # the GUI wrote nothing

    def test_second_window_shares_the_reader_and_closes_independently(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 2.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        source = self.source(live, threaded=True)
        app = self.app(source, second_window=True, window_geometry='1600x900')
        app.second['window'].withdraw()
        self.assertEqual(len(live.listeners), 2)                                   # one reader for every window
        self.assertEqual([type(x).__name__ for x in app.visible_pages()], ['Page1Main', 'Page2Modeling'])
        app.second['notebook'].select(1)
        self.assertEqual([type(x).__name__ for x in app.visible_pages()], ['Page1Main', 'Page3Bench'])
        source.poll_now()
        app.tick()
        self.assertEqual(len(app.last_views), 2)
        self.assertIn('LIVE', app.second['header']['data'].cget('text'))
        window = app.second['window']
        app._close_second()
        self.assertFalse(window.winfo_exists())
        self.assertEqual([type(x).__name__ for x in app.visible_pages()], ['Page1Main'])
        self.assertIsNotNone(app.tick())
        self.assertTrue(source.thread.is_alive())

    def test_reader_error_is_shown_and_recovers(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        real_poll, calls = live.poll, {'n': 0}

        def flaky():
            calls['n'] += 1
            if calls['n'] <= 2:
                raise OSError('log locked')
            return real_poll()
        live.poll = flaky
        source = self.source(live, threaded=True)
        app = self.app(source)
        deadline = time.time() + 3
        while source.error is None and time.time() < deadline and calls['n'] < 2:
            time.sleep(0.01)
        app.notebook.select(2)
        if source.error:                                                           # shown while it lasts
            app.tick()
            self.assertIn('reader error', app.header['run'].cget('text'))
            self.assertIn('log locked', app.pages[2].src_note.cget('text'))
        deadline = time.time() + 3
        while (source.error is not None or calls['n'] < 3) and time.time() < deadline:
            time.sleep(0.02)
        self.assertIsNone(source.error)                                            # the reader recovered
        app.tick()
        self.assertNotIn('reader error', app.header['run'].cget('text'))
        self.assertIn('LIVE', app.header['data'].cget('text'))

    def test_long_running_memory_is_bounded(self):
        p = Producer(self.root / 'run')
        clock = Clock(T0)
        live = bl.BenchLive(run_dir=p.run, clock=clock, buffer_sizes={
            'esp32': 600, 'cycles': 600, 'commands': 1200, 'telemetry': 1500, 'events': 100})
        source = self.source(live)
        app = self.app(source, plot_ms=200)
        start = T0
        traced = memory_bytes() is None
        if traced:
            tracemalloc.start()
        try:
            for i in range(240):                                                   # 240 s of bench data
                start = p.drive(start, 1.0)
                clock.now = start
                source.poll_now()
                app.notebook.select(i % 3)                                          # every page in turn
                if i % 3 == 0:
                    app.last_plot = 0.0
                app.tick()
                app.root.update()
                if i == 80:
                    gc.collect()
                    warm = tracemalloc.get_traced_memory()[0] if traced else memory_bytes()
            gc.collect()
            grown = (tracemalloc.get_traced_memory()[0] if traced else memory_bytes()) - warm
        finally:
            if traced:
                tracemalloc.stop()
        self.assertLessEqual(live.buf.sizes()['telemetry'], 1500)
        self.assertLess(grown, 20e6, f'memory grew by {grown / 1e6:.1f} MB over 160 s after warm-up')

    def test_run_entry_point_builds_one_shared_reader(self):
        p = Producer(self.root / 'run')
        p.drive(T0, 1.0)
        args = SimpleNamespace(run=p.run, root=None, from_start=True, refresh_ms=150)
        source = d3.build_source(args, threaded=False)
        self.addCleanup(source.close)
        self.assertEqual(len(source.live.listeners), 3)          # validation, SOC events, whole-run trends
        self.assertIsNotNone(source.validation)
        self.assertIsNotNone(source.soc_events)
        self.assertIsNotNone(source.trends)


if __name__ == '__main__':
    unittest.main()
