"""Display-only cell SOC/SOP estimate from a recorded ESP32 session.

Follows the raw.log written line by line by esp32_monitor.py / esp32_plot.py,
so it never opens a serial port and can run beside the live plot window.

SOC  = initial SOC + Coulomb counting of the measured cell current (i3_A),
       using the existing cell_soc.CoulombCounter.
SOP  = existing cell_sop.RintEstimator (unvalidated assumed R0 and limits).

Everything printed here is an ESTIMATE for display only. It is not used for
control, TORCS feedback or protection, and the initial SOC comes from a single
voltage reading that does not satisfy the candidate rest-qualification policy.
"""
import argparse
import csv
import datetime as dt
import json
import math
import sys
import time
from pathlib import Path

import esp32_monitor as monitor

STARTER = monitor.ROOT / 'aps380_torcs_starter'
sys.path.insert(0, str(STARTER))
from cell_soc import CellMeasurement, CoulombCounter, load_reference  # noqa: E402
from cell_sop import RintEstimator, RintParameters  # noqa: E402

DEFAULT_SOP_CONFIG = STARTER / 'profiles' / 'rint_sop_live_mock_example.json'
SESSIONS = monitor.ROOT / '.local' / 'esp32-sessions'


def latest_session_dir(root=SESSIONS):
    candidates = [d for d in root.glob('*') if (d / 'raw.log').exists()]
    if not candidates:
        raise FileNotFoundError(f'No ESP32 session with raw.log under {root}')
    return max(candidates, key=lambda d: (d / 'raw.log').stat().st_mtime)


def cell_current_charging_positive(row, cell_positive, offset_A=0.0):
    """Convert the reported cell current once into the APS380 convention (+ = charging)."""
    value = row.get('i3_A', math.nan)
    if not isinstance(value, float) or math.isnan(value):
        return math.nan
    signed = value if cell_positive == 'charging' else -value
    return signed - offset_A


class SocTracker:
    """Coulomb-counted SOC on the ESP32 clock (t_ms); reinitialization is explicit."""

    def __init__(self, initial_soc, capacity_Ah, cell_positive, temperature_C, sop_params,
                 voltage_key='vbus3_V', offset_A=0.0, max_gap_s=2.0, firmware_ah_offset=False):
        self.initial_soc, self.capacity_Ah = initial_soc, capacity_Ah
        self.cell_positive, self.temperature_C = cell_positive, temperature_C
        self.voltage_key, self.offset_A, self.max_gap_s = voltage_key, offset_A, max_gap_s
        self.firmware_ah_offset = firmware_ah_offset
        self.reference = load_reference()
        self.sop = RintEstimator(sop_params, self.reference)
        self.r0 = sop_params.r0_ohm
        self.counter = None
        self.first_fw_net_Ah = None
        self.session_id = 'esp32'
        self.last_t_ms = None
        self.resets = []
        self.skipped = 0

    def _measurement(self, row):
        current = cell_current_charging_positive(row, self.cell_positive, self.offset_A)
        voltage = row.get(self.voltage_key, math.nan)
        if math.isnan(current) or not isinstance(voltage, float) or math.isnan(voltage) or voltage <= 0:
            return None
        return CellMeasurement(self.session_id, row['t_ms'] / 1000.0, voltage, current, self.temperature_C)

    def update(self, row):
        m = self._measurement(row)
        if m is None:
            self.skipped += 1
            return None
        fw_net = _fw_net(row)
        if self.counter is None:
            soc0 = self.initial_soc
            if self.firmware_ah_offset and not math.isnan(fw_net):
                soc0 = min(1.0, max(0.0, soc0 + fw_net / self.capacity_Ah))
            self.counter = CoulombCounter(self.capacity_Ah, self.max_gap_s, soc0, m)
            self.first_fw_net_Ah, self.last_t_ms = fw_net, row['t_ms']
            return self._report(row, m, self.counter.initial_estimate())
        if row['t_ms'] < self.last_t_ms:
            self.resets.append(row['t_ms'])  # ESP32 rebooted: keep SOC, restart the clock
            self.counter.previous = m
            self.last_t_ms = row['t_ms']
            return self._report(row, m, None)
        try:
            estimate = self.counter.update(m)
        except ValueError:
            # Gap longer than max_gap_s: do not integrate the unobserved interval.
            self.resets.append(row['t_ms'])
            self.counter.previous = m
            estimate = None
        self.last_t_ms = row['t_ms']
        return self._report(row, m, estimate)

    def _report(self, row, m, estimate):
        soc = self.counter.soc
        sop = self.sop.estimate(soc, self.temperature_C)
        v = m.cell_voltage_V
        ocv_ir = v - m.net_cell_current_A * self.r0  # charging raises the terminal voltage
        fw_net = _fw_net(row)
        fw_delta = fw_net - self.first_fw_net_Ah if not (math.isnan(fw_net) or self.first_fw_net_Ah is None
                                                        or math.isnan(self.first_fw_net_Ah)) else math.nan
        return {
            't_ms': row['t_ms'], 'cell_current_chg_pos_A': round(m.net_cell_current_A, 5),
            'cell_voltage_V': v, 'soc_coulomb': round(soc, 6),
            'counted_charge_Ah': round(-self.counter.net_discharged_Ah, 6),
            'firmware_net_charge_since_start_Ah': round(fw_delta, 6) if not math.isnan(fw_delta) else math.nan,
            'soc_from_terminal_voltage': _soc_from_v(self.reference, v),
            'soc_from_ir_corrected_ocv': _soc_from_v(self.reference, ocv_ir),
            'sop_max_discharge_W': round(sop['sop_max_discharge_W'], 4),
            'sop_max_discharge_A': round(sop['sop_max_discharge_A'], 4),
            'sop_reason': sop['sop_reason'], 'integrated': estimate is not None,
        }


