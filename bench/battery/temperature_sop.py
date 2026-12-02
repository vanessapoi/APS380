"""Literature-based candidate: temperature-dependent cell resistance for the Rint SOP (Mock/simulation only).

LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V.

Model
    R(T) = R_fixed + R_cell,25 * k(T)              R_fixed = R0_total(25 C) - R_cell,25  (temperature independent)
    k(T) = R_eff,cell(T, dt) / R_eff,cell(25 C, dt)
    R_eff(T, dt) = Rs + R1 (1 - exp(-dt / (R1 C1))) + R2 (1 - exp(-dt / (R2 C2)))

  - Rs, R1, C1, R2, C2: second-order RC ECM discharge parameters of four comparable NMC 18650 cells at 5, 25
    and 40 C (Zatta et al., Batteries 2024, 10, 248, Appendix A; transcribed in zatta2024_ecm_discharge.json).
    k at each tabulated temperature is the median over cells and SoC 0.2-0.8 of the per-row ratio.
  - dt is the SOP horizon (the soc_budget_horizon_s of the bench SOP parameters, 10 s): the effective
    resistance of a constant-current pulse of that length. R2 (time constant minutes) adds about 2 % at 10 s.
  - Between tabulated temperatures ln k is linear in 1/T (Arrhenius form). Outside 5-40 C k is held at the
    nearest tabulated value (no extrapolation of the literature data).
  - Current derating D(T) (ASSUMED, BMS style; 'derating' in temperature_sop_candidate.json): the discharge
    current is capped at maximum_discharge_A x D(T). D = 1 between cold_full_current_C (5 C) and
    hot_full_current_C (45 C), linear to 0 at the datasheet discharge limits -20 C and 60 C (EVE INR18650/35V).
    Together: slightly warmer than 25 C -> lower R -> more power; cold -> higher R and, below 5 C, the derating;
    hot (above 45 C) -> derating; at -20 C / 60 C no discharge. Outside -20..60 C the SOP is invalid (0).
  - R0_total(25 C) is the bench's configured r0_ohm (0.1 ohm, measured on the bench as cell + wiring + shunt +
    contacts). Only the assumed cell share R_cell,25 depends on temperature. At 25 C the result equals the
    existing (temperature-independent) SOP exactly.

The temperature input must be a valid reading: finite, without an RTD fault flag, physically plausible
(PLAUSIBLE_RANGE_C; outside it the reading is a sensor or wiring fault such as an open RTD, not a cell temperature)
and no older than temperature_stale_s. Otherwise the SOP is invalid with a stated reason; no other temperature is
substituted (in particular never 25 C).

Temperature sources (battery_feedback.MeasuredRintPolicy):
  - active: the candidate R(T) replaces the fixed R0 (Mock only; the input is the injected mock temperature, carried
    in the same Sample fields temp_C / rtd_fault as an ESP32 DATA row).
  - shadow: the existing SOP stays in control; the candidate is evaluated alongside from the latest sample (on the
    physical bench the ESP32 RTD reading) and only logged (sop_temperature_shadow_* telemetry), never applied.
"""
import json
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / 'temperature_sop_candidate.json'
LABEL = 'LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V'
# ASCII form for telemetry rows: the TORCS receiver writes live_profile.csv in the system code page.
TELEMETRY_LABEL = LABEL.replace('—', '-')
KELVIN = 273.15
# Outside this window a reading is a sensor or wiring fault (open RTD about -242 C), not a cell temperature.
PLAUSIBLE_RANGE_C = (-40.0, 100.0)
OUTSIDE_OPERATING = 'TEMPERATURE_OUTSIDE_OPERATING_RANGE'
# Telemetry text of the temperature source (ASCII, see TELEMETRY_LABEL).
SOURCE_MOCK = 'mock injected via the ESP32 sample fields (simulation only)'
SOURCE_RTD = 'ESP32 RTD temp_C (uncalibrated)'


class CandidateConfigError(ValueError):
    pass


def effective_resistance(p, dt_s):
    """Voltage drop / current after a constant-current pulse of dt_s on a 2RC model (ohm)."""
    out = p['Rs']
    for r, c in (('R1', 'C1'), ('R2', 'C2')):
        tau = p[r] * p[c]
        out += p[r] * (1.0 - math.exp(-dt_s / tau)) if tau > 0 else p[r]
    return out


