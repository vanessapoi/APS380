"""One pack-to-cell power scaling for the battery bench (--power-ratio).

The bench used two factors: experiment_scale (0.06, in the shared TORCS scaling config) and the bench
--demand-gain (4.5). Their product is the only thing that matters physically. --power-ratio replaces
them with one documented ratio r, applied once by the TORCS receiver, so the telemetry/HUD cell demand
and the bench demand are the same number (gain 1):

    r      = P_cell / (P_pack * E_cell / E_pack)           fraction of the energy-equivalent load
    k_eff  = r * E_cell / E_pack                           cell W per Tesla pack W
    I_req  = -P_pack * k_eff / V_nominal                   cell current request, charging positive
    E_virt = E_pack / r                                    Tesla battery energy that one cell represents

E_cell = V_nominal * capacity_Ah of the cell (EVE INR18650/35V datasheet values, 3.65 V x 3.5 Ah), E_pack the
captured Tesla profile capacity (50 kWh). The Tesla vehicle model (mass, drag, motor, pack power demand)
is unchanged; only the battery energy is scaled. Because the request uses the nominal voltage, the
charge the cell gives (its Coulomb-counted SOC) is proportional to the Tesla pack energy: one cell SOC
point corresponds to E_virt / 100 of Tesla energy.

r = 0.27 is the largest ratio within the approved bench envelope (2026-11-29 design review):
  - maximum regeneration (60 kW shaft, -51 kW pack) -> +0.96 A <= +1 A charge (the PSU is fixed at 1 A);
  - full propulsion (220 kW pack) -> -4.16 A <= 5 A discharge;
  - the cell SOP at the 5 A bench ceiling still allows full Tesla power at mid/high SOC.
The bench current limits themselves are unchanged and still applied by the bench (stage clamp, e-load
saturation, slew).

Separate charge ratio (--charge-power-ratio, default = r): regeneration (P_pack < 0) uses r_chg instead of r,
so a larger discharge ratio does not raise the regen charge current. With r_chg != r the scaling is no longer
one energy-equivalent battery: a Tesla Wh discharged and a Tesla Wh regenerated move the cell SOC by
different amounts (E_virt = E_pack / r for discharge, E_pack / r_chg for regeneration).

Bench current profiles (--current-profile, MOCK ONLY except 5A) and their default ratios:
  6A  EV driving: r 0.39 -> full propulsion -6.0 A;  10A high load: r 0.65 -> -10.0 A (the 10 A stage clamp);
  both use r_chg 0.27 -> regeneration +0.96 A, unchanged from the 5 A configuration.
"""
import json
import math
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_SCALING_CONFIG = ROOT / 'aps380_torcs_starter' / 'profiles' / 'live_scaling_demo.json'
VEHICLE_PROFILE = ROOT / 'aps380_torcs_starter' / 'profiles' / 'tesla_model3_rwd.json'
DEFAULT_POWER_RATIO = 0.27
MAX_POWER_RATIO = 1.0
# Suggested (discharge r, charge r_chg) per bench current profile; the bench never picks them silently.
PROFILE_RATIOS = {'5A': (0.27, 0.27), '6A': (0.39, 0.27), '10A': (0.65, 0.27)}


def _check_ratio(name, ratio):
    if not (isinstance(ratio, (int, float)) and math.isfinite(ratio) and 0 < ratio <= MAX_POWER_RATIO):
        raise ValueError(f'{name} must be in (0, {MAX_POWER_RATIO:g}]')


