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
"""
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

DEFAULT_SOP_CONFIG = HERE / 'rint_sop_bench.json'


def load_sop_parameters(path=DEFAULT_SOP_CONFIG):
    return RintParameters(**json.loads(Path(path).read_text(encoding='utf-8'))['parameters'])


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


class MeasuredRintPolicy:
    """PowerFeedback policy: measured SOC -> Rint SOP -> TORCS availability."""
    label = 'ESP32 MEASURED CELL CURRENT SOC + RINT SOP (UNVALIDATED R0/OCV); NOT PHYSICAL PROTECTION'

    def __init__(self, parameters, observer, demand_gain, controller_state, sop_temperature_C=25.0):
        if not (math.isfinite(demand_gain) and demand_gain > 0):
            raise ValueError('demand_gain must be positive')
        self.estimator = RintEstimator(parameters, load_reference())
        self.observer, self.gain = observer, demand_gain
        self.controller_state = controller_state
        self.sop_temperature_C = sop_temperature_C
        self.cell = self.profile = None
        self.was_running = False

    def configure(self, cell, profile):
        self.cell, self.profile = cell, profile

    def describe(self):
        p = self.estimator.p
        return dict(policy='battery-bench-measured-rint', demand_gain=self.gain,
                    sop_temperature_C=self.sop_temperature_C, r0_ohm=p.r0_ohm,
                    minimum_voltage_V=p.minimum_voltage_V, maximum_discharge_A=p.maximum_discharge_A,
                    capacity_Ah=p.capacity_Ah, soc_reserve_fraction=p.soc_reserve_fraction,
                    soc_source='ESP32 measured cell current (Coulomb counting)',
                    physical_safety_authorization=False)

    def evaluate_row(self, row):
        if self.cell is None:
            raise ValueError('Policy requires the receiver scaling/profile (configure)')
        snap = self.observer.snapshot()
        state = self.controller_state()
        result = self.estimator.estimate(snap['soc'], self.sop_temperature_C)
        # Same gain as the forward demand scaling: cell W / gain -> standard-scale cell W.
        result.update(vehicle_mapping(result['sop_max_discharge_W'] / self.gain, self.cell, self.profile, row))
        fraction = math.floor(result['sop_vehicle_fraction'] * 1e9) / 1e9
        result.update(sop_unquantized_vehicle_fraction=result['sop_vehicle_fraction'],
                      measured_soc=snap['soc'], measured_soc_age_s=snap['age_s'],
                      measured_soc_gaps=snap['gaps'], bench_state=state, demand_gain=self.gain)
        if state == 'RUNNING':
            self.was_running = True
        if state != 'RUNNING' or not snap['fresh']:
            reason = (f'BENCH_{state}' if state != 'RUNNING' else 'ESP32_MEASUREMENT_STALE')
            fraction = 0.0
            result.update(sop_vehicle_fraction=0.0, sop_model_valid=False,
                          sop_waiting_for_measurement=not self.was_running,
                          sop_reason=reason + '; propulsion unavailable')
        else:
            result['sop_vehicle_fraction'] = fraction
        return snap['soc'], fraction, result
