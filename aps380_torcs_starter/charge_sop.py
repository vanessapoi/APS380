"""Unvalidated MOCK Rint charge-side SOP (regeneration headroom). No measurement or hardware interfaces.

Mirror of the discharge Rint SOP in cell_sop.py, for charging (cell current charging-positive):

    terminal voltage while charging   V = OCV(z) + I * R
    voltage ceiling                   I_V   = (V_max - OCV_g) / R_g,  OCV_g = OCV(min(1, z + dz)) + dV
    SOC headroom over the horizon     I_SOC = 3600 * C * (z_max - min(1, z + dz)) / t_h
    allowed charge current            I_chg = min(I_max, I_V, I_SOC)   (0 when any term is <= 0)

R_g = R0 + dR, dV (OCV margin), dz (SOC margin), C, t_h and the assumed temperature range are the
discharge SOP's own RintParameters, so both directions use one set of assumptions. The guard moves
the OCV up (higher SOC and +dV) because a higher OCV leaves less voltage headroom while charging.

regen_vehicle_mapping() turns I_chg into the TORCS charge availability: the fraction of the native
regeneration shaft-power cap (max_regen_shaft_power_W) that keeps the bench's charge request at or
below I_chg. The forward demand is current = cell power / nominal cell voltage (cell_scaling), so the
inverse is done in current with that same nominal voltage, not with terminal power (V_term > V_nom
while charging, so a terminal-power inverse would let the request exceed I_chg).

Not validated on the EVE cell: OCV curve, R0 (a low-current charging dV/dI), margins and the PSU's
real CC/CV behaviour are assumptions. This is a demonstration limit, not physical protection.
"""
from dataclasses import asdict, dataclass
import math

from cell_soc import finite
from cell_scaling import scale_to_cell


@dataclass(frozen=True)
class ChargeParameters:
    maximum_charge_A: float      # charge current ceiling (bench stage limit; the smaller one is used at runtime)
    maximum_voltage_V: float     # terminal voltage ceiling (bench v_max; the smaller one is used at runtime)
    soc_ceiling_fraction: float  # highest SOC the charge budget may reach
    parameter_status: str

    def __post_init__(self):
        if self.parameter_status != 'unvalidated_mock_assumptions':
            raise ValueError('This estimator only accepts explicitly unvalidated mock assumptions')
        for k, v in asdict(self).items():
            if k != 'parameter_status':
                finite(k, v)
        if self.maximum_charge_A < 0:
            raise ValueError('Charge current limit must be nonnegative')
        if self.maximum_voltage_V <= 0:
            raise ValueError('Maximum voltage must be positive')
        if not 0 < self.soc_ceiling_fraction <= 1:
            raise ValueError('SOC ceiling must be a fraction in (0, 1]')


def load_charge_parameters(path):
    import json
    from pathlib import Path
    return ChargeParameters(**json.loads(Path(path).read_text(encoding='utf-8'))['parameters'])


