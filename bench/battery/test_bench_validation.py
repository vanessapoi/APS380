"""Tests for bench_validation.py (Page 2 metrics): agreement with the P0-3 offline analysis, incremental
behaviour, resets and missing data. Synthetic runs only, in temporary folders (plus a read-only 11/25 check)."""
import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

import analyze_bench_run as an
import bench_live as bl
import bench_validation as bv
from test_analyze_bench_run import make_run
from test_bench_live import ORIGINAL_1125, Producer, T0


def follow(run, **kw):
    """BenchLive + accumulator over a whole run folder (optionally re-reading as the files grow)."""
    live = bl.BenchLive(run_dir=run, clock=lambda: 0.0, backfill_bytes=None, **kw)
    acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
    live.add_listener(acc)
    while any(live.poll().values()):
        pass
    acc.finish()
    return live, acc


def p03(run, out):
    with redirect_stdout(io.StringIO()):
        return an.analyze_run(run, out, plots=False)


class ParityTests(unittest.TestCase):
    """The live metrics use the P0-3 definitions: same sample sets, same numbers."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def assert_parity(self, live_summary, offline):
        for comparison, segments in offline['current_tracking']['metrics'].items():
            for segment, m in segments.items():
                lm = live_summary['tracking']['metrics'][comparison][segment]
                with self.subTest(comparison=comparison, segment=segment):
                    self.assertEqual(lm['n'], m['n'])
                    for key in ('MAE_A', 'RMSE_A', 'bias_A', 'MAE_percent_full_scale'):
                        self.assertAlmostEqual(lm[key], m[key], places=9)
                    self.assertAlmostEqual(lm['max_abs_A'], m['max_abs_A'], places=12)
                    self.assertAlmostEqual(lm['p95_abs_A'], m['p95_abs_A'], delta=0.00026)   # half a 0.5 mA bin
        delay, offline_delay = live_summary['tracking']['delay'], offline['current_tracking']['delay']
        if offline_delay.get('basis') == 'estimate':
            self.assertEqual(delay['best_lag_s'], offline_delay['best_lag_s'])
            self.assertAlmostEqual(delay['rmse_at_best_A'], offline_delay['rmse_at_best_A'], places=9)
            self.assertEqual(delay['at_search_edge'], offline_delay['at_search_edge'])

    def test_tracking_metrics_and_delay_match_p03(self):
        run = make_run(self.root, delay_s=0.2)
        _live, acc = follow(run)
        s = acc.summary()
        self.assert_parity(s, p03(run, self.root / 'out'))
        self.assertAlmostEqual(s['tracking']['delay']['best_lag_s'], 0.2, delta=0.06)
        self.assertTrue(s['tracking']['delay']['reliable'])

    def test_sign_gain_clamp_and_kcl(self):
        run = make_run(self.root, gain=6.0, kcl_offset=0.004)               # +0.2 A x 6 = 1.2 A > charge_max 1 A
        _live, acc = follow(run)
        s = acc.summary()
        offline = p03(run, self.root / 'out')
        self.assertEqual(s['scaling']['stage_clamp']['above_charge_max'],
                         offline['power_profile']['stage_clamp']['above_charge_max'])
        self.assertGreater(s['scaling']['stage_clamp']['above_charge_max'], 0)
        self.assertEqual(s['scaling']['gain_check']['outside_tolerance'], 0)
        self.assertAlmostEqual(s['scaling']['gain_check']['median_ratio'], 6.0, delta=6e-4)
        self.assertAlmostEqual(s['sensing']['kcl_residual_A']['median'], 0.004, delta=0.00026)  # PSU-eload-cell
        self.assertAlmostEqual(s['sensing']['pre_arm_offsets_A']['i_cell'], -0.016, delta=0.00026)
        self.assert_parity(s, offline)

    def test_steady_and_transient_are_separated(self):
        _live, acc = follow(make_run(self.root, delay_s=0.2))
        m = acc.summary()['tracking']['metrics']['measured_minus_requested']
        self.assertLess(m['steady_request']['MAE_A'], 1e-9)
        self.assertGreater(m['transient']['MAE_A'], 0.05)
        self.assertEqual(m['steady_request']['n'] + m['transient']['n'], m['all']['n'])

    def test_incremental_reading_gives_the_batch_result(self):
        run = make_run(self.root)
        _live, batch = follow(run)
        _live, chunked = follow(run, max_read_bytes=3000)                    # many small reads
        self.assertEqual(json.dumps(batch.summary(), sort_keys=True, default=str),
                         json.dumps(chunked.summary(), sort_keys=True, default=str))

    @unittest.skipUnless((ORIGINAL_1125 / 'control.jsonl').exists(), '2026-11-25 logs not present')
    def test_real_run_matches_p03(self):
        _live, acc = follow(ORIGINAL_1125)                                   # read only
        s = acc.summary()
        offline = p03(ORIGINAL_1125, self.root / 'out')
        self.assert_parity(s, offline)
        fit, ofit = s['sensing']['ch1_vs_setpoint']['fit'], \
            offline['battery_sensing']['eload_ch1_vs_setpoint_steady']['linear_fit_setpoint_gt_0p2A']
        self.assertAlmostEqual(fit['slope'], ofit['slope'], places=9)
        self.assertAlmostEqual(fit['intercept_A'], ofit['intercept_A'], places=9)
        limit = offline['vehicle']['power_limit']
        self.assertAlmostEqual(s['limits']['state_limited_fraction'], limit['state_limited_fraction_of_samples'])
        self.assertAlmostEqual(s['limits']['sop_limited_fraction'], limit['sop_limited_fraction_of_samples'])
        self.assertGreater(s['limits']['state_limited_fraction'], 0.15)       # the FAULT_STALE latch of 14:50
        sat = offline['power_profile']['eload_saturation']
        self.assertEqual(s['scaling']['eload_saturation']['saturated_samples'], sat['saturated_samples'])


class BehaviourTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_limit_causes_and_ocv_checks(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        for k in range(10):
            p.telemetry(end + k * 0.02, -0.5, state='ACTIVE', requested=0.8, applied=0.8)
        for k in range(10, 15):
            p.telemetry(end + k * 0.02, -0.5, state='FAULT_STALE', requested=1.0, applied=0.0)
        p.event(end + 1, 'OCV_CHECK', ocv_soc=0.40, cc_soc=0.45, soc_difference_pp=5.0, qualification='approximate')
        _live, acc = follow(p.run)
        s = acc.summary()
        total = s['limits']['samples']
        self.assertEqual(round(s['limits']['sop_limited_fraction'] * total), 10)
        self.assertEqual(round(s['limits']['state_limited_fraction'] * total), 5)
        self.assertEqual(s['limits']['min_requested_fraction_active'], 0.8)
        self.assertEqual(s['ocv_checks'][-1]['soc_difference_pp'], 5.0)

    def test_missing_values_are_not_counted_and_empty_runs_are_not_available(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')                                  # tracking counts connected samples only
        end = p.drive(T0, 2.0)
        _live, acc = follow(p.run)
        before = acc.summary()['tracking']['metrics']['measured_minus_requested']['all']['n']
        self.assertGreater(before, 10)
        q = Producer(self.root / 'nan')
        q.event(T0 - 1, 'CELL_CONNECTED')
        end = q.drive(T0, 2.0)
        t_ms, i_eload = q.data(end, math.nan)
        q.cycle(end + 0.003, t_ms, math.nan, i_eload, request=-1.0)
        _live, acc = follow(q.run)
        self.assertEqual(acc.summary()['tracking']['metrics']['measured_minus_requested']['all']['n'], before)
        empty = self.root / 'empty'
        empty.mkdir()
        _live, acc = follow(empty)
        s = acc.summary()
        self.assertEqual(s['tracking']['metrics']['measured_minus_requested'], {})
        self.assertEqual(s['tracking']['delay']['basis'], 'not_available')
        self.assertFalse(s['tracking']['delay']['reliable'])
        self.assertIsNone(s['sensing']['kcl_residual_A'])
        self.assertIsNone(s['scaling']['latest_chain'])

    def test_a_large_gain_mismatch_is_not_reported_as_a_median(self):
        p = Producer(self.root / 'run', gain=1.0)                          # config says x1
        p.drive(T0, 2.0, pre_gain=-0.5, gain=4.0)                          # the logs show x4
        _live, acc = follow(p.run)
        g = acc.summary()['scaling']['gain_check']
        self.assertIsNone(g['median_ratio'])
        self.assertTrue(g['median_outside_range'])
        self.assertEqual(g['outside_tolerance'], g['compared'])

    def test_run_change_and_file_restart_reset_the_metrics(self):
        root = self.root / 'runs'
        a = Producer(root / '20990101_000000', started='2099-01-01T00:00:00')
        a.drive(T0, 3.0)
        live = bl.BenchLive(root=root, clock=lambda: 0.0)
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        live.poll()
        self.assertGreater(acc.summary()['coverage']['cycles'], 0)
        b = Producer(root / '20990101_010000', started='2099-01-01T01:00:00')
        live.poll()
        self.assertEqual(live.run_dir.name, b.run.name)
        self.assertEqual(acc.summary()['coverage']['cycles'], 0)                # nothing of run A remains
        b.drive(T0, 1.0)
        live.poll()
        self.assertGreater(acc.summary()['coverage']['cycles'], 0)
        b.paths['control'].write_text('', encoding='utf-8')                     # control log restarted
        live.poll()
        self.assertEqual(acc.summary()['coverage']['cycles'], 0)


if __name__ == '__main__':
    unittest.main()
