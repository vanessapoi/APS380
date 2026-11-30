"""Tests for the single pack-to-cell scaling (--power-ratio), the unified battery SOC options of the bench
(--unified-soc), their TORCS launch environment, the data layer fields and the 3-page display.
No hardware, no serial ports, no TORCS process (the launcher is replaced by mocks)."""
import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import battery_bench as b
import bench_dashboard3 as d3
import bench_live as bl
import power_scaling
from test_bench_dashboard import snap_of
from test_bench_live import Producer, T0

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'aps380_torcs_starter'))
from cell_scaling import CellParameters, scale_to_cell  # noqa: E402
from torcs_live import LiveProcessor  # noqa: E402

PROFILE = json.loads(power_scaling.VEHICLE_PROFILE.read_text(encoding='utf-8'))
LIVE = json.loads(power_scaling.LIVE_SCALING_CONFIG.read_text(encoding='utf-8'))


def parse(*argv):
    with contextlib.redirect_stderr(io.StringIO()):
        return b.parse_args(list(argv))


class PowerRatioTests(unittest.TestCase):
    def test_summary_values_for_0_27(self):
        s = power_scaling.summary_for(0.27, 3.65, 3.5, 50000)
        self.assertAlmostEqual(s['energy_ratio'], 12.775 / 50000, places=15)
        self.assertAlmostEqual(s['k_eff_cell_W_per_pack_W'], 0.27 * 12.775 / 50000, places=15)
        self.assertAlmostEqual(s['virtual_pack_energy_Wh'], 50000 / 0.27, places=6)
        ex = s['examples_A']
        self.assertAlmostEqual(ex['pack_+220kW'], -220e3 * 0.27 * 12.775 / 50000 / 3.65, places=12)   # -4.158 A
        self.assertAlmostEqual(ex['pack_+220kW'], -4.158, places=3)
        self.assertAlmostEqual(ex['pack_+100kW'], -1.890, places=3)
        self.assertAlmostEqual(ex['pack_-51kW'], +0.964, places=3)            # within the +1 A charge limit
        for bad in (0, -0.1, 1.5, float('nan')):
            with self.assertRaises(ValueError):
                power_scaling.summary_for(bad, 3.65, 3.5, 50000)

    def test_ratio_reproduces_the_11_25_gain_path(self):
        """0.06 x gain 4.5 and r = 0.27 request the same cell current (one factor instead of two)."""
        old = CellParameters(**LIVE['cell'], equivalent_pack_energy_Wh=PROFILE['unvalidated']['capacity_Wh'])
        new = CellParameters(**dict(LIVE['cell'], experiment_scale=0.27),
                             equivalent_pack_energy_Wh=PROFILE['unvalidated']['capacity_Wh'])
        for pack_W in (50e3, 100e3, 220e3, -51e3, 300.0):
            self.assertAlmostEqual(scale_to_cell(pack_W, old)['cell_current_unclamped_A'] * 4.5,
                                   scale_to_cell(pack_W, new)['cell_current_unclamped_A'], places=12)

    def test_receiver_uses_r_once_with_the_bench_limits(self):
        limits = b.BenchLimits(eload_max_A=6, charge_max_A=1, discharge_max_A=5).validate()
        scaling, current, summary = power_scaling.for_ratio(0.27, limits)
        self.assertEqual(scaling['cell']['experiment_scale'], 0.27)
        self.assertEqual((current.battery_current_min_A, current.battery_current_max_A), (-5, 1))
        self.assertEqual(summary['power_ratio'], 0.27)
        p = LiveProcessor(power_scaling.VEHICLE_PROFILE.read_bytes(), scaling, True, current)
        self.assertEqual((p.cell.discharge_limit_A, p.cell.charge_limit_A), (5, 1))
        full = scale_to_cell(220e3, p.cell)
        # The telemetry command now equals the bench request (no -2 A prototype clip, no 4.5 gain).
        self.assertAlmostEqual(full['cell_current_command_A'], full['cell_current_unclamped_A'])
        self.assertAlmostEqual(full['cell_current_unclamped_A'], summary['examples_A']['pack_+220kW'], places=9)
        # The shared live config file itself is unchanged.
        self.assertEqual(json.loads(power_scaling.LIVE_SCALING_CONFIG.read_text())['cell']['experiment_scale'], 0.06)


