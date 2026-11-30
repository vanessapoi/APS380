/* SPDX-License-Identifier: GPL-2.0-or-later
 * Opt-in MOCK battery feedback. Not a physical safety controller. */
#ifndef APS380_POWER_LIMIT_H
#define APS380_POWER_LIMIT_H
#include <cmath>
#include <sstream>
#include <locale>
#include <string>

namespace aps380_power {
/* Packets (one line, ASCII):
 *   APS380POWER1 <session> <seq> <sent_s> <fraction> <reset>
 *   APS380POWER2 <session> <seq> <sent_s> <fraction> <reset> <cell_soc>
 *   APS380POWER3 <session> <seq> <sent_s> <fraction> <reset> <charge_fraction>
 *   APS380POWER4 <session> <seq> <sent_s> <fraction> <reset> <cell_soc> <charge_fraction>
 * Version 2 adds the measured cell state of charge (fraction 0..1, Coulomb-counted by the bench) for the
 * opt-in cell-based battery state. The fraction, reset and expiry rules are the same for all versions.
 * A valid SOC is kept even while propulsion is latched (FAULT_STALE): it is the last measured value.
 *
 * Versions 3/4 add the opt-in charge availability (APS380_CHARGE_LIMIT=1): the fraction of the regen
 * shaft power cap the battery side allows (charge-side SOP). It is accepted, expires and latches with the
 * propulsion fraction; while not ACTIVE the applied charge availability is 0 (no regeneration). With the
 * charge limit enabled only versions 3/4 are valid, without it only 1/2 (a mismatch is FAULT_INVALID). */
struct Limit {
    bool enabled, active, fault;
    double commanded, applied, stamp, faultTime;
    long long sequence;
    const char *status;
    bool socValid;          // a cell SOC has been received in a valid version-2/4 packet
    double soc, socStamp;   // last valid cell SOC and its sender time
    bool chargeEnabled;     // opt-in charge availability (versions 3/4)
    double chargeCommanded, chargeApplied;
    Limit(): enabled(false), active(false), fault(false), commanded(1), applied(1),
        stamp(0), faultTime(0), sequence(-1), status("DISABLED"), socValid(false), soc(0), socStamp(0),
        chargeEnabled(false), chargeCommanded(1), chargeApplied(1) {}
    void enable() { enabled=true; commanded=applied=0; status="WAITING"; }
    void enableCharge() { if (enabled) { chargeEnabled=true; chargeCommanded=chargeApplied=0; } }
    void trip(const char *reason, double now) {
        if (!fault) { faultTime=now; status=reason; }
        fault=true; active=false; applied=0;
        if (chargeEnabled) chargeApplied=0;
    }
    bool receive(const std::string &text, const std::string &session, double now) {
        if (!enabled) return false;
        apply(now); // A late heartbeat must not erase an expired interval.
        std::istringstream in(text); in.imbue(std::locale::classic());
        std::string tag, id, extra; long long seq; double sent, fraction, cellSoc=0, charge=1; int reset;
        const bool parsed = static_cast<bool>(in>>tag>>id);
        const bool known = parsed &&
            (tag=="APS380POWER1" || tag=="APS380POWER2" || tag=="APS380POWER3" || tag=="APS380POWER4");
        const bool withCharge = tag=="APS380POWER3" || tag=="APS380POWER4";
        if (!known || withCharge!=chargeEnabled) {
            trip("FAULT_INVALID",now); return false;
        }
        const bool withSoc = tag=="APS380POWER2" || tag=="APS380POWER4";
        if (id!=session) return false; // A retired race cannot affect this car.
        if (!(in>>seq>>sent>>fraction>>reset) || (withSoc && !(in>>cellSoc)) || (withCharge && !(in>>charge)) ||
            (in>>extra) ||
            seq<0 || seq>1000000000LL || !std::isfinite(sent) || !std::isfinite(fraction) ||
            fraction<0 || fraction>1 || (reset!=0 && reset!=1) ||
            (withSoc && (!std::isfinite(cellSoc) || cellSoc<0 || cellSoc>1)) ||
            (withCharge && (!std::isfinite(charge) || charge<0 || charge>1))) {
            trip("FAULT_INVALID",now); return false;
        }
        if (seq<=sequence) return false; // Never refresh expiry with a replay.
        sequence=seq;
        if (now-sent>.25 || sent-now>.001) {
            trip("FAULT_INVALID",now); return false;
        }
        if (withSoc) { soc=cellSoc; socStamp=sent; socValid=true; } // fresh, in-session, in-order measurement
        if ((!active || fault) && (!reset || (fault && sent<=faultTime))) return false;
        commanded=fraction; stamp=sent; active=true; fault=false; status="ACTIVE";
        if (withCharge) chargeCommanded=charge;
        return true;
    }
    double apply(double now) {
        if (!enabled) return applied=1;
        if (active && (now-stamp>.5 || now<stamp-.001)) trip("FAULT_STALE",now);
        if (chargeEnabled) chargeApplied=(active && !fault ? chargeCommanded : 0);
        return applied=(active && !fault ? commanded : 0);
    }
    // Charge availability for this step: 1 (unchanged regeneration) unless the charge limit is enabled.
    double applyCharge(double now) {
        if (!enabled || !chargeEnabled) return 1;
        apply(now);
        return chargeApplied;
    }
};
}
#endif
