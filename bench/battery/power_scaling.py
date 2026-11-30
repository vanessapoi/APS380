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


def summary_for(ratio, cell_nominal_V, cell_capacity_Ah, pack_energy_Wh):
    """The scaling quantities for one ratio (pure)."""
    if not (isinstance(ratio, (int, float)) and math.isfinite(ratio) and 0 < ratio <= MAX_POWER_RATIO):
        raise ValueError(f'power ratio must be in (0, {MAX_POWER_RATIO:g}]')
    cell_Wh = cell_nominal_V * cell_capacity_Ah
    energy_ratio = cell_Wh / pack_energy_Wh
    k_eff = ratio * energy_ratio

    def current(pack_W):
        return -pack_W * k_eff / cell_nominal_V
    return {'power_ratio': ratio, 'cell_energy_Wh': cell_Wh, 'pack_energy_Wh': pack_energy_Wh,
            'energy_ratio': energy_ratio, 'k_eff_cell_W_per_pack_W': k_eff,
            'virtual_pack_energy_Wh': pack_energy_Wh / ratio, 'cell_nominal_voltage_V': cell_nominal_V,
            'cell_capacity_Ah': cell_capacity_Ah,
            'examples_A': {'pack_+50kW': current(50e3), 'pack_+100kW': current(100e3),
                           'pack_+220kW': current(220e3), 'pack_-51kW': current(-51e3)},
            'definition': 'I_req = -P_pack * k_eff / V_nominal; k_eff = r * E_cell / E_pack; E_virt = E_pack / r'}


def for_ratio(ratio, limits, scaling_path=LIVE_SCALING_CONFIG, profile_path=VEHICLE_PROFILE):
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
                          profile['unvalidated']['capacity_Wh'])
    cell['experiment_scale'] = ratio
    # mode stays 'simulation_only': the receiver itself never commands hardware (the bench does).
    scaling_config = dict(config, cell=cell,
                          scale_basis=(f'Bench --power-ratio {ratio:g}: fraction of the energy-equivalent load, '
                                       'applied once (bench demand gain 1)'),
                          power_ratio=summary)
    current_config = replace(PROTOTYPE, battery_current_min_A=-limits.discharge_max_A,
                             battery_current_max_A=limits.charge_max_A, transition_timeout_s=None)
    return scaling_config, current_config, summary


def describe(summary):
    e = summary['examples_A']
    return (f"Power ratio r {summary['power_ratio']:g} (k_eff {summary['k_eff_cell_W_per_pack_W']:.3e} W/W, "
            f"one cell = {summary['virtual_pack_energy_Wh'] / 1000:.0f} kWh of Tesla battery): "
            f"+220 kW -> {e['pack_+220kW']:+.2f} A, +100 kW -> {e['pack_+100kW']:+.2f} A, "
            f"regen -51 kW -> {e['pack_-51kW']:+.2f} A")
