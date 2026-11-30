"""Optional BK8500 measured-current readback for the battery bench (analysis only, never a safety input).

The bench can poll the e-load's own measurement (BK8500 command 0x5F through the existing driver's
measure()) at a low rate and log it next to the ESP32 samples. This gives an instrument reading to
compare with ESP32 CH1 (the e-load branch of the INA3221), which the bench did not record before.

Rules that keep the e-load command path unchanged:
  - Off by default (`--eload-readback-hz 0`). The command and safety paths do not read these values.
  - One query per poll, no retries. In RUNNING a query is started only if the time left before the
    next scheduled e-load command is longer than the expected query time, and its serial timeout is
    capped to that time, so a lost reply cannot delay the next command beyond the slot.
  - A timed-out query disables readback for the rest of the run (its late reply could otherwise reach
    the next command's read, which the driver rejects and retries). So do repeated errors, or a query
    that still makes a command late. Each stop is logged as ELOAD_READBACK_DISABLED with its reason.
  - Polled only in RUNNING (scheduled commands) and in DISARMED / OFF (no e-load commands). In
    STARTING and SAFE_HOLD the e-load follows each ESP32 sample, so no query is added there.

Sign convention: the BK8500 reports the current it sinks as a nonnegative value; ESP32 CH1 is also
positive for current into the e-load (the bench faults on a negative CH1). The comparison is
difference = BK8500 measured - ESP32 CH1, in A.

Time alignment: each readback is stamped at the midpoint of its query on the bench clock
(perf_counter, the clock of the bench log). When inside the query the instrument sampled is not known,
so the timestamp uncertainty is about +/- query_s / 2. Each readback is paired with the ESP32 sample
nearest in time, within PAIR_MAX_DT_S. Steady pairs (setpoint unchanged for STEADY_S before the
readback and up to the paired sample) are the basis for offset statements; transient pairs also
contain timing differences between two instruments.
"""
import math

import numpy as np

FRAME_BYTES = 26
BITS_PER_BYTE = 10                  # 8N1
MAX_SERIAL_DUTY = 0.5               # commands + readbacks may use at most half of the serial line time
MAX_RATE_HZ = 10.0
PROCESSING_ESTIMATE_S = 0.005       # instrument turnaround added to the wire time for the first estimate
SLOT_MARGIN_S = 0.003
MAX_TIMEOUT_S = 0.1
LATE_TOLERANCE_S = 0.005
MAX_ERRORS = 3                      # consecutive non-timeout errors before readback stops
MAX_LATE = 3                        # commands made late before readback stops
POLL_STATES = ('RUNNING', 'DISARMED', 'OFF')

PAIR_MAX_DT_S = 0.075               # ESP32 streams at 10 Hz: the nearest sample is normally within 50 ms
STEADY_S = 0.5                      # same as the analysis steady_setpoint_s
STEADY_TOL_A = 0.001
NEGATIVE_TOLERANCE_A = 0.005        # a BK8500 reading below -5 mA is not a valid sink current


def wire_roundtrip_s(baud):
    """Time on the wire for one 26-byte request plus one 26-byte reply."""
    return 2 * FRAME_BYTES * BITS_PER_BYTE / baud


def budget_error(baud, command_hz, readback_hz):
    """None if the readback rate fits beside the e-load commands on this serial link, else the reason."""
    if not (math.isfinite(readback_hz) and 0 < readback_hz <= MAX_RATE_HZ):
        return f'--eload-readback-hz must be 0 (off) or in (0, {MAX_RATE_HZ:g}]'
    if readback_hz > command_hz / 2:
        return f'--eload-readback-hz must be at most half of --command-hz ({command_hz / 2:g} Hz)'
    if baud is not None:
        duty = (command_hz + readback_hz) * wire_roundtrip_s(baud)
        if duty > MAX_SERIAL_DUTY:
            return (f'{command_hz:g} Hz commands + {readback_hz:g} Hz readback need {100 * duty:.0f} % of the '
                    f'{baud} baud line (limit {100 * MAX_SERIAL_DUTY:.0f} %); use --eload-baud 38400 or a lower rate')
    return None


