"""Live plot window for the ESP32 battery-monitor serial stream.

Standalone ESP32 view (not part of the TORCS / BK8500 dashboard). It reuses the
listen-only Session from esp32_monitor.py, so the same safety rules apply:
explicit --port, COM10 refused, zero bytes sent unless an allow-listed
command is requested, and the same .local/esp32-sessions/<timestamp>/ outputs.

Values are ESP32 diagnostics only; nothing here feeds control or SOC/SOP.

Example:
    python -B bench/esp32/esp32_plot.py --port COM11 --send HDR --cell-positive charging
"""
import argparse
import collections
import math
import sys
import threading
import time
from pathlib import Path

import esp32_monitor as monitor

REFRESH_MS = 500
STATE_COLORS = {'OK': '#1a7f37', 'WARN': '#b58100', 'CRIT': '#c62828'}
CELL_NOTES = {'charging': '+ = charging, - = discharging',
              'discharging': '+ = discharging, - = charging',
              'unknown': 'sign convention not confirmed'}


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    monitor.add_common_args(parser)
    parser.set_defaults(duration=600.0)
    parser.add_argument('--window-s', type=float, default=120.0,
                        help='Seconds of history shown in the plots (default 120)')
    parser.add_argument('--channel-names', default='ELOAD,PSU,CELL',
                        help='Display names for INA3221 CH1,CH2,CH3 (default ELOAD,PSU,CELL)')
    parser.add_argument('--cell-positive', choices=sorted(CELL_NOTES), default='unknown',
                        help='Meaning of a positive cell current in the flashed firmware (display only)')
    args = monitor.validate_args(parser, parser.parse_args(argv))
    names = [n.strip() for n in args.channel_names.split(',')]
    if len(names) != 3 or not all(names):
        parser.error('--channel-names needs exactly three comma-separated names')
    if not math.isfinite(args.window_s) or not 10 <= args.window_s <= monitor.MAX_DURATION_S:
        parser.error(f'--window-s must be in [10, {monitor.MAX_DURATION_S:.0f}] seconds')
    args.names = names
    return args


def series(rows, start_s, now_s, window_s):
    """Columns for rows received in the last window_s seconds (time relative to start_s)."""
    keys = ('i1_A', 'i2_A', 'i3_A', 'vbus1_V', 'vbus2_V', 'vbus3_V', 'cell_chg_Ah', 'cell_dis_Ah')
    out = {k: [] for k in ('t',) + keys}
    cutoff = now_s - window_s
    for row in rows:
        t = row['host_s'] - start_s
        if t < cutoff:
            continue
        out['t'].append(t)
        for k in keys:
            value = row.get(k, math.nan)
            if not isinstance(value, float):
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    value = math.nan
            out[k].append(value)
    return out


def fmt(value, spec, unit=''):
    if not isinstance(value, (int, float)) or (isinstance(value, float) and math.isnan(value)):
        return 'nan'
    return format(value, spec) + unit


def latest_lines(row, names, cell_positive):
    """Human-readable panel text for the newest DATA row."""
    if not row:
        return ['Waiting for DATA...']
    lines = [f"{names[0]:>6s} (CH1)  {fmt(row.get('i1_A'), '+.4f', ' A')}   {fmt(row.get('vbus1_V'), '.3f', ' V')}",
             f"{names[1]:>6s} (CH2)  {fmt(row.get('i2_A'), '+.4f', ' A')}   {fmt(row.get('vbus2_V'), '.3f', ' V')}",
             f"{names[2]:>6s} (CH3)  {fmt(row.get('i3_A'), '+.4f', ' A')}   {fmt(row.get('vbus3_V'), '.3f', ' V')}",
             f"Cell sign: {CELL_NOTES[cell_positive]}",
             '',
             f"Cell charged    {fmt(_num(row.get('cell_chg_Ah')), '.5f', ' Ah')}",
             f"Cell discharged {fmt(_num(row.get('cell_dis_Ah')), '.5f', ' Ah')}",
             f"Temperature     {fmt(row.get('temp_C'), '.2f', ' C')}  (rtd {fmt(row.get('rtd_ohm'), '.3f', ' ohm')})",
             f"ESP32 t_ms      {row.get('t_ms')}   src {row.get('src')}"]
    return lines


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return math.nan


