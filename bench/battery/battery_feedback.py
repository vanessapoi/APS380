"""Propulsion feedback from ESP32-measured cell current (battery bench, TORCS mode).

SOC  = Coulomb counting of the measured, charging-positive cell current
       (existing cell_soc.CoulombCounter), on the ESP32 clock (t_ms).
SOP  = existing cell_sop.RintEstimator with bench-specific, unvalidated parameters
       (rint_sop_bench.json).
TORCS availability = existing cell_sop.vehicle_mapping applied to SOP / demand_gain,
       so the inverse mapping uses the same gain as the forward demand scaling
       (cell demand = standard scaling x demand_gain).

The resulting fraction goes to the existing native power limiter through
vehicle_power_limit.PowerFeedback. Propulsion is 0 unless the bench controller is
RUNNING with a fresh measurement. This is a demonstration estimate, not protection.

Optional temperature SOP (temperature_sop.TemperatureCandidate, literature-based candidate, NOT VALIDATED ON
EVE INR18650/35V): R0 becomes R_fixed + R_cell,25 * k(T) with the temperature of the latest sample.
  temperature_mode='active' (Mock only): the candidate replaces the SOP.
  temperature_mode='shadow': the existing SOP stays in control; the candidate is evaluated alongside (on the physical
    bench from the ESP32 RTD reading) and logged as sop_temperature_shadow_*; it never changes the fraction.
Without a model the SOP is exactly the existing one (the fixed sop_temperature_C 25 C is only the assumed-range
check of the existing estimator; no measured temperature enters it).
"""
import dataclasses
import json
import math
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / 'aps380_torcs_starter'))
from cell_soc import CellMeasurement, CoulombCounter, load_reference  # noqa: E402
from cell_sop import RintEstimator, RintParameters, vehicle_mapping  # noqa: E402
from charge_sop import regen_vehicle_mapping  # noqa: E402

DEFAULT_SOP_CONFIG = HERE / 'rint_sop_bench.json'
DEFAULT_SOP_CONFIG_10A = HERE / 'rint_sop_bench_10a.json'   # --current-profile 10A (mock only)
DEFAULT_SOP_CONFIG_6A = HERE / 'rint_sop_bench_6a.json'     # --current-profile 6A (mock only)
DEFAULT_CHARGE_SOP_CONFIG = HERE / 'charge_sop_bench.json'


def load_sop_parameters(path=DEFAULT_SOP_CONFIG):
    return RintParameters(**json.loads(Path(path).read_text(encoding='utf-8'))['parameters'])


def constrain_to_bench(params, limits):
    """SOP parameters no looser than the run's bench limits: (effective parameters, record).

    The discharge SOP must not assume more current or a lower voltage floor than this run's stage
    limits allow (--discharge-max-A, --v-min); otherwise TORCS would use power the bench never draws
    from the cell. The tighter value is used; the configured file is unchanged and the record says
    which values were tightened."""
    effective = dataclasses.replace(params, maximum_discharge_A=min(params.maximum_discharge_A, limits.discharge_max_A),
                                    minimum_voltage_V=max(params.minimum_voltage_V, limits.v_min))
    return effective, _constraint_record(params, effective, {'maximum_discharge_A': ('discharge_max_A', limits.discharge_max_A),
                                                             'minimum_voltage_V': ('v_min', limits.v_min)})


def constrain_charge_to_bench(params, limits):
    """Charge-side SOP no looser than the run's --charge-max-A and --v-max: (effective, record)."""
    effective = dataclasses.replace(params, maximum_charge_A=min(params.maximum_charge_A, limits.charge_max_A),
                                    maximum_voltage_V=min(params.maximum_voltage_V, limits.v_max))
    return effective, _constraint_record(params, effective, {'maximum_charge_A': ('charge_max_A', limits.charge_max_A),
                                                             'maximum_voltage_V': ('v_max', limits.v_max)})


