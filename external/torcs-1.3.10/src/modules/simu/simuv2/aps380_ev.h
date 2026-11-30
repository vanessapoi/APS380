/* SPDX-License-Identifier: GPL-2.0-or-later
 * APS380 reduced-order electric motor/battery model. Not Tesla firmware. */
#ifndef APS380_EV_H
#define APS380_EV_H
#include <algorithm>
#include <cmath>

namespace aps380 {
struct EvParameters {
    double maxTorque, maxPower, maxRegenPower, regenTorque;
    double driveEfficiency, regenEfficiency, auxiliaryPower;
    double capacityWh, voltage, maxSpeed, neutralPedal;
    // Width (m/s) of the band below maxSpeed in which propulsion torque falls linearly to zero.
    // 0 keeps the original hard cut at maxSpeed, which made the motor switch fully on and off
    // every few physics steps at top speed.
    double maxSpeedTaper = 0.0;
    // Brake-pedal regeneration (blended): extra motor regen torque, in Nm at the motor, that
    // replaces part of the rear friction brake request. 0 disables it (original model).
    double brakeRegenMaxTorque = 0.0;
    // Battery SOC band (energy fraction of the battery state used by the step: the vehicle model, or the
    // measured cell in cell-SOC mode) over which the extra brake regeneration falls linearly from full
    // to zero.
    double brakeRegenSocTaperStart = 1.0, brakeRegenSocTaperEnd = 1.0;
    // true: the same SOC band also tapers accelerator-release (lift-off) regeneration, so both paths
    // behave the same at high SOC. false (struct default): lift-off is not tapered (original model).
    bool liftOffRegenSocTaper = false;
    // Low-speed hand-over (m/s): the extra regeneration is zero at or below brakeRegenZeroSpeed and
    // full from brakeRegenFullSpeed, so friction alone holds the car and finishes the stop. In
    // TORCS, friction loses effect near standstill (the brake torque is clamped when wheel spin
    // stops) while motor torque does not; replacing friction there would add braking.
    double brakeRegenZeroSpeed = 1.0, brakeRegenFullSpeed = 2.0;
    // Reverse gear (modelling values, not Tesla specifications). Reverse uses its own hard speed
    // cut with the same maxSpeedTaper band, and a propulsion torque cap of
    // reverseTorqueFraction x maxTorque. 0 for either disables reverse.
    double reverseMaxSpeed = 0.0, reverseTorqueFraction = 0.0;
};

inline bool reverseAvailable(const EvParameters &p)
{
    return p.reverseMaxSpeed > 0.0 && p.reverseTorqueFraction > 0.0;
}

// Drive/reverse selection for the single-speed EV (no neutral). current is the engaged gear,
// requested the driver's gear command. Leaving drive needs an explicit reverse request (<= -1):
// a sequential down-shift (1 -> 0) or a neutral request is not a reverse request. Leaving reverse
// accepts any request >= 0 (drive key or up-shift). Either change only happens nearly stopped
// (|longitudinal speed| < switchSpeed) with the brake pedal pressed; otherwise the request is
// ignored and the current gear is kept. Anything but an engaged reverse becomes drive.
inline int selectEvGear(const EvParameters &p, int current, int requested, double longitudinalSpeed,
                        double brake, double switchSpeed = 0.5, double minBrake = 0.05)
{
    if (current != -1 && current != 1) return 1;
    if (!reverseAvailable(p)) return 1;
    const bool allowed = std::fabs(longitudinalSpeed) < switchSpeed && brake > minBrake;
    if (current == 1 && requested <= -1 && allowed) return -1;
    if (current == -1 && requested >= 0 && allowed) return 1;
    return current;
}
// brakeRegenTorque: the extra brake-pedal regeneration actually applied (motor Nm, >= 0), after
// every limit. Friction compensation must use this value, never the request.
struct EvStep { double torque, shaftPower, packPower, energyWh, brakeRegenTorque; };

// Cell-based battery state (opt-in). The measured cell SOC is the single source of truth: every step
// passes the latest valid cell SOC to electricStep() as its energy state, so the propulsion gate, the
// regeneration headroom and the brake-regen SOC taper all use the cell, and the vehicle's battery
// energy (telemetry soc / pack_energy_Wh) mirrors it. electricStep's own next energy is NOT kept in this
// mode: the cell SOC is never decremented or overwritten by the simulator; only a new measurement
// changes it. The pack power and the discharge/charge counters are still the vehicle-scale values.
inline double batteryEnergyForStep(const EvParameters &p, bool cellMode, double cellSoc, double modelEnergyWh)
{
    if (!cellMode || !std::isfinite(cellSoc)) return modelEnergyWh;
    return (std::max)(0.0, (std::min)(1.0, cellSoc)) * p.capacityWh;
}
// Battery energy kept after a step: the step's own integration without a cell, the cell mirror with one.
inline double batteryEnergyAfterStep(bool cellMode, double energyForStep, double stepEnergyWh)
{
    return cellMode ? energyForStep : stepEnergyWh;
}

// Fraction of the regeneration allowed at a battery SOC (energy fraction): brake-pedal regeneration,
// and lift-off regeneration when liftOffRegenSocTaper is set.
inline double brakeRegenSocFactor(const EvParameters &p, double soc)
{
    if (soc >= p.brakeRegenSocTaperEnd) return 0.0;
    if (soc <= p.brakeRegenSocTaperStart) return 1.0;
    return (p.brakeRegenSocTaperEnd - soc) / (p.brakeRegenSocTaperEnd - p.brakeRegenSocTaperStart);
}

// Fraction of the brake-pedal regeneration allowed at a vehicle speed (low-speed hand-over).
inline double brakeRegenSpeedFactor(const EvParameters &p, double speed)
{
    if (speed <= p.brakeRegenZeroSpeed) return 0.0;
    if (speed >= p.brakeRegenFullSpeed) return 1.0;
    return (speed - p.brakeRegenZeroSpeed) / (p.brakeRegenFullSpeed - p.brakeRegenZeroSpeed);
}

// Motor-side torque equivalent of the rear-axle friction torque requested by the brake pedal:
// both rear wheels get pressure brakeCmd*maxPressure*(1-repartition), and each wheel's friction
// torque is its brake coefficient times that pressure. rearCoeffSum is the sum of the two rear
// coefficients; overallRatio converts motor torque to axle torque (axle Nm = motor Nm * ratio).
inline double rearFrictionRequestMotorNm(double brakeCmd, double maxPressure, double repartition,
                                         double rearCoeffSum, double overallRatio)
{
    if (!(brakeCmd > 0.0) || !(overallRatio > 0.0) || !(rearCoeffSum > 0.0)) return 0.0;
    return brakeCmd * maxPressure * (1.0 - repartition) * rearCoeffSum / overallRatio;
}

// Rear brake pressure after removing exactly the axle torque now supplied by the applied extra
// regeneration. Never negative; unchanged when no extra regeneration was applied.
inline double rearPressureAfterBrakeRegen(double pressure, double appliedBrakeRegenNm,
                                          double rearCoeffSum, double overallRatio)
{
    if (!(appliedBrakeRegenNm > 0.0) || !(rearCoeffSum > 0.0)) return pressure;
    return (std::max)(0.0, pressure - appliedBrakeRegenNm * overallRatio / rearCoeffSum);
}

inline EvStep electricStep(const EvParameters &p, double energyWh,
                          double omega, double speed, double throttle,
                          double dt, bool engaged, double brake = 0.0,
                          double propulsionFraction = 1.0, double brakeRegenRequestNm = 0.0,
                          bool reverse = false, double chargeFraction = 1.0)
{
    // In reverse the gearbox ratio is negative, so omega is positive while the car moves backwards:
    // the motor-frame rules below (propulsion, lift-off, limiter, energy) apply unchanged. Reverse
    // only changes the propulsion torque cap and the speed limit, and disables brake regeneration.
    const double w = std::fabs(omega);
    double torque = 0.0;
    const double torqueCap = reverse ? p.maxTorque * p.reverseTorqueFraction : p.maxTorque;
    const double maxSpeed = reverse ? p.reverseMaxSpeed : p.maxSpeed;
    const double available = (std::min)(torqueCap, p.maxPower / (std::max)(w, 1.0));
    if (engaged && energyWh > 0.0 && throttle > p.neutralPedal && brake <= 0.05 && speed < maxSpeed) {
        torque = available * (throttle-p.neutralPedal)/(1.0-p.neutralPedal);
        // Top-speed taper: full torque up to maxSpeed - maxSpeedTaper, then linear to 0 at maxSpeed
        // (the hard cut above still applies). Shaft and pack power follow from this torque.
        if (p.maxSpeedTaper > 0.0)
            torque *= (std::min)(1.0, (maxSpeed - speed) / p.maxSpeedTaper);
        // Opt-in external availability scales propulsion, not pedal inputs or
        // negative shaft work when rolling backwards. Regeneration is unchanged.
        if (omega >= 0.0)
            torque *= std::isfinite(propulsionFraction) ?
                (std::max)(0.0,(std::min)(1.0,propulsionFraction)) : 0.0;
        // Prevent the last time step from drawing energy below zero.
        if (w > 0.0 && dt > 0.0)
            torque = (std::min)(torque, (std::max)(0.0, energyWh*3600.0/dt-p.auxiliaryPower)*p.driveEfficiency/w);
    } else if (engaged && throttle <= p.neutralPedal && speed > 0.0 && energyWh < p.capacityWh) {
        // Accelerator-release regeneration; pedal braking remains friction.
        const double fade = (std::min)(speed / 2.0, 1.0);
        double regen = (std::min)(p.regenTorque, p.maxRegenPower/(std::max)(w, 1.0))*fade
            *(1.0-throttle/p.neutralPedal);
        if (p.liftOffRegenSocTaper)
            regen *= brakeRegenSocFactor(p, energyWh / p.capacityWh);
        if (w > 0.0 && dt > 0.0)
            regen = (std::min)(regen, ((p.capacityWh-energyWh)*3600.0/dt+p.auxiliaryPower)/(p.regenEfficiency*w));
        torque = omega < 0.0 ? regen : -regen;
    }
    // Brake-pedal regeneration, added on top of the lift-off result above (which is not changed).
    // Forward rotation only; the pedal also blocks propulsion here (brake > 0.05), so the torque
    // so far is zero or lift-off regeneration. The extra torque shares the combined limits with
    // lift-off: motor torque rating, the regen shaft power cap and the pack energy headroom.
    double brakeRegen = 0.0;
    const double liftOff = -torque;
    if (engaged && !reverse && p.brakeRegenMaxTorque > 0.0 && brake > 0.05 && brakeRegenRequestNm > 0.0 &&
        omega > 0.0 && speed > 0.0 && energyWh < p.capacityWh && liftOff >= 0.0) {
        double extra = (std::min)(brakeRegenRequestNm, p.brakeRegenMaxTorque)
            * brakeRegenSpeedFactor(p, speed) * brakeRegenSocFactor(p, energyWh / p.capacityWh);
        extra = (std::min)(extra, (std::min)(p.maxTorque, p.maxRegenPower / (std::max)(w, 1.0)) - liftOff);
        if (dt > 0.0)
            extra = (std::min)(extra, ((p.capacityWh-energyWh)*3600.0/dt+p.auxiliaryPower)/(p.regenEfficiency*w) - liftOff);
        brakeRegen = (std::max)(0.0, extra);
        torque -= brakeRegen;
    }
    // Account for signed shaft work, including a vehicle rolling backwards.
    // Opt-in charge availability (charge-side SOP from the battery side): the recovered shaft power is
    // capped at chargeFraction x maxRegenPower. It applies to every regenerating case (lift-off, brake
    // pedal, rolling backwards); brakeRegenTorque below reports what remains, so friction makes up the rest.
    const double chargeCap = p.maxRegenPower * (std::isfinite(chargeFraction) ?
        (std::max)(0.0, (std::min)(1.0, chargeFraction)) : 0.0);
    double shaft = torque*omega;
    if (shaft < 0.0 && w > 0.0) {
        double recovered = (std::min)(-shaft, chargeCap);
        if (dt > 0.0)
            recovered = (std::min)(recovered, ((p.capacityWh-energyWh)*3600.0/dt+p.auxiliaryPower)/p.regenEfficiency);
        shaft = -recovered;
        torque = shaft/omega;
    }
    // Report the extra regeneration actually applied after the final cap; lift-off has priority.
    if (brakeRegen > 0.0)
        brakeRegen = (std::max)(0.0, (std::min)(brakeRegen, -torque - liftOff));
    double pack = (shaft >= 0.0 ? shaft/p.driveEfficiency : shaft*p.regenEfficiency) + p.auxiliaryPower;
    if (dt > 0.0)
        pack = (std::min)(pack, energyWh*3600.0/dt);
    const double next = (std::max)(0.0, (std::min)(p.capacityWh, energyWh-pack*dt/3600.0));
    return {torque, shaft, pack, next, brakeRegen};
}
}
#endif
