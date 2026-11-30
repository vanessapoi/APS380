#include "../../external/torcs-1.3.10/src/modules/simu/simuv2/aps380_ev.h"
#include <cassert>
#include <cstdio>
#include <iostream>

// Top-speed taper checks. They use check() so they also run in builds with NDEBUG.
static int failures = 0;
static int checks = 0;

static void check(bool ok, const char *name)
{
    ++checks;
    if (!ok) {
        ++failures;
        std::cerr << "FAIL: " << name << "\n";
    }
}

static bool near(double a, double b, double tol = 1e-9) { return std::fabs(a - b) <= tol; }

struct CruiseResult { int transitions; double minSpeed, maxSpeed, endSpeed, meanShaftW, maxTorqueStep; };

// Point-mass vehicle at full throttle, stepped like TORCS (0.002 s). Motor speed is proportional to
// road speed and the drivetrain is lossless, so wheel force = torque * omega / speed. The road load
// c*v^2 is chosen so that holding 62.5 m/s needs about 133 kW, the mean seen on 2026-11-25.
static CruiseResult cruise(const aps380::EvParameters &p, double seconds)
{
    const double dt = .002, mass = 1800.0, radPerMps = 1710.0/62.5, c = 133000.0/(62.5*62.5*62.5);
    double v = 60.0, energy = 40000.0, previousTorque = -1.0, shaftSum = 0.0;
    bool previousOn = false;
    CruiseResult r = {0, 1e9, 0, 0, 0, 0};
    const int steps = (int)(seconds/dt), settle = steps/2;
    for (int k = 0; k < steps; ++k) {
        const auto s = aps380::electricStep(p, energy, v*radPerMps, v, 1.0, dt, true);
        energy = s.energyWh;
        const double force = s.torque*radPerMps - c*v*v;
        v += force/mass*dt;
        const bool on = s.torque > 1e-9;
        if (k >= settle) {
            if (k > settle && on != previousOn)
                ++r.transitions;
            r.minSpeed = (std::min)(r.minSpeed, v);
            r.maxSpeed = (std::max)(r.maxSpeed, v);
            shaftSum += s.shaftPower;
            if (previousTorque >= 0)
                r.maxTorqueStep = (std::max)(r.maxTorqueStep, std::fabs(s.torque - previousTorque));
            previousTorque = s.torque;
        }
        previousOn = on;
    }
    r.endSpeed = v;
    r.meanShaftW = shaftSum/(steps - settle);
    return r;
}

static int taperChecks(const aps380::EvParameters &legacy)
{
    aps380::EvParameters p = legacy;
    p.maxSpeedTaper = 1.0;                                  // band 61.5-62.5 m/s
    const double omega = 1000.0, full = 202.0;              // power-limited: 202 kW / 1000 rad/s
    check(legacy.maxSpeedTaper == 0.0, "struct default keeps the original hard cut");
    // taper = 0: identical to the original model right up to max speed
    check(near(aps380::electricStep(legacy, 40000, omega, 62.49, 1, .002, true).torque, full),
          "no taper: full torque just below max speed");
    check(aps380::electricStep(legacy, 40000, omega, 62.5, 1, .002, true).torque == 0,
          "no taper: zero at max speed");
    // taper band: start, middle, end
    check(near(aps380::electricStep(p, 40000, omega, 60.0, 1, .002, true).torque, full),
          "below the band: unchanged");
    check(near(aps380::electricStep(p, 40000, omega, 61.5, 1, .002, true).torque, full), "band start: full torque");
    check(near(aps380::electricStep(p, 40000, omega, 62.0, 1, .002, true).torque, full*.5), "band middle: half");
    check(near(aps380::electricStep(p, 40000, omega, 62.4, 1, .002, true).torque, full*.1, 1e-6),
          "band end: 10 % at 0.1 m/s below max");
    check(aps380::electricStep(p, 40000, omega, 62.5, 1, .002, true).torque == 0, "max speed: zero (hard cut kept)");
    check(aps380::electricStep(p, 40000, omega, 63.0, 1, .002, true).torque == 0, "above max speed: zero");
    double last = 1e9;
    bool monotonic = true;
    for (double v = 61.0; v <= 62.6; v += .01) {
        const double t = aps380::electricStep(p, 40000, omega, v, 1, .002, true).torque;
        monotonic = monotonic && t <= last + 1e-12;
        last = t;
    }
    check(monotonic, "torque never rises with speed in the band");
    // Shaft power, pack power and energy follow the tapered torque (current demand comes from pack power).
    const auto mid = aps380::electricStep(p, 40000, omega, 62.0, 1, .002, true);
    check(near(mid.shaftPower, mid.torque*omega), "shaft power = tapered torque x omega");
    check(near(mid.packPower, mid.shaftPower/.92 + 300, 1e-6), "pack power = shaft / efficiency + auxiliary");
    check(near((40000 - mid.energyWh)*3600/.002, mid.packPower, 1e-3), "energy step consistent with pack power");
    // Pedal and external propulsion fraction multiply with the taper.
    const auto pedal = aps380::electricStep(p, 40000, omega, 62.0, .5, .002, true);
    check(near(pedal.torque, full*(.5 - .05)/.95*.5, 1e-9), "pedal scaling x taper");
    const auto limited = aps380::electricStep(p, 40000, omega, 62.0, 1, .002, true, 0, .4);
    check(near(limited.torque, full*.5*.4), "propulsion fraction x taper");
    check(aps380::electricStep(p, 40000, omega, 62.0, 1, .002, true, 0, 0).torque == 0, "fraction 0 still blocks");
    // Regeneration and braking are outside the propulsion branch: unchanged.
    for (double v : {61.8, 62.2, 63.0}) {
        const auto a = aps380::electricStep(p, 40000, omega, v, 0, .002, true);
        const auto b = aps380::electricStep(legacy, 40000, omega, v, 0, .002, true);
        check(a.torque == b.torque && a.packPower == b.packPower && a.energyWh == b.energyWh,
              "lift-off regeneration unchanged by the taper");
        check(aps380::electricStep(p, 40000, omega, v, 1, .002, true, 1).torque == 0, "brake still blocks propulsion");
    }
    // Ordinary driving well below max speed is identical.
    bool same = true;
    for (double v = 0; v < 61.5; v += .5)
        for (double thr : {.05, .3, 1.0}) {
            const auto a = aps380::electricStep(p, 40000, 40*v, v, thr, .002, true);
            const auto b = aps380::electricStep(legacy, 40000, 40*v, v, thr, .002, true);
            same = same && a.torque == b.torque && a.packPower == b.packPower && a.energyWh == b.energyWh;
        }
    check(same, "identical below the band at any pedal");

    // Closed loop at full throttle: the hard cut chatters, the taper settles.
    const auto hard = cruise(legacy, 60.0);
    const auto soft = cruise(p, 60.0);
    std::printf("cruise, hard cut: %d on/off transitions in 30 s, speed %.4f-%.4f m/s, mean shaft %.1f kW\n",
                hard.transitions, hard.minSpeed, hard.maxSpeed, hard.meanShaftW/1000);
    std::printf("cruise, 1 m/s taper: %d transitions, speed %.4f-%.4f m/s (end %.4f), mean shaft %.1f kW, "
                "max torque step %.4f Nm\n", soft.transitions, soft.minSpeed, soft.maxSpeed, soft.endSpeed,
                soft.meanShaftW/1000, soft.maxTorqueStep);
    check(hard.transitions > 1000, "hard cut reproduces the on/off chatter");
    check(soft.transitions == 0, "taper: no on/off transitions once settled");
    check(soft.maxSpeed < 62.5, "taper: never reaches the hard limit");
    check(soft.endSpeed > 61.5 && soft.maxSpeed - soft.minSpeed < .01, "taper: settles inside the band");
    check(soft.maxTorqueStep < .05, "taper: torque changes smoothly");
    check(std::fabs(soft.meanShaftW - hard.meanShaftW) / hard.meanShaftW < .05,
          "taper: same mean power to hold top speed (within 5 %)");
    std::printf("%d top-speed taper checks, %d failed\n", checks, failures);
    return failures ? 1 : 0;
}