def counters_text(state, elapsed_s, stop_reason=None):
    c = state.counts
    text = (f"t={elapsed_s:6.1f}s  DATA={c['DATA']}  EVENT={c['EVENT']}  BAD={c['MALFORMED']}  "
            f"gaps={len(state.t_ms_gaps)}  reboots={state.reboots}")
    return text + (f"  |  STOPPED: {stop_reason}" if stop_reason else '')


def event_line(event):
    return f"{event['t_ms']:>9} {event['level']:<4} {event['code']} {event['action']} ({fmt(event['value'], '.4f')})"


class PlotApp:
    def __init__(self, args, session=None):
        import tkinter as tk
        import matplotlib
        matplotlib.use('TkAgg')
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        self.tk = tk
        self.args = args
        self.session = session or monitor.Session(args)
        self.events = collections.deque(maxlen=200)
        self.finished = False
        self.summary = None

        self.root = tk.Tk()
        self.root.title(f'APS380 ESP32 monitor - {args.port} (diagnostic only, not used for control)')
        self.root.geometry('1250x780')
        self.root.minsize(900, 600)
        self.root.protocol('WM_DELETE_WINDOW', self.close)

        top = tk.Frame(self.root)
        top.pack(side='top', fill='x', padx=8, pady=6)
        self.state_label = tk.Label(top, text='WAITING', width=8, fg='white', bg='#555555',
                                    font=('Segoe UI', 14, 'bold'))
        self.state_label.pack(side='left')
        self.counter_label = tk.Label(top, text='', font=('Consolas', 11), anchor='w')
        self.counter_label.pack(side='left', padx=10)
        tk.Button(top, text='Stop and save', command=self.stop).pack(side='right')

        body = tk.Frame(self.root)
        body.pack(side='top', fill='both', expand=True)
        side = tk.Frame(body, width=380)
        side.pack(side='right', fill='y', padx=8)
        side.pack_propagate(False)
        tk.Label(side, text='Latest values', font=('Segoe UI', 11, 'bold'), anchor='w').pack(fill='x')
        self.latest = tk.Label(side, text='', font=('Consolas', 10), justify='left', anchor='nw')
        self.latest.pack(fill='x', pady=(0, 8))
        tk.Label(side, text='Active alarms (from EVENT lines)', font=('Segoe UI', 11, 'bold'),
                 anchor='w').pack(fill='x')
        self.alarm_label = tk.Label(side, text='-', font=('Consolas', 10), justify='left', anchor='nw',
                                    fg='#c62828')
        self.alarm_label.pack(fill='x', pady=(0, 8))
        tk.Label(side, text='Recent events', font=('Segoe UI', 11, 'bold'), anchor='w').pack(fill='x')
        self.event_list = tk.Listbox(side, font=('Consolas', 9), height=18)
        self.event_list.pack(fill='both', expand=True)
        tk.Label(side, text='Alarms latched before connecting do not appear here;\n'
                            'the state box still shows them.', font=('Segoe UI', 8),
                 fg='#666666', justify='left', anchor='w').pack(fill='x', pady=4)

        self.figure = Figure(figsize=(8.5, 6.5), dpi=100)
        self.ax_i, self.ax_v, self.ax_ah = self.figure.subplots(3, 1, sharex=True)
        names = args.names
        self.lines_i = [self.ax_i.plot([], [], label=f'{n} (CH{k + 1})')[0] for k, n in enumerate(names)]
        self.lines_v = [self.ax_v.plot([], [], label=f'{n} (CH{k + 1})')[0] for k, n in enumerate(names)]
        self.lines_ah = [self.ax_ah.plot([], [], label='charged')[0], self.ax_ah.plot([], [], label='discharged')[0]]
        self.ax_i.set_ylabel('Current [A]')
        self.ax_i.set_title(f'Cell sign: {CELL_NOTES[args.cell_positive]}', fontsize=9, loc='left')
        self.ax_v.set_ylabel('Bus voltage [V]')
        self.ax_ah.set_ylabel('Cell charge [Ah]')
        self.ax_ah.set_xlabel('PC time since start [s]')
        for ax in (self.ax_i, self.ax_v, self.ax_ah):
            ax.grid(True, alpha=0.3)
            ax.legend(loc='upper left', fontsize=8)
        self.ax_i.axhline(0, color='#888888', linewidth=0.8)
        self.figure.tight_layout()
        self.canvas = FigureCanvasTkAgg(self.figure, master=body)
        self.canvas.get_tk_widget().pack(side='left', fill='both', expand=True)

        self.worker = threading.Thread(target=self.session.read_loop, kwargs={'on_line': self.on_line},
                                       daemon=True, name='esp32-reader')

    def on_line(self, kind, payload, text):  # reader thread: no Tk calls here
        if kind == 'EVENT':
            self.events.append(payload)

    def run(self):
        self.worker.start()
        self.root.after(REFRESH_MS, self.refresh)
        self.root.mainloop()
        return self.summary

    def refresh(self):
        elapsed = self.session.elapsed()
        with self.session.lock:
            state = self.session.state
            latest = state.latest()
            data = series(state.rows, self.session.start, elapsed, self.args.window_s)
            alarms = dict(state.alarms)
            counters = counters_text(state, elapsed, self.session.meta['stop_reason'] if self.finished else None)
        current_state = latest['state'] if latest else None
        self.state_label.config(text=current_state or 'WAITING',
                                bg=STATE_COLORS.get(current_state, '#555555'))
        self.counter_label.config(text=counters)
        self.latest.config(text='\n'.join(latest_lines(latest, self.args.names, self.args.cell_positive)))
        self.alarm_label.config(text='\n'.join(f'{lvl} {code}' for code, lvl in sorted(alarms.items())) or '-')
        while self.events:
            self.event_list.insert(0, event_line(self.events.popleft()))
        if self.event_list.size() > 200:
            self.event_list.delete(200, 'end')
        t = data['t']
        for line, key in zip(self.lines_i, ('i1_A', 'i2_A', 'i3_A')):
            line.set_data(t, data[key])
        for line, key in zip(self.lines_v, ('vbus1_V', 'vbus2_V', 'vbus3_V')):
            line.set_data(t, data[key])
        for line, key in zip(self.lines_ah, ('cell_chg_Ah', 'cell_dis_Ah')):
            line.set_data(t, data[key])
        right = max(elapsed, self.args.window_s)
        self.ax_ah.set_xlim(right - self.args.window_s, right)
        for ax in (self.ax_i, self.ax_v, self.ax_ah):
            ax.relim()
            ax.autoscale_view(scalex=False)
        self.canvas.draw_idle()
        if not self.worker.is_alive() and not self.finished:
            self.finalize()
        if not self.finished or self.worker.is_alive():
            self.root.after(REFRESH_MS, self.refresh)

    def finalize(self):
        self.finished = True
        self.summary = self.session.finish()
        if isinstance(self.session, FollowSession):
            print(f'Stopped following {self.session.path} (nothing written).')
        else:
            print(f'Saved raw.log, data.csv, events.csv and summary.json in {self.session.out_dir}')
        self.counter_label.config(text=counters_text(self.session.state, self.session.elapsed(),
                                                     self.session.meta['stop_reason']))

    def stop(self):
        self.session.stop_event.set()

    def close(self):
        self.stop()
        self.worker.join(timeout=2.0)
        if not self.finished:
            self.finalize()
        self.root.destroy()