def _constraint_record(configured, effective, bench):
    fields = {}
    for name, (limit_name, limit_value) in bench.items():
        before, after = getattr(configured, name), getattr(effective, name)
        fields[name] = dict(configured=before, bench_limit=limit_value, bench_limit_name=limit_name, effective=after,
                            tightened=after != before)
    return dict(rule="SOP limits are the tighter of the SOP configuration and this run's bench stage limits",
                fields=fields, tightened=[n for n, f in fields.items() if f['tightened']])


class MeasuredSocObserver:
    """Thread-safe Coulomb counter fed with bench Samples (charging-positive i_cell).

    Integration status is counted so a run can be audited: samples skipped for missing values,
    re-anchors after a gap or ESP32 reboot (the unobserved interval is never integrated) and
    samples where the SOC hit the [0, 1] boundary. on_event(name, **fields), if set, receives
    SOC_SAMPLE_MISSING / SOC_REANCHOR / SOC_CLAMPED once at the start of each episode.
    The SOC calculation itself is unchanged by this bookkeeping.
    """

    def __init__(self, capacity_Ah, initial_soc, max_gap_s=1.0, stale_s=0.5,
                 temperature_C=25.0, clock=time.perf_counter, on_event=None):
        if not (math.isfinite(initial_soc) and 0 <= initial_soc <= 1):
            raise ValueError('initial SOC must be a fraction in [0, 1]')
        self.capacity_Ah, self.initial_soc = capacity_Ah, initial_soc
        self.max_gap_s, self.stale_s = max_gap_s, stale_s
        self.temperature_C, self.clock = temperature_C, clock
        self.lock = threading.Lock()
        self.counter = None
        self.soc = initial_soc
        self.last_t_ms = None
        self.last_host_s = None
        self.gaps = 0
        self.samples = 0
        self.on_event = on_event
        self.missing_samples = 0
        self.reanchors = {'gap': 0, 'reboot': 0}
        self.clamped_samples = 0
        self._missing_episode = False
        self._clamp_episode = False

    def _emit(self, events):
        if self.on_event is not None:
            for name, fields in events:
                self.on_event(name, **fields)

    def update(self, sample):
        events = []
        values = (sample.i_cell, sample.v_cell)
        if any(not isinstance(v, (int, float)) or math.isnan(v) for v in values) or sample.v_cell <= 0:
            with self.lock:
                self.missing_samples += 1
                if not self._missing_episode:
                    self._missing_episode = True
                    events.append(('SOC_SAMPLE_MISSING', dict(t_ms=sample.t_ms, soc=self.soc,
                                                              missing_samples=self.missing_samples)))
            self._emit(events)
            return
        m = CellMeasurement('esp32', sample.t_ms / 1000.0, sample.v_cell, sample.i_cell, self.temperature_C)
        with self.lock:
            self._missing_episode = False
            if self.counter is None:
                self.counter = CoulombCounter(self.capacity_Ah, self.max_gap_s, self.soc, m)
            elif sample.t_ms <= self.last_t_ms or (sample.t_ms - self.last_t_ms) / 1000.0 > self.max_gap_s:
                # Reboot or gap: never integrate the unobserved interval; re-anchor at the current SOC.
                kind = 'reboot' if sample.t_ms <= self.last_t_ms else 'gap'
                self.gaps += 1
                self.reanchors[kind] += 1
                events.append(('SOC_REANCHOR', dict(kind=kind, t_ms=sample.t_ms, previous_t_ms=self.last_t_ms,
                                                    soc=self.soc, gaps=self.gaps)))
                self.counter = CoulombCounter(self.capacity_Ah, self.max_gap_s, self.soc, m)
            else:
                estimate = self.counter.update(m)
                self.soc = estimate.soc
                if estimate.boundary_clipped:
                    self.clamped_samples += 1
                    if not self._clamp_episode:
                        events.append(('SOC_CLAMPED', dict(t_ms=sample.t_ms, soc=self.soc,
                                                           soc_unclamped=estimate.soc_unclamped)))
                self._clamp_episode = estimate.boundary_clipped
            self.last_t_ms, self.last_host_s = sample.t_ms, sample.host_s
            self.samples += 1
        self._emit(events)

    def snapshot(self):
        with self.lock:
            age = None if self.last_host_s is None else self.clock() - self.last_host_s
            return dict(soc=self.soc, age_s=age, fresh=age is not None and age <= self.stale_s,
                        gaps=self.gaps, samples=self.samples, missing_samples=self.missing_samples,
                        reanchors=dict(self.reanchors), clamped_samples=self.clamped_samples)