// ---------------------------------------------------------------------------------------------
// Blended brake-pedal regeneration.
//
// reference::electricStep is a verbatim copy of the kernel before brake regeneration was added
// (commit b6e63c6). The new kernel is compared against it, not against a re-derivation.
namespace reference {
struct Step { double torque, shaftPower, packPower, energyWh; };
inline Step electricStep(const aps380::EvParameters &p, double energyWh,
                         double omega, double speed, double throttle,
                         double dt, bool engaged, double brake = 0.0,
                         double propulsionFraction = 1.0)
{
    const double w = std::fabs(omega);
    double torque = 0.0;
    const double available = (std::min)(p.maxTorque, p.maxPower / (std::max)(w, 1.0));
    if (engaged && energyWh > 0.0 && throttle > p.neutralPedal && brake <= 0.05 && speed < p.maxSpeed) {
        torque = available * (throttle-p.neutralPedal)/(1.0-p.neutralPedal);
        if (p.maxSpeedTaper > 0.0)
            torque *= (std::min)(1.0, (p.maxSpeed - speed) / p.maxSpeedTaper);
        if (omega >= 0.0)
            torque *= std::isfinite(propulsionFraction) ?
                (std::max)(0.0,(std::min)(1.0,propulsionFraction)) : 0.0;
        if (w > 0.0 && dt > 0.0)
            torque = (std::min)(torque, (std::max)(0.0, energyWh*3600.0/dt-p.auxiliaryPower)*p.driveEfficiency/w);
    } else if (engaged && throttle <= p.neutralPedal && speed > 0.0 && energyWh < p.capacityWh) {
        const double fade = (std::min)(speed / 2.0, 1.0);
        double regen = (std::min)(p.regenTorque, p.maxRegenPower/(std::max)(w, 1.0))*fade
            *(1.0-throttle/p.neutralPedal);
        if (w > 0.0 && dt > 0.0)
            regen = (std::min)(regen, ((p.capacityWh-energyWh)*3600.0/dt+p.auxiliaryPower)/(p.regenEfficiency*w));
        torque = omega < 0.0 ? regen : -regen;
    }
    double shaft = torque*omega;
    if (shaft < 0.0 && w > 0.0) {
        double recovered = (std::min)(-shaft, p.maxRegenPower);
        if (dt > 0.0)
            recovered = (std::min)(recovered, ((p.capacityWh-energyWh)*3600.0/dt+p.auxiliaryPower)/p.regenEfficiency);
        shaft = -recovered;
        torque = shaft/omega;
    }
    double pack = (shaft >= 0.0 ? shaft/p.driveEfficiency : shaft*p.regenEfficiency) + p.auxiliaryPower;
    if (dt > 0.0)
        pack = (std::min)(pack, energyWh*3600.0/dt);
    const double next = (std::max)(0.0, (std::min)(p.capacityWh, energyWh-pack*dt/3600.0));
    return {torque, shaft, pack, next};
}
}

// Brake system of the generated aps380-model3-rwd car XML (TORCS: coeff = diameter/2 * area * mu,
// wheel torque = coeff * pressure). Single-speed 9:1, 235/45R18 wheel radius.
namespace car {
const double maxPressure = 6000e3, repartition = .6, ratio = 9.0, radius = .4572/2 + .235*.45, mass = 1686.0;
const double frontCoeffSum = 2 * .32*.5*25e-4*.45, rearCoeffSum = 2 * .335*.5*25e-4*.45;
}

static bool sameAsReference(const aps380::EvStep &a, const reference::Step &b)
{
    return a.torque == b.torque && a.shaftPower == b.shaftPower && a.packPower == b.packPower &&
           a.energyWh == b.energyWh && a.brakeRegenTorque == 0.0;
}

// Total braking torque at the wheels (positive = retarding), as TORCS applies it: front friction,
// rear friction (after any compensation) and motor torque through the 9:1 reduction.
struct AxleTorques { double front, rearFriction, motor; double total() const { return front + rearFriction + motor; } };

static AxleTorques axleTorques(double brakeCmd, double motorTorque, double appliedBrakeRegen, bool blended)
{
    const double pressure = brakeCmd * car::maxPressure;
    double rearPressure = pressure * (1 - car::repartition);
    if (blended)
        rearPressure = aps380::rearPressureAfterBrakeRegen(rearPressure, appliedBrakeRegen, car::rearCoeffSum, car::ratio);
    return {pressure * car::repartition * car::frontCoeffSum, rearPressure * car::rearCoeffSum,
            -motorTorque * car::ratio};
}

struct StopResult { double distance, seconds, regenWh, maxDecelGap, maxTotalGap, minRearFriction; int steps; };

// Point-mass straight-line stop at a fixed pedal, 0.002 s steps, comparing the original model
// (reference kernel, full friction) with the blended model (new kernel + rear friction
// compensation) under the same accelerator, brake, speed and SOC. Each model integrates its own
// trajectory; the decel gap compares them step by step.
static StopResult stop(aps380::EvParameters p, double kmh, double throttle, double brakeCmd, double soc, bool blended)
{
    const double dt = .002, radPerMps = car::ratio / car::radius;
    double v = kmh / 3.6, x = 0, energy = soc * p.capacityWh, t = 0;
    StopResult r = {0, 0, 0, 0, 0, 1e9, 0};
    double regen = 0;
    while (v > .01 && t < 120) {
        const double omega = v * radPerMps;
        const double request = aps380::rearFrictionRequestMotorNm(brakeCmd, car::maxPressure, car::repartition,
                                                                  car::rearCoeffSum, car::ratio);
        double motor, applied = 0, next;
        if (blended) {
            const auto s = aps380::electricStep(p, energy, omega, v, throttle, dt, true, brakeCmd, 1.0, request);
            motor = s.torque; applied = s.brakeRegenTorque; next = s.energyWh;
            regen += (std::max)(0.0, -s.packPower) * dt / 3600;
        } else {
            const auto s = reference::electricStep(p, energy, omega, v, throttle, dt, true, brakeCmd);
            motor = s.torque; next = s.energyWh;
            regen += (std::max)(0.0, -s.packPower) * dt / 3600;
        }
        const AxleTorques axle = axleTorques(brakeCmd, motor, applied, blended);
        r.minRearFriction = (std::min)(r.minRearFriction, axle.rearFriction);
        const double road = .5*1.2*.23*2.22*v*v + .012*car::mass*9.81;
        const double decel = axle.total() / car::radius / car::mass + road / car::mass;
        v -= decel * dt;
        x += v * dt;
        t += dt;
        energy = next;
        ++r.steps;
    }
    r.distance = x; r.seconds = t; r.regenWh = regen;
    return r;
}