def _fw_net(row):
    chg, dis = row.get('cell_chg_Ah', math.nan), row.get('cell_dis_Ah', math.nan)
    if not isinstance(chg, float) or not isinstance(dis, float):
        return math.nan
    return chg - dis


def _soc_from_v(reference, voltage):
    try:
        return round(reference.soc_from_ocv(voltage), 4)
    except ValueError:
        return math.nan


def load_sop_params(path):
    profile = json.loads(Path(path).read_text(encoding='utf-8'))
    return RintParameters(**profile['parameters'])


def follow(path, poll_s=0.2, stop_after_s=None, from_start=True):
    """Yield (host_s, text) from a raw.log that is still being written."""
    start = time.monotonic()
    with open(path, encoding='utf-8') as fh:
        if not from_start:
            fh.seek(0, 2)
        pending = ''
        while True:
            chunk = fh.readline()
            if chunk:
                pending += chunk
                if pending.endswith('\n'):
                    parts = pending.rstrip('\n').split('\t', 2)
                    pending = ''
                    if len(parts) == 3:
                        yield float(parts[0]), parts[2]
                continue
            if stop_after_s is not None and time.monotonic() - start >= stop_after_s:
                return
            time.sleep(poll_s)


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--session-dir', type=Path, help='ESP32 session folder (default: most recently written)')
    ap.add_argument('--cell-positive', choices=('charging', 'discharging'), required=True,
                    help='Meaning of positive i3_A in the flashed firmware')
    init = ap.add_mutually_exclusive_group(required=True)
    init.add_argument('--initial-soc', type=float, help='Initial SOC fraction (0-1), operator-asserted')
    init.add_argument('--initial-ocv-V', type=float,
                      help='Rest voltage used as OCV for the initial SOC (candidate OCV curve)')
    ap.add_argument('--add-firmware-ah', action='store_true',
                    help='Add the firmware net Ah counter at the first row to the initial SOC '
                         '(use when the rest voltage was taken before that charge was counted)')
    ap.add_argument('--capacity-Ah', type=float, default=3.5)
    ap.add_argument('--assumed-temperature-C', type=float, default=25.0,
                    help='No RTD probe: assumed cell temperature for the SOP model (default 25)')
    ap.add_argument('--cell-offset-A', type=float, default=0.0,
                    help='Zero offset subtracted from the charging-positive cell current')
    ap.add_argument('--sop-config', type=Path, default=DEFAULT_SOP_CONFIG)
    ap.add_argument('--duration', type=float, default=600.0, help='Stop once this many seconds have passed and no new line is waiting (default 600)')
    ap.add_argument('--output-dir', type=Path)
    args = ap.parse_args(argv)
    if args.initial_soc is not None and not 0 <= args.initial_soc <= 1:
        ap.error('--initial-soc must be a fraction in [0, 1]')
    for name in ('capacity_Ah', 'duration'):
        if not math.isfinite(getattr(args, name)) or getattr(args, name) <= 0:
            ap.error(f'--{name.replace("_", "-")} must be positive')
    return args


