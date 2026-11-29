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
    return taperChecks(p);
}
