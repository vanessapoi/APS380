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
    // Pack SOC band (energy fraction of this vehicle model, not a cell SOC) over which the extra
    // brake regeneration falls linearly from full to zero. Lift-off regeneration is not tapered.
    double brakeRegenSocTaperStart = 1.0, brakeRegenSocTaperEnd = 1.0;
    // Low-speed hand-over (m/s): the extra regeneration is zero at or below brakeRegenZeroSpeed and
    // full from brakeRegenFullSpeed, so friction alone holds the car and finishes the stop. In
    // TORCS, friction loses effect near standstill (the brake torque is clamped when wheel spin
    // stops) while motor torque does not; replacing friction there would add braking.
    double brakeRegenZeroSpeed = 1.0, brakeRegenFullSpeed = 2.0;
};
// brakeRegenTorque: the extra brake-pedal regeneration actually applied (motor Nm, >= 0), after
// every limit. Friction compensation must use this value, never the request.
struct EvStep { double torque, shaftPower, packPower, energyWh, brakeRegenTorque; };

// Fraction of the brake-pedal regeneration allowed at a pack SOC (energy fraction).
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
                          double propulsionFraction = 1.0, double brakeRegenRequestNm = 0.0)
{
    const double w = std::fabs(omega);
    double torque = 0.0;
    const double available = (std::min)(p.maxTorque, p.maxPower / (std::max)(w, 1.0));
    if (engaged && energyWh > 0.0 && throttle > p.neutralPedal && brake <= 0.05 && speed < p.maxSpeed) {
        torque = available * (throttle-p.neutralPedal)/(1.0-p.neutralPedal);
        // Top-speed taper: full torque up to maxSpeed - maxSpeedTaper, then linear to 0 at maxSpeed
        // (the hard cut above still applies). Shaft and pack power follow from this torque.
        if (p.maxSpeedTaper > 0.0)
            torque *= (std::min)(1.0, (p.maxSpeed - speed) / p.maxSpeedTaper);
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
    if (engaged && p.brakeRegenMaxTorque > 0.0 && brake > 0.05 && brakeRegenRequestNm > 0.0 &&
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
    double shaft = torque*omega;
    if (shaft < 0.0 && w > 0.0) {
        double recovered = (std::min)(-shaft, p.maxRegenPower);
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
