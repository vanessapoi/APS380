"""Rest tracking and OCV CHECK for the battery bench (record only, never corrects SOC).

OCV CHECK compares the Coulomb-counted SOC (MeasuredSocObserver) with the SOC that the
candidate OCV curve (aps380_torcs_starter/profiles/eve_35v_ocv_candidate.json) gives for the
measured cell voltage. The comparison is only meaningful when the cell has relaxed, so every
result carries a qualification:

    qualified    rest >= the reference rest (3600 s), |I| <= 10 mA throughout, voltage settled,
                 temperature measured within 25 +/- 2 C, cell connection confirmed.
    approximate  rest >= min_rest_s with |I| <= 10 mA and a settled voltage, but the reference
                 rest time or a measured temperature is missing (the usual bench case).
    unqualified  anything else (current above the rest limit, rest too short, voltage still
                 moving, data stale, cell connection not confirmed, voltage outside the table).

Rest is judged only from measured cell current, voltage and time on the ESP32 clock. A stopped
TORCS vehicle is not evidence of rest (auxiliary load, regulation error and relaxation remain).
Charging-positive current, as everywhere in the bench.
"""
import collections
import dataclasses
import datetime as dt
import math

# Reasons that make a check unqualified (the OCV-SOC is not a usable reference).
BLOCKING = ('NO_SAMPLE', 'ESP32_SAMPLE_STALE', 'CELL_CONNECTION_NOT_CONFIRMED', 'NOT_AT_REST',
            'REST_TOO_SHORT', 'VOLTAGE_NOT_SETTLED', 'VOLTAGE_OUTSIDE_OCV_TABLE',
            'TEMPERATURE_OUTSIDE_REFERENCE')
# Reasons that leave the check approximate.
SOFT = ('REST_SHORTER_THAN_REFERENCE', 'TEMPERATURE_NOT_MEASURED')


def _missing(value):
    return not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value)


@dataclasses.dataclass(frozen=True)
class OcvCheckPolicy:
    rest_current_A: float = 0.01        # reference initialization_policy.max_abs_rest_current_A
    min_rest_s: float = 60.0            # shortest rest for an 'approximate' result (bench choice)
    reference_rest_s: float = 3600.0    # paper rest duration behind the OCV fit
    settle_window_s: float = 30.0       # voltage must be stable over this trailing window
    settle_max_dv_V: float = 0.008      # one INA3221 bus-voltage LSB
    reference_temperature_C: float = 25.0
    temperature_tolerance_C: float = 2.0
    max_gap_s: float = 1.0              # same gap rule as the SOC observer

    def validate(self):
        for f in dataclasses.fields(self):
            value = getattr(self, f.name)
            if _missing(value) or (value <= 0 and f.name != 'reference_temperature_C'):
                raise ValueError(f'{f.name} must be a positive finite number')
        if self.min_rest_s > self.reference_rest_s:
            raise ValueError('min_rest_s must not exceed reference_rest_s')
        if self.settle_window_s > self.min_rest_s:
            raise ValueError('settle_window_s must not exceed min_rest_s')
        return self

    @classmethod
    def from_reference(cls, reference, **overrides):
        """Take the rest current, rest time and temperature window from the OCV reference."""
        return cls(rest_current_A=reference.max_abs_rest_current_A,
                   reference_rest_s=reference.min_rest_duration_s,
                   reference_temperature_C=reference.temperature_C,
                   temperature_tolerance_C=reference.temperature_tolerance_C, **overrides).validate()


class RestTracker:
    """Follows bench Samples and measures the current rest period on the ESP32 clock.

    A rest period starts at the first sample with |i_cell| <= rest_current_A and ends at any
    sample above that limit, a missing value, a data gap or an ESP32 reboot.
    """

    def __init__(self, policy):
        self.policy = policy.validate()
        self.start_t_ms = None
        self.last_t_ms = None
        self.max_abs_i = 0.0
        self.window = collections.deque()   # (t_ms, v) inside the settle window
        self.temp_min = self.temp_max = None
        self.temp_missing = False
        self.last_break = 'NO_DATA'
        self.breaks = collections.Counter()

    def _break(self, reason):
        if self.start_t_ms is not None or self.last_break != reason:
            self.breaks[reason] += 1
        self.start_t_ms = None
        self.window.clear()
        self.max_abs_i = 0.0
        self.temp_min = self.temp_max = None
        self.temp_missing = False
        self.last_break = reason

    def update(self, sample):
        t = sample.t_ms
        if self.last_t_ms is not None and (t <= self.last_t_ms or
                                           (t - self.last_t_ms) / 1000.0 > self.policy.max_gap_s):
            self._break('GAP_OR_REBOOT')
        self.last_t_ms = t
        if _missing(sample.i_cell) or _missing(sample.v_cell) or sample.v_cell <= 0:
            self._break('MISSING_VALUE')
            return
        if abs(sample.i_cell) > self.policy.rest_current_A:
            self._break('CURRENT_ABOVE_REST_LIMIT')
            return
        if self.start_t_ms is None:
            self.start_t_ms = t
        self.max_abs_i = max(self.max_abs_i, abs(sample.i_cell))
        self.window.append((t, sample.v_cell))
        while self.window and (t - self.window[0][0]) / 1000.0 > self.policy.settle_window_s:
            self.window.popleft()
        temp = getattr(sample, 'temp_C', math.nan)
        if _missing(temp):
            self.temp_missing = True
        else:
            self.temp_min = temp if self.temp_min is None else min(self.temp_min, temp)
            self.temp_max = temp if self.temp_max is None else max(self.temp_max, temp)

    def snapshot(self):
        at_rest = self.start_t_ms is not None
        volts = [v for _, v in self.window]
        return dict(at_rest=at_rest,
                    rest_s=(self.last_t_ms - self.start_t_ms) / 1000.0 if at_rest else 0.0,
                    rest_max_abs_current_A=self.max_abs_i if at_rest else None,
                    settle_window_dv_V=(max(volts) - min(volts)) if volts else None,
                    temperature_min_C=self.temp_min, temperature_max_C=self.temp_max,
                    temperature_missing=self.temp_missing or self.temp_min is None,
                    last_break=None if at_rest else self.last_break,
                    rest_breaks=dict(self.breaks))