class FollowSession:
    """Read-only stand-in for monitor.Session that tails a raw.log being written elsewhere.

    Used to watch a running battery bench (which owns the ESP32 port) without opening
    any serial port. raw.log lines are '<host perf_counter s>\\t<wall>\\t<protocol line>'.
    """

    def __init__(self, path, period_s=monitor.EXPECTED_PERIOD_S, duration_s=None):
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(f'No raw.log at {self.path}')
        self.out_dir = self.path.parent
        self.state = monitor.MonitorState(period_s)
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.start = time.perf_counter()
        self.duration_s = duration_s   # None: follow until the window is closed (the bench run has no time limit)
        self.meta = {'follow': str(self.path), 'stop_reason': None}

    def elapsed(self):
        return time.perf_counter() - self.start

    def read_loop(self, on_line=None, on_tick=None):
        with open(self.path, encoding='utf-8') as fh:
            pending = ''
            while not self.stop_event.is_set():
                if self.duration_s is not None and self.elapsed() >= self.duration_s:
                    self.meta['stop_reason'] = 'duration_elapsed'
                    return
                chunk = fh.readline()
                if not chunk:
                    time.sleep(0.05)
                    continue
                pending += chunk
                if not pending.endswith('\n'):
                    continue
                parts = pending.rstrip('\n').split('\t', 2)
                pending = ''
                if len(parts) != 3:
                    continue
                try:
                    host_s = float(parts[0])
                except ValueError:
                    continue
                with self.lock:
                    kind, payload = self.state.feed(parts[2], host_s, parts[1])
                if on_line:
                    on_line(kind, payload, parts[2])
        self.meta['stop_reason'] = self.meta['stop_reason'] or 'operator_stop'

    def finish(self):
        with self.lock:
            return self.state.summary()

    def succeeded(self):
        return True