static int brakeRegenChecks(const aps380::EvParameters &legacy)
{
    const int checksBefore = checks, failedBefore = failures;
    aps380::EvParameters p = legacy;                      // the v3 profile values
    p.brakeRegenMaxTorque = 100.0;
    p.brakeRegenSocTaperStart = .90;
    p.brakeRegenSocTaperEnd = .98;
    check(legacy.brakeRegenMaxTorque == 0.0, "struct default: brake regeneration disabled");

    // Request conversion: rear friction torque of the pedal, expressed at the motor.
    const double full = aps380::rearFrictionRequestMotorNm(1, car::maxPressure, car::repartition, car::rearCoeffSum, car::ratio);
    check(near(full, 6000e3*.4*car::rearCoeffSum/9, 1e-9) && full > 100.4 && full < 100.6,
          "request: full pedal = 905 Nm rear axle friction = 100.5 Nm at the motor");
    check(near(aps380::rearFrictionRequestMotorNm(.35, car::maxPressure, car::repartition, car::rearCoeffSum, car::ratio),
               .35*full, 1e-9), "request is linear in the pedal");
    check(aps380::rearFrictionRequestMotorNm(0, car::maxPressure, car::repartition, car::rearCoeffSum, car::ratio) == 0 &&
          aps380::rearFrictionRequestMotorNm(1, car::maxPressure, car::repartition, car::rearCoeffSum, 0) == 0,
          "request: no pedal or no reduction ratio gives 0");
    const double rearP = .35 * car::maxPressure * .4;
    check(aps380::rearPressureAfterBrakeRegen(rearP, 0, car::rearCoeffSum, 9) == rearP, "compensation: none without regen");
    check(near(aps380::rearPressureAfterBrakeRegen(rearP, .35*full, car::rearCoeffSum, 9), 0, 1e-6),
          "compensation: regen equal to the request removes all rear friction");
    check(near((rearP - aps380::rearPressureAfterBrakeRegen(rearP, 10, car::rearCoeffSum, 9)) * car::rearCoeffSum, 10*9, 1e-9),
          "compensation: removed rear friction = applied regen x ratio (axle Nm)");
    check(aps380::rearPressureAfterBrakeRegen(rearP, 2*full, car::rearCoeffSum, 9) == 0, "compensation: never negative");

    // 1) Disabled, or brake pedal 0: identical to the original kernel everywhere.
    bool disabledSame = true, noPedalSame = true;
    for (double omega : {-300.0, 0.0, .5, 50.0, 200.0, 500.0, 1000.0, 1700.0})
        for (double thr : {0.0, .025, .05, .3, 1.0})
            for (double brake : {0.0, .03, .06, .35, 1.0})
                for (double energy : {0.0, 20000.0, 45000.0, 49999.0, 50000.0}) {
                    const double speed = std::fabs(omega) / 26.9, req = full * brake;
                    disabledSame = disabledSame && sameAsReference(
                        aps380::electricStep(legacy, energy, omega, speed, thr, .002, true, brake, 1, req),
                        reference::electricStep(legacy, energy, omega, speed, thr, .002, true, brake));
                    noPedalSame = noPedalSame && sameAsReference(
                        aps380::electricStep(p, energy, omega, speed, thr, .002, true, 0, 1, 0),
                        reference::electricStep(p, energy, omega, speed, thr, .002, true, 0));
                }
    check(disabledSame, "disabled: identical to the original model (all pedals, speeds, SOC)");
    check(noPedalSame, "enabled, brake 0: identical to the original model, lift-off included");

    // 2) Additional regen on top of unchanged lift-off.
    const double e = 40000;                               // 80 % SOC
    auto step = [&](double omega, double speed, double thr, double brake, double energy = 40000, double req = -1) {
        return aps380::electricStep(p, energy, omega, speed, thr, .002, true, brake, 1, req < 0 ? full*brake : req);
    };
    auto ref = [&](double omega, double speed, double thr, double brake, double energy = 40000) {
        return reference::electricStep(p, energy, omega, speed, thr, .002, true, brake);
    };
    const auto a = step(200, 7.43, 0, .35);               // 60 kW / 200 rad/s = 300 Nm: not limiting
    check(near(ref(200, 7.43, 0, .35).torque, -100), "lift-off part: 100 Nm as before");
    check(near(a.brakeRegenTorque, .35*full) && near(a.torque, -100 - .35*full),
          "brake 0.35: extra = rear friction request (35.2 Nm), added to lift-off 100 Nm");
    check(near(a.torque, ref(200, 7.43, 0, .35).torque - a.brakeRegenTorque, 1e-12),
          "no double counting: new torque = original torque - applied extra");
    const auto capped = step(500, 18.6, 0, 1);            // 60 kW / 500 rad/s = 120 Nm combined
    check(near(capped.brakeRegenTorque, 20, 1e-9) && near(capped.shaftPower, -60000, 1e-6),
          "60 kW combined cap: lift-off 100 + extra 20 Nm at 500 rad/s");
    const auto noRoom = step(1000, 37.2, 0, 1);           // cap 60 Nm, lift-off already 60
    check(noRoom.brakeRegenTorque == 0 && noRoom.shaftPower == -60000 &&
          noRoom.torque == ref(1000, 37.2, 0, 1).torque, "above ~80 km/h no extra: lift-off already at 60 kW");
    bool neverAbove = true;
    for (double omega = 1; omega <= 1700; omega += 7)
        for (double brake : {.06, .35, 1.0})
            for (double thr : {0.0, .02, .5})
                neverAbove = neverAbove && step(omega, omega/26.9, thr, brake).shaftPower >= -60000 - 1e-6;
    check(neverAbove, "combined regen shaft power never exceeds 60 kW");
    const auto big = step(100, 3.7, 0, 1, e, 500);        // request above the configured cap
    check(near(big.brakeRegenTorque, 100), "configured brake regen torque cap (100 Nm)");
    aps380::EvParameters strong = p;
    strong.brakeRegenMaxTorque = 1000;
    check(near(-aps380::electricStep(strong, e, 100, 3.7, 0, .002, true, 1, 1, 1000).torque, 404, 1e-9),
          "combined regen never exceeds the motor torque rating");
    const auto overlap = step(200, 7.43, .5, .5);         // both pedals: brake override, no lift-off
    check(ref(200, 7.43, .5, .5).torque == 0 && near(overlap.torque, -.5*full) && near(overlap.brakeRegenTorque, .5*full),
          "both pedals: no propulsion, no lift-off, extra regen replaces rear friction");
    const auto aiStop = step(200, 7.43, .05, .35);        // AI friction stop: accelerator at neutral
    check(ref(200, 7.43, .05, .35).torque == 0 && near(aiStop.torque, -.35*full),
          "accelerator at neutral: lift-off 0, extra only");
    const auto partial = step(500, 18.6, .025, 1);        // half lift-off (50 Nm) leaves 70 Nm room
    check(near(partial.brakeRegenTorque, 70, 1e-9) && near(partial.torque, -120, 1e-9),
          "partial lift-off: extra fills the remaining combined cap");
    check(step(200, 7.43, 0, .05).brakeRegenTorque == 0, "brake 0.05 or less: no extra regen");
    check(aps380::electricStep(p, e, 200, 7.43, 0, .002, false, 1, 1, full).brakeRegenTorque == 0,
          "not engaged: no extra regen");
    // The propulsion SOP limiter (fraction, incl. a FAULT_STALE block at 0) and the top-speed
    // taper act on propulsion only: braking regeneration is the same with or without them.
    bool independent = true;
    aps380::EvParameters tapered = p;
    tapered.maxSpeedTaper = 1.0;
    for (double fraction : {0.0, .4, 1.0})
        for (double omega : {200.0, 500.0, 1000.0}) {
            const auto x = aps380::electricStep(p, e, omega, omega/26.9, 0, .002, true, .6, fraction, .6*full);
            const auto y = aps380::electricStep(tapered, e, omega, omega/26.9, 0, .002, true, .6, 1.0, .6*full);
            const auto z = step(omega, omega/26.9, 0, .6);
            independent = independent && x.torque == z.torque && x.brakeRegenTorque == z.brakeRegenTorque &&
                          y.torque == z.torque && y.packPower == z.packPower;
        }
    check(independent, "braking regeneration independent of propulsion fraction and top-speed taper");

    // 3) High-SOC taper (extra only); lift-off unchanged at every SOC.
    const double soc[] = {.85, .90, .94, .97, .98, .99};
    const double factor[] = {1, 1, .5, .125, 0, 0};
    bool taperOk = true, liftOffSame = true;
    for (int i = 0; i < 6; ++i) {
        const auto s = step(200, 7.43, 0, .35, soc[i]*50000);
        taperOk = taperOk && near(s.brakeRegenTorque, .35*full*factor[i], 1e-9);
        liftOffSame = liftOffSame && near(s.torque + s.brakeRegenTorque, ref(200, 7.43, 0, .35, soc[i]*50000).torque, 1e-12);
    }
    check(taperOk, "SOC taper: full to 90 %, half at 94 %, 1/8 at 97 %, zero from 98 %");
    check(liftOffSame, "SOC taper does not change lift-off regeneration");
    const auto atFull = step(200, 7.43, 0, 1, 50000);
    check(atFull.brakeRegenTorque == 0 && atFull.torque == 0 && atFull.energyWh <= 50000 && atFull.packPower == 300,
          "SOC 100 %: no regeneration (only the auxiliary load)");
    // Energy headroom, isolated from the SOC taper (which would already give 0 above 98 %).
    aps380::EvParameters noTaper = p;
    noTaper.brakeRegenSocTaperStart = noTaper.brakeRegenSocTaperEnd = 1.0;
    // 0.01 Wh headroom in a 1 s step: lift-off alone already uses it, so the extra must be 0.
    const auto nearlyFull = aps380::electricStep(noTaper, 49999.99, 200, 7.43, 0, 1.0, true, 1, 1, full);
    const auto nearlyFullRef = reference::electricStep(noTaper, 49999.99, 200, 7.43, 0, 1.0, true, 1);
    check(nearlyFull.brakeRegenTorque == 0 && nearlyFull.torque == nearlyFullRef.torque &&
          nearlyFull.energyWh <= 50000, "energy headroom used by lift-off first: no extra, pack not overfilled");
    // Accelerator at neutral (no lift-off): the extra itself is cut to the headroom.
    const auto headroom = aps380::electricStep(noTaper, 49999.99, 200, 7.43, .05, 1.0, true, 1, 1, full);
    check(headroom.brakeRegenTorque > 0 && headroom.brakeRegenTorque < full && near(-headroom.torque, headroom.brakeRegenTorque) &&
          headroom.energyWh <= 50000 + 1e-9, "energy headroom: extra cut to what the pack can take");

    // 4) Low-speed fade and stopping.
    // Hand-over to friction: zero at or below 1 m/s, linear to full at 2 m/s. Lift-off keeps its own fade.
    check(near(step(54, 2.0, 0, .35).brakeRegenTorque, .35*full, 1e-9), "hand-over: full extra at 2 m/s");
    check(near(step(40, 1.5, 0, .35).brakeRegenTorque, .35*full*.5, 1e-9), "hand-over: half extra at 1.5 m/s");
    check(step(27, 1.0, 0, .35).brakeRegenTorque == 0 && step(13, .5, 0, .35).brakeRegenTorque == 0,
          "hand-over: no extra at or below 1 m/s (friction finishes the stop)");
    check(sameAsReference(step(13, .5, 0, .35), ref(13, .5, 0, .35)), "below 1 m/s: original result incl. lift-off fade");
    check(sameAsReference(step(.2, .006, .05, .5), ref(.2, .006, .05, .5)),
          "standstill hold with slight rocking: original result (friction holds)");
    check(step(0, 0, 0, 1).brakeRegenTorque == 0, "standstill: no extra regen");

    // 5) Reverse rotation excluded (the reverse gear is a separate task).
    for (double omega : {-50.0, -500.0})
        check(sameAsReference(step(omega, std::fabs(omega)/26.9, 0, 1), ref(omega, std::fabs(omega)/26.9, 0, 1)),
              "rolling backwards: no extra regen, original result");

    // 6) Power and energy consistency of the blended step (cell current demand follows pack power).
    const auto c = step(300, 11.15, 0, .6);
    check(near(c.shaftPower, c.torque*300, 1e-9), "shaft power = total regen torque x omega");
    check(near(c.packPower, c.shaftPower*.85 + 300, 1e-9), "pack power = shaft x regen efficiency + auxiliary");
    check(near((e - c.energyWh)*3600/.002, c.packPower, 1e-3), "energy step consistent with pack power");

    // 7) Actual applied vs requested; friction compensation uses the actual value.
    const auto limitedStep = step(500, 18.6, 0, 1);       // request 100.5, applied 20
    const AxleTorques before = axleTorques(1, ref(500, 18.6, 0, 1).torque, 0, false);
    const AxleTorques after = axleTorques(1, limitedStep.torque, limitedStep.brakeRegenTorque, true);
    check(limitedStep.brakeRegenTorque < full - 1, "limits: applied extra (20 Nm) below the request (100.5 Nm)");
    check(near(after.total(), before.total(), 1e-6), "limited: total braking torque unchanged (friction fills the rest)");
    check(near(before.rearFriction - after.rearFriction, limitedStep.brakeRegenTorque*9, 1e-6),
          "limited: rear friction reduced by applied extra x 9, not by the request");
    check(after.front == before.front, "front friction never changes");
    bool totalSame = true, rearNeverNegative = true;
    double worst = 0;
    for (double omega = 0; omega <= 1700; omega += 13)
        for (double thr : {0.0, .02, .05, .5})
            for (double brake : {.06, .2, .35, .7, 1.0})
                for (double s : {.5, .8, .92, .96, .99}) {
                    const double speed = omega / 26.9;
                    const auto n = step(omega, speed, thr, brake, s*50000);
                    const auto o = ref(omega, speed, thr, brake, s*50000);
                    const AxleTorques A = axleTorques(brake, o.torque, 0, false);
                    const AxleTorques B = axleTorques(brake, n.torque, n.brakeRegenTorque, true);
                    worst = (std::max)(worst, std::fabs(A.total() - B.total()));
                    totalSame = totalSame && std::fabs(A.total() - B.total()) <= 1e-6 * (std::max)(1.0, A.total());
                    rearNeverNegative = rearNeverNegative && B.rearFriction >= 0;
                }
    std::printf("blending: worst total braking torque difference over the grid %.3g Nm\n", worst);
    check(totalSame, "same accelerator/brake/speed/SOC: blended total braking = original (lift-off included)");
    check(rearNeverNegative, "rear friction never negative");

    // 8) Straight-line stops, original vs blended model.
    struct Case { const char *name; double kmh, thr, brake, soc; } cases[] = {
        {"50 km/h, lift-off + brake 0.35 (human)", 50, 0, .35, .8},
        {"50 km/h, accelerator neutral + brake 0.35 (AI friction stop)", 50, .05, .35, .8},
        {"100 km/h, lift-off + brake 0.8", 100, 0, .8, .8},
        {"50 km/h, brake 0.35, SOC 95 %", 50, 0, .35, .95},
        {"50 km/h, both pedals 0.5", 50, .5, .5, .8}};
    for (const Case &k : cases) {
        const StopResult o = stop(p, k.kmh, k.thr, k.brake, k.soc, false);
        const StopResult n = stop(p, k.kmh, k.thr, k.brake, k.soc, true);
        std::printf("stop %-62s original %.3f m %.3f s %.2f Wh | blended %.3f m %.3f s %.2f Wh\n",
                    k.name, o.distance, o.seconds, o.regenWh, n.distance, n.seconds, n.regenWh);
        check(std::fabs(o.distance - n.distance) < 1e-3, "stop: same stopping distance (within 1 mm)");
        check(o.steps == n.steps, "stop: same stopping time (same number of steps)");
        check(n.regenWh >= o.regenWh - 1e-9, "stop: blended recovers at least as much energy");
        check(n.minRearFriction >= 0, "stop: rear friction stays non-negative");
    }
    std::printf("%d brake regeneration checks, %d failed\n", checks - checksBefore, failures - failedBefore);
    return failures ? 1 : 0;
}

