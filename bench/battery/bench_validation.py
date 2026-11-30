"""Incremental validation metrics for the live dashboard (Page 2), with the P0-3 definitions.

ValidationAccumulator is a BenchLive listener: the live reader hands it every control.jsonl record
and every TORCS sample exactly once, in file order, and it keeps running sums and fixed-size
histograms. Nothing is re-analysed per screen refresh, and memory does not grow with run length.

The definitions are those of analyze_bench_run.py (P0-3), so the live numbers can be checked
against the offline report:
  - valid tracking sample: bench RUNNING, cell connected, a command no older than 0.2 s "as of"
    the ESP32 sample, all four ESP32 values present, a finite request
  - errors: measured - requested, measured - applied, applied - requested (A); MAE, RMSE, max,
    p95 and bias; MAE % of discharge_max_A
  - steady request: the request stayed within 50 mA over the previous 1.0 s (transient = the rest)
  - delay: the lag (0-1 s, 10 ms steps) of the zero-order-held request that minimizes the RMSE
    against the measured current; reported as reliable only when not at the search edge
  - KCL residual = I_PSU - I_eload - I_cell; CH1 vs the commanded e-load setpoint when the setpoint
    has not changed for 0.5 s; propulsion limiting split into SOP and limiter state
Percentiles and medians come from fixed-width histograms (0.5 mA bins for currents), so they can
differ from the exact offline values by up to one bin.

  - BK8500 readback vs ESP32 CH1 (only when the run enabled --eload-readback-hz): each readback is
    paired with the nearest ESP32 sample with eload_readback.pair_readbacks, the same rule as the
    offline analysis; mean offset, MAE, RMSE, max and P95 of BK8500 - CH1, for all pairs and for
    steady pairs (setpoint unchanged for 0.5 s)

A command-vs-measurement difference is a tracking error, not an instrument accuracy. BK8500 vs CH1
compares two measurements; neither is a calibrated reference, and no PSU readback is recorded.
"""
import bisect
import collections
import math
from array import array

from analyze_bench_run import SETTINGS
import eload_readback

CONNECTED_STATES = ('STARTING', 'RUNNING', 'SAFE_HOLD')
LAGS = [round(SETTINGS['delay_search_s'][0] + k * SETTINGS['delay_step_s'], 6)
        for k in range(int(round((SETTINGS['delay_search_s'][1] - SETTINGS['delay_search_s'][0])
                                 / SETTINGS['delay_step_s'])) + 1)]


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _num(value):
    return float(value) if _finite(value) else math.nan


class AbsHistogram:
    """Running n / sum / sum of squares / max of a signed error, plus a histogram of |error|."""

    def __init__(self, bin_width=0.0005, max_value=12.0):
        self.bin = bin_width
        self.counts = array('I', [0]) * (int(max_value / bin_width) + 2)
        self.n = 0
        self.total = self.total_abs = self.total_sq = 0.0
        self.max_abs = 0.0
        self.min = self.max = None

    def add(self, e):
        a = abs(e)
        self.n += 1
        self.total += e
        self.total_abs += a
        self.total_sq += e * e
        self.max_abs = max(self.max_abs, a)
        self.min = e if self.min is None else min(self.min, e)
        self.max = e if self.max is None else max(self.max, e)
        self.counts[min(int(a / self.bin), len(self.counts) - 1)] += 1

    def _order_statistic(self, index):
        """The index-th smallest |error| (0-based), resolved to its bin centre; the largest one is exact."""
        if index >= self.n - 1:
            return self.max_abs
        seen = 0
        for i, c in enumerate(self.counts):
            seen += c
            if seen > index:
                return self.max_abs if i == len(self.counts) - 1 else min((i + 0.5) * self.bin, self.max_abs)
        return self.max_abs

    def percentile_abs(self, q):
        """|error| at quantile q, interpolated between neighbouring order statistics like numpy's default."""
        if not self.n:
            return None
        rank = q * (self.n - 1)
        low = int(math.floor(rank))
        a = self._order_statistic(low)
        if rank == low:
            return a
        return a + (rank - low) * (self._order_statistic(low + 1) - a)

    def metrics(self, full_scale):
        if self.n < 2:
            return None
        mae = self.total_abs / self.n
        return {'n': self.n, 'MAE_A': mae, 'RMSE_A': math.sqrt(self.total_sq / self.n), 'max_abs_A': self.max_abs,
                'p95_abs_A': self.percentile_abs(0.95), 'bias_A': self.total / self.n,
                'MAE_percent_full_scale': mae / full_scale * 100}