def ratio_table(data, horizon_s, soc_rows, reference_C=25.0):
    """{T_C: [per-row k]} and the flagged rows left out, from the transcribed literature table."""
    cols = data['columns']
    rows = [dict(zip(cols, r)) for r in data['rows']]
    flagged = {(f['cell'], f['T_C'], f['soc']) for f in data.get('flags', [])}
    by_key = {(r['cell'], r['T_C'], round(r['soc'], 3)): r for r in rows}
    temps = sorted({r['T_C'] for r in rows})
    if reference_C not in temps:
        raise CandidateConfigError(f'reference temperature {reference_C} C is not tabulated')
    ratios = {t: [] for t in temps}
    excluded = []
    for (cell, t, soc), r in sorted(by_key.items()):
        if round(soc, 3) not in soc_rows:
            continue
        base = by_key.get((cell, reference_C, soc))
        if base is None or (cell, t, soc) in flagged or (cell, reference_C, soc) in flagged:
            excluded.append((cell, t, soc))
            continue
        ratios[t].append(effective_resistance(r, horizon_s) / effective_resistance(base, horizon_s))
    return ratios, excluded


@dataclass(frozen=True)
class TemperatureCandidate:
    horizon_s: float
    cell_resistance_25C_ohm: float
    cell_resistance_basis: str
    points_C: tuple                    # tabulated temperatures (ascending)
    k_points: tuple                    # median k at each point (1 at the reference)
    k_spread: tuple                    # (min, max) of the per-row ratios at each point
    temperature_stale_s: float
    reference_temperature_C: float
    source: dict = field(default_factory=dict)
    config_path: str = ''
    operating_range_C: tuple = (-20.0, 60.0)          # datasheet discharge range: D = 0 at the ends
    cold_full_current_C: float = 5.0                  # full current at or above (linear to 0 at the low end)
    hot_full_current_C: float = 45.0                  # full current at or below (linear to 0 at the high end)
    derating_source: str = ''

    @classmethod
    def load(cls, horizon_s, path=DEFAULT_CONFIG, cell_resistance_ohm=None):
        path = Path(path)
        try:
            cfg = json.loads(path.read_text(encoding='utf-8'))
            data = json.loads((path.parent / cfg['data_file']).read_text(encoding='utf-8'))
            soc_rows = [round(float(s), 3) for s in cfg['soc_rows_used']]
            reference = float(cfg['reference_temperature_C'])
            stale = float(cfg['temperature_stale_s'])
            der = cfg.get('derating') or {}
            operating = tuple(float(x) for x in der.get('operating_range_C', (-20.0, 60.0)))
            cold_full = float(der.get('cold_full_current_C', 5.0))
            hot_full = float(der.get('hot_full_current_C', 45.0))
            cell = float(cfg['cell_resistance_25C_ohm'] if cell_resistance_ohm is None else cell_resistance_ohm)
            basis = (cfg['cell_resistance_basis'] if cell_resistance_ohm is None else
                     f'ASSUMED by --candidate-cell-resistance-ohm {cell_resistance_ohm:g} (not measured)')
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise CandidateConfigError(f'temperature SOP candidate configuration unusable ({path}): {exc!r}')
        if cfg.get('label') != LABEL or cfg.get('status') != 'literature_candidate_unvalidated':
            raise CandidateConfigError('the candidate configuration must carry the unvalidated literature label')
        for name, value in (('horizon_s', horizon_s), ('cell_resistance_25C_ohm', cell), ('temperature_stale_s', stale)):
            if not (isinstance(value, (int, float)) and math.isfinite(value) and value > 0):
                raise CandidateConfigError(f'{name} must be a positive number')
        if not (len(operating) == 2 and operating[0] < cold_full < hot_full < operating[1]):
            raise CandidateConfigError('derating needs operating low < cold full-current < hot full-current < '
                                       'operating high')
        ratios, _excluded = ratio_table(data, float(horizon_s), soc_rows, reference)
        points = tuple(sorted(ratios))
        if any(len(ratios[t]) < 3 for t in points) or len(points) < 2:
            raise CandidateConfigError('too few literature rows for the candidate statistics')
        k = tuple(1.0 if t == reference else statistics.median(ratios[t]) for t in points)
        spread = tuple((min(ratios[t]), max(ratios[t])) for t in points)
        return cls(float(horizon_s), cell, basis, points, k, spread, stale, reference, data['source'], str(path),
                   operating, cold_full, hot_full, str(der.get('source', '')))

    @property
    def range_C(self):
        return self.points_C[0], self.points_C[-1]

    def k(self, temperature_C):
        """Resistance multiplier at temperature_C; None outside the tabulated range (no extrapolation)."""
        lo, hi = self.range_C
        if not (isinstance(temperature_C, (int, float)) and math.isfinite(temperature_C) and lo <= temperature_C <= hi):
            return None
        for (t0, k0), (t1, k1) in zip(zip(self.points_C, self.k_points), zip(self.points_C[1:], self.k_points[1:])):
            if t0 <= temperature_C <= t1:
                x0, x1, x = (1 / (t0 + KELVIN), 1 / (t1 + KELVIN), 1 / (temperature_C + KELVIN))
                return math.exp(math.log(k0) + (math.log(k1) - math.log(k0)) * (x - x0) / (x1 - x0))
        return None

    def derate(self, temperature_C):
        """Discharge current factor D(T) in [0, 1]; None outside the operating range."""
        lo, hi = self.operating_range_C
        if not (isinstance(temperature_C, (int, float)) and math.isfinite(temperature_C) and lo <= temperature_C <= hi):
            return None
        if temperature_C < self.cold_full_current_C:
            return (temperature_C - lo) / (self.cold_full_current_C - lo)
        if temperature_C > self.hot_full_current_C:
            return (hi - temperature_C) / (hi - self.hot_full_current_C)
        return 1.0

    def resistance(self, temperature_C, r0_total_ohm):
        """Split and temperature-adjusted resistance plus the derating factor, or None outside the operating range.

        Inside 5-40 C k(T) is interpolated; elsewhere in the operating range it is held at the nearest tabulated
        value ('k_held' True) and the current derating limits the discharge.
        """
        if not self.cell_resistance_25C_ohm < r0_total_ohm:
            raise CandidateConfigError(f'assumed cell resistance {self.cell_resistance_25C_ohm} ohm must be below the '
                                       f'configured total R0 {r0_total_ohm} ohm')
        derate = self.derate(temperature_C)
        if derate is None:
            return None
        lo, hi = self.range_C
        k = self.k(min(hi, max(lo, temperature_C)))
        fixed = r0_total_ohm - self.cell_resistance_25C_ohm
        cell = self.cell_resistance_25C_ohm * k
        return {'k': k, 'k_held': not lo <= temperature_C <= hi, 'derate': derate, 'r_cell_ohm': cell,
                'r_fixed_ohm': fixed, 'r_effective_ohm': fixed + cell}

    def describe(self):
        return {'label': LABEL, 'model': 'R(T) = R_fixed + R_cell,25 * k(T); k from Zatta et al. 2024 R_eff(T, dt) ratios',
                'source_doi': self.source.get('doi'), 'horizon_s': self.horizon_s,
                'cell_resistance_25C_ohm': self.cell_resistance_25C_ohm,
                'cell_resistance_basis': self.cell_resistance_basis,
                'points_C': list(self.points_C), 'k_points': [round(k, 6) for k in self.k_points],
                'k_spread': [[round(a, 4), round(b, 4)] for a, b in self.k_spread],
                'supported_range_C': list(self.range_C), 'temperature_stale_s': self.temperature_stale_s,
                'operating_range_C': list(self.operating_range_C),
                'derating': {'cold_full_current_C': self.cold_full_current_C,
                             'hot_full_current_C': self.hot_full_current_C,
                             'shape': 'D = 1 between them, linear to 0 at the operating limits (ASSUMED)',
                             'source': self.derating_source},
                'outside_range': 'outside the operating range: SOP invalid, propulsion fraction 0',
                'k_outside_literature': 'held at the nearest tabulated value (no extrapolation)',
                'config': self.config_path}


def temperature_input(sample, now, stale_s, plausible_C=PLAUSIBLE_RANGE_C):
    """(status, temperature or None) from the latest ESP32 / mock sample. Nothing is substituted.

    status: VALID, NO_SAMPLE, TEMPERATURE_NAN, TEMPERATURE_SENSOR_FAULT, TEMPERATURE_IMPLAUSIBLE,
    TEMPERATURE_STALE. The operating range (-20..60 C) is checked later (TEMPERATURE_OUTSIDE_OPERATING_RANGE).
    """
    if sample is None:
        return 'NO_SAMPLE', None
    fault = getattr(sample, 'rtd_fault', None)
    if isinstance(fault, (int, float)) and not isinstance(fault, bool) and math.isfinite(fault) and fault != 0:
        return 'TEMPERATURE_SENSOR_FAULT', None
    temp = getattr(sample, 'temp_C', None)
    if not (isinstance(temp, (int, float)) and math.isfinite(temp)):
        return 'TEMPERATURE_NAN', None
    if not plausible_C[0] <= temp <= plausible_C[1]:
        return 'TEMPERATURE_IMPLAUSIBLE', None
    if now - sample.host_s > stale_s:
        return 'TEMPERATURE_STALE', None
    return 'VALID', float(temp)