def main(argv=None):
    args = parse_args(argv)
    session_dir = args.session_dir or latest_session_dir()
    reference = load_reference()
    initial = args.initial_soc if args.initial_soc is not None else reference.soc_from_ocv(args.initial_ocv_V)
    tracker = SocTracker(initial, args.capacity_Ah, args.cell_positive, args.assumed_temperature_C,
                         load_sop_params(args.sop_config), offset_A=args.cell_offset_A,
                         firmware_ah_offset=args.add_firmware_ah)
    stamp = dt.datetime.now().strftime('%Y%m%d_%H%M%S')
    out_dir = args.output_dir or monitor.ROOT / '.local' / 'esp32-soc' / stamp
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f'Following {session_dir / "raw.log"} (no serial port opened)')
    print(f'Initial SOC {initial:.4f} ({"operator" if args.initial_soc is not None else "OCV " + str(args.initial_ocv_V) + " V"})'
          f'{" + firmware Ah at first row" if args.add_firmware_ah else ""}; capacity {args.capacity_Ah} Ah; '
          f'assumed {args.assumed_temperature_C} C; cell + = {args.cell_positive} in firmware')
    print('ESTIMATES ONLY - not used for control or protection. Ctrl+C to stop.')
    state = monitor.MonitorState()
    rows_out = []
    last_print = 0.0
    try:
        for host_s, text in follow(session_dir / 'raw.log', stop_after_s=args.duration):
            kind, payload = state.feed(text, host_s)
            if kind != 'DATA':
                continue
            report = tracker.update(payload)
            if report is None:
                continue
            rows_out.append(report)
            if time.monotonic() - last_print >= 1.0:
                last_print = time.monotonic()
                print(f"t_ms={report['t_ms']}  I_cell={report['cell_current_chg_pos_A']:+.3f} A (+chg)  "
                      f"V={report['cell_voltage_V']:.3f}  SOC={100 * report['soc_coulomb']:6.2f}%  "
                      f"[V-SOC {_pct(report['soc_from_terminal_voltage'])}, IR-OCV-SOC "
                      f"{_pct(report['soc_from_ir_corrected_ocv'])}]  "
                      f"SOP={report['sop_max_discharge_W']:.3f} W ({report['sop_reason']})")
    except KeyboardInterrupt:
        pass
    finally:
        if rows_out:
            with open(out_dir / 'soc_sop.csv', 'w', newline='', encoding='utf-8') as fh:
                writer = csv.DictWriter(fh, fieldnames=list(rows_out[0]))
                writer.writeheader()
                writer.writerows(rows_out)
        meta = {'session_dir': str(session_dir), 'initial_soc': initial, 'args': {k: str(v) for k, v in vars(args).items()},
                'rows': len(rows_out), 'clock_resets_or_gaps': tracker.resets, 'skipped_rows': tracker.skipped,
                'status': 'Display-only estimate; unvalidated OCV candidate, assumed R0 and temperature'}
        (out_dir / 'soc_sop_meta.json').write_text(json.dumps(meta, indent=2), encoding='utf-8')
        print(f'Saved soc_sop.csv and soc_sop_meta.json in {out_dir}')
    return 0


def _pct(value):
    return 'nan' if isinstance(value, float) and math.isnan(value) else f'{100 * value:.1f}%'


if __name__ == '__main__':
    sys.exit(main())