class EloadReadback:
    """Low-rate poller. read_fn(timeout_s) -> dict with measured_A, voltage_V, power_W, input_on.

    emit(record) writes one control-log record (the controller's _append: in memory + control.jsonl).
    """

    def __init__(self, read_fn, rate_hz, emit, clock, baud=None):
        if not (math.isfinite(rate_hz) and 0 < rate_hz <= MAX_RATE_HZ):
            raise ValueError('readback rate out of range')
        self.read_fn, self.emit, self.clock = read_fn, emit, clock
        self.rate_hz, self.period_s = rate_hz, 1.0 / rate_hz
        self.baud = baud
        self.floor_s = wire_roundtrip_s(baud) if baud else 0.0
        self.expected_s = self.floor_s + PROCESSING_ESTIMATE_S if baud else 0.001
        self.next_due = None
        self.disabled_reason = None
        self.counts = dict(ok=0, errors=0, invalid=0, skipped_no_slot=0, late_commands=0)
        self.consecutive_errors = 0
        self.max_query_s = 0.0
        self.query_sum_s = 0.0

    @property
    def enabled(self):
        return self.disabled_reason is None

    def _event(self, name, **fields):
        self.emit({'host_s': round(self.clock(), 4), 'event': name, **fields})

    def _disable(self, reason, **fields):
        self.disabled_reason = reason
        self._event('ELOAD_READBACK_DISABLED', reason=reason, **fields)

    def poll(self, state, next_cmd_s, setpoint_A):
        """Maybe run one query. Returns the logged record, or None (not due, no slot, error, disabled)."""
        if self.disabled_reason is not None or state not in POLL_STATES:
            return None
        now = self.clock()
        if self.next_due is not None and now < self.next_due:
            return None
        slot = (next_cmd_s - now - SLOT_MARGIN_S) if state == 'RUNNING' else MAX_TIMEOUT_S
        if slot < self.expected_s:
            self.counts['skipped_no_slot'] += 1      # try again on the next loop pass
            return None
        timeout = min(slot, MAX_TIMEOUT_S)
        t0 = self.clock()
        try:
            m = self.read_fn(timeout)
        except Exception as exc:  # serial/protocol errors: logged, never raised into the bench loop
            t1 = self.clock()
            self.next_due = t1 + self.period_s
            self.counts['errors'] += 1
            self.consecutive_errors += 1
            timed_out = (t1 - t0) >= 0.9 * timeout
            self._event('ELOAD_READBACK_ERROR', error=repr(exc), query_s=round(t1 - t0, 4),
                      timeout_s=round(timeout, 4), timed_out=timed_out, state=state)
            if timed_out:
                self._disable('query timed out: a late reply could reach the next e-load command',
                              timeout_s=round(timeout, 4))
            elif self.consecutive_errors >= MAX_ERRORS:
                self._disable(f'{MAX_ERRORS} consecutive readback errors')
            return None
        t1 = self.clock()
        query_s = t1 - t0
        self.next_due = max(t1, now + self.period_s)
        self.consecutive_errors = 0
        self.max_query_s = max(self.max_query_s, query_s)
        self.query_sum_s += query_s
        self.expected_s = max(self.floor_s, 0.8 * self.expected_s + 0.2 * query_s)
        if state == 'RUNNING' and t1 > next_cmd_s + LATE_TOLERANCE_S:
            self.counts['late_commands'] += 1
            if self.counts['late_commands'] >= MAX_LATE:
                self._disable(f'readback delayed {MAX_LATE} e-load commands', query_s=round(query_s, 4))
        measured = m.get('measured_A') if isinstance(m, dict) else None
        if not (isinstance(measured, (int, float)) and math.isfinite(measured)
                and measured >= -NEGATIVE_TOLERANCE_A):
            self.counts['invalid'] += 1
            self._event('ELOAD_READBACK_ERROR', error=f'invalid measured current {measured!r}',
                      query_s=round(query_s, 4), timed_out=False, state=state)
            return None
        self.counts['ok'] += 1
        record = dict(host_s=round((t0 + t1) / 2, 4), event='eload_readback', measured_A=round(measured, 5),
                      voltage_V=_round(m.get('voltage_V'), 4), power_W=_round(m.get('power_W'), 4),
                      input_on=m.get('input_on'), query_s=round(query_s, 4), setpoint_A=round(setpoint_A, 4),
                      state=state)
        self.emit(record)
        return record

    def stats(self):
        ok = self.counts['ok']
        return dict(self.counts, rate_hz=self.rate_hz, baud=self.baud, enabled=self.enabled,
                    disabled_reason=self.disabled_reason, max_query_s=round(self.max_query_s, 4),
                    mean_query_s=round(self.query_sum_s / ok, 4) if ok else None,
                    expected_query_s=round(self.expected_s, 4))

    def finish(self):
        self._event('ELOAD_READBACK_STATS', **self.stats())