def ocv_check(reference, tracker, sample, now_s, stale_s, cell_connection_confirmed, bench_state,
              cc=None, soc_init=None):
    """Build one OCV CHECK record. Pure: it reads state and never changes the SOC estimate.

    cc: MeasuredSocObserver.snapshot() or None when SOC tracking is off.
    Difference = (CC-SOC - OCV-SOC) in percentage points of SOC.
    """
    policy = tracker.policy
    rest = tracker.snapshot()
    reasons = []
    rec = dict(check_wall_time=dt.datetime.now().isoformat(timespec='milliseconds'),
               bench_state=bench_state, cell_connection_confirmed=bool(cell_connection_confirmed))
    if sample is None:
        reasons.append('NO_SAMPLE')
    else:
        rec.update(t_ms=sample.t_ms, sample_host_s=sample.host_s, sample_age_s=round(now_s - sample.host_s, 3),
                   v_cell_V=sample.v_cell, i_cell_A=sample.i_cell,
                   temperature_C=None if _missing(getattr(sample, 'temp_C', math.nan)) else sample.temp_C)
        if now_s - sample.host_s > stale_s:
            reasons.append('ESP32_SAMPLE_STALE')
    if not cell_connection_confirmed:
        reasons.append('CELL_CONNECTION_NOT_CONFIRMED')
    rec.update(rest_s=round(rest['rest_s'], 1), rest_max_abs_current_A=rest['rest_max_abs_current_A'],
               rest_current_limit_A=policy.rest_current_A, settle_window_s=policy.settle_window_s,
               settle_window_dv_V=None if rest['settle_window_dv_V'] is None else round(rest['settle_window_dv_V'], 4),
               settle_max_dv_V=policy.settle_max_dv_V, min_rest_s=policy.min_rest_s,
               reference_rest_s=policy.reference_rest_s, rest_last_break=rest['last_break'])
    if not rest['at_rest']:
        reasons.append('NOT_AT_REST')
    else:
        if rest['rest_s'] < policy.min_rest_s:
            reasons.append('REST_TOO_SHORT')
        # 1e-6 V absorbs float error, so one-LSB toggling (e.g. 3.696 <-> 3.704 V) counts as settled.
        if rest['rest_s'] < policy.settle_window_s or rest['settle_window_dv_V'] > policy.settle_max_dv_V + 1e-6:
            reasons.append('VOLTAGE_NOT_SETTLED')
        if rest['rest_s'] < policy.reference_rest_s:
            reasons.append('REST_SHORTER_THAN_REFERENCE')
        if rest['temperature_missing']:
            reasons.append('TEMPERATURE_NOT_MEASURED')
        else:
            low = policy.reference_temperature_C - policy.temperature_tolerance_C
            high = policy.reference_temperature_C + policy.temperature_tolerance_C
            if not (low <= rest['temperature_min_C'] and rest['temperature_max_C'] <= high):
                reasons.append('TEMPERATURE_OUTSIDE_REFERENCE')
    ocv_soc = None
    if sample is not None and not _missing(sample.v_cell):
        try:
            ocv_soc = reference.soc_from_ocv(sample.v_cell)
        except ValueError as exc:
            reasons.append('VOLTAGE_OUTSIDE_OCV_TABLE')
            rec['ocv_lookup_error'] = str(exc)
    cc_soc = None if cc is None else cc.get('soc')
    rec.update(ocv_reference=reference.reference_id, ocv_soc=ocv_soc, cc_soc=cc_soc,
               soc_difference_pp=None if ocv_soc is None or cc_soc is None else round(100.0 * (cc_soc - ocv_soc), 3),
               cc_status=None if cc is None else {k: cc.get(k) for k in (
                   'fresh', 'gaps', 'reanchors', 'clamped_samples', 'missing_samples', 'samples')},
               soc_init=None if soc_init is None else {k: soc_init.get(k) for k in (
                   'method', 'initial_soc', 'qualification')})
    blocking = [r for r in reasons if r in BLOCKING]
    rec['qualification'] = 'unqualified' if blocking else ('approximate' if reasons else 'qualified')
    rec['reasons'] = reasons
    rec['correction_applied'] = False
    return rec


def describe(rec):
    """One console line for an OCV CHECK record."""
    def pct(x):
        return '-' if x is None else f'{100 * x:.1f} %'
    diff = rec.get('soc_difference_pp')
    v = rec.get('v_cell_V')
    i = rec.get('i_cell_A')
    return (f"OCV CHECK [{rec['qualification'].upper()}] "
            f"V {'-' if v is None else f'{v:.3f}'} V, I {'-' if i is None else f'{i:+.3f}'} A, "
            f"rest {rec['rest_s']:.0f} s | OCV-SOC {pct(rec['ocv_soc'])}, CC-SOC {pct(rec['cc_soc'])}, "
            f"difference {'-' if diff is None else f'{diff:+.2f} %p'}"
            + (f" | reasons: {', '.join(rec['reasons'])}" if rec['reasons'] else '')
            + ' | recorded only; SOC not corrected.')