class BenchOptionTests(unittest.TestCase):
    def test_option_rules(self):
        args = parse('--demand', 'torcs', '--power-ratio', '0.27')
        self.assertEqual((args.power_ratio, args.demand_gain, args.unified_soc), (0.27, 1.0, False))
        for argv in (('--power-ratio', '0.27'),                                        # needs torcs
                     ('--demand', 'torcs', '--power-ratio', '0.27', '--demand-gain', '4.5'),
                     ('--demand', 'torcs', '--power-ratio', '0'),
                     ('--demand', 'torcs', '--power-ratio', '1.5'),
                     ('--demand', 'torcs', '--power-ratio', '0.27', '--unified-soc'),  # needs feedback
                     ('--demand', 'torcs', '--propulsion-feedback', '--initial-soc', '0.5', '--unified-soc'),
                     ('--demand', 'torcs', '--torcs', 'g29', '--torcs-profile-dir', 'x')):
            with self.assertRaises(SystemExit, msg=argv):
                parse(*argv)
        args = parse('--demand', 'torcs', '--torcs', 'ai', '--power-ratio', '0.27', '--propulsion-feedback',
                     '--initial-soc', '0.5', '--unified-soc', '--torcs-profile-dir', 'scratch')
        self.assertTrue(args.unified_soc)
        self.assertEqual(args.torcs_profile_dir, Path('scratch'))

    def test_config_records_the_scaling_and_mode(self):
        args = parse('--demand', 'torcs', '--power-ratio', '0.27', '--propulsion-feedback', '--initial-soc', '0.5',
                     '--unified-soc')
        args.scaling_summary = power_scaling.for_ratio(0.27, args.limits)[2]
        cfg = b.bench_config(args)
        self.assertEqual((cfg['power_ratio'], cfg['unified_soc'], cfg['demand_gain']), (0.27, True, 1.0))
        self.assertAlmostEqual(cfg['scaling']['k_eff_cell_W_per_pack_W'], 0.27 * 12.775 / 50000)
        old = b.bench_config(parse('--demand', 'torcs', '--demand-gain', '4.5'))
        self.assertEqual((old['power_ratio'], old['scaling'], old['unified_soc']), (None, None, False))

    def launch(self, *argv):
        """start_torcs with the receiver, profile builder and TORCS process replaced; returns the calls."""
        args = parse(*argv)
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        receiver = mock.MagicMock()
        receiver.port = 5000
        calls = {}
        import torcs_live
        import live_torcs
        with mock.patch.object(torcs_live, 'LiveReceiver', return_value=receiver) as rec, \
                mock.patch.object(live_torcs, 'prepare_launch_profile', return_value=out / 'profile') as prof, \
                mock.patch('subprocess.Popen') as popen, contextlib.redirect_stdout(io.StringIO()):
            feedback = mock.MagicMock() if args.propulsion_feedback else None
            _receiver, _child, demand_fn = b.start_torcs(args, out, feedback)
            calls.update(receiver=rec.call_args, profile=prof.call_args, env=popen.call_args.kwargs['env'],
                         demand_fn=demand_fn)
        return args, calls

    def test_launch_environment(self):
        args, c = self.launch('--demand', 'torcs', '--torcs', 'ai', '--power-ratio', '0.27', '--propulsion-feedback',
                              '--initial-soc', '0.5', '--unified-soc', '--torcs-profile-dir', 'scratch_profile')
        self.assertEqual((c['env']['APS380_MOCK_POWER_LIMIT'], c['env']['APS380_CELL_SOC']), ('1', '1'))
        self.assertEqual(c['profile'].kwargs, {'ai_destination': Path('scratch_profile')})
        self.assertEqual(c['receiver'].kwargs['scaling_config']['cell']['experiment_scale'], 0.27)
        self.assertEqual(c['receiver'].kwargs['current_config'].battery_current_min_A, -args.limits.discharge_max_A)
        self.assertEqual(c['receiver'].kwargs['current_config'].battery_current_max_A, args.limits.charge_max_A)
        args, c = self.launch('--demand', 'torcs', '--torcs', 'ai', '--demand-gain', '4.5', '--propulsion-feedback',
                              '--initial-soc', '0.5')
        self.assertEqual(c['env']['APS380_MOCK_POWER_LIMIT'], '1')
        self.assertNotIn('APS380_CELL_SOC', c['env'])                                 # default: off
        self.assertNotIn('scaling_config', c['receiver'].kwargs)                      # the 11/25 path unchanged
        self.assertEqual(c['profile'].args, ('ai',))


class DataAndDisplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def run_folder(self, unified, ratio=0.27):
        p = Producer(self.root / ('u' if unified else 'm'))
        cfg = dict(p.config, demand_gain=1.0, power_ratio=ratio, unified_soc=unified,
                   scaling=power_scaling.summary_for(ratio, 3.65, 3.5, 50000))
        (p.run / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
        (p.run / 'telemetry' / 'scaling_config.json').write_text(
            json.dumps(dict(LIVE, cell=dict(LIVE['cell'], experiment_scale=ratio))), encoding='utf-8')
        (p.run / 'telemetry' / 'vehicle_profile.json').write_text(json.dumps(PROFILE), encoding='utf-8')
        echo = {'vehicle_limit_battery_soc': 0.749, 'vehicle_limit_cell_soc_mode': True,
                'battery_state_source': 'cell'} if unified else {'battery_state_source': 'pack_model'}
        p.row_extra = lambda host: echo
        return p

    def test_snapshot_fields_and_scaling_info(self):
        p = self.run_folder(True)
        end = p.drive(T0, 2.0)
        snap = snap_of(p.run, end)
        self.assertEqual(snap['vehicle']['battery_soc_torcs']['value'], 0.749)
        self.assertEqual(snap['vehicle']['battery_state_source']['value'], 'cell')
        self.assertEqual((snap['run']['unified_soc'], snap['run']['power_ratio']), (True, 0.27))
        info = d3.scaling_info(snap['run']['folder'], json.loads((p.run / 'config.json').read_text()))
        self.assertAlmostEqual(info['ratio'], 0.27)
        self.assertAlmostEqual(info['virtual_pack_Wh'], 50000 / 0.27)
        self.assertIn('--power-ratio 0.27', info['source'])
        # 11/25-style run: experiment scale 0.06 x demand gain 4.5 is the same ratio.
        legacy = json.loads((p.run / 'config.json').read_text())
        legacy.update(demand_gain=4.5, power_ratio=None)
        (p.run / 'telemetry' / 'scaling_config.json').write_text(json.dumps(LIVE), encoding='utf-8')
        info = d3.scaling_info(p.run, legacy)
        self.assertAlmostEqual(info['ratio'], 0.27)
        self.assertIn('0.06 x demand gain 4.5', info['source'])
        self.assertIsNone(d3.scaling_info(self.root / 'nowhere', {}))

    def test_unified_view_and_pages(self):
        p = self.run_folder(True)
        end = p.drive(T0, 2.0)
        snap = snap_of(p.run, end)
        cfg = json.loads((p.run / 'config.json').read_text())
        ctx = {'mode': d3.run_mode(snap), 'config': cfg, 'scaling': d3.scaling_info(p.run, cfg)}
        uni = d3.unified_view(snap, ctx['scaling'])
        self.assertEqual(uni['state'], 'UNIFIED')
        self.assertAlmostEqual(uni['diff_pp'], (0.749 - 0.75) * 100)
        view = d3.Page1Model.build(snap, ctx)
        self.assertEqual(view['tiles']['soc']['title'], 'BATTERY SOC (CELL CC)')
        self.assertEqual(view['tiles']['soc']['sub'], 'TORCS uses this SOC')
        self.assertEqual(view['cards']['pack']['kind'], 'SIMULATED · SOC = CELL')
        self.assertEqual(view['cards']['pack']['soc']['text'], '74.9')                # the echoed cell SOC
        self.assertIn('k_eff', view['scaling']['text'])
        self.assertIn('requested', view['cards']['cell']['currents'])
        # Producer: pack +10 kW -> cell -0.69 W -> -0.189 A with r = 0.27
        self.assertIn('cell -0.69 W', view['scaling']['text'])
        page2 = d3.Page2Model.build(snap, {}, ctx)
        rows = {r['label']: r for r in page2['table']}
        self.assertEqual(rows['TORCS battery state']['text'], 'cell SOC (unified)')
        self.assertEqual(rows['TORCS echo − cell CC-SOC']['text'], '-0.10 %p')
        variables = {sym: v for sym, _m, v in page2['variables']}
        self.assertEqual(variables['E_virt'], '185 kWh')
        page3 = d3.Page3Model.build(snap, {}, ctx)
        self.assertIn('--power-ratio 0.27', page3['scaling_source'])

    def test_independent_mode_is_labelled(self):
        p = self.run_folder(False)
        end = p.drive(T0, 2.0)
        snap = snap_of(p.run, end)
        cfg = json.loads((p.run / 'config.json').read_text())
        ctx = {'mode': d3.run_mode(snap), 'config': cfg, 'scaling': d3.scaling_info(p.run, cfg)}
        self.assertEqual(d3.unified_view(snap, ctx['scaling'])['state'], 'INDEPENDENT')
        view = d3.Page1Model.build(snap, ctx)
        self.assertEqual(view['tiles']['soc']['title'], 'CELL SOC (CC ESTIMATE)')
        self.assertEqual(view['cards']['pack']['kind'], 'SIMULATED · SOC = PACK MODEL')
        self.assertEqual(view['cards']['pack']['soc']['text'], '60.0')                # the pack model (Producer)

    def test_replay_and_mock_never_read_as_a_live_cell_check(self):
        p = self.run_folder(True)
        (p.run / d3.REPLAY_MARKER).write_text('{}', encoding='utf-8')
        end = p.drive(T0, 2.0)
        snap = snap_of(p.run, end)
        cfg = json.loads((p.run / 'config.json').read_text())
        ctx = {'mode': d3.run_mode(snap), 'config': cfg, 'scaling': d3.scaling_info(p.run, cfg)}
        view = d3.Page1Model.build(snap, ctx)
        self.assertEqual(view['tiles']['soc']['sub'], 'TORCS used it (recorded)')
        rows = {r['label']: r for r in d3.Page2Model.build(snap, {}, ctx)['table']}
        self.assertEqual(rows['TORCS battery state']['text'], 'cell SOC (unified) · recorded')
        q = Producer(self.root / 'mockrun', device='mock')
        cfg = dict(q.config, unified_soc=True, power_ratio=0.27)
        (q.run / 'config.json').write_text(json.dumps(cfg), encoding='utf-8')
        q.row_extra = lambda host: {'vehicle_limit_battery_soc': 0.75, 'battery_state_source': 'cell'}
        end = q.drive(T0, 2.0)
        snap = snap_of(q.run, end)
        view = d3.Page1Model.build(snap, {'mode': d3.run_mode(snap), 'config': cfg, 'scaling': None})
        self.assertEqual(view['tiles']['soc']['sub'], 'TORCS uses this SOC (MOCK cell)')


class HudFrameTests(unittest.TestCase):
    def test_hud_frame_uses_the_bench_ratio_and_limits(self):
        """The TORCS HUD frame, the telemetry row and the bench demand carry the same r and limits."""
        from driver_feedback import DriverFeedback
        from test_torcs_live import accept, packet
        limits = b.BenchLimits(eload_max_A=6, charge_max_A=1, discharge_max_A=5).validate()
        scaling, current, summary = power_scaling.for_ratio(0.27, limits)
        p = LiveProcessor(power_scaling.VEHICLE_PROFILE.read_bytes(), scaling, True, current)
        row = accept(p, packet(p, .02, power=220000.0))
        values = [float(x) for x in DriverFeedback().encode(p, 1, now=row['received_qpc_s'] + .01).decode().split()[5:]]
        expected = -220000.0 * summary['k_eff_cell_W_per_pack_W'] / 3.65
        self.assertAlmostEqual(row['cell_current_unclamped_A'], expected, places=12)
        self.assertAlmostEqual(row['cell_current_command_A'], expected, places=12)    # no -2 A prototype clip
        self.assertAlmostEqual(values[14], expected, places=6)                       # HUD unclamped
        self.assertAlmostEqual(values[15], expected, places=6)                       # HUD command
        self.assertEqual((values[16], values[17], values[20]), (5.0, 1.0, 0.27))     # HUD bounds and ratio


if __name__ == '__main__':
    unittest.main()