def _round(value, digits):
    return round(value, digits) if isinstance(value, (int, float)) and math.isfinite(value) else None


# ------------------------------------------------------------------------- comparison with ESP32 CH1

def setpoint_steady(changes, t_start, t_end, setpoint, tol=STEADY_TOL_A):
    """True if every recorded setpoint in [t_start, t_end] is within tol of setpoint.

    changes: time-sorted list of (host_s, setpoint_A) from cmd events and cycle records.
    """
    if not (isinstance(setpoint, (int, float)) and math.isfinite(setpoint)):
        return False
    lo = _bisect_left(changes, t_start)
    seen = False
    for t, sp in changes[lo:]:
        if t > t_end:
            break
        seen = True
        if not (isinstance(sp, (int, float)) and math.isfinite(sp)) or abs(sp - setpoint) > tol:
            return False
    return seen


def _bisect_left(changes, t):
    lo, hi = 0, len(changes)
    while lo < hi:
        mid = (lo + hi) // 2
        if changes[mid][0] < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


def pair_readbacks(readbacks, samples, changes, max_dt=PAIR_MAX_DT_S, steady_s=STEADY_S):
    """Pair each readback with the nearest ESP32 sample.

    readbacks: time-sorted dicts with host_s, measured_A, setpoint_A, state.
    samples:   time-sorted (host_s, i_eload_A) of ESP32 CH1 (bench cycle records).
    changes:   time-sorted (host_s, setpoint_A) from cmd events and cycle records.
    Returns rows: host_s, bk8500_A, esp32_ch1_A, diff_A, dt_s, steady, setpoint_A, state, paired.
    """
    times = [t for t, _ in samples]
    rows = []
    for r in readbacks:
        t = r['host_s']
        k = _bisect_left(samples, t)
        best = None
        for j in (k - 1, k):
            if 0 <= j < len(samples):
                dt = samples[j][0] - t
                if abs(dt) <= max_dt and (best is None or abs(dt) < abs(best[1])):
                    best = (j, dt)
        row = dict(host_s=t, bk8500_A=r['measured_A'], setpoint_A=r.get('setpoint_A'), state=r.get('state'),
                   query_s=r.get('query_s'), esp32_ch1_A=math.nan, diff_A=math.nan, dt_s=math.nan,
                   steady=False, paired=False)
        if best is not None:
            ch1 = samples[best[0]][1]
            if isinstance(ch1, (int, float)) and math.isfinite(ch1):
                t_lo, t_hi = min(t, times[best[0]]), max(t, times[best[0]])
                row.update(esp32_ch1_A=ch1, diff_A=r['measured_A'] - ch1, dt_s=best[1], paired=True,
                           steady=setpoint_steady(changes, t_lo - steady_s, t_hi, r.get('setpoint_A')))
        rows.append(row)
    return rows


def comparison_metrics(diffs):
    """n, mean offset (bias), MAE, RMSE, max |diff| and P95 |diff| of BK8500 - ESP32 CH1 (A)."""
    v = np.array([d for d in diffs if isinstance(d, (int, float)) and math.isfinite(d)], dtype=float)
    if not len(v):
        return {'n': 0}
    return {'n': int(len(v)), 'mean_offset_A': float(v.mean()), 'MAE_A': float(np.abs(v).mean()),
            'RMSE_A': float(np.sqrt((v ** 2).mean())), 'max_abs_A': float(np.abs(v).max()),
            'p95_abs_A': float(np.percentile(np.abs(v), 95))}


def sign_check(rows, min_span_A=0.2, min_n=10):
    """Linear fit ESP32 CH1 = a x BK8500 + b over steady pairs; a negative slope means a sign mismatch."""
    use = [(r['bk8500_A'], r['esp32_ch1_A']) for r in rows if r['paired'] and r['steady']]
    if len(use) < min_n:
        return {'status': 'NOT_ASSESSED', 'reason': f'fewer than {min_n} steady pairs', 'n': len(use)}
    x = np.array([u[0] for u in use])
    y = np.array([u[1] for u in use])
    if np.ptp(x) <= min_span_A:
        return {'status': 'NOT_ASSESSED', 'reason': f'steady readings span less than {min_span_A} A', 'n': len(use)}
    slope, intercept = np.polyfit(x, y, 1)
    return {'status': 'CONSISTENT' if slope > 0 else 'SIGN_MISMATCH', 'slope': float(slope),
            'intercept_A': float(intercept), 'n': len(use), 'span_A': [float(x.min()), float(x.max())]}