// ---------------------------------------------------------------------------------------------
// Reverse gear (drive/reverse selection, reverse torque cap and speed limit).
//
// TORCS reverse uses the gearbox ratio -1 (overall -9), so the motor speed omega = axle x ratio is
// positive while the car moves backwards and a positive motor torque pushes the car backwards. The
// closed-loop model below therefore uses backward speed and motor-frame torque directly.
struct ReverseCruise { int transitions; double maxSpeed, endSpeed, minTorque, maxTorqueStep; };

static ReverseCruise reverseCruise(const aps380::EvParameters &p, double seconds)
{
    const double dt = .002, mass = 1686.0, radPerMps = 9.0/.3343;
    double v = 0.0, energy = 40000.0, previous = -1.0;
    bool previousOn = false;
    ReverseCruise r = {0, 0, 0, 1e9, 0};
    const int steps = (int)(seconds/dt), settle = steps/2;
    for (int k = 0; k < steps; ++k) {
        const auto s = aps380::electricStep(p, energy, v*radPerMps, v, 1.0, dt, true, 0, 1, 0, true);
        energy = s.energyWh;
        const double road = .5*1.2*.23*2.22*v*v + .012*mass*9.81;
        v += (s.torque*radPerMps - road)/mass*dt;
        const bool on = s.torque > 1e-9;
        if (k >= settle) {
            if (k > settle && on != previousOn) ++r.transitions;
            r.maxSpeed = (std::max)(r.maxSpeed, v);
            r.minTorque = (std::min)(r.minTorque, s.torque);
            if (previous >= 0) r.maxTorqueStep = (std::max)(r.maxTorqueStep, std::fabs(s.torque - previous));
            previous = s.torque;
        }
        previousOn = on;
    }
    r.endSpeed = v;
    return r;
}

