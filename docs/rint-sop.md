# Rint discharge SOP: literature-motivated mock policy

The separate opt-in [live mock Cell SOC mode](live-cell-state.md) now feeds this
same estimator from Coulomb Counting of qualified prototype mock readbacks.
The fixed-SOC Rint workflow described below remains available and unchanged.

This extends the working vehicle feedback path. It does not authorize physical
cell/instrument operation or establish validated battery safety limits. The
original SOC-band and fixed-fraction policies remain selectable and unchanged.

## Reference and parameter assessment

The supplied *An Enhanced Li-ion Battery Model with Optimized OCV Estimation*
(Oh Sing Ee Jenna et al., PEPSC 2025, DOI
[10.1109/PEPSC67251.2025.11453369](https://doi.org/10.1109/PEPSC67251.2025.11453369))
is identical to the existing repository PDF (SHA-256
`101dd5893d5ac550ef67a950c58137af6fc94d27b6d3328ce3c1668916d5c919`).
Its equation (15), PDF page 3, is already implemented in `cell_soc.py`:

```text
s = 100*z                       z: SOC fraction, s: SOC percent
U(z) = 6.634e-10*s^5 - 2.012e-7*s^4 + 2.221e-5*s^3
       - 0.001107*s^2 + 0.03365*s + 3.163      [V]
```

It names EVE-INR18650/35V cells and tests near 25 C. The printed polynomial is
monotonic over z=0..1, with image 3.163..4.182 V; it is not a fit down to the
2.50 V loaded cutoff. Do not extrapolate it or invert loaded voltage as OCV.
The prior [paper review](ocv-paper-review.md) still applies: the stated 6.8 mA /
five-minute / 10% procedure is inconsistent, and Table III repeats polynomial
MSE values as RMSE. The reported fit error is not an uncertainty bound for our
cell. Raw independent validation data and DC resistance parameters are absent.

The existing `documentation/18650.pdf`, printed specifications page 1 (PDF page
4), identifies typical capacity 3500 mAh, minimum capacity 3400 mAh, nominal
3.65 V and 2.50 V discharge cutoff. Its listed 10.2 A maximum-discharge condition
is marked not for cycle life; it is not our approved experiment current. The
datasheet's 1 kHz AC impedance measurement is not a DC/pulse R0 identification.
Published temperature conditions do not validate this OCV fit across that range.

| Quantity | Available evidence | Implementation treatment |
|---|---|---|
| OCV(SOC) | Candidate published relation, approximately 25 C | Reuse existing bounded reference; physically unvalidated |
| Capacity | Datasheet 3.5 Ah typical / 3.4 Ah minimum | Example uses typical value, not measured effective capacity |
| Voltage cutoff | Datasheet 2.50 V under discharge | Explicit mock choice, not lab approval |
| DC R0(SOC,T,SOH) | No experimental map | Mandatory explicit assumption; no hidden default |
| Discharge current limit | No approved cell envelope in software | Explicit mock setting; does not change instrument limits |
| Temperature dependence | No identified OCV/R0/thermal map | Reject outside assumed model qualification, not physical protection |
| SOC/error bounds | No independently validated live cell estimate/bounds | Supplied mock SOC and explicit assumed margins |
| Dynamic parameters | No RC, hysteresis or thermal identification | Not implemented or claimed |

Academic basis:

- Malysz, Ye, Gu, Yang and Emadi, *Battery State-of-Power Peak Current Calculation
  and Verification Using an Asymmetric Parameter Equivalent Circuit Model*, IEEE
  TVT 65(6), 4512-4522 (2016), DOI 10.1109/TVT.2015.2443975.
  [Author-hosted paper](https://intelligentpower.engr.uga.edu/wp-content/uploads/2019/10/Pawel2016Battery.pdf).
  Equations (12)-(14) describe SOC-current and ohmic voltage constraints. The
  following dynamic methods require additional identified states/parameters and
  a prediction horizon. This implementation uses the simpler instantaneous case.
- Nejad, Gladwin and Stone, *A systematic review of lumped-parameter equivalent
  circuit models for real-time estimation of lithium-ion battery states*, JPS
  316, 183-196 (2016), DOI 10.1016/j.jpowsour.2016.03.042.
  [Accepted manuscript](https://eprints.whiterose.ac.uk/id/eprint/113902/1/03493R2.pdf).
  Sections 3 and 4.2 discuss SOP and Rint; the simple circuit omits dynamics and
  can give uncertain SOP estimates. Pulse-derived effective resistance depends
  on duration and should not silently be substituted for instantaneous R0.

These references justify the method, not transfer of their cell parameters.

## Implemented equations and scope

All discharge currents below are **positive magnitudes**. Existing signed cell
telemetry is unchanged: discharge negative, charging positive. SOC is fractional
at every API boundary; only the candidate polynomial internally uses percent.

```text
z_low = max(0, z - assumed_SOC_margin)
U_guard = OCV(z_low) - assumed_OCV_margin_V
R_guard = assumed_R0 + assumed_R0_margin

V_terminal(I) = U_guard - I*R_guard
I_voltage = max(0, (U_guard - V_min)/R_guard)
I_SOC = max(0, 3600*Q_Ah*(z_low-z_reserve)/horizon_s)
I_allowable = min(I_configured, I_voltage, I_SOC)
```

The stated horizon applies only to removable charge with an assumed effective
discharge capacity. Voltage is quasi-static at the current guarded SOC. There
is no claim of sustained voltage over that horizon, polarization, hysteresis or
temperature prediction. The sample 10 s value is a demonstration assumption.

For ordinary voltage limits (V_min >= U_guard/2), maximum allowed current also
maximizes allowed power. For arbitrary test inputs the parabola has a peak, so
the implementation separately reports:

```text
I_at_SOP = min(I_allowable, U_guard/(2*R_guard))
P_SOP = (U_guard - I_at_SOP*R_guard)*I_at_SOP
```

This avoids returning a smaller supposed maximum by evaluating past the power
peak. At/below the SOC reserve, a zero current cap, or OCV below the voltage
floor, the permissible discharge is zero. Temperature outside the explicitly
assumed range invalidates the model. The candidate reference's existing 25 +/-2 C
qualification is itself an engineering assumption, not validated thermal limits.

Assumed uncertainty margins reduce OCV/SOC and increase resistance. They are not
statistical confidence intervals, fitted error distributions or guarantees. The
model never labels the current reference/configuration physically validated.

## Converting cell SOP to native propulsion availability

Use the receiver's actual `CellParameters` and captured vehicle profile:

```text
k = nominal_cell_voltage * nominal_cell_capacity_Ah / pack_capacity_Wh
    * experiment_scale
P_cell_discharge = k * P_pack_draw
P_pack_allowable = P_SOP / k
P_motor_allowable = clamp(eta_drive*(P_pack_allowable - P_aux), 0, P_motor_rated)
availability = P_motor_allowable / P_motor_rated
```

k comes from the receiver's own scaling: k = 3.65*3.5/50000*0.06 = 1.533e-5 on the legacy gain path
(the bench then divides the SOP by `--demand-gain`), and k = 3.65*3.5/50000*0.27 = 6.8985e-5 with
`--power-ratio 0.27`. eta_drive=0.92, P_aux=300 W and P_motor_rated=202000 W. These are the exact existing simulation
choices, not validated Tesla efficiencies or a real cell series/parallel count.
The adapter calls existing `scale_to_cell(1)` to obtain k rather than duplicating
or changing its signs/calculations. Protocol fractions round down to nine decimal
places so formatting cannot increase this ceiling.

### Torque derating, not a maximum-power cap (intentional)

The availability above is computed as a power ceiling (P_motor_allowable / P_motor_rated), but the
native limiter applies it as a **torque scale**: `aps380_ev.h` multiplies the pedal-mapped torque by
the fraction at every speed,

```
T = T_available(omega) * pedal * f            (implemented: torque derating)
T = min(T_available(omega) * pedal, f * P_motor_rated / omega)   (a true power cap: NOT implemented)
```

Delivered motor power therefore never exceeds f * P_motor_rated, so the SOP ceiling is respected, but
the car is also derated where the requested power is far below that ceiling: at launch and low speed
(power ~ 0), and at part pedal. This is a deliberate, conservative choice that makes the battery
state visible in vehicle performance; it was kept unchanged on 2026-11-30.

Consequences for reading results:
- Acceleration differences at launch or part pedal (for example the 2026-11-30 AI launch 0-30 km/h at
  SOC 25 %: 9.60 s at 5 C vs 8.14 s at 25 C, about 24 % pedal) come from the torque derating. They do
  **not** show that the cell's maximum-power ceiling was reached: at launch the motor power is far
  below f x 202 kW.
- Only at full pedal above the motor base speed (202 kW / 404 Nm = 500 rad/s, about 66 km/h with the
  9:1 reducer) do derating and a power cap give the same torque. The full-pedal 35->95 km/h runs
  confirm the ceiling (maximum power = f x 202 kW) but their time also includes the derated
  constant-torque part below about 66 km/h.

A physically accurate power cap would need (not implemented in this task):
1. `aps380_ev.h`: replace the multiplication by `torque = min(torque, f * maxPower / max(w, 1))`
   (keeping the torque rating, the top-speed taper and the energy guard); decide the behaviour near
   standstill, where the cap is not binding.
2. The fraction keeps its meaning (allowed motor power / rated power), so the protocol and the
   Python mapping need no change; the HUD/GUI wording "availability" would mean "power ceiling".
3. Tests that pin the scaling semantics would change: `vehicle_power_test.cpp` (launch torque scales
   with the fraction), `scripts/validate_vehicle_power.py` (launch speed ordering 100 > 70 > 50 > 20 %)
   and the E2E evidence of 2026-11-30.
4. With a cap the SOP binds at part pedal less often; the forward demand's 3.65 V basis versus the
   SOP's terminal voltage (a few percent) would then matter more and should be revisited.
5. New TORCS/mock E2E runs, then hardware runs.

Dividing by already-derated delivered power would instead produce an unstable
feedback ratio. Requested unlimited motor power is reconstructed using the
existing torque envelope/pedal law, with braking and speed constraints; actual
delivered motor power remains separately logged.

### Bench stage limits (2026-11-30)

`battery_bench.py` uses the tighter of `rint_sop_bench.json` and the run's stage limits:
`maximum_discharge_A = min(SOP file, --discharge-max-A)` and
`minimum_voltage_V = max(SOP file, --v-min)` (`battery_feedback.constrain_to_bench`). With the lab
settings (5 A, 3.0 V) nothing changes. With a low-current stage (for example the default 0.5 A) the
SOP, and with it the TORCS availability, is limited to what that stage lets the cell supply, so the
vehicle cannot use power the bench never draws. `config.json` records the configured and effective
values (`feedback.sop_runtime_constraints`); the console prints any tightening.

If SOP cannot cover scaled auxiliary load, propulsion is zero and that condition
is flagged. Native auxiliaries are not switched off, so total pack draw cannot
then satisfy a zero battery budget. This is propulsion derating, not isolation.
Likewise legacy scaled current uses nominal 3.65 V; it is not a physical Rint
terminal-current measurement and need not equal the positive modeled I_allowable.

## Launch and dashboard

No hardware mode is added. From the repository root, with TORCS closed:

```powershell
& .\.venv-bench\Scripts\python.exe -B scripts/run_vehicle_power_limit.py --policy rint --sop-config aps380_torcs_starter/profiles/rint_sop_mock_example.json --mode keyboard --duration 300 --skip-build
```

The previously built vehicle-feedback native DLL is required. Omit `--skip-build`
to rebuild it. For the existing G29 profile change only `--mode g29`; controls,
calibration and smoothing remain unchanged. The example contains a **synthetic
50 mOhm R0** and explicit margins, chosen only for mock testing; no EVE parameter
identification is implied. Edit a copy under ignored `.local/` for other mock
cases. The launcher requires `--sop-config`; `--fraction`/`--demo-soc` cannot
silently override an Rint run. The default `--policy demo` behavior is retained.

The dashboard labels supplied mock cell SOC/temperature, candidate OCV, assumed
R0, estimated current/SOP, requested unlimited motor power and applied native
fraction. There are no physically measured cell quantities in this mode. The
mock cell SOC input is separate from native pack SOC and is not an online cell
SOC observer. Existing measured-current SOC replay remains a separate workflow.

Invalid model data stops feedback; native 500 ms expiry still latches zero
propulsion. Restoring valid model state alone cannot resume feedback: explicit
RESET is required, and native fault recovery remains unchanged. Known low-SOC
or current-budget exhaustion commands zero without treating a valid constrained
estimate as a communication fault. Native malformed-command, replay/session,
timeout, reset and zero-shutdown acknowledgement behavior is reused unchanged.

Outputs retain original CSV/JSONL and add `sop_*` diagnostic fields, copied mock
configuration and source hashes. No measurements are synthesized as real data.

The supplied mock cell SOC/temperature are held inputs, not fresh physical
measurements or a new online SOC observer. Before measured state integration,
add measurement age/quality checks and independently validate the existing SOC
counter and voltage/current/temperature acquisition chain.

## Literature-based temperature candidate (Mock/simulation only)

**LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V.** Opt-in
(`battery_bench.py --device mock ... --temperature-sop-candidate --mock-temperature-C <C>`); refused with
`--device hardware`. Without it the SOP is exactly the model above (25 C, fixed R0).

**Source.** Zatta, De Cesaro, Dal Cin, Carraro, Cristofoli, Trovò, Lazzaretto, Guarnieri, *Holistic Testing
and Characterization of Commercial 18650 Lithium-Ion Cells*, Batteries 2024, 10, 248,
[doi:10.3390/batteries10070248](https://doi.org/10.3390/batteries10070248) (CC BY 4.0). Appendix A, Tables A1–A4
give second-order RC ECM parameters (Rs, R1, C1, R2, C2) from GITT (2C discharge pulses of 72 s, or 180 s at
25–75 % SoC, 1 h rest) at 5, 25 and 40 C and SoC 0.1–0.9 for four NMC 18650 cells: Molicel P28A, P28B, P30B and
Sony/Murata VTC5D. **None of them is the EVE INR18650/35V.** The discharge columns are transcribed in
`bench/battery/zatta2024_ecm_discharge.json` (108 rows). They were taken from the published PDF's text layer
and checked for row structure (108/108 rows; Rs falls with temperature in all 36 cell/SoC rows) and against
spot values; the publisher's HTML page was not reachable (HTTP 403) for a second comparison. Table A2 prints
C1 = "12,08" for P28B, 5 C, SoC 0.3; that row is flagged and left out of the statistics.

**Model.**

```text
R_eff(T, dt) = Rs + R1 (1 - exp(-dt / (R1 C1))) + R2 (1 - exp(-dt / (R2 C2)))   (2RC, constant-current pulse)
k(T)         = median over cells and SoC 0.2-0.8 of R_eff(T, dt) / R_eff(25 C, dt)
R(T)         = R_fixed + R_cell,25 * k(T),       R_fixed = R0 - R_cell,25
I_V = max(0, (V_g - V_min) / (R(T) + dR)),  then the unchanged Rint SOP and vehicle mapping
```

- **Horizon dt = 10 s**, the existing `soc_budget_horizon_s`. The literature time constants are tau1 =
  R1·C1 ≈ 17–23 s (median) and tau2 = R2·C2 ≈ 270–500 s, so at 10 s about 35–45 % of R1 has built up and R2
  adds about 2 % to R_eff. k hardly depends on dt within seconds to a minute: k(5 C) = 1.58–1.66 and k(40 C) = 0.74–0.77 for
  dt = 0.1–60 s. Only the fully settled DC value (Rs + R1 + R2, dt → ∞, minutes) would give a larger k(5 C) of
  about 1.9, which does not apply to accelerations of a few seconds.
- **k(5 C) = 1.58** (per-row range 1.39–1.79), **k(25 C) = 1**, **k(40 C) = 0.74** (0.67–0.84). Between them,
  ln k is linear in 1/T (Arrhenius form; the 5 C fit predicts the 40 C ratio within the spread).
- **Supported range 5–40 C** (the tabulated temperatures). Outside it the candidate is not evaluated (no
  extrapolation): the SOP is invalid and the propulsion fraction is 0. There is no other cut-off.
- **Cell share R_cell,25 = 30 mΩ: an ASSUMPTION, not a measurement.** The bench R0 of 0.1 Ω was measured on the
  bench (dV/dI, 2026-11-25) and includes wiring, shunt and contacts, which do not depend on the cell
  temperature. The EVE datasheet gives AC 1 kHz impedance ≤ 30 mΩ, which is an ohmic-dominated AC value, not a
  DC resistance. For the comparable cells, R_eff(10 s, 25 C) is 1.00–1.11 × their datasheet AC value; the
  default 30 mΩ applies that relation. `--candidate-cell-resistance-ohm` changes it; the sweep compares
  20–70 mΩ.
- At 25 C the result equals the existing SOP for any cell share.
- OCV(SOC) stays the 25 C candidate curve; its temperature dependence is not modelled.
- **Temperature input:** the latest sample's temperature, used only when finite, without an RTD fault flag and
  no older than 2 s. Otherwise the SOP is invalid with the reason (TEMPERATURE_NAN, TEMPERATURE_SENSOR_FAULT,
  TEMPERATURE_STALE, TEMPERATURE_OUTSIDE_LITERATURE_RANGE) and **no other temperature is substituted**. As for
  any invalid SOP model, `PowerFeedback` stops sending, the native limiter latches `FAULT_STALE`, and
  `RESET POWER` is needed once the input is valid again.
- **Mock/simulation only.** The injected temperature (`--mock-temperature-C`, `MOCK TEMP <C>|NAN|FAULT|OK`) is
  a simulation input, labelled INJECTED (MOCK) in the dashboard. It is not a hardware temperature
  protection and does not touch the bench safety logic.

`bench/battery/temperature_sop_sweep.py --output-dir <dir>` evaluates the same policy code over SOC,
temperature and cell share and writes CSV, `summary.json` and figures.

## Charge-side SOP (regeneration headroom; Mock/simulation only)

`aps380_torcs_starter/charge_sop.py`, `bench/battery/charge_sop_bench.json`, opt-in
`battery_bench.py --charge-sop` (refused with `--device hardware` until reviewed). Status: implemented,
unit-tested, TORCS E2E with the mock bench; **not validated on the EVE cell or the physical bench**.

Equations (cell current charging-positive, the discharge SOP's own R0, margins, capacity, horizon and
assumed temperature range):

```
z_g     = min(1, z + dz)                       dz = soc_margin_fraction (0.02)
OCV_g   = OCV(z_g) + dV                        dV = ocv_margin_V (0.05 V)
R_g     = R0 + dR                              0.1 + 0.01 ohm
I_V     = max(0, (V_max - OCV_g) / R_g)        voltage ceiling: OCV + I*R <= V_max while charging
I_SOC   = max(0, 3600*C*(z_max - z_g) / t_h)   SOC headroom over the 10 s horizon (z_max = 1.0)
I_chg   = min(I_max, I_V, I_SOC)               0 outside the assumed temperature range
P_chg   = (OCV_g + I_chg*R_g) * I_chg          guarded terminal power (reported)
```

The guard moves the OCV **up** (higher SOC, +dV) because a higher OCV leaves less charging headroom.
At the allowed current the Rint terminal voltage OCV(z) + I*R0 stays at least 0.05 V below V_max
(checked over SOC 0-1 by `test_charge_sop.py`).

Runtime limits: I_max = min(1.0 A, `--charge-max-A`), V_max = min(4.18 V, `--v-max`). 4.18 V is the
bench's existing cell overvoltage fault limit and the PSU's voltage limit; no threshold was changed.

| SOC | 0.60 | 0.70 | 0.72 | 0.75 | 0.80 | 0.85 | 0.87 | >= 0.88 |
|---|---|---|---|---|---|---|---|---|
| I_chg (A), 1 A stage | 1.00 | 1.00 | 0.91 | 0.70 | 0.39 | 0.12 | 0.02 | 0 |
| binding | current | current | voltage | voltage | voltage | voltage | voltage | voltage |

Full lift-off/brake regeneration at r = 0.27 requests about +0.96 A, so the charge SOP starts to limit
regeneration near SOC 0.72 and removes it by about 0.88 (with these unvalidated parameters).

Mapping to TORCS (`charge_sop.regen_vehicle_mapping`). The forward demand is
`I_request = k * P_pack_charge / V_nom` (`cell_scaling.scale_to_cell`, V_nom = 3.65 V), and the native
pack power while regenerating is `P_pack = -P_shaft_recovered * eta_regen + P_aux`. The inverse is done
in current with the same V_nom, so the request equals I_chg at the cap (a terminal-power inverse would
let the request exceed I_chg because V_terminal > V_nom while charging):

```
P_shaft_max  = (I_chg * V_nom / k + P_aux) / eta_regen            eta_regen 0.85, P_aux 300 W
charge_frac  = min(1, P_shaft_max / P_regen_cap)                   P_regen_cap 60 kW (native)
```

Native side (`aps380_ev.h`, `aps380_power_limit.h`, `aps380_live.h`, `APS380_CHARGE_LIMIT=1` set by the
bench): packets `APS380POWER3` / `APS380POWER4` (with the cell SOC) carry `charge_frac`; it is accepted,
expires (0.5 s) and latches with the propulsion fraction. The recovered shaft power of every
regenerating case (lift-off, brake pedal, rolling backwards) is capped at `charge_frac * 60 kW`;
lift-off keeps priority and the brake-pedal share that is removed goes back to friction (the existing
compensation uses the applied, not the requested, regeneration), so total braking is unchanged. While
the feedback is not ACTIVE (waiting, stale, invalid) the applied charge availability is 0: no
regeneration, friction only. Without `APS380_CHARGE_LIMIT` the native code accepts only versions 1/2
and regeneration is unchanged (charge availability 1).

Lift-off SOC taper: the existing brake-regen SOC band (0.90-0.98) now also tapers lift-off
regeneration (`lift off regen soc taper`, default `yes`; struct default off so earlier unit tests are
unchanged). It uses the same battery SOC as the brake taper: the vehicle model, or the measured cell
SOC with unified SOC. The thresholds were not changed. With the charge SOP on, the voltage ceiling
binds first (from about 0.72); the taper still matters when the charge SOP is off.

Assumptions and limitations:
- Same unvalidated R0 (a 0.07-0.72 A **charging** dV/dI with wiring), OCV curve (25 C candidate) and
  margins as the discharge SOP; no RC overpotential, no OCV hysteresis, no temperature dependence (the
  temperature candidate is not applied to charging).
- The real PSU's CC/CV behaviour is not modelled: MockBench treats the PSU as an ideal 1 A source while
  the cell is connected. On hardware the PSU voltage setting may limit charging before this SOP does.
- The 4.18 V ceiling is the bench fault limit, not a cell rating; the EVE datasheet charge voltage
  (4.2 V) is not used to loosen it.
- Software limit only; not physical protection.

## Validation and lab work still required

`scripts/validate_rint_sop.py --output .local/rint-sop-validation/new-comparison`
uses actual TORCS with the existing isolated human-code fixture and mock PSU/
eLoad coordinator. It compares the same key inputs/initial conditions with 1.0,
0.5 and 0.2 A **assumed** cell-current caps. A separate invalid-temperature model
test verifies native zero, no automatic recovery, explicit reset and shutdown.

Observed mock results (same controls over 51 matching samples in the 1..2 s
window; 2105 valid telemetry samples across the three driving runs):

| Assumed current cap | Estimated cell SOP | Vehicle availability | Speed at 2 s | Peak motor power first 2 s |
|---|---:|---:|---:|---:|
| 1.0 A | 3.950 W | 100% | 3.223 m/s | 25.757 kW |
| 0.5 A | 1.990 W | 58.99% | 1.796 m/s | 9.480 kW |
| 0.2 A | 0.800 W | 23.62% | 0.681 m/s | 1.435 kW |

Power ratios differ from the fractions because motor RPM changes during
acceleration. Native applied fractions and motor ceilings were also checked.
The invalid-model run passed fault-response acceptance with zero positive motor
power, valid telemetry, explicit recovery and zero shutdown. Normal operation
remained FAIL for that deliberate fault. A graphical run used mock cell SOC 50%
while native pack SOC remained separate. All 192 starter tests (18 new SOP
tests), 73 BK8500 tests, four setup tests and 131 existing native checks passed.
Native code/protocol/DLL hashes matched the working limiter, and all 39 protected
instrument, input, profile and scaling hashes remained identical. These are
Windows mock results, not EVE cell validation. Local evidence is under
`.local/rint-sop-validation/`.

Before physical SOP use, independently establish rested SOC/OCV points, effective
discharge capacity, DC pulse R0 over SOC/temperature/age, voltage/current sensing
bias and timing, terminal-voltage residuals under dynamic load and the required
prediction horizon. Identify RC/relaxation or duration-specific effective
resistance if finite-duration power is required. Establish temperature dependence
and approved electrical/thermal limits with independent protection. Quantify
SOC/OCV/R0/model uncertainty against held-out measurements. Neither paper RMSE
nor a passing mock test supplies those bounds. Do not run pulses or physical
current from this documentation without a separately approved lab procedure.