def binding_constraint(result, maximum_discharge_A):
    """Which constraint sets the allowed discharge current: CURRENT_LIMIT, VOLTAGE_FLOOR, SOC_BUDGET or INVALID."""
    if result.get('sop_model_valid') is False:
        return 'INVALID'
    allowed = result['sop_max_discharge_A']
    for name, value in (('VOLTAGE_FLOOR', result['sop_voltage_constraint_A']),
                        ('SOC_BUDGET', result['sop_soc_budget_constraint_A']), ('CURRENT_LIMIT', maximum_discharge_A)):
        if abs(allowed - value) <= 1e-12:
            return name
    return 'UNKNOWN'


class MeasuredRintPolicy:
    """PowerFeedback policy: measured SOC -> Rint SOP -> TORCS availability."""
    label = 'ESP32 MEASURED CELL CURRENT SOC + RINT SOP (UNVALIDATED R0/OCV); NOT PHYSICAL PROTECTION'

    def __init__(self, parameters, observer, demand_gain, controller_state, sop_temperature_C=25.0,
                 temperature_model=None, temperature_source=None, clock=time.perf_counter, charge_parameters=None,
                 current_basis='terminal', voltage_guard=None, measurement_source=None, temperature_mode='active',
                 temperature_source_label=None):
        if not (math.isfinite(demand_gain) and demand_gain > 0):
            raise ValueError('demand_gain must be positive')
        # current_basis: how the SOP discharge limit becomes TORCS availability.
        #   'terminal' (original): cell power = I_sop x V_terminal(I_sop) (~ the voltage floor when it binds). The
        #     forward demand converts cell power to current at V_nominal, so the bench requests only
        #     I_sop x V_terminal / V_nominal (~0.82 x I_sop at a 3.0 V floor).
        #   'nominal': cell power = I_sop x V_nominal, the inverse of the forward demand conversion (the charge
        #     SOP mapping already uses this basis), so full pedal requests exactly I_sop. The voltage-floor
        #     current itself is unchanged.
        if current_basis not in ('terminal', 'nominal'):
            raise ValueError("current_basis must be 'terminal' or 'nominal'")
        # voltage_guard (dict(margin_V=...)) or None: closed-loop limit from the latest measured terminal voltage and
        # current. With V(I) ~ V_meas + (I - I_meas) * R (charging-positive I, R = r0 + margin), the discharge
        # current that reaches V_min + margin and the charge current that reaches V_max - margin are computed and
        # only ever LOWER the model limits (min). It covers voltage drop the Rint model does not predict
        # (polarisation, resistance above the assumption). Needs measurement_source() -> latest bench Sample.
        if voltage_guard is not None:
            if measurement_source is None:
                raise ValueError('the measured-voltage guard needs a measurement source')
            margin = voltage_guard.get('margin_V')
            if not (isinstance(margin, (int, float)) and math.isfinite(margin) and 0 <= margin < 0.5):
                raise ValueError('voltage guard margin_V must be in [0, 0.5) V')
        self.current_basis, self.voltage_guard, self.measurement_source = current_basis, voltage_guard, measurement_source
        self.estimator = RintEstimator(parameters, load_reference())
        self.observer, self.gain = observer, demand_gain
        self.controller_state = controller_state
        self.sop_temperature_C = sop_temperature_C
        self.cell = self.profile = None
        self.was_running = False
        # Literature-based candidate; None = the existing temperature-independent SOP. 'active' replaces the SOP
        # (Mock only, enforced by the bench CLI); 'shadow' only evaluates and logs it next to the existing SOP.
        if temperature_mode not in ('active', 'shadow'):
            raise ValueError("temperature_mode must be 'active' or 'shadow'")
        if temperature_model is not None:
            if temperature_source is None:
                raise ValueError('the temperature SOP candidate needs a temperature source')
            temperature_model.resistance(25.0, parameters.r0_ohm)      # rejects a cell share >= the total R0
        self.temperature_model, self.temperature_source, self.clock = temperature_model, temperature_source, clock
        self.temperature_mode = temperature_mode
        self.temperature_source_label = temperature_source_label or 'mock injected (simulation only)'
        self._candidate_cache = (None, None)
        # Optional charge-side SOP (--charge-sop, mock only): regeneration availability for TORCS.
        self.charge = None
        if charge_parameters is not None:
            from charge_sop import ChargeEstimator
            self.charge = ChargeEstimator(charge_parameters, parameters, self.estimator.reference)

    def configure(self, cell, profile):
        self.cell, self.profile = cell, profile

    def describe(self):
        p = self.estimator.p
        return dict(policy='battery-bench-measured-rint', demand_gain=self.gain,
                    sop_temperature_C=self.sop_temperature_C, r0_ohm=p.r0_ohm,
                    minimum_voltage_V=p.minimum_voltage_V, maximum_discharge_A=p.maximum_discharge_A,
                    capacity_Ah=p.capacity_Ah, soc_reserve_fraction=p.soc_reserve_fraction,
                    soc_source='ESP32 measured cell current (Coulomb counting)',
                    physical_safety_authorization=False, current_basis=self.current_basis,
                    voltage_guard=self.voltage_guard,
                    **({('temperature_sop_candidate' if self.temperature_mode == 'active' else
                         'temperature_sop_shadow'): dict(self.temperature_model.describe(), mode=self.temperature_mode,
                                                         source=self.temperature_source_label,
                                                         applied_to_propulsion=self.temperature_mode == 'active')}
                       if self.temperature_model is not None else {}),
                    **({'charge_sop': dict(dataclasses.asdict(self.charge.c), r0_ohm=p.r0_ohm,
                                           r0_margin_ohm=p.r0_margin_ohm, ocv_margin_V=p.ocv_margin_V,
                                           soc_margin_fraction=p.soc_margin_fraction,
                                           note='unvalidated; temperature candidate (if any) not applied to charging')}
                       if self.charge is not None else {}))

    def _candidate_estimate(self, soc):
        """Rint SOP with the candidate R(T) and the temperature current derating D(T); invalid (0 W) when the
        temperature is unusable or outside the operating range."""
        from temperature_sop import OUTSIDE_OPERATING, TELEMETRY_LABEL, temperature_input
        model, p = self.temperature_model, self.estimator.p
        status, temp = temperature_input(self.temperature_source(), self.clock(), model.temperature_stale_s)
        split = model.resistance(temp, p.r0_ohm) if status == 'VALID' else None
        if status == 'VALID' and split is None:
            status = OUTSIDE_OPERATING
        cap = None
        if split is not None:
            key = round(split['r_effective_ohm'], 12)
            if self._candidate_cache[0] != key:
                params = dataclasses.replace(p, r0_ohm=split['r_effective_ohm'])
                self._candidate_cache = (key, RintEstimator(params, self.estimator.reference))
            result = self._candidate_cache[1].estimate(soc, self.sop_temperature_C)
            cap = p.maximum_discharge_A * split['derate']          # cold / hot current derating (ASSUMED)
            if cap < result['sop_max_discharge_A']:
                at_power = min(result['sop_current_at_max_power_A'], cap)
                terminal = result['sop_guarded_ocv_V'] - at_power * result['sop_r0_guarded_ohm']
                result.update(sop_max_discharge_A=cap, sop_current_at_max_power_A=at_power,
                              sop_terminal_at_max_power_V=terminal, sop_max_discharge_W=max(0.0, terminal * at_power),
                              sop_reason='TEMPERATURE_DERATING')
        else:
            result = self.estimator.estimate(soc, self.sop_temperature_C)
            result.update(sop_max_discharge_A=0.0, sop_current_at_max_power_A=0.0, sop_max_discharge_W=0.0,
                          sop_terminal_at_max_power_V=None, sop_model_valid=False,
                          sop_reason=f'{status}: temperature SOP candidate not evaluated (no substitute temperature)')
        lo, hi = model.range_C
        result.update(
            sop_temperature_model='literature_candidate', sop_temperature_label=TELEMETRY_LABEL,
            sop_temperature_input_C=temp, sop_temperature_status=status,
            sop_temperature_source=self.temperature_source_label, sop_temperature_mode=self.temperature_mode,
            sop_temperature_k=split and split['k'], sop_r_cell_ohm=split and split['r_cell_ohm'],
            sop_r_fixed_ohm=p.r0_ohm - model.cell_resistance_25C_ohm, sop_r_effective_ohm=split and split['r_effective_ohm'],
            sop_temperature_range_C=f'{lo:g}-{hi:g}',
            sop_temperature_operating_range_C='{:g}-{:g}'.format(*model.operating_range_C),
            sop_temperature_derate=split and split['derate'], sop_temperature_cap_A=cap,
            sop_temperature_k_held=split and split['k_held'],
            sop_binding=(status if split is None else 'TEMPERATURE_DERATING'
                         if result.get('sop_reason') == 'TEMPERATURE_DERATING' else
                         binding_constraint(result, p.maximum_discharge_A)))
        return result

    def _guard_sample(self, snap):
        """Latest measured sample for the voltage guard, or None (guard off, stale or incomplete data)."""
        if self.voltage_guard is None or not snap['fresh']:
            return None
        s = self.measurement_source()
        values = (getattr(s, 'v_cell', None), getattr(s, 'i_cell', None))
        if s is None or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in values) or s.v_cell <= 0:
            return None
        return s

    def _guard_discharge(self, result, s):
        p = self.estimator.p
        r = p.r0_ohm + p.r0_margin_ohm
        target = p.minimum_voltage_V + self.voltage_guard['margin_V']
        guard = max(0.0, (s.v_cell - target) / r - s.i_cell)      # discharge magnitude reaching the target
        result.update(sop_measured_guard_A=guard, sop_measured_guard_target_V=target,
                      sop_measured_V=s.v_cell, sop_measured_I=s.i_cell)
        if guard < result['sop_max_discharge_A']:
            result.update(sop_max_discharge_A=guard, sop_current_at_max_power_A=guard,
                          sop_terminal_at_max_power_V=target, sop_max_discharge_W=guard * target,
                          sop_reason='MEASURED_VOLTAGE_GUARD')

    def _guard_charge(self, charge, s):
        p, c = self.estimator.p, self.charge.c
        r = p.r0_ohm + p.r0_margin_ohm
        target = c.maximum_voltage_V - self.voltage_guard['margin_V']
        guard = max(0.0, s.i_cell + (target - s.v_cell) / r)      # charge current reaching the target
        charge.update(charge_sop_measured_guard_A=guard, charge_sop_measured_guard_target_V=target)
        if guard < charge['charge_sop_max_charge_A']:
            charge.update(charge_sop_max_charge_A=guard, charge_sop_terminal_V=target,
                          charge_sop_max_charge_W=guard * target, charge_sop_binding='MEASURED_VOLTAGE_GUARD')

    def _guard_and_map(self, result, sample, row):
        """Measured-voltage guard (if any), current basis and TORCS mapping of one discharge SOP result; fraction."""
        if sample is not None and result.get('sop_model_valid', True):
            self._guard_discharge(result, sample)
        if self.current_basis == 'nominal':
            basis_W = result['sop_max_discharge_A'] * self.cell.nominal_voltage_V
        else:
            basis_W = result['sop_max_discharge_W']
        result.update(sop_current_basis=self.current_basis, sop_request_basis_W=basis_W)
        # Same gain as the forward demand scaling: cell W / gain -> standard-scale cell W.
        result.update(vehicle_mapping(basis_W / self.gain, self.cell, self.profile, row))
        return math.floor(result['sop_vehicle_fraction'] * 1e9) / 1e9

    def _shadow(self, soc, sample, row, usable):
        """sop_temperature_shadow_* fields: what the candidate would allow; never applied, never raises."""
        try:
            sh = self._candidate_estimate(soc)
            fraction = self._guard_and_map(sh, sample, row) if usable else 0.0
            return dict(sop_temperature_shadow_status=sh['sop_temperature_status'],
                        sop_temperature_shadow_input_C=sh['sop_temperature_input_C'],
                        sop_temperature_shadow_k=sh['sop_temperature_k'],
                        sop_temperature_shadow_r_effective_ohm=sh['sop_r_effective_ohm'],
                        sop_temperature_shadow_max_discharge_A=sh['sop_max_discharge_A'],
                        sop_temperature_shadow_vehicle_fraction=fraction,
                        sop_temperature_shadow_source=self.temperature_source_label,
                        sop_temperature_mode='shadow')
        except Exception as exc:                                   # logging only: the applied SOP is unaffected
            return dict(sop_temperature_shadow_status='SHADOW_ERROR', sop_temperature_shadow_input_C=None,
                        sop_temperature_shadow_reason=repr(exc)[:120], sop_temperature_mode='shadow')

    def evaluate_row(self, row):
        if self.cell is None:
            raise ValueError('Policy requires the receiver scaling/profile (configure)')
        snap = self.observer.snapshot()
        state = self.controller_state()
        active = self.temperature_model is not None and self.temperature_mode == 'active'
        result = (self._candidate_estimate(snap['soc']) if active else
                  self.estimator.estimate(snap['soc'], self.sop_temperature_C))
        sample = self._guard_sample(snap)
        fraction = self._guard_and_map(result, sample, row)
        if self.temperature_model is not None and not active:
            result.update(self._shadow(snap['soc'], sample, row, state == 'RUNNING' and snap['fresh']))
        result.update(sop_unquantized_vehicle_fraction=result['sop_vehicle_fraction'],
                      measured_soc=snap['soc'], measured_soc_age_s=snap['age_s'],
                      measured_soc_gaps=snap['gaps'], bench_state=state, demand_gain=self.gain)
        if state == 'RUNNING':
            self.was_running = True
        if self.charge is not None:
            # Charge-side SOP at the same SOC; the temperature candidate (if any) is not applied to charging.
            charge = self.charge.estimate(snap['soc'], self.sop_temperature_C)
            if sample is not None and charge.get('charge_sop_model_valid', True):
                self._guard_charge(charge, sample)
            charge.update(regen_vehicle_mapping(charge['charge_sop_max_charge_A'] / self.gain, self.cell, self.profile))
            result.update(charge)
        if state != 'RUNNING' or not snap['fresh']:
            reason = (f'BENCH_{state}' if state != 'RUNNING' else 'ESP32_MEASUREMENT_STALE')
            fraction = 0.0
            result.update(sop_vehicle_fraction=0.0, sop_model_valid=False,
                          sop_waiting_for_measurement=not self.was_running,
                          sop_reason=reason + '; propulsion unavailable')
            if self.charge is not None:
                result.update(charge_vehicle_fraction=0.0, charge_sop_binding=reason)
        else:
            result['sop_vehicle_fraction'] = fraction
        return snap['soc'], fraction, result