static int reverseChecks(const aps380::EvParameters &legacy)
{
    const int checksBefore = checks, failedBefore = failures;
    check(!aps380::reverseAvailable(legacy), "struct default: reverse disabled");
    aps380::EvParameters p = legacy;                      // simulator defaults (engine.cpp)
    p.maxSpeedTaper = 1.0;
    p.reverseMaxSpeed = 15.0/3.6;
    p.reverseTorqueFraction = .25;
    p.brakeRegenMaxTorque = 100;
    p.brakeRegenSocTaperStart = .9;
    p.brakeRegenSocTaperEnd = .98;

    // 1) Gear selection: D <-> R only nearly stopped with the brake on; explicit reverse request.
    using aps380::selectEvGear;
    check(selectEvGear(legacy, 1, -1, 0, 1) == 1 && selectEvGear(legacy, -1, -1, 0, 1) == 1,
          "reverse disabled: always drive");
    check(selectEvGear(p, 0, 0, 0, 0) == 1 && selectEvGear(p, 0, -1, 0, 1) == 1, "start or neutral: drive");
    check(selectEvGear(p, 1, -1, 0, .5) == -1, "D -> R: stopped, brake, reverse request");
    check(selectEvGear(p, 1, -1, -.4, .5) == -1 && selectEvGear(p, 1, -1, .49, .06) == -1,
          "D -> R: below 0.5 m/s either way, brake above 0.05");
    check(selectEvGear(p, 1, -1, .5, 1) == 1 && selectEvGear(p, 1, -1, -.5, 1) == 1, "D -> R rejected at 0.5 m/s");
    check(selectEvGear(p, 1, -1, 0, .05) == 1 && selectEvGear(p, 1, -1, 0, 0) == 1, "D -> R rejected without brake");
    check(selectEvGear(p, 1, -1, 27.8, 1) == 1 && selectEvGear(p, 1, -1, 13.9, 1) == 1,
          "high-speed reverse request ignored (50 and 100 km/h)");
    check(selectEvGear(p, 1, 0, 0, 1) == 1 && selectEvGear(p, 1, 2, 0, 1) == 1 && selectEvGear(p, 1, 1, 0, 1) == 1,
          "down-shift/neutral (0) or up-shift is not a reverse request");
    check(selectEvGear(p, -1, -1, 0, 1) == -1 && selectEvGear(p, -1, -1, -3, 0) == -1, "R held while requested");
    check(selectEvGear(p, -1, 1, 0, .5) == 1 && selectEvGear(p, -1, 0, 0, .5) == 1, "R -> D: drive key or up-shift");
    check(selectEvGear(p, -1, 1, -1.0, 1) == -1 && selectEvGear(p, -1, 1, 0, 0) == -1,
          "R -> D rejected while moving or without brake");
    // A held key (request repeated every step) gives exactly one change.
    int gear = 1, changes = 0;
    for (int k = 0; k < 500; ++k) {
        const int next = selectEvGear(p, gear, -1, 0, 1);
        changes += next != gear;
        gear = next;
    }
    check(gear == -1 && changes == 1, "held reverse request: one change, no toggling");

    // 2) Forward unchanged by the reverse parameters (and by the explicit reverse=false argument).
    bool forwardSame = true;
    for (double omega : {0.0, 100.0, 500.0, 1700.0})
        for (double thr : {0.0, .3, 1.0})
            for (double brake : {0.0, .6}) {
                const double speed = omega/26.9, req = brake*100.5;
                const auto a = aps380::electricStep(p, 40000, omega, speed, thr, .002, true, brake, 1, req, false);
                const auto b = aps380::electricStep(p, 40000, omega, speed, thr, .002, true, brake, 1, req);
                aps380::EvParameters noReverse = p;
                noReverse.reverseMaxSpeed = noReverse.reverseTorqueFraction = 0;
                const auto c = aps380::electricStep(noReverse, 40000, omega, speed, thr, .002, true, brake, 1, req);
                forwardSame = forwardSame && a.torque == b.torque && a.packPower == b.packPower &&
                              b.torque == c.torque && b.packPower == c.packPower && b.brakeRegenTorque == c.brakeRegenTorque;
            }
    check(forwardSame, "forward driving identical with reverse parameters set");

    // 3) Reverse propulsion: 25 % torque cap, power and energy signs.
    auto rev = [&](double omega, double speed, double thr, double brake = 0, double fraction = 1, double req = 0) {
        return aps380::electricStep(p, 40000, omega, speed, thr, .002, true, brake, fraction, req, true);
    };
    const auto launch = rev(0, 0, 1);
    check(near(launch.torque, 404*.25), "reverse launch torque = 25 % of 404 Nm");
    check(near(aps380::electricStep(p, 40000, 0, 0, 1, .002, true).torque, 404), "forward launch still 404 Nm");
    const auto back = rev(80, 2.97, 1);                    // moving backwards, motor frame omega > 0
    check(near(back.torque, 101) && back.shaftPower > 0 && near(back.shaftPower, 101*80),
          "reverse drive: positive torque x omega = positive shaft power");
    check(near(back.packPower, back.shaftPower/.92 + 300, 1e-9) && near((40000-back.energyWh)*3600/.002, back.packPower, 1e-3),
          "reverse drive: pack power = shaft / efficiency + aux, battery discharges");
    check(near(rev(80, 2.97, .5).torque, 101*(.5-.05)/.95, 1e-9), "reverse pedal scaling");
    // 4) Reverse speed limit with the shared taper band (1 m/s): full to 3.17, half at 3.67, 0 at 4.17 m/s.
    const double vmax = 15.0/3.6;
    check(near(rev(80, vmax-1.0, 1).torque, 101, 1e-9), "reverse taper band start: full torque");
    check(near(rev(80, vmax-.5, 1).torque, 50.5, 1e-9), "reverse taper band middle: half");
    check(rev(80, vmax, 1).torque == 0 && rev(80, vmax+.5, 1).torque == 0, "reverse hard cut at 15 km/h kept");
    aps380::EvParameters hardCut = p;
    hardCut.maxSpeedTaper = 0;
    const auto chatter = reverseCruise(hardCut, 20);
    const auto smooth = reverseCruise(p, 20);
    std::printf("reverse cruise, hard cut: %d on/off transitions, max %.3f km/h | 1 m/s taper: %d transitions, "
                "end %.3f km/h, max %.3f km/h, max torque step %.4f Nm\n", chatter.transitions, chatter.maxSpeed*3.6,
                smooth.transitions, smooth.endSpeed*3.6, smooth.maxSpeed*3.6, smooth.maxTorqueStep);
    check(chatter.transitions > 100, "reverse hard cut alone would chatter");
    check(smooth.transitions == 0 && smooth.maxSpeed < vmax && smooth.endSpeed > vmax-1.0 && smooth.maxTorqueStep < .05,
          "reverse taper: settles below 15 km/h without on/off switching");
    // 5) Limits combine: SOP fraction scales the (reverse-capped, tapered) torque; 0 blocks it.
    check(near(rev(80, 2.97, 1, 0, .4).torque, 101*.4, 1e-9) && rev(80, 2.97, 1, 0, 0).torque == 0,
          "propulsion fraction applies after the reverse cap");
    check(near(rev(80, vmax-.5, 1, 0, .4).torque, 101*.5*.4, 1e-9), "order: cap x pedal x taper x fraction");
    // 6) Braking in reverse: lift-off regenerates (opposes backward motion), no brake regeneration.
    const auto lift = rev(100, 3.7, 0);
    check(near(lift.torque, -100) && lift.shaftPower < 0 && lift.packPower < 0 && lift.energyWh > 40000,
          "reverse lift-off: negative motor torque, energy recovered");
    const auto braking = rev(100, 3.7, 0, .6, 1, .6*100.5);
    check(braking.brakeRegenTorque == 0 && braking.torque == lift.torque,
          "reverse brake pedal: friction only (no brake regeneration)");
    check(rev(100, 3.7, .05, .6, 1, 60).torque == 0, "reverse brake at neutral accelerator: no motor torque");
    check(rev(80, 2.97, 1, .6).torque == 0, "brake pedal blocks reverse propulsion");
    std::printf("%d reverse gear checks, %d failed\n", checks - checksBefore, failures - failedBefore);
    return failures ? 1 : 0;
}