def latest_raw_log(root=monitor.ROOT / '.local'):
    """Most recently written raw.log under .local (battery bench or ESP32 sessions)."""
    logs = list(root.glob('battery-bench/*/esp32/raw.log')) + list(root.glob('esp32-sessions/*/raw.log'))
    if not logs:
        raise FileNotFoundError(f'No raw.log under {root}')
    return max(logs, key=lambda p: p.stat().st_mtime)


def parse_follow_args(argv):
    ap = argparse.ArgumentParser(description='Plot a raw.log that another program is writing (no serial port).')
    ap.add_argument('--follow-log', nargs='?', const='latest',
                    help='Path to raw.log, or no value for the most recently written one')
    ap.add_argument('--window-s', type=float, default=120.0)
    ap.add_argument('--channel-names', default='ELOAD,PSU,CELL')
    ap.add_argument('--cell-positive', choices=sorted(CELL_NOTES), default='charging')
    ap.add_argument('--period-s', type=float, default=monitor.EXPECTED_PERIOD_S)
    args = ap.parse_args(argv)
    args.names = [n.strip() for n in args.channel_names.split(',')]
    if len(args.names) != 3 or not all(args.names):
        ap.error('--channel-names needs exactly three comma-separated names')
    if not (math.isfinite(args.window_s) and 10 <= args.window_s <= monitor.MAX_DURATION_S):
        ap.error('--window-s must be in [10, 3600]')
    args.follow_log = latest_raw_log() if args.follow_log == 'latest' else Path(args.follow_log)
    args.port = f'file:{args.follow_log.parent.parent.name}/{args.follow_log.parent.name}'
    return args


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if '--follow-log' in argv:
        args = parse_follow_args(argv)
        print(f'Following {args.follow_log} (read-only, no serial port)')
        app = PlotApp(args, FollowSession(args.follow_log, args.period_s))
        app.run()
        return 0
    args = parse_args(argv)
    app = PlotApp(args)
    try:
        app.run()
    except KeyboardInterrupt:
        app.session.meta['stop_reason'] = 'operator_interrupt'
        app.close()
    return 0 if app.session.succeeded() else 1


if __name__ == '__main__':
    sys.exit(main())