class ChargeEstimator:
    """Charge-side counterpart of cell_sop.RintEstimator (same OCV reference and Rint assumptions)."""

    def __init__(self, charge_parameters, rint_parameters, reference):
        self.c, self.p, self.reference = charge_parameters, rint_parameters, reference
        if self.c.maximum_voltage_V > reference.voltage(1.0) + 0.5:
            raise ValueError('Maximum charge voltage is implausibly far above the OCV reference')

    def estimate(self, soc, temperature_C):
        finite('SOC fraction', soc)
        finite('mock temperature', temperature_C)
        if not 0 <= soc <= 1:
            raise ValueError('SOC must be a fraction in [0,1]')
        c, p = self.c, self.p
        high_soc = min(1.0, soc + p.soc_margin_fraction)
        ocv = self.reference.voltage(soc)
        guarded_ocv = self.reference.voltage(high_soc) + p.ocv_margin_V
        resistance = p.r0_ohm + p.r0_margin_ohm
        valid = p.temperature_min_C <= temperature_C <= p.temperature_max_C
        voltage_current = max(0.0, (c.maximum_voltage_V - guarded_ocv) / resistance)
        soc_current = max(0.0, 3600 * p.capacity_Ah * (c.soc_ceiling_fraction - high_soc) / p.soc_budget_horizon_s)
        allowed = min(c.maximum_charge_A, voltage_current, soc_current) if valid else 0.0
        terminal = guarded_ocv + allowed * resistance          # guarded terminal voltage at the allowed current
        power = terminal * allowed
        for name, value in (('charge voltage current', voltage_current), ('charge SOC current', soc_current),
                            ('charge SOP', power)):
            finite(name, value)
        binding = ('INVALID' if not valid else
                   'VOLTAGE_CEILING' if allowed == voltage_current else
                   'SOC_CEILING' if allowed == soc_current else 'CURRENT_LIMIT')
        return dict(charge_sop_soc_fraction=soc, charge_sop_ocv_V=ocv, charge_sop_guarded_ocv_V=guarded_ocv,
                    charge_sop_r_guarded_ohm=resistance, charge_sop_max_voltage_V=c.maximum_voltage_V,
                    charge_sop_max_current_limit_A=c.maximum_charge_A,
                    charge_sop_voltage_constraint_A=voltage_current, charge_sop_soc_constraint_A=soc_current,
                    charge_sop_max_charge_A=allowed, charge_sop_terminal_V=terminal, charge_sop_max_charge_W=power,
                    charge_sop_binding=binding, charge_sop_model_valid=valid, charge_sop_physically_validated=False,
                    charge_sop_parameter_status=c.parameter_status)


def regen_vehicle_mapping(cell_charge_A, cell, profile):
    """Charge availability for TORCS: fraction of the regen shaft-power cap that keeps the cell charge
    request at or below cell_charge_A (on the experiment scaling, not a physical pack topology).

    Native regeneration (aps380_ev.h): pack power = -shaft_recovered * eta_regen + aux, and the bench
    request is current = k * pack_charge_W / V_nom (cell_scaling.scale_to_cell). Hence
        shaft_recovered_max = (cell_charge_A * V_nom / k + aux) / eta_regen
        charge fraction     = min(1, shaft_recovered_max / max_regen_shaft_power_W)
    """
    finite('charge SOP current', cell_charge_A)
    if cell_charge_A < 0:
        raise ValueError('Charge SOP current must be nonnegative')
    # Regeneration side of the scaling (charge_experiment_scale when the bench uses a separate charge ratio).
    k = scale_to_cell(-1., cell)['cell_power_requested_W']
    u = profile['unvalidated']
    v_nom, eta, aux, cap = cell.nominal_voltage_V, u['regen_efficiency'], u['auxiliary_power_W'], u['max_regen_shaft_power_W']
    for name, value in (('nominal voltage', v_nom), ('regen efficiency', eta), ('auxiliary power', aux),
                        ('regen cap', cap)):
        finite(name, value)
    if not 0 < eta <= 1 or aux < 0 or min(v_nom, cap, k) <= 0:
        raise ValueError('Invalid regeneration conversion basis')
    pack_charge = cell_charge_A * v_nom / k
    shaft = max(0.0, (pack_charge + aux) / eta)
    fraction = max(0.0, min(1.0, shaft / cap))
    return dict(charge_cell_per_pack_scale=k, charge_pack_allowable_W=pack_charge,
                charge_regen_shaft_allowable_W=min(shaft, cap), charge_regen_shaft_cap_W=cap,
                charge_vehicle_fraction=math.floor(fraction * 1e9) / 1e9, charge_unquantized_vehicle_fraction=fraction,
                charge_conversion_basis='Inverse of the forward demand current (cell power / nominal cell voltage) on the '
                                        'experiment scaling; configured regen efficiency/auxiliary load')