// Cell-based battery state (simu.cpp with APS380_CELL_SOC=1): the measured cell SOC is the battery state.
static int cellSocChecks(const aps380::EvParameters &legacy)
{
    const int checksBefore = checks, failedBefore = failures;
    aps380::EvParameters p = legacy;
    p.brakeRegenMaxTorque = 100.0;
    p.brakeRegenSocTaperStart = .90;
    p.brakeRegenSocTaperEnd = .98;
    const double cap = p.capacityWh;
    check(aps380::batteryEnergyForStep(p, false, .3, 40000) == 40000, "off: the pack model energy is used");
    check(aps380::batteryEnergyForStep(p, true, .3, 40000) == .3*cap, "on: energy = cell SOC x capacity");
    check(aps380::batteryEnergyForStep(p, true, NAN, 40000) == 40000, "on: a non-finite SOC never replaces the state");
    check(aps380::batteryEnergyForStep(p, true, 1.2, 0) == cap && aps380::batteryEnergyForStep(p, true, -.1, cap) == 0,
          "on: SOC bounded to 0..1");

    // No double integration: 30 s of full power at a fixed measured SOC leaves the battery state at
    // exactly that SOC (the simulator never decrements the cell); the pack model alone would drop.
    double cellEnergy = .5*cap, modelEnergy = .5*cap, packWh = 0;
    for (int i = 0; i < 15000; ++i) {
        const double forStep = aps380::batteryEnergyForStep(p, true, .5, cellEnergy);
        const auto step = aps380::electricStep(p, forStep, 1000, 35, 1, .002, true);
        cellEnergy = aps380::batteryEnergyAfterStep(true, forStep, step.energyWh);
        packWh += step.packPower*.002/3600;
        const auto model = aps380::electricStep(p, modelEnergy, 1000, 35, 1, .002, true);
        modelEnergy = aps380::batteryEnergyAfterStep(false, modelEnergy, model.energyWh);
    }
    check(cellEnergy == .5*cap, "cell mode: no simulator-side SOC decrement over 15000 steps");
    check(near(modelEnergy, .5*cap - packWh, 1e-6) && packWh > 1800,
          "model mode: the same pack power integrates (about 1.84 kWh in 30 s)");
    check(aps380::batteryEnergyForStep(p, true, .4999, cellEnergy) == .4999*cap, "a new measurement replaces the state");

    // The cell SOC drives the propulsion gate, the regeneration headroom and the brake-regen taper.
    check(aps380::electricStep(p, aps380::batteryEnergyForStep(p, true, 0, 40000), 1000, 35, 1, .002, true).torque == 0,
          "empty cell: no propulsion even with a charged pack model");
    check(aps380::electricStep(p, aps380::batteryEnergyForStep(p, true, 1, 0), 1000, 35, 0, .002, true).torque == 0,
          "full cell: no regeneration even with an empty pack model");
    const auto mid = aps380::electricStep(p, aps380::batteryEnergyForStep(p, true, .5, 49900), 200, 10, 0, .002, true, .5,
                                          1.0, 100, false);
    const auto high = aps380::electricStep(p, aps380::batteryEnergyForStep(p, true, .95, 20000), 200, 10, 0, .002, true, .5,
                                           1.0, 100, false);
    check(near(mid.brakeRegenTorque, 100, 1e-9), "cell SOC 0.50: full brake regeneration");
    check(near(high.brakeRegenTorque, 100*(.98-.95)/(.98-.90), 1e-9), "cell SOC 0.95: brake regeneration tapered (0.375)");
    std::printf("%d cell-SOC checks, %d failed\n", checks - checksBefore, failures - failedBefore);
    return failures ? 1 : 0;
}

