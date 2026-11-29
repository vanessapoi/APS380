"""Tests for bench_dashboard.py: display model without Tk, and the Tk app with a hidden window.

Logs come from the mock producer of test_bench_live.py (and a read-only 11/25 replay when present);
everything is written to temporary folders. No ports, no instruments, no TORCS.
"""
import gc
import hashlib
import json
import tempfile
import tracemalloc
import unittest
from pathlib import Path

import bench_dashboard as bd
import bench_live as bl
import bench_validation as bv
from test_bench_live import ORIGINAL_1125, Producer, T0


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def snap_of(run, now, **kw):
    live = bl.BenchLive(run_dir=run, clock=Clock(now), **kw)
    live.poll()
    return live.snapshot(now=now)


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_live_monitoring_values_units_and_sources(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 2.0, pre_gain=-0.5, gain=2.0)
        view = bd.MainPageModel.build(snap_of(p.run, end))
        tiles = view['tiles']
        self.assertEqual((tiles['soc']['text'], tiles['soc']['unit'], tiles['soc']['state']), ('75.0', '%', 'live'))
        self.assertIn('ESTIMATE', tiles['soc']['detail'])
        self.assertEqual((tiles['fraction']['text'], tiles['fraction']['unit']), ('100.0', '%'))
        self.assertIn('requested by SOP 100.0 %', tiles['fraction']['sub'])
        self.assertEqual((tiles['voltage']['text'], tiles['voltage']['unit']), ('3.700', 'V'))
        self.assertIn('MEASURED · ESP32 INA3221', tiles['voltage']['detail'])
        self.assertEqual(tiles['current']['text'], '-1.000')
        self.assertIn('start 80.0 %', tiles['soc']['sub'])
        values = view['values']
        self.assertEqual((values['speed']['text'], values['speed']['unit']), ('72.0', 'km/h'))
        self.assertIn('SIMULATED · TORCS', values['speed']['detail'])
        self.assertEqual(values['requested']['kind'], 'COMMANDED')
        self.assertEqual(values['power']['kind'], 'COMPUTED')
        self.assertEqual(values['sop']['text'], '15.20')
        self.assertEqual(values['temperature']['text'], bl.NOT_AVAILABLE)
        self.assertIn('RTD', values['temperature']['detail'])
        status = view['status']
        self.assertEqual((status['bench']['role'], status['bench']['text']), ('good', 'RUNNING'))
        self.assertEqual((status['esp32']['role'], status['esp32']['text']), ('good', 'OK'))
        self.assertEqual((status['limiter']['role'], status['limiter']['text']), ('good', 'ACTIVE'))
        self.assertEqual((status['propulsion']['role'], status['propulsion']['text']), ('good', 'FULL PROPULSION'))
        self.assertEqual(view['header']['chip']['text'], 'LIVE')
        self.assertIn('hardware', view['header']['run'])

    def test_sop_limiting_and_limiter_blocking_are_distinct(self):
        p = Producer(self.root / 'sop')
        end = p.drive(T0, 1.0)
        p.telemetry(end, -0.5, state='ACTIVE', requested=0.62, applied=0.62)
        view = bd.MainPageModel.build(snap_of(p.run, end + 0.01))
        self.assertEqual((view['status']['propulsion']['role'], view['status']['propulsion']['text']),
                         ('warning', 'LIMITED BY SOP'))
        self.assertIn('62.0 %', view['status']['propulsion']['detail'])
        self.assertEqual(view['status']['limiter']['role'], 'good')            # the limiter itself is healthy
        q = Producer(self.root / 'stale')
        end = q.drive(T0, 1.0)
        q.telemetry(end, -0.5, state='FAULT_STALE', requested=1.0, applied=0.0)
        view = bd.MainPageModel.build(snap_of(q.run, end + 0.01))
        prop = view['status']['propulsion']
        self.assertEqual((prop['role'], prop['text']), ('critical', 'BLOCKED BY LIMITER (FAULT_STALE)'))
        self.assertIn('not by the SOP model', prop['detail'])
        self.assertIn('RESET POWER', view['status']['limiter']['detail'])
        self.assertEqual(view['values']['pedals']['text'], '50 / 0')
        self.assertEqual((view['status']['limiter']['role'], view['status']['limiter']['text']),
                         ('critical', 'FAULT_STALE'))
        self.assertEqual(view['tiles']['fraction']['text'], '0.0')
        self.assertIn('requested by SOP 100.0 %', view['tiles']['fraction']['sub'])

    def test_missing_stale_ended_and_clock_mismatch(self):
        p = Producer(self.root / 'run')
        t_ms, i_eload = p.data(T0 + 0.1, -0.25)
        p.cycle(T0 + 0.103, t_ms, -0.25, i_eload)
        p.paths['telemetry'].unlink()                                        # manual mode: no TORCS
        view = bd.MainPageModel.build(snap_of(p.run, T0 + 0.2))
        self.assertEqual(view['tiles']['soc']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(view['tiles']['soc']['state'], 'na')
        self.assertEqual(view['tiles']['fraction']['state'], 'na')
        self.assertEqual(view['status']['propulsion']['text'], 'NO FEEDBACK')
        self.assertEqual(view['status']['limiter']['text'], 'NOT AVAILABLE')
        self.assertEqual(view['tiles']['current']['state'], 'live')
        stale = bd.MainPageModel.build(snap_of(p.run, T0 + 30))
        self.assertEqual(stale['tiles']['current']['state'], 'stale')
        self.assertIn('STALE', stale['tiles']['current']['detail'])
        self.assertEqual(stale['header']['chip']['text'], 'STALE')
        self.assertIn('(stale)', stale['status']['bench']['text'])
        self.assertEqual(stale['status']['bench']['role'], 'neutral')
        mismatch = bd.MainPageModel.build(snap_of(p.run, T0 - 1000))          # log from before a reboot
        self.assertEqual(mismatch['header']['chip']['role'], 'warning')
        self.assertIn('another clock', mismatch['header']['chip']['detail'])
        self.assertNotEqual(mismatch['tiles']['current']['state'], 'live')
        p.event(T0 + 1, 'SOC_FINAL', soc=0.7, exit_clean=True)
        ended = bd.MainPageModel.build(snap_of(p.run, T0 + 30))
        self.assertEqual(ended['header']['chip']['text'], 'ENDED')
        self.assertEqual(ended['tiles']['current']['state'], 'ended')
        self.assertIn('LAST VALUE', ended['tiles']['current']['detail'])

    def test_waiting_and_invalid_lines(self):
        empty = self.root / 'empty'
        empty.mkdir()
        view = bd.MainPageModel.build(snap_of(empty, T0))
        self.assertEqual(view['header']['chip']['text'], 'WAITING')
        self.assertEqual(view['status']['bench']['text'], 'NO DATA')
        p = Producer(self.root / 'bad')
        end = p.drive(T0, 0.5)
        p.write('control', '{"broken": \n')
        p.write('telemetry', 'not json\n')
        view = bd.MainPageModel.build(snap_of(p.run, end))
        self.assertEqual(view['header']['chip']['text'], 'LIVE')               # bad lines are skipped, counted

    def test_plot_window_end(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        self.assertEqual(bd.MainPageModel.plot_end(snap_of(p.run, end)), end)
        stale_end = bd.MainPageModel.plot_end(snap_of(p.run, end + 100))
        self.assertLess(stale_end, end + 1)                                    # old data is not slid to "now"


class MathModelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_page2_without_data_shows_not_available(self):
        empty = self.root / 'empty'
        empty.mkdir()
        snap = snap_of(empty, T0)
        acc = bv.ValidationAccumulator()
        view = bd.MathPageModel.build(snap, acc.summary())
        self.assertTrue(all(row['cells'] == ['-'] * 6 and row['state'] == 'na' for row in view['tracking']['rows']))
        self.assertTrue(view['tracking']['delay'].startswith('NOT RELIABLE'))
        self.assertIn('not instrument accuracy', view['tracking']['note'])
        self.assertEqual(view['scaling']['stages'][0]['value'], bl.NOT_AVAILABLE)
        sensing = {r['label']: r for r in view['sensing']}
        self.assertEqual(sensing['BK8500 readback']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(sensing['PSU readback']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(sensing['CH1 e-load']['text'], bl.NOT_AVAILABLE)
        soc = {r['label']: r for r in view['soc']}
        self.assertEqual(soc['Last OCV CHECK']['text'], bl.NOT_AVAILABLE)
        self.assertEqual(view['ocv_points'], [])

    def scope_of(self, run, **kw):
        live = bl.BenchLive(run_dir=run, clock=Clock(T0), **kw)
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        return live, acc

    def test_metric_scope_full_partial_and_reading_history(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        p.drive(T0, 30.0)
        # Attached to a running bench without --from-start: only the recent part is read.
        live, acc = self.scope_of(p.run, backfill_bytes=50_000)
        while any(live.poll().values()):
            pass
        view = bd.MathPageModel.build(live.snapshot(), acc.summary())
        self.assertEqual((view['scope']['text'], view['scope']['role']), ('PARTIAL RUN', 'warning'))
        self.assertIn('--from-start', view['scope']['detail'])
        self.assertIn('since the dashboard attached', view['coverage'])
        # --from-start: the whole run, but only once the history has been read.
        live, acc = self.scope_of(p.run, backfill_bytes=None, max_read_bytes=20_000)
        live.poll()
        reading = bd.MathPageModel.build(live.snapshot(), acc.summary())
        self.assertEqual(reading['scope']['text'], 'FULL RUN (READING HISTORY)')
        self.assertIn('still to read', reading['scope']['detail'])
        while any(live.poll().values()):
            pass
        full = bd.MathPageModel.build(live.snapshot(), acc.summary())
        self.assertEqual((full['scope']['text'], full['scope']['role']), ('FULL RUN', 'good'))
        self.assertIn('since the start of the run', full['coverage'])
        empty = self.root / 'empty'
        empty.mkdir()
        live, acc = self.scope_of(empty)
        live.poll()
        self.assertEqual(bd.MathPageModel.build(live.snapshot(), acc.summary())['scope']['text'], 'NO DATA')

    def test_restarted_logs_are_read_in_full_again(self):
        p = Producer(self.root / 'run')
        p.drive(T0, 30.0)
        live, acc = self.scope_of(p.run, backfill_bytes=50_000)
        while any(live.poll().values()):
            pass
        self.assertEqual(bd.MathPageModel.scope(live.snapshot())['text'], 'PARTIAL RUN')
        for name in ('control', 'telemetry'):                                  # both logs start again
            p.paths[name].write_text('', encoding='utf-8')
        p.drive(T0 + 100, 2.0)
        while any(live.poll().values()):
            pass
        self.assertEqual(bd.MathPageModel.scope(live.snapshot())['text'], 'FULL RUN')

    def test_from_start_option(self):
        self.assertTrue(bd.parse_args(['--from-start']).from_start)
        self.assertFalse(bd.parse_args([]).from_start)
        self.assertTrue(bd.parse_args(['--page2-window', '--geometry2', '1920x1080+1920+0']).page2_window)

    def test_page2_rows_label_kinds_and_ocv_is_an_estimate(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 3.0, pre_gain=-0.5, gain=2.0)
        p.event(end, 'OCV_CHECK', ocv_soc=0.40, cc_soc=0.45, soc_difference_pp=5.0, qualification='approximate')
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        live.poll()
        view = bd.MathPageModel.build(live.snapshot(now=end + 0.01), acc.summary())
        sensing = {r['label']: r for r in view['sensing']}
        self.assertEqual(sensing['CH3 cell']['kind'], 'MEASURED')
        self.assertEqual(sensing['KCL residual (now)']['text'], '+4.0 mA')
        self.assertEqual(sensing['BK8500 readback']['text'], bl.NOT_AVAILABLE)          # never the command
        soc = {r['label']: r for r in view['soc']}
        self.assertEqual(soc['Last OCV CHECK']['text'], '+5.00 %p (OCV 40.0 %)')
        self.assertEqual(soc['Last OCV CHECK']['kind'], 'APPROXIMATE')
        self.assertIn('not ground truth', soc['Last OCV CHECK']['detail'])
        self.assertEqual(view['ocv_points'], [(end, 40.0)])
        stages = {s['stage']: s for s in view['scaling']['stages']}
        self.assertEqual(stages['TORCS raw demand']['value'], '-0.500 A')
        self.assertEqual(stages['x demand gain']['value'], '-1.000 A')
        self.assertEqual(stages['Measured (ESP32 CH3)']['kind'], 'MEASURED')
        self.assertEqual(view['tracking']['rows'][0]['state'], 'live')
        self.assertIn('old', view['scaling']['note'])                                # the sample's age is shown
        stale = bd.MathPageModel.build(live.snapshot(now=end + 60), acc.summary())
        self.assertIn('(STALE)', stale['scaling']['note'])
        shown = [s for s in stale['scaling']['stages'] if s['value'] != bl.NOT_AVAILABLE]
        self.assertTrue(shown and all(s['state'] == 'stale' for s in shown))          # dimmed, not live


def memory_bytes():
    """Private bytes of this process on Windows (cheap, includes Tk/matplotlib); None elsewhere."""
    try:
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                        ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
                        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
                        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                        ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t),
                        ('PrivateUsage', ctypes.c_size_t)]
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE          # 64-bit pseudo-handle, not a C int
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        if not psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return None
        return counters.PrivateUsage
    except (AttributeError, OSError):
        return None


def tk_available():
    try:
        import tkinter
        root = tkinter.Tk()
        root.destroy()
        return True
    except Exception:
        return False


def digest(folder):
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob('*')) if p.is_file()}


@unittest.skipUnless(tk_available(), 'Tk display not available')
class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def app(self, live, threaded=False, **kw):
        source = bd.LiveSource(live, period_s=0.05, threaded=threaded)
        app = bd.DashboardApp(source, geometry='1400x820', **kw)
        app.root.withdraw()
        self.addCleanup(app.close)
        return app, source

    def test_widgets_show_the_model(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 2.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        app, source = self.app(live)
        source.poll_now()
        view = app.tick()
        page = app.pages[0]
        self.assertEqual(page.tiles['voltage']['value'].cget('text'), '3.700 V')
        self.assertEqual(page.values['temperature']['value'].cget('text'), bl.NOT_AVAILABLE)
        self.assertIn('LIVE', app.data_chip.cget('text'))
        self.assertIn('FULL PROPULSION', page.chips['propulsion']['chip'].cget('text'))
        self.assertEqual(page.chips['propulsion']['chip'].cget('bg'), bd.THEME['good'])
        x, y = page.lines['cell_current_A'][0].get_data()
        self.assertGreater(len(x), 5)
        self.assertLessEqual(max(x), 0.0)                                      # time axis ends at the latest data
        self.assertEqual(view['tiles']['soc']['state'], 'live')

    def test_run_change_clears_old_data_and_close_stops_the_reader(self):
        a = Producer(self.root / 'runs' / '20990101_000000', started='2099-01-01T00:00:00')
        end = a.drive(T0, 2.0)
        clock = Clock(end)
        live = bl.BenchLive(root=self.root / 'runs', clock=clock)
        app, source = self.app(live, threaded=True)
        source.poll_now()
        app.tick()
        self.assertEqual(app.pages[0].tiles['voltage']['value'].cget('text'), '3.700 V')
        before = digest(a.run)
        Producer(self.root / 'runs' / '20990101_010000', started='2099-01-01T01:00:00')   # new run, no data yet
        source.poll_now()
        app.tick()
        page = app.pages[0]
        self.assertIn('New run 20990101_010000', app.banner.cget('text'))
        self.assertEqual(page.tiles['voltage']['value'].cget('text'), bl.NOT_AVAILABLE)   # nothing from run A
        self.assertIn('WAITING', app.data_chip.cget('text'))
        x, _y = page.lines['cell_current_A'][0].get_data()
        self.assertEqual(len(x), 0)
        app.close()
        self.assertFalse(source.thread.is_alive())
        self.assertIsNone(app.tick())
        self.assertEqual(digest(a.run), before)                                # the GUI wrote nothing

    def test_long_running_memory_is_bounded(self):
        p = Producer(self.root / 'run')
        clock = Clock(T0)
        live = bl.BenchLive(run_dir=p.run, clock=clock, buffer_sizes={
            'esp32': 600, 'cycles': 600, 'commands': 1200, 'telemetry': 1500, 'events': 100})
        app, source = self.app(live, plot_ms=200)
        start = T0
        traced = memory_bytes() is None                                         # tracemalloc only off Windows
        if traced:
            tracemalloc.start()
        try:
            for i in range(240):                                               # 240 s of bench data
                start = p.drive(start, 1.0)
                clock.now = start
                source.poll_now()
                if i % 3 == 0:
                    app.last_plot = 0.0                                        # plots every third tick, as 150/500 ms
                app.tick()
                app.root.update()
                if i == 80:                                                    # buffers are full from here on
                    gc.collect()
                    warm = tracemalloc.get_traced_memory()[0] if traced else memory_bytes()
            gc.collect()
            grown = (tracemalloc.get_traced_memory()[0] if traced else memory_bytes()) - warm
        finally:
            if traced:
                tracemalloc.stop()
        self.assertLessEqual(live.buf.sizes()['telemetry'], 1500)
        self.assertLessEqual(live.buf.sizes()['cycles'], 600)
        self.assertLess(grown, 15e6, f'memory grew by {grown / 1e6:.1f} MB over 160 s after warm-up')

    def test_page2_window_shares_the_reader_and_closes_independently(self):
        p = Producer(self.root / 'run')
        p.event(T0 - 1, 'CELL_CONNECTED')
        end = p.drive(T0, 3.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end + 0.01))
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        source = bd.LiveSource(live, period_s=0.05, threaded=True, validation=acc)
        app = bd.DashboardApp(source, geometry='1400x820', window_pages=(bd.MathPage,), window_geometry='1400x820')
        app.root.withdraw()
        self.addCleanup(app.close)
        self.assertEqual(len(live.listeners), 1)                                      # one reader, one accumulator
        self.assertEqual([type(p).__name__ for p in app.visible_pages()], ['MainPage', 'MathPage'])
        source.poll_now()
        app.last_plot = 0.0
        app.tick()
        main_view, math_view = app.last_views
        # Same snapshot on both pages: the same cell voltage, current and limiter state.
        self.assertEqual(main_view['tiles']['voltage']['text'] + ' V',
                         {r['label']: r for r in math_view['sensing']}['Cell voltage']['text'])
        self.assertEqual(main_view['tiles']['current']['text'] + ' A',
                         {r['label']: r for r in math_view['sensing']}['CH3 cell']['text'])
        self.assertEqual(main_view['status']['limiter'], math_view['chips']['limiter'])
        self.assertEqual(main_view['status']['propulsion'], math_view['chips']['propulsion'])
        self.assertIn('LIVE', app.windows[0]['chip'].cget('text'))
        self.assertIn('FULL RUN', app.windows[0]['page'].scope_chip.cget('text'))      # small run, read in full
        window = app.windows[0]['window']
        app._close_window(app.windows[0])                                            # close only Page 2
        self.assertFalse(window.winfo_exists())
        self.assertEqual([type(p).__name__ for p in app.visible_pages()], ['MainPage'])
        self.assertIsNotNone(app.tick())                                             # main window keeps running
        self.assertTrue(source.thread.is_alive())
        app.close()
        self.assertFalse(source.thread.is_alive())
        self.assertIsNone(app.tick())

    def test_page2_tab_refreshes_only_when_selected(self):
        p = Producer(self.root / 'run')
        end = p.drive(T0, 1.0)
        live = bl.BenchLive(run_dir=p.run, clock=Clock(end))
        acc = bv.ValidationAccumulator(config_fn=lambda: live.config)
        live.add_listener(acc)
        app, source = self.app(live)
        source.validation = acc
        source.poll_now()
        self.assertEqual([type(p).__name__ for p in app.visible_pages()], ['MainPage'])
        app.notebook.select(1)
        self.assertEqual([type(p).__name__ for p in app.visible_pages()], ['MathPage'])
        view = app.tick()
        self.assertIn('tracking', view)

    @unittest.skipUnless((ORIGINAL_1125 / 'control.jsonl').exists(), '2026-11-25 logs not present')
    def test_replay_of_1125_shows_fault_stale_then_full_propulsion(self):
        out = self.root / '20261125_145051'
        (out / 'esp32').mkdir(parents=True)
        (out / 'telemetry').mkdir()
        (out / 'config.json').write_bytes((ORIGINAL_1125 / 'config.json').read_bytes())
        lines = {}
        for rel, n in (('control.jsonl', 4000), ('telemetry/received.jsonl', 5000), ('esp32/raw.log', 1200)):
            with (ORIGINAL_1125 / rel).open('rb') as fh:
                lines[rel] = [fh.readline() for _ in range(n)]
        clock = Clock(0.0)
        live = bl.BenchLive(run_dir=out, clock=clock)
        app, source = self.app(live)
        seen = set()
        tel = lines['telemetry/received.jsonl']
        for start in range(0, len(tel), 250):
            for rel, chunk in (('telemetry/received.jsonl', tel[start:start + 250]),
                               ('control.jsonl', lines['control.jsonl'][start // 5 * 4:(start + 250) // 5 * 4]),
                               ('esp32/raw.log', lines['esp32/raw.log'][start // 25 * 6:(start + 250) // 25 * 6])):
                with (out / rel).open('ab') as fh:
                    fh.writelines(chunk)
            rows = [json.loads(x)['row'] for x in tel[start:start + 250] if b'"sample"' in x[:20]]
            if rows:
                clock.now = rows[-1]['received_qpc_s']
            source.poll_now()
            view = app.tick()
            seen.add(view['status']['propulsion']['text'])
        self.assertIn('BLOCKED BY LIMITER (FAULT_STALE)', seen)                 # the 93 s latch of that run
        self.assertEqual(view['status']['propulsion']['text'], 'FULL PROPULSION')
        self.assertNotIn('LIMITED BY SOP', seen)                               # SOC ~38 %: no SOP limiting


if __name__ == '__main__':
    unittest.main()
