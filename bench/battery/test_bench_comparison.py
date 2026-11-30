"""Tests for the Page 1 pack-vs-cell comparison, the DRIVE / REGEN / COAST state, the run energy totals
and the Page 2 SOP rows (bench_live.py data layer and bench_dashboard.py display model, plus Tk).

Logs come from the mock producer of test_bench_live.py (and a read-only 11/25 replay when present);
everything is written to temporary folders. No ports, no instruments, no TORCS.
"""
import gc
import json
import tempfile
import unittest
from pathlib import Path

import bench_dashboard as bd
import bench_live as bl
import bench_validation as bv
from test_bench_dashboard import Clock, digest, memory_bytes, tk_available
from test_bench_live import ORIGINAL_1125, Producer, T0

V2 = {'neutral_pedal': .05, 'lift_off_torque_Nm': 100, 'max_regen_shaft_power_W': 60000}
V3 = dict(V2, brake_regen_max_torque_Nm=100, brake_regen_soc_taper_start=.9, brake_regen_soc_taper_end=.98)


def write_profile(run, unvalidated, profile_id='tesla-model3-2019-srplus-3d1-v3'):
    (Path(run) / 'telemetry' / 'vehicle_profile.json').write_text(
        json.dumps({'id': profile_id, 'unvalidated': unvalidated}), encoding='utf-8')


def counters(start_charge=0.0, start_discharge=0.25, rate_charge=0.0, rate_discharge=2.0, session='s-1'):
    """row_extra: TORCS counters that already hold energy at the first sample (as on 2026-11-25)."""
    def extra(host):
        t = host - T0
        return {'charge_Wh': start_charge + rate_charge * t, 'discharge_Wh': start_discharge + rate_discharge * t,
                'session_id': session, 'pack_voltage_V': 355.0, 'pack_current_A': 1e4 / 355.0,
                'longitudinal_mps': 20.0}
    return extra


class EnergyTotalsTests(unittest.TestCase):
    def test_pack_counters_use_the_first_value_bridge_resets_and_sum_sessions(self):
        e = bl.EnergyTotals()
        self.assertEqual(e.pack_totals(), (None, None))
        feed = [('A', .5, 10.0), ('A', 1.5, 12.0),          # +1.0 / +2.0 from the first observed value
                ('A', .1, .2), ('A', .6, 1.2),              # counter reset: segment closed, +0.5 / +1.0
                ('B', 5.0, 5.0), ('B', 7.0, 6.0)]           # second session: +2.0 / +1.0
        for session, c, d in feed:
            e.on_telemetry({'session_id': session, 'charge_Wh': c, 'discharge_Wh': d})
        e.on_telemetry({'session_id': 'B', 'charge_Wh': None, 'discharge_Wh': 7.0})     # ignored
        regen, discharge = e.pack_totals()
        self.assertAlmostEqual(regen, 3.5)
        self.assertAlmostEqual(discharge, 4.0)
        self.assertEqual((e.counter_resets, len(e.sessions), e.pack_invalid), (1, 2, 1))
        e.reset_pack()
        self.assertEqual(e.pack_totals(), (None, None))

    def test_cell_energy_integrates_valid_samples_and_skips_gaps(self):
        e = bl.EnergyTotals()
        host = 0.0
        for _ in range(5):                                   # 4 W charging for 4 x 0.1 s
            e.on_cycle({'host_s': host, 'v_cell': 4.0, 'i_cell': 1.0})
            host += .1
        self.assertAlmostEqual(e.cell_totals()[0], 4.0 * .4 / 3600)
        e.on_cycle({'host_s': host + 2.0, 'v_cell': 4.0, 'i_cell': -.5})   # 2.1 s gap: not integrated
        self.assertEqual(e.gaps, 1)
        self.assertAlmostEqual(e.gap_s, 2.1)
        self.assertAlmostEqual(e.cell_totals()[0], 4.0 * .4 / 3600)
        e.on_cycle({'host_s': host + 2.1, 'v_cell': 4.0, 'i_cell': -.5})   # 2 W discharging for 0.1 s
        self.assertAlmostEqual(e.cell_totals()[1], 2.0 * .1 / 3600)
        e.on_cycle({'host_s': host + 2.2, 'v_cell': None, 'i_cell': 1.0})  # invalid: breaks the chain
        e.on_cycle({'host_s': host + 2.3, 'v_cell': 4.0, 'i_cell': .01})   # below 0.02 A: counts as 0
        e.on_cycle({'host_s': host + 2.4, 'v_cell': 4.0, 'i_cell': 1.0})
        self.assertAlmostEqual(e.cell_totals()[0], 4.0 * .4 / 3600)
        self.assertAlmostEqual(e.cell_totals()[1], 2.0 * .1 / 3600)
        self.assertEqual(e.cell_invalid, 1)
        e.on_cycle({'host_s': host + 2.5, 'v_cell': 9.0, 'i_cell': 1.0})   # outside 2.5-4.5 V: invalid
        self.assertEqual(e.cell_invalid, 2)