class SignedHistogram:
    """Median (and mean) of a signed quantity within [low, high], resolved to one bin."""

    def __init__(self, low, high, bin_width):
        self.low, self.bin = low, bin_width
        self.counts = array('I', [0]) * (int((high - low) / bin_width) + 1)
        self.n = 0
        self.total = 0.0
        self.outside = 0                      # values beyond [low, high], kept in the edge bins

    def add(self, x):
        self.n += 1
        self.total += x
        i = int((x - self.low) / self.bin)
        if not 0 <= i < len(self.counts):
            self.outside += 1
        self.counts[min(max(i, 0), len(self.counts) - 1)] += 1

    def median(self):
        """Median to one bin; None when it falls in an edge bin that also holds out-of-range values."""
        if not self.n:
            return None
        rank = 0.5 * (self.n - 1)
        seen = 0
        for i, c in enumerate(self.counts):
            seen += c
            if seen > rank:
                if self.outside and i in (0, len(self.counts) - 1):
                    return None
                return self.low + (i + 0.5) * self.bin
        return None

    def mean(self):
        return self.total / self.n if self.n else None


class LinearFit:
    """Least-squares y = slope * x + intercept from running sums (same result as numpy.polyfit, degree 1)."""

    def __init__(self):
        self.n = 0
        self.sx = self.sy = self.sxx = self.sxy = 0.0
        self.x_min = self.x_max = None

    def add(self, x, y):
        self.n += 1
        self.sx += x
        self.sy += y
        self.sxx += x * x
        self.sxy += x * y
        self.x_min = x if self.x_min is None else min(self.x_min, x)
        self.x_max = x if self.x_max is None else max(self.x_max, x)

    def result(self, min_n=10, min_range=0.2):
        if self.n < min_n or self.x_max - self.x_min <= min_range:
            return None
        den = self.n * self.sxx - self.sx * self.sx
        if den == 0:
            return None
        slope = (self.n * self.sxy - self.sx * self.sy) / den
        return {'slope': slope, 'intercept_A': (self.sy - slope * self.sx) / self.n, 'n': self.n,
                'setpoint_range_A': [self.x_min, self.x_max]}