def summary_for(ratio, cell_nominal_V, cell_capacity_Ah, pack_energy_Wh, charge_ratio=None):
    """The scaling quantities for one ratio (pure). charge_ratio None = the same ratio for regeneration."""
    _check_ratio('power ratio', ratio)
    charge = ratio if charge_ratio is None else charge_ratio
    _check_ratio('charge power ratio', charge)
    cell_Wh = cell_nominal_V * cell_capacity_Ah
    energy_ratio = cell_Wh / pack_energy_Wh
    k_eff = ratio * energy_ratio
    k_chg = charge * energy_ratio

    def current(pack_W):
        return -pack_W * (k_eff if pack_W >= 0 else k_chg) / cell_nominal_V
    return {'power_ratio': ratio, 'charge_power_ratio': charge, 'cell_energy_Wh': cell_Wh,
            'pack_energy_Wh': pack_energy_Wh,
            'energy_ratio': energy_ratio, 'k_eff_cell_W_per_pack_W': k_eff, 'k_charge_cell_W_per_pack_W': k_chg,
            'virtual_pack_energy_Wh': pack_energy_Wh / ratio, 'charge_virtual_pack_energy_Wh': pack_energy_Wh / charge,
            'cell_nominal_voltage_V': cell_nominal_V, 'cell_capacity_Ah': cell_capacity_Ah,
            'examples_A': {'pack_+50kW': current(50e3), 'pack_+100kW': current(100e3),
                           'pack_+220kW': current(220e3), 'pack_-51kW': current(-51e3)},
            'definition': ('I_req = -P_pack * k / V_nominal; k = r * E_cell / E_pack for discharge, '
                           'r_chg * E_cell / E_pack for regeneration; E_virt = E_pack / r')}


def for_ratio(ratio, limits, scaling_path=LIVE_SCALING_CONFIG, profile_path=VEHICLE_PROFILE, charge_ratio=None):
    """(scaling_config for LiveReceiver, current_config for LiveReceiver, summary) for --power-ratio.

    The scaling config is the shared live config with experiment_scale = r (the energy ratio stays the
    exact one of the cell and the Tesla profile). The receiver's cell-current bounds are set to the
    bench stage limits, so the telemetry command field and the HUD frame use the bench limits too.
    """
    import sys
    starter = str(ROOT / 'aps380_torcs_starter')
    if starter not in sys.path:
        sys.path.insert(0, starter)
    from prototype_current_config import PROTOTYPE
    config = json.loads(Path(scaling_path).read_text(encoding='utf-8'))
    profile = json.loads(Path(profile_path).read_text(encoding='utf-8'))
    cell = dict(config['cell'])
    summary = summary_for(ratio, cell['nominal_voltage_V'], cell['capacity_Ah'],
                          profile['unvalidated']['capacity_Wh'], charge_ratio)
    cell['experiment_scale'] = ratio
    if summary['charge_power_ratio'] != ratio:
        cell['charge_experiment_scale'] = summary['charge_power_ratio']
    # mode stays 'simulation_only': the receiver itself never commands hardware (the bench does).
    basis = f'Bench --power-ratio {ratio:g}'
    if summary['charge_power_ratio'] != ratio:
        basis += f" (regeneration --charge-power-ratio {summary['charge_power_ratio']:g})"
    scaling_config = dict(config, cell=cell,
                          scale_basis=basis + ': fraction of the energy-equivalent load, applied once (bench demand gain 1)',
                          power_ratio=summary)
    current_config = replace(PROTOTYPE, battery_current_min_A=-limits.discharge_max_A,
                             battery_current_max_A=limits.charge_max_A, transition_timeout_s=None)
    return scaling_config, current_config, summary


def describe(summary):
    e = summary['examples_A']
    charge = summary.get('charge_power_ratio', summary['power_ratio'])
    regen = '' if charge == summary['power_ratio'] else f', regeneration r_chg {charge:g}'
    return (f"Power ratio r {summary['power_ratio']:g}{regen} (k_eff {summary['k_eff_cell_W_per_pack_W']:.3e} W/W, "
            f"one cell = {summary['virtual_pack_energy_Wh'] / 1000:.0f} kWh of Tesla battery): "
            f"+220 kW -> {e['pack_+220kW']:+.2f} A, +100 kW -> {e['pack_+100kW']:+.2f} A, "
            f"regen -51 kW -> {e['pack_-51kW']:+.2f} A")