// Charge availability (charge-side SOP, APS380_CHARGE_LIMIT=1) and the lift-off SOC taper.
static int chargeChecks(const aps380::EvParameters &legacy)
{
    const int checksBefore = checks, failedBefore = failures;
    aps380::EvParameters p = legacy;
    p.brakeRegenMaxTorque = 100.0;
    p.brakeRegenSocTaperStart = .90;
    p.brakeRegenSocTaperEnd = .98;
    // Charge availability 1 (the default) is the original model in every regenerating case.
    for (double soc : {.5, .95}) {
        const double e = soc * p.capacityWh;
        const auto a = aps380::electricStep(p, e, 1000, 35, 0, .002, true);
        const auto b = aps380::electricStep(p, e, 1000, 35, 0, .002, true, 0, 1.0, 0, false, 1.0);
        const auto c = aps380::electricStep(p, e, 200, 10, 0, .002, true, .5, 1.0, 100, false);
        const auto d = aps380::electricStep(p, e, 200, 10, 0, .002, true, .5, 1.0, 100, false, 1.0);
        check(a.torque == b.torque && a.packPower == b.packPower && a.energyWh == b.energyWh,
              "charge 1: lift-off identical to the default");
        check(c.torque == d.torque && c.brakeRegenTorque == d.brakeRegenTorque && c.packPower == d.packPower,
              "charge 1: brake regeneration identical to the default");
    }
    // Lift-off at 1000 rad/s normally recovers the 60 kW cap; charge availability scales that cap.
    for (double f : {.75, .5, .25}) {
        const auto r = aps380::electricStep(p, 25000, 1000, 35, 0, .002, true, 0, 1.0, 0, false, f);
        check(near(r.shaftPower, -60000 * f, 1e-6), "lift-off recovered power capped at f x 60 kW");
        check(near(r.packPower, -60000 * f * .85 + 300, 1e-6), "pack charge follows the capped shaft power");
        check(r.energyWh > 25000, "capped regeneration still charges");
    }
    const auto none = aps380::electricStep(p, 25000, 1000, 35, 0, .002, true, 0, 1.0, 0, false, 0.0);
    check(none.torque == 0 && none.shaftPower == 0 && near(none.packPower, 300), "charge 0: no lift-off regeneration");
    const auto bad = aps380::electricStep(p, 25000, 1000, 35, 0, .002, true, 0, 1.0, 0, false, NAN);
    check(bad.torque == 0 && bad.shaftPower == 0, "non-finite charge availability: no regeneration");
    const auto over = aps380::electricStep(p, 25000, 1000, 35, 0, .002, true, 0, 1.0, 0, false, 7.0);
    check(near(over.shaftPower, -60000, 1e-6), "charge availability above 1 is clamped to 1");
    // Brake pedal: lift-off 100 Nm + brake 100 Nm = 200 Nm = 40 kW at 200 rad/s. A 30 kW cap keeps the
    // lift-off part and reports 50 Nm of brake regeneration, so friction replaces the other 50 Nm.
    const auto full = aps380::electricStep(p, 25000, 200, 10, 0, .002, true, .5, 1.0, 100, false, 1.0);
    const auto half = aps380::electricStep(p, 25000, 200, 10, 0, .002, true, .5, 1.0, 100, false, .5);
    const auto liftOnly = aps380::electricStep(p, 25000, 200, 10, 0, .002, true, .5, 1.0, 100, false, 100.0 * 200 / 60000);
    const auto zero = aps380::electricStep(p, 25000, 200, 10, 0, .002, true, .5, 1.0, 100, false, 0.0);
    check(near(full.torque, -200, 1e-9) && near(full.brakeRegenTorque, 100, 1e-9), "brake: full regeneration at charge 1");
    check(near(half.shaftPower, -30000, 1e-6) && near(half.brakeRegenTorque, 50, 1e-9),
          "brake: 30 kW cap -> lift-off kept, 50 Nm brake regeneration reported");
    check(near(liftOnly.brakeRegenTorque, 0, 1e-9) && near(liftOnly.torque, -100, 1e-9),
          "brake: cap equal to lift-off -> no brake regeneration (friction takes it all)");
    check(zero.torque == 0 && zero.brakeRegenTorque == 0, "brake: charge 0 -> friction only");
    // Propulsion is not affected by the charge availability.
    for (double f : {1.0, .3, 0.0}) {
        const auto drive = aps380::electricStep(p, 25000, 1000, 35, 1, .002, true, 0, 1.0, 0, false, f);
        check(near(drive.shaftPower, 202000, 1e-6), "propulsion unchanged by charge availability");
    }
    // Rolling backwards in drive (motor turning backwards) is also regeneration and is capped.
    const auto back = aps380::electricStep(p, 25000, -1000, 35, 0, .002, true, 0, 1.0, 0, false, .5);
    check(near(back.shaftPower, -30000, 1e-6) && back.torque > 0, "rolling backwards: recovered power capped");
    // Reverse gear: no brake regeneration; lift-off regeneration obeys the cap.
    const auto rev = aps380::electricStep(p, 25000, 1000, 2, 0, .002, true, .5, 1.0, 100, true, .5);
    check(rev.brakeRegenTorque == 0 && -rev.shaftPower <= 30000 + 1e-6, "reverse: no brake regen, cap respected");

    // Lift-off SOC taper: off in the struct default, on with liftOffRegenSocTaper (same 0.90-0.98 band).
    const double cap = p.capacityWh;
    const auto offHigh = aps380::electricStep(p, .95 * cap, 200, 10, 0, .002, true);
    check(near(offHigh.torque, -100, 1e-9), "taper off (default): lift-off untapered at SOC 0.95");
    aps380::EvParameters t = p;
    t.liftOffRegenSocTaper = true;
    check(near(aps380::electricStep(t, .50 * cap, 200, 10, 0, .002, true).torque, -100, 1e-9), "taper on: full at SOC 0.50");
    check(near(aps380::electricStep(t, .90 * cap, 200, 10, 0, .002, true).torque, -100, 1e-9), "taper on: full at SOC 0.90");
    check(near(aps380::electricStep(t, .95 * cap, 200, 10, 0, .002, true).torque, -100 * .375, 1e-9),
          "taper on: 0.375 at SOC 0.95");
    check(aps380::electricStep(t, .98 * cap, 200, 10, 0, .002, true).torque == 0, "taper on: zero at SOC 0.98");
    // Both paths together at SOC 0.95: lift-off 37.5 Nm + brake 37.5 Nm.
    const auto both = aps380::electricStep(t, .95 * cap, 200, 10, 0, .002, true, .5, 1.0, 100, false);
    check(near(both.torque, -75, 1e-9) && near(both.brakeRegenTorque, 37.5, 1e-9), "taper on: both paths 0.375 at SOC 0.95");
    // Cell-SOC mode: the taper uses the measured cell SOC (battery energy for the step).
    const auto cell = aps380::electricStep(t, aps380::batteryEnergyForStep(t, true, .95, .10 * cap), 200, 10, 0, .002, true);
    check(near(cell.torque, -37.5, 1e-9), "taper on: cell SOC 0.95 tapers lift-off even with a low pack model");
    // Propulsion is unaffected by the taper.
    check(near(aps380::electricStep(t, .95 * cap, 1000, 35, 1, .002, true).shaftPower, 202000, 1e-6),
          "taper on: propulsion unchanged at high SOC");
    std::printf("%d charge/lift-off taper checks, %d failed\n", checks - checksBefore, failures - failedBefore);
    return failures ? 1 : 0;
}