class ClassificationTests(unittest.TestCase):
    def row(self, power, brake=0.0, throttle=0.0, torque=-50.0, omega=135.0, v=5.0):
        return {'motor_power_W': power, 'brake': brake, 'throttle': throttle, 'motor_torque_Nm': torque,
                'motor_radps': omega, 'longitudinal_mps': v}

    def test_drive_regen_coast_and_regen_sources(self):
        c = bl.classify_drive
        self.assertEqual(c(self.row(1000.0), V3)[0], 'DRIVE')
        self.assertEqual(c(self.row(30.0), V3)[0], 'COAST')
        self.assertEqual(c(self.row(-30.0), V3)[0], 'COAST')
        self.assertEqual(c(self.row(None), V3)[0], None)
        self.assertEqual(c(self.row(-5000.0), V3)[:2], ('REGEN', 'LIFT-OFF'))                    # no brake
        # The brake pedal alone does not make brake regeneration: a v2 profile has none.
        self.assertEqual(c(self.row(-5000.0, brake=.5), V2)[:2], ('REGEN', 'LIFT-OFF'))
        # Accelerator at the neutral point: no lift-off possible, so it is brake-blended.
        self.assertEqual(c(self.row(-5000.0, brake=.35, throttle=.05, torque=-35.0), V3)[:2],
                         ('REGEN', 'BRAKE-BLENDED'))
        # Lift-off 100 Nm at 5 m/s, 135 rad/s; torque above it means extra brake regeneration.
        self.assertEqual(c(self.row(-18000.0, brake=.35, torque=-135.0), V3)[:2],
                         ('REGEN', 'LIFT-OFF + BRAKE-BLENDED'))
        self.assertEqual(c(self.row(-13500.0, brake=.35, torque=-100.5), V3)[:2], ('REGEN', 'LIFT-OFF'))
        # Reverse (inferred): the brake pedal is friction only.
        self.assertEqual(c(self.row(-5000.0, brake=.6, torque=-100.0, omega=80.0, v=-3.0), V3)[:2],
                         ('REGEN', 'LIFT-OFF'))
        self.assertEqual(c(self.row(-5000.0, brake=.5), None)[:2], ('REGEN', 'UNKNOWN'))

    def test_direction_is_only_inferred_from_motion(self):
        d = bl.infer_direction
        self.assertEqual(d({'longitudinal_mps': 5.0, 'motor_radps': 100.0}), 'D')
        self.assertEqual(d({'longitudinal_mps': -3.0, 'motor_radps': 80.0}), 'R')
        self.assertEqual(d({'longitudinal_mps': -3.0, 'motor_radps': -80.0}), 'D')      # rolling back in D
        self.assertIsNone(d({'longitudinal_mps': .1, 'motor_radps': 3.0}))
        self.assertIsNone(d({'motor_radps': 100.0}))
        self.assertIsNone(d(None))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def live(self, run, now, **kw):
        live = bl.BenchLive(run_dir=run, clock=Clock(now), **kw)
        while any(live.poll().values()):
            pass
        return live

    def test_pack_and_cell_readings_labels_and_energy_totals(self):
        p = Producer(self.root / 'run')
        write_profile(p.run, V3)
        p.row_extra = counters()
        end = p.drive(T0, 2.0, pre_gain=-0.5, gain=2.0)
        snap = self.live(p.run, end).snapshot(now=end)
        v, e = snap['vehicle'], snap['energy']
        self.assertEqual((v['pack_voltage_V']['value'], v['pack_voltage_V']['kind']), (355.0, 'simulated'))
        self.assertIn('not a measurement', v['pack_voltage_V']['note'])
        self.assertIn('positive = discharge', v['pack_current_A']['note'])
        self.assertIn('discharges', v['pack_power_kW']['note'])
        # Pack energy from the first observed counter value (0.25 Wh were already counted).
        self.assertAlmostEqual(e['pack_discharge_Wh']['value'], 2.0 * 1.98, places=9)
        self.assertEqual(e['pack_regen_Wh']['value'], 0.0)
        self.assertEqual(e['pack_regen_Wh']['kind'], 'simulated')
        # Cell: the producer measures -1 A at 3.7 V from its second cycle; discharging only.
        self.assertEqual(e['cell_charge_Wh']['value'], 0.0)
        # 19 cycles, -1 A from the second: held over 17 intervals of 0.1 s
        self.assertAlmostEqual(e['cell_discharge_Wh']['value'], 3.7 * 1.0 * 1.7 / 3600, places=9)
        self.assertEqual(e['cell_charge_Wh']['kind'], 'computed')
        self.assertIn('ESP32', e['cell_charge_Wh']['source'])
        self.assertEqual((e['meta']['sessions'], e['meta']['counter_resets'], e['meta']['cell_gaps']), (1, 0, 0))
        self.assertEqual(v['drive_state']['value'], 'DRIVE')
        self.assertEqual(v['direction_inferred']['value'], 'D')
        self.assertIn('INFERRED', v['direction_inferred']['note'])
        # The plot series: cell power with the discharge-positive sign, pack power in kW.
        cell = [x for _h, x in bl.BenchLive.history(self.live(p.run, end), 'cell_discharge_power_W', 10, end)
                if x is not None]
        self.assertAlmostEqual(cell[-1], 3.7 * 1.0, places=3)
        pack = bl.BenchLive.history(self.live(p.run, end), 'pack_power_kW', 10, end)
        self.assertAlmostEqual(pack[-1][1], 10.0)

    def test_mock_run_energy_is_labelled_mock_and_missing_telemetry_is_not_available(self):
        p = Producer(self.root / 'mock', device='mock')
        end = T0 + 2.0
        for k in range(1, 20):
            p.cycle(T0 + k * .1, 100000 + k * 100, .5, .5, request=.5)
        snap = self.live(p.run, end).snapshot(now=end)
        e, v = snap['energy'], snap['vehicle']
        self.assertIn('MOCK', e['cell_charge_Wh']['source'])
        self.assertGreater(e['cell_charge_Wh']['value'], 0)
        self.assertEqual(bd.source_label(e['cell_charge_Wh']['source']), 'from MOCK values')
        self.assertEqual(bd.source_label(snap['cell']['power_W']['source']), 'from MOCK values')
        for key in ('pack_regen_Wh', 'pack_discharge_Wh'):
            self.assertIsNone(e[key]['value'])
        for key in ('pack_voltage_V', 'drive_state', 'direction_inferred'):
            self.assertIsNone(v[key]['value'])

    def test_telemetry_restart_resets_the_pack_total(self):
        p = Producer(self.root / 'run')
        p.row_extra = counters(session='first')
        end = p.drive(T0, 2.0)
        live = self.live(p.run, end)
        self.assertAlmostEqual(live.snapshot(now=end)['energy']['pack_discharge_Wh']['value'], 3.96)
        # The receiver restarts: the file is replaced by a new one with a different head.
        p.paths['telemetry'].write_text(json.dumps({'kind': 'state', 'state': 'NEW', 'host_qpc_s': end}) + '\n',
                                        encoding='utf-8')
        p.telemetry(end + .1, -0.5, charge_Wh=7.0, discharge_Wh=100.0, session_id='second')
        p.telemetry(end + .2, -0.5, charge_Wh=7.5, discharge_Wh=101.0, session_id='second')
        live.poll()
        snap = live.snapshot(now=end + .2)
        self.assertAlmostEqual(snap['energy']['pack_regen_Wh']['value'], 0.5)
        self.assertAlmostEqual(snap['energy']['pack_discharge_Wh']['value'], 1.0)
        self.assertEqual(snap['energy']['meta']['sessions'], 1)


class PageModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def build(self, p, end, **kw):
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end), **kw)
        while any(live.poll().values()):
            pass
        return bd.MainPageModel.build(live.snapshot(now=end)), live

    def regen_run(self, name, profile=V3, brake=.35, throttle=.05, device='hardware'):
        p = Producer(self.root / name, device=device)
        write_profile(p.run, profile)

        def extra(host):
            row = counters(start_charge=2.0, rate_charge=1.0)(host)
            row.update(motor_power_W=-20000.0, motor_torque_Nm=-35.0, brake=brake, throttle=throttle,
                       pack_power_W=-17000.0, pack_current_A=-17000.0 / 355)
            return row
        p.row_extra = extra
        return p, p.drive(T0, 2.0, pre_gain=0.25, gain=2.0)

    def test_comparison_separates_simulation_and_measurement_with_signs(self):
        p = Producer(self.root / 'drive')
        p.row_extra = counters()
        end = p.drive(T0, 2.0, pre_gain=-0.5, gain=2.0)
        view, _live = self.build(p, end)
        cmp = view['comparison']
        self.assertIn('SIMULATED', cmp['left'][0])
        self.assertIn('not measured on a real car', cmp['left'][1])
        self.assertIn('MEASURED', cmp['right'][0])
        rows = {r['key']: r for r in cmp['rows']}
        self.assertEqual((rows['power']['pack']['text'], rows['power']['pack']['unit']), ('+10.00', 'kW'))
        self.assertEqual(rows['power']['pack']['word'], 'discharging')          # pack: + = discharging
        self.assertEqual(rows['current']['cell']['text'], '-1.000')
        self.assertEqual(rows['current']['cell']['word'], 'discharging')        # cell: + = charging
        self.assertEqual(rows['power']['cell']['word'], 'discharging')
        self.assertEqual(rows['voltage']['pack']['word'], 'model nominal (constant)')
        self.assertEqual(rows['voltage']['cell']['word'], 'measured')
        self.assertEqual(rows['soc']['pack']['word'], 'simulated pack energy')
        self.assertEqual(rows['soc']['cell']['word'], 'Coulomb-count estimate')
        self.assertEqual(rows['soc']['cell']['kind'], 'ESTIMATE')
        self.assertEqual(rows['energy']['pack']['unit'], 'Wh')
        notes = ' '.join(cmp['notes'])
        self.assertIn('not an SOC estimation error', notes)
        self.assertIn('not a measurement', notes)
        self.assertIn('not proportional', notes)
        self.assertEqual(cmp['energy_scope']['text'], 'FULL RUN')
        chip = view['status']['vehicle']
        self.assertEqual((chip['role'], chip['text']), ('drive', 'DRIVE'))
        self.assertIn('INFERRED', chip['detail'])

    def test_regeneration_words_states_and_mock_heading(self):
        p, end = self.regen_run('regen', device='mock')
        view, _live = self.build(p, end)
        rows = {r['key']: r for r in view['comparison']['rows']}
        self.assertEqual(rows['power']['pack']['word'], 'charging')
        self.assertEqual(rows['current']['cell']['word'], 'charging')           # +0.5 A into the cell
        self.assertIn('MOCK', view['comparison']['right'][0])
        self.assertEqual(rows['voltage']['cell']['kind'], 'MOCK')
        self.assertAlmostEqual(float(rows['energy']['pack']['text']), 1.98, places=2)
        chip = view['status']['vehicle']
        self.assertEqual((chip['role'], chip['text']), ('regen', 'REGEN · BRAKE-BLENDED'))
        p2, end2 = self.regen_run('regen_v2', profile=V2)
        self.assertEqual(self.build(p2, end2)[0]['status']['vehicle']['text'], 'REGEN · LIFT-OFF')

    def test_stale_no_data_and_partial_energy_scope(self):
        p, end = self.regen_run('stale')
        stale, _live = self.build(p, end + 5.0)
        self.assertIn('(stale)', stale['status']['vehicle']['text'])
        self.assertEqual(stale['comparison']['rows'][0]['pack']['state'], 'stale')
        empty = self.root / 'empty'
        empty.mkdir()
        live = bl.BenchLive(run_dir=empty, clock=Clock(T0))
        live.poll()
        view = bd.MainPageModel.build(live.snapshot())
        self.assertEqual(view['status']['vehicle']['text'], 'NOT AVAILABLE')
        self.assertTrue(all(r[s]['text'] == bl.NOT_AVAILABLE for r in view['comparison']['rows'] for s in ('pack', 'cell')))
        long = Producer(self.root / 'long')
        long.row_extra = counters()
        long_end = long.drive(T0, 30.0)
        partial, _live = self.build(long, long_end, backfill_bytes=50_000)
        self.assertEqual(partial['comparison']['energy_scope']['text'], 'PARTIAL RUN')
        self.assertIn('since the dashboard attached', partial['comparison']['energy_note'])

    def test_page2_sop_validity_reason_and_model_ocv(self):
        p = Producer(self.root / 'sop')
        p.row_extra = lambda host: {'sop_model_valid': True, 'sop_reason': 'CONSTRAINED_RINT_ESTIMATE',
                                    'sop_ocv_candidate_V': 3.6912}
        end = p.drive(T0, 2.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        live.poll()
        view = bd.MathPageModel.build(live.snapshot(now=end), bv.ValidationAccumulator().summary())
        soc = {r['label']: r for r in view['soc']}
        self.assertEqual(soc['SOP model']['text'], 'VALID')
        self.assertEqual((soc['SOP limiting reason']['text'], soc['SOP limiting reason']['detail']),
                         ('Rint model', 'CONSTRAINED_RINT_ESTIMATE (cell_sop.py)'))
        ocv = soc['Candidate OCV (model)']
        self.assertEqual((ocv['text'], ocv['kind']), ('3.691 V', 'MODEL EST.'))
        self.assertIn('not a rested OCV measurement', ocv['detail'])
        p.row_extra = lambda host: {'sop_model_valid': False, 'sop_reason': 'SOC_RESERVE'}
        p.drive(end, 1.0)
        live.poll()
        soc = {r['label']: r for r in bd.MathPageModel.build(live.snapshot(now=end + 1.0), None)['soc']}
        self.assertEqual((soc['SOP model']['text'], soc['SOP limiting reason']['text']), ('NOT VALID', 'SOC RESERVE'))
        self.assertEqual(soc['Candidate OCV (model)']['text'], bl.NOT_AVAILABLE)


@unittest.skipUnless(tk_available(), 'Tk display not available')
class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_comparison_widgets_vehicle_chip_and_power_plot(self):
        p = Producer(self.root / 'run')
        write_profile(p.run, V3)

        def extra(host):                       # alternating 0.5 s drive / regeneration
            row = counters(rate_charge=1.0)(host)
            if int((host - T0) * 2) % 2:
                row.update(motor_power_W=-20000.0, brake=.35, throttle=.05, motor_torque_Nm=-35.0)
            return row
        p.row_extra = extra
        end = p.drive(T0, 4.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        source = bd.LiveSource(live, threaded=False)
        app = bd.DashboardApp(source, geometry='1600x900')
        app.root.withdraw()
        self.addCleanup(app.close)
        source.poll_now()
        app.tick()
        page = app.pages[0]
        value, meta = page.comparison['rows']['voltage']['pack']
        self.assertEqual(value.cget('text'), '355.0 V')
        self.assertIn('model nominal', meta.cget('text'))
        self.assertIn('SIMULATED', page.comparison['heads']['left'][0].cget('text'))
        self.assertIn('not an SOC estimation error', page.comparison['notes'].cget('text'))
        self.assertIn('FULL RUN', page.comparison['energy'].cget('text'))
        self.assertIn('VEHICLE', page.chips['vehicle']['title'].cget('text'))
        for series, _label in bd.MainPageModel.POWER_SERIES:
            x, _y = page.lines[series][0].get_data()
            self.assertGreater(len(x), 5, series)
        self.assertGreater(len(page.regen_bands.get_paths()), 0)               # shaded REGEN intervals

    def test_memory_stays_bounded_with_the_new_plot(self):
        p = Producer(self.root / 'mem')
        write_profile(p.run, V3)
        p.row_extra = lambda host: dict(counters(rate_charge=1.0)(host), **(
            {'motor_power_W': -20000.0, 'brake': .35, 'throttle': .05} if int(host * 2) % 2 else {}))
        clock = Clock(T0)
        live = bl.BenchLive(run_dir=p.run, clock=clock, buffer_sizes={
            'esp32': 600, 'cycles': 600, 'commands': 1200, 'telemetry': 1500, 'events': 100})
        source = bd.LiveSource(live, threaded=False)
        app = bd.DashboardApp(source, geometry='1600x900', plot_ms=200)
        app.root.withdraw()
        self.addCleanup(app.close)
        if memory_bytes() is None:
            self.skipTest('process memory counter not available')
        start = T0
        for i in range(200):
            start = p.drive(start, 1.0)
            clock.now = start
            source.poll_now()
            if i % 3 == 0:
                app.last_plot = 0.0
            app.tick()
            app.root.update()
            if i == 60:
                gc.collect()
                warm = memory_bytes()
        gc.collect()
        grown = memory_bytes() - warm
        self.assertLess(grown, 15e6, f'memory grew by {grown / 1e6:.1f} MB')


@unittest.skipUnless(ORIGINAL_1125.exists(), '2026-11-25 logs not present')
class Replay1125Tests(unittest.TestCase):
    def test_energy_totals_match_the_counters_and_the_log_is_unchanged(self):
        before = digest(ORIGINAL_1125)
        live = bl.BenchLive(run_dir=ORIGINAL_1125, backfill_bytes=None)
        while any(live.poll().values()):
            pass
        first = last = None
        states = {'DRIVE': 0, 'REGEN': 0, 'COAST': 0, None: 0}
        unvalidated = (live.vehicle_profile or {}).get('unvalidated')
        with (ORIGINAL_1125 / 'telemetry' / 'received.jsonl').open(encoding='utf-8') as fh:
            for line in fh:
                d = json.loads(line)
                if d.get('kind') == 'sample':
                    row = d['row']
                    first = first or row
                    last = row
                    states[bl.classify_drive(row, unvalidated)[0]] += 1
        snap = live.snapshot()
        e = snap['energy']
        self.assertAlmostEqual(e['pack_regen_Wh']['value'], last['charge_Wh'] - first['charge_Wh'], places=6)
        self.assertAlmostEqual(e['pack_discharge_Wh']['value'], last['discharge_Wh'] - first['discharge_Wh'], places=6)
        self.assertGreater(e['cell_charge_Wh']['value'], 0)
        self.assertGreater(e['cell_discharge_Wh']['value'], e['cell_charge_Wh']['value'])
        self.assertEqual(e['meta']['counter_resets'], 0)
        self.assertGreater(states['REGEN'], 0)
        self.assertGreater(states['DRIVE'], 0)
        self.assertEqual(states[None], 0)
        self.assertEqual(live.vehicle_profile['id'], 'tesla-model3-2019-srplus-3d1-v2')   # no brake regeneration
        self.assertEqual(digest(ORIGINAL_1125), before)                                   # read only


if __name__ == '__main__':
    unittest.main()