class ValidationAccumulator:
    """BenchLive listener that keeps the Page 2 metrics up to date, one record at a time."""

    SEGMENTS = ('all', 'steady_request', 'transient', 'propulsion', 'regen', 'near_zero', 'unclamped_unsaturated')
    COMPARISONS = ('measured_minus_requested', 'measured_minus_applied', 'applied_minus_requested')

    def __init__(self, config_fn=lambda: None, settings=SETTINGS):
        self.config_fn, self.s = config_fn, settings
        self._reset_control()
        self._reset_telemetry()

    # ---- listener interface
    def on_reset(self, reason):
        if reason in ('run', 'control'):
            self._reset_control()
        if reason in ('run', 'telemetry'):
            self._reset_telemetry()

    def on_control(self, record):
        host = record['host_s']
        while self.pending_cycles and self.pending_cycles[0][0]['host_s'] < host:
            self._process_cycle(*self.pending_cycles.popleft())
        name = record.get('event')
        if name == 'cycle' and record.get('t_ms') is not None:
            self.rb_samples.append((host, record.get('i_eload')))
        if name in ('cycle', 'cmd'):
            self.rb_changes.append((host, record.get('setpoint_A')))
        # A readback is paired once every ESP32 sample that could be its nearest has been read.
        while self.readback_pending and self.readback_pending[0]['host_s'] + eload_readback.PAIR_MAX_DT_S < host:
            self._pair_readback(self.readback_pending.popleft())
        self.first_host = host if self.first_host is None else self.first_host
        self.last_host = host
        if name == 'cmd':
            self._on_command(record)
        elif name == 'cycle':
            if record.get('t_ms') is not None:
                # Processed once a later record arrives, so a command logged with the same host time counts
                # ("as of" includes equal times, as in P0-3).
                self.pending_cycles.append((record, self.connected))
        elif name == 'CELL_CONNECTED':
            self.connected = True
        elif name in ('DISCONNECT_PROBE', 'OFF'):
            self.connected = False
        elif name == 'eload_readback':
            if _finite(record.get('measured_A')):
                self.readback_pending.append(record)
                self.readback_n += 1
                if _finite(record.get('query_s')):
                    self.readback_max_query = max(self.readback_max_query, record['query_s'])
        elif name in ('ELOAD_READBACK_DISABLED', 'ELOAD_READBACK_ERROR'):
            self.readback_events[name] += 1
            if name == 'ELOAD_READBACK_DISABLED':
                self.readback_disabled_reason = record.get('reason')
        elif name == 'OCV_CHECK':
            self.ocv_checks.append({k: record.get(k) for k in (
                'host_s', 'rest_s', 'v_cell_V', 'i_cell_A', 'ocv_soc', 'cc_soc', 'soc_difference_pp',
                'qualification', 'reasons')})

    def on_telemetry(self, row):
        host = row['received_qpc_s']
        while self.pending_gain and self.pending_gain[0][0] < host:
            self._resolve_gain(*self.pending_gain.popleft())
        self.tel_hosts.append(host)
        self.tel_pre.append(row.get('cell_current_unclamped_A'))
        self.n_telemetry += 1
        if row.get('bench_state') in (None, 'RUNNING') and _finite(row.get('vehicle_limit_applied_fraction')):
            self.limit_n += 1
            state = row.get('vehicle_limit_state')
            self.limit_states[state] += 1
            requested = row.get('vehicle_limit_requested_fraction')
            if state == 'ACTIVE':
                if _finite(requested):
                    self.min_requested_active = requested if self.min_requested_active is None else min(
                        self.min_requested_active, requested)
                    if requested < self.s['limited_fraction']:
                        self.limit_sop += 1
            elif row['vehicle_limit_applied_fraction'] < self.s['limited_fraction']:
                self.limit_state += 1

    def finish(self):
        """End of a finished log: process waiting cycles, and match waiting commands to the last TORCS sample."""
        while self.pending_cycles:
            self._process_cycle(*self.pending_cycles.popleft())
        while self.readback_pending:
            self._pair_readback(self.readback_pending.popleft())
        while self.pending_gain:
            self._resolve_gain(*self.pending_gain.popleft())

    # ---- state
    def _reset_control(self):
        self.connected = False
        self.pending_cycles = collections.deque()
        self.first_host = self.last_host = None
        self.commands = collections.deque(maxlen=400)       # (host, request, demand_raw, setpoint, psu, record)
        self.n_commands = 0
        self.n_cycles = 0
        self.req_n, self.req_mean, self.req_m2 = 0, 0.0, 0.0  # Welford over finite command requests
        self.rows = collections.deque()                     # (host, request) of recent rows, steady test
        self.errors = {c: {s: AbsHistogram() for s in self.SEGMENTS} for c in self.COMPARISONS}
        self.valid = 0
        self.lag_sq = [0.0] * len(LAGS)
        self.lag_n = [0] * len(LAGS)
        self.kcl_abs = AbsHistogram()
        self.kcl_signed = SignedHistogram(-1.0, 1.0, 0.0005)
        self.offsets = {k: SignedHistogram(-0.05, 0.05, 0.0005) for k in ('i_eload', 'i_psu', 'i_cell')}
        self.sp_last = self.sp_change = None
        self.ch1_diff_abs = AbsHistogram()
        self.ch1_diff_signed = SignedHistogram(-1.0, 1.0, 0.0005)
        self.ch1_fit = LinearFit()
        self.running_rows = self.saturated_rows = 0
        self.slew_rows = self.slew_limited = 0
        self.slew_abs_total = 0.0
        self.clamp_n = self.clamp_above = self.clamp_below = 0
        self.ocv_checks = collections.deque(maxlen=50)
        self.latest_chain = None
        # BK8500 readback vs ESP32 CH1
        self.rb_samples = collections.deque(maxlen=200)      # (host, CH1) of recent cycles: 20 s at 10 Hz
        self.rb_changes = collections.deque(maxlen=600)      # (host, setpoint) of recent cycles and commands
        self.readback_pending = collections.deque()
        self.readback_n = self.readback_paired = 0
        self.readback_max_query = 0.0
        self.readback_max_dt = 0.0
        self.readback_events = collections.Counter()
        self.readback_disabled_reason = None
        self.readback_diff = {k: AbsHistogram() for k in ('all', 'steady')}
        self.readback_fit = LinearFit()
        self.readback_latest = None

    def _reset_telemetry(self):
        self.tel_hosts = collections.deque(maxlen=3000)
        self.tel_pre = collections.deque(maxlen=3000)
        self.pending_gain = collections.deque(maxlen=20000)
        self.n_telemetry = 0
        self.gain_n = self.gain_outside = 0
        self.gain_hist = SignedHistogram(0.0, 3.0, 1e-4)   # ratio / configured gain
        self.gain_cmds_without_telemetry = 0
        self.limit_n = self.limit_sop = self.limit_state = 0
        self.limit_states = collections.Counter()
        self.min_requested_active = None

    def _limits(self):
        cfg = self.config_fn() or {}
        return cfg.get('limits') or {}, cfg.get('demand_gain')

    # ---- commands and gain
    def _on_command(self, r):
        request, raw = _num(r.get('request_A')), _num(r.get('demand_raw_A'))
        self.n_commands += 1
        self.commands.append((r['host_s'], request, raw, _num(r.get('setpoint_A')), _num(r.get('psu_meas_A')), r))
        if _finite(request):
            self.req_n += 1
            delta = request - self.req_mean
            self.req_mean += delta / self.req_n
            self.req_m2 += delta * (request - self.req_mean)
        limits, _gain = self._limits()
        if _finite(raw):
            self.clamp_n += 1
            if _finite(limits.get('charge_max_A')) and raw > limits['charge_max_A']:
                self.clamp_above += 1
            if _finite(limits.get('discharge_max_A')) and raw < -limits['discharge_max_A']:
                self.clamp_below += 1
            if self.tel_hosts and self.tel_hosts[-1] > r['host_s']:
                self._resolve_gain(r['host_s'], raw, r)           # telemetry already read past this command
            else:
                self.pending_gain.append((r['host_s'], raw, r))

    def _resolve_gain(self, host, raw, record):
        pre, found = None, False
        for i in range(len(self.tel_hosts) - 1, -1, -1):       # the match is almost always near the newest end
            if self.tel_hosts[i] <= host:
                pre, found = self.tel_pre[i], True
                break
        if not found:
            self.gain_cmds_without_telemetry += 1
            return
        record['_pre_gain'] = pre
        _limits, gain = self._limits()
        if _finite(pre) and abs(pre) >= self.s['gain_min_pre_gain_A']:
            ratio = raw / pre
            self.gain_n += 1
            if _finite(gain) and gain:
                if abs(ratio / gain - 1) > self.s['gain_ratio_tol']:
                    self.gain_outside += 1
                self.gain_hist.add(ratio / gain)

    def _telemetry_as_of(self, host):
        """Pre-gain TORCS current of the latest sample at or before host, from what has been read so far."""
        for i in range(len(self.tel_hosts) - 1, -1, -1):
            if self.tel_hosts[i] <= host:
                return self.tel_pre[i]
        return None

    # ---- cycles
    def _command_as_of(self, host):
        for cmd in reversed(self.commands):
            if cmd[0] <= host:
                return cmd
        return None

    def _process_cycle(self, r, connected):
        s = self.s
        self.n_cycles += 1
        host, state = r['host_s'], r.get('state')
        i_eload, i_psu, i_cell, v_cell = (_num(r.get(k)) for k in ('i_eload', 'i_psu', 'i_cell', 'v_cell'))
        values_ok = all(_finite(x) for x in (i_eload, i_psu, i_cell, v_cell))
        cmd = self._command_as_of(host)
        fresh = cmd is not None and host - cmd[0] <= s['command_max_age_s'] and state == 'RUNNING'
        request, raw, setpoint, psu = (cmd[1], cmd[2], cmd[3], cmd[4]) if fresh else (math.nan,) * 4
        applied = psu - setpoint
        saturated = bool(r.get('saturated')) if state == 'RUNNING' else False
        connected_now = connected and state in CONNECTED_STATES

        if values_ok:                                                   # KCL residual and pre-arm offsets
            residual = i_psu - i_eload - i_cell
            self.kcl_abs.add(residual)
            self.kcl_signed.add(residual)
            if state == 'DISARMED' and max(abs(i_eload), abs(i_psu), abs(i_cell)) < 0.05:
                for key, value in (('i_eload', i_eload), ('i_psu', i_psu), ('i_cell', i_cell)):
                    self.offsets[key].add(value)
        if state == 'RUNNING':                                          # saturation and slew (logged values)
            self.running_rows += 1
            self.saturated_rows += saturated
            target, sp_now = _num(r.get('target')), _num(r.get('setpoint_A'))
            if _finite(target) and _finite(sp_now):
                self.slew_rows += 1
                gap = target - sp_now
                if abs(gap) > 1e-3:
                    self.slew_limited += 1
                self.slew_abs_total += abs(gap)

        # Steady request: every earlier row within 1 s finite and within the band, and an older row exists.
        steady = False
        valid = state == 'RUNNING' and connected_now and fresh and values_ok and _finite(request)
        if valid:
            lo = hi = request
            ok, older = True, False
            for h, req in reversed(self.rows):
                if host - h > s['steady_request_s']:
                    older = True
                    break
                if not _finite(req):
                    ok = False
                    break
                lo, hi = min(lo, req), max(hi, req)
            steady = ok and older and hi - lo <= s['zero_band_A']
        self.rows.append((host, request))
        while len(self.rows) > 1 and host - self.rows[1][0] > s['steady_request_s']:
            self.rows.popleft()

        if valid:
            self.valid += 1
            band = s['zero_band_A']
            segments = ['all', 'steady_request' if steady else 'transient',
                        'propulsion' if request < -band else 'regen' if request > band else 'near_zero']
            if not saturated and (not _finite(raw) or abs(raw - request) < 1e-4):
                segments.append('unclamped_unsaturated')
            pairs = {'measured_minus_requested': i_cell - request, 'measured_minus_applied': i_cell - applied,
                     'applied_minus_requested': applied - request}
            for comparison, error in pairs.items():
                if _finite(error):
                    for segment in segments:
                        self.errors[comparison][segment].add(error)
            self._add_delay(host, i_cell)
            self.latest_chain = {'host_s': host, 'command': cmd[5], 'demand_raw_A': raw,
                                 'requested_A': request, 'achievable_A': _num(r.get('achievable_cell_A')),
                                 'applied_A': applied, 'measured_A': i_cell, 'saturated': saturated,
                                 'target_A': _num(r.get('target')), 'setpoint_A': setpoint}

        # CH1 vs the commanded setpoint, once it has been unchanged for steady_setpoint_s (P0-3 rule).
        if not _finite(setpoint):
            self.sp_last = self.sp_change = None
        else:
            if self.sp_last is None or abs(setpoint - self.sp_last) > s['steady_setpoint_tol_A']:
                self.sp_last, self.sp_change = setpoint, host
            if host - self.sp_change >= s['steady_setpoint_s'] and values_ok:
                self.ch1_diff_abs.add(i_eload - setpoint)
                self.ch1_diff_signed.add(i_eload - setpoint)
                if setpoint > 0.2:
                    self.ch1_fit.add(setpoint, i_eload)

    def _pair_readback(self, record):
        row = eload_readback.pair_readbacks([record], list(self.rb_samples), list(self.rb_changes))[0]
        self.readback_latest = row
        if not row['paired']:
            return
        self.readback_paired += 1
        self.readback_max_dt = max(self.readback_max_dt, abs(row['dt_s']))
        self.readback_diff['all'].add(row['diff_A'])
        if row['steady']:
            self.readback_diff['steady'].add(row['diff_A'])
            self.readback_fit.add(row['bk8500_A'], row['esp32_ch1_A'])

    def readback_summary(self):
        def metrics(h):
            if not h.n:
                return {'n': 0}
            return {'n': h.n, 'mean_offset_A': h.total / h.n, 'MAE_A': h.total_abs / h.n,
                    'RMSE_A': math.sqrt(h.total_sq / h.n), 'max_abs_A': h.max_abs, 'p95_abs_A': h.percentile_abs(0.95)}
        fit = self.readback_fit.result()
        if fit is None:
            sign = {'status': 'NOT_ASSESSED', 'reason': 'fewer than 10 steady pairs or span <= 0.2 A',
                    'n': self.readback_fit.n}
        else:
            sign = {'status': 'CONSISTENT' if fit['slope'] > 0 else 'SIGN_MISMATCH', 'slope': fit['slope'],
                    'intercept_A': fit['intercept_A'], 'n': fit['n']}
        return {'readbacks': self.readback_n, 'paired': self.readback_paired,
                'all': metrics(self.readback_diff['all']), 'steady': metrics(self.readback_diff['steady']),
                'sign_check': sign, 'max_pair_dt_s': self.readback_max_dt if self.readback_paired else None,
                'max_query_s': self.readback_max_query if self.readback_n else None,
                'errors': self.readback_events['ELOAD_READBACK_ERROR'],
                'disabled_reason': self.readback_disabled_reason, 'latest': self.readback_latest,
                'basis': 'measured (BK8500 readback) vs measured (ESP32 CH1); difference = BK8500 - CH1. Neither is '
                         'a calibrated reference; steady pairs exclude timing differences'}

    def _add_delay(self, host, measured):
        """Accumulate the squared error of each lag (zero-order hold of the finite requests)."""
        cmds = [(c[0], c[1]) for c in self.commands if _finite(c[1])]
        if not cmds:
            return
        hosts = [c[0] for c in cmds]
        j = bisect.bisect_right(hosts, host - LAGS[0]) - 1
        for k, lag in enumerate(LAGS):
            t = host - lag
            while j >= 0 and hosts[j] > t:
                j -= 1
            if j < 0:
                break
            self.lag_sq[k] += (measured - cmds[j][1]) ** 2
            self.lag_n[k] += 1

    # ---- results
    def delay(self):
        std = math.sqrt(self.req_m2 / self.req_n) if self.req_n else 0.0
        if self.req_n < 10 or self.valid < 50:
            return {'basis': 'not_available', 'reliable': False, 'reason': 'too few commanded/measured samples'}
        if std < 0.05:
            return {'basis': 'not_available', 'reliable': False,
                    'reason': 'request nearly constant; no dynamics to correlate'}
        rmse = [math.sqrt(sq / n) if n else math.inf for sq, n in zip(self.lag_sq, self.lag_n)]
        best = min(range(len(LAGS)), key=lambda k: rmse[k])
        edge = best in (0, len(LAGS) - 1)
        return {'basis': 'estimate', 'best_lag_s': LAGS[best], 'at_search_edge': edge, 'reliable': not edge,
                'rmse_at_best_A': rmse[best], 'rmse_at_zero_lag_A': rmse[0],
                'reason': 'best lag at the search edge (0 or 1 s)' if edge else ''}

    def _chain(self):
        """Latest scaling chain. The pre-gain TORCS value is looked up now: control is read before telemetry."""
        if self.latest_chain is None:
            return None
        chain = dict(self.latest_chain)
        command = chain.pop('command')
        chain['pre_gain_A'] = (command['_pre_gain'] if '_pre_gain' in command
                               else self._telemetry_as_of(command['host_s']))
        return chain

    def summary(self):
        limits, gain = self._limits()
        full_scale = limits.get('discharge_max_A') or 1.0
        tracking = {c: {seg: m for seg, h in segs.items() if (m := h.metrics(full_scale)) is not None}
                    for c, segs in self.errors.items()}
        kcl = None
        if self.kcl_abs.n:
            kcl = {'n': self.kcl_abs.n, 'median': self.kcl_signed.median(), 'mean': self.kcl_signed.mean(),
                   'p95_abs': self.kcl_abs.percentile_abs(0.95), 'min': self.kcl_abs.min, 'max': self.kcl_abs.max}
        return {
            'coverage': {'cycles': self.n_cycles, 'commands': self.n_commands, 'telemetry': self.n_telemetry,
                         'valid_tracking_samples': self.valid, 'first_host_s': self.first_host,
                         'last_host_s': self.last_host},
            'tracking': {'basis': 'measured (ESP32 CH3) vs commanded (bench request/setpoint); tracking error, '
                                  'not instrument accuracy',
                         'full_scale_A': full_scale, 'metrics': tracking, 'delay': self.delay()},
            'sensing': {
                'kcl_residual_A': kcl,
                'ch1_vs_setpoint': {'n': self.ch1_diff_abs.n, 'median_A': self.ch1_diff_signed.median(),
                                    'p95_abs_A': self.ch1_diff_abs.percentile_abs(0.95),
                                    'fit': self.ch1_fit.result(),
                                    'basis': 'ESP32 CH1 vs the commanded setpoint; consistency only (no readback)'},
                'pre_arm_offsets_A': {k: h.median() for k, h in self.offsets.items()},
                'pre_arm_samples': self.offsets['i_cell'].n,
                'bk8500_vs_ch1': self.readback_summary()},
            'scaling': {
                'demand_gain': gain,
                'gain_check': {'compared': self.gain_n, 'outside_tolerance': self.gain_outside,
                               'median_ratio': (median * gain if (median := self.gain_hist.median()) is not None
                                                else None) if self.gain_n and gain else None,
                               'median_outside_range': bool(self.gain_n and gain and self.gain_hist.median() is None),
                               'without_telemetry': self.gain_cmds_without_telemetry},
                'stage_clamp': {'commands_with_demand': self.clamp_n, 'above_charge_max': self.clamp_above,
                                'below_minus_discharge_max': self.clamp_below,
                                'fraction': (self.clamp_above + self.clamp_below) / self.clamp_n
                                if self.clamp_n else None},
                'eload_saturation': {'running_samples': self.running_rows, 'saturated_samples': self.saturated_rows,
                                     'fraction': self.saturated_rows / self.running_rows if self.running_rows else None},
                'slew': {'samples': self.slew_rows, 'limited_samples': self.slew_limited,
                         'fraction': self.slew_limited / self.slew_rows if self.slew_rows else None,
                         'mean_abs_gap_A': self.slew_abs_total / self.slew_rows if self.slew_rows else None,
                         'basis': 'e-load target before the slew limit minus the setpoint sent (logged values)'},
                'latest_chain': self._chain()},
            'limits': {'samples': self.limit_n, 'states': dict(self.limit_states),
                       'sop_limited_fraction': self.limit_sop / self.limit_n if self.limit_n else None,
                       'state_limited_fraction': self.limit_state / self.limit_n if self.limit_n else None,
                       'min_requested_fraction_active': self.min_requested_active},
            'ocv_checks': list(self.ocv_checks),
        }