int main()
{
    const aps380::EvParameters p = {404, 202000, 60000, 100, .92, .85, 300, 50000, 355, 62.5, .05};
    const auto launch = aps380::electricStep(p, 40000, 0, 0, 1, .002, true);
    assert(std::fabs(launch.torque-404) < 1e-9);
    const auto fast = aps380::electricStep(p, 40000, 1000, 35, 1, .002, true);
    assert(fast.shaftPower <= 202000.00001);
    assert(std::fabs(fast.packPower-(202000/.92+300)) < .001);
    assert(std::fabs((40000-fast.energyWh)*3600/.002-fast.packPower) < .001);
    const auto regen = aps380::electricStep(p, 40000, 1000, 35, 0, .002, true);
    assert(regen.shaftPower == -60000);
    assert(regen.packPower == -50700);
    assert(regen.energyWh > 40000);
    const auto full = aps380::electricStep(p, 50000, 1000, 35, 0, .002, true);
    assert(full.torque == 0 && full.energyWh <= 50000);
    const auto nearFull = aps380::electricStep(p, 49999.999, 1000, 35, 0, 1, true);
    assert(nearFull.energyWh <= 50000 && nearFull.energyWh >= 49999.999);
    const auto empty = aps380::electricStep(p, 0, 1000, 35, 1, .002, true);
    assert(empty.torque == 0 && empty.packPower == 0 && empty.energyWh == 0);
    const auto nearlyEmpty = aps380::electricStep(p, .001, 1000, 35, 1, 1, true);
    assert(nearlyEmpty.energyWh >= 0 && nearlyEmpty.packPower <= 3.60001);
    const auto stopped = aps380::electricStep(p, 40000, 0, 0, 0, .002, true);
    assert(stopped.torque == 0 && stopped.packPower == 300);
    const auto neutral = aps380::electricStep(p, 40000, 1000, 35, 1, .002, false);
    assert(neutral.torque == 0);
    const auto braking = aps380::electricStep(p, 40000, 1000, 35, 1, .002, true, 1);
    assert(braking.torque == 0);
    const auto limited = aps380::electricStep(p, 40000, 1000, 63, 1, .002, true);
    assert(limited.torque == 0);
    const auto fade = aps380::electricStep(p, 40000, 10, 1, 0, .002, true);
    assert(fade.torque == -50);
    const auto backward = aps380::electricStep(p, 40000, -1000, 35, 0, .002, true);
    assert(backward.torque > 0 && backward.shaftPower < 0);
    assert(backward.energyWh > 40000);
    const auto coast = aps380::electricStep(p, 40000, 100, 5, .05, .002, true);
    assert(coast.torque == 0);
    const auto fineDrive = aps380::electricStep(p, 40000, 100, 5, .050001, .002, true);
    const auto fineRegen = aps380::electricStep(p, 40000, 100, 5, .049999, .002, true);
    assert(fineDrive.torque > 0 && fineDrive.torque < .001);
    assert(fineRegen.torque < 0 && fineRegen.torque > -.01);
    const auto lowRpmEmpty = aps380::electricStep(p, .001, .5, .1, 1, 1, true);
    assert(lowRpmEmpty.shaftPower == 0 && lowRpmEmpty.packPower <= 3.60001);
    std::cout << "18 EV kernel checks passed\n";
    const int taper = taperChecks(p);
    const int brakeRegen = brakeRegenChecks(p);
    const int cellSoc = cellSocChecks(p);
    const int charge = chargeChecks(p);
    return reverseChecks(p) | brakeRegen | taper | cellSoc | charge;
}
