# APS380 Final Report: Results Draft (software and driving data)

**What this is.** A draft of the Results section for the final report. It follows the validation tests of the
project proposal (Section 4.0, 2026-09-22) and covers the tests that use the TORCS simulation, the bench software,
SOC/SOP estimation and the driving data. Each section states the proposal requirement, the evidence and the result.

**Data.** Eight driver-in-the-loop runs on the physical bench with one EVE INR18650/35V cell, on 2026-12-02 and
2026-12-04. Together they cover 87 % to 15 % SOC with two current profiles (6A and 10A).

**How to read the numbers.** *Measured* values come from the ESP32, a DMM or TORCS telemetry. *Calculated* values
are derived from measured ones (Coulomb count, error statistics, lap estimates). *Model* values come from an
assumed model (literature OCV curve, Rint SOP). The capacity (3.5 Ah), the resistance (0.10 Ω) and the OCV curve are
assumptions that were not calibrated on this cell.

Figures, the tables behind them (CSV) and the script are in `docs/figures/final_results/`:
`python make_final_figures.py <artifacts/2026-12-02_lab> <artifacts/2026-12-04_lab> <out_dir>`.
In all figures, blue circles are 6A runs and orange squares are 10A runs.

---

## 1. Datasets

| Run | Profile | SOC [calculated] | Time in RUNNING | Max motor power | Exit | Notes |
|---|---|---|---|---|---|---|
| 12-02 R1 | 6A | 58.0 → 47.8 % | 9.9 min | 202 kW | clean | |
| 12-02 R2 | 10A | 47.8 → 32.6 % | 11.7 min | 131 kW | clean | 34 s FAULT_STALE at race start, cleared with RESET POWER |
| 12-02 R3 | 6A | 32.6 → 21.3 % | 8.7 min | 178 kW | clean | |
| 12-02 R4 | 10A | 21.3 → 14.8 % | 12.2 min | 78 kW | clean | |
| 12-04 R1 | 10A | 87.0 → 78.1 % | 16.6 min | 193 kW | clean | One invalid TORCS packet latched FAULT_INVALID; later a 0.53 s ESP32 sample gap put the bench in SAFE_HOLD |
| 12-04 R2 | 10A | 78.1 → 72.7 % | 14.3 min | 182 kW | forced | ESP32 USB cable unplugged during the run; bench went to SAFE_HOLD and was stopped by hand |
| 12-04 R3 | 10A | 72.7 → 69.5 % | 12.0 min | 174 kW | clean | |
| 12-04 R4 | 6A | 69.5 → 54.7 % | 9.2 min | 202 kW | clean | |

- Setup for all runs: TORCS e-speedway (4.10 km), Logitech G29, ESP32 firmware v2 with the matching profile,
  BK8500 e-load, PSU hand-set to 1 A / 4.18 V, branch `feature/unified-soc`.
- Within each day the SOC is carried from run to run. The start value of each day was entered by hand: 58 % on
  12-02 (previous final SOC plus the charge counted by the ESP32) and 87 % on 12-04 (4.12 V after a short rest).
- Raw data stay in `.local/` (not committed). Checked copies are in `artifacts/2026-12-02_lab/` and
  `artifacts/2026-12-04_lab/`, each with a `MANIFEST.sha256`.

---

## 2. Power profile and scaling

**Proposal.** Verify that TORCS telemetry is correctly converted and scaled to a current profile within the
voltage, current and power limits of the cell.

**Method.** The pack power of the simulated car is scaled by the ratio of cell energy to pack energy, times a
profile factor *r*, and divided by the nominal cell voltage:

    k = r · E_cell / E_pack        I_request = − P_pack · k / 3.65 V
    E_cell = 3.65 V × 3.5 Ah = 12.775 Wh,  E_pack = 50 kWh

| Profile | r | Cell current per 100 kW of pack power | At full motor power (202 kW) |
|---|---|---|---|
| 6A | 0.39 | 2.73 A | 6.0 A |
| 10A | 0.65 | 4.55 A | 10.0 A |
| Regeneration (both) | 0.27 | 1.89 A | +0.96 A at the 60 kW regeneration cap |

![Power profile and scaling](figures/final_results/r1_power_profile_scaling.png)

**Result.**
- Every logged request equals the formula. The largest difference over all samples of all eight runs is below
  10⁻¹⁴ A [calculated].
- Requested and measured values stayed inside the bench limits in every run. The bench voltage window is 3.0 V to
  4.18 V. The lowest cell voltage in any run was 3.048 V and the highest was 4.128 V [measured].

| Run | Profile | Max discharge | Ceiling | Max charge | Limit | Min cell voltage | Max cell voltage |
|---|---|---|---|---|---|---|---|
| 12-02 R1 | 6A | 6.01 A | 6.5 A | 0.96 A | 1 A | 3.296 V | 3.920 V |
| 12-02 R2 | 10A | 6.48 A | 10 A | 0.95 A | 1 A | 3.048 V | 3.800 V |
| 12-02 R3 | 6A | 5.30 A | 6.5 A | 0.00 A | 1 A | 3.048 V | 3.584 V |
| 12-02 R4 | 10A | 3.86 A | 10 A | 0.02 A | 1 A | 3.048 V | 3.432 V |
| 12-04 R1 | 10A | 9.56 A | 10 A | 0.50 A | 1 A | 3.096 V | 4.128 V |
| 12-04 R2 | 10A | 9.02 A | 10 A | 0.85 A | 1 A | 3.128 V | 4.072 V |
| 12-04 R3 | 10A | 8.62 A | 10 A | 0.95 A | 1 A | 3.112 V | 4.008 V |
| 12-04 R4 | 6A | 6.00 A | 6.5 A | 0.95 A | 1 A | 3.088 V | 3.944 V |

---

## 3. Bidirectional loading and current tracking

**Proposal.** Test propulsion, zero-current and regenerative-braking conditions using the PSU / e-load
current-shifting method. Compare desired and measured cell current to quantify the tracking error.

**Method.** The PSU supplies a constant 1 A and the e-load sinks a variable current, so the cell current is
`I_cell = I_PSU − I_eload`. The e-load setpoint follows the request with a slew limit of 5 A/s. The error is
measured minus requested cell current in every 10 Hz control cycle [calculated].

![Requested vs measured current](figures/final_results/r2_requested_vs_measured_current.png)

| Run | Profile | Largest request | RMSE, all cycles | RMSE, steady request | Share of steady cycles | RMSE, changing request |
|---|---|---|---|---|---|---|
| 12-02 R1 | 6A | 6.0 A | 305 mA | 10 mA | 76 % | 623 mA |
| 12-02 R2 | 10A | 6.5 A | 256 mA | 17 mA | 92 % | 904 mA |
| 12-02 R3 | 6A | 5.3 A | 61 mA | 24 mA | 82 % | 133 mA |
| 12-02 R4 | 10A | 3.9 A | 20 mA | 20 mA | 98 % | 28 mA |
| 12-04 R1 | 10A | 9.6 A | 1,175 mA | 8 mA | 76 % | 2,405 mA |
| 12-04 R2 | 10A | 9.0 A | 956 mA | 6 mA | 83 % | 2,300 mA |
| 12-04 R3 | 10A | 8.6 A | 771 mA | 6 mA | 88 % | 2,208 mA |
| 12-04 R4 | 6A | 6.0 A | 1,040 mA | 10 mA | 38 % | 1,319 mA |

"Steady" means that the request moved by at most 0.2 A during the previous 2 s.

**Result.**
- All three conditions occur in the runs: propulsion (up to −9.56 A), zero current, and regeneration (up to
  +0.96 A).
- When the request is steady, the cell current follows it within 6–24 mA RMSE, with a mean offset of 7 mA or less.
- The all-cycle RMSE is set by transients. A full-pedal step in the 10A profile is a 9–10 A change, which the
  e-load follows in about 2 s at 5 A/s. The 12-04 runs have the largest steps and the most pedal changes, so their
  all-cycle RMSE is the highest (0.8–1.2 A).

---

## 4. SOC estimation against rested OCV

**Proposal.** Validate SOC against an OCV measurement after dynamic loading, aiming for less than 10 % error.

**Method.** SOC is Coulomb counting of the ESP32 cell current with a 3.5 Ah capacity. The check compares it with
the SOC read from the rested cell voltage on the literature OCV curve [model].

| Check | Coulomb-count SOC | Rested voltage | SOC from OCV curve | Difference |
|---|---|---|---|---|
| 12-02, before the runs (start value vs OCV before charging plus counted charge) | 57.9 % | 3.54 V before charging | 50.6 % | 7.3 %-points |
| 12-04, about 5 min after the last run | 54.7 % | 3.767 V | 46.1 % | 8.6 %-points |
| 12-04, about 10 min after the last run | 54.7 % | 3.775 V | 47.0 % | 7.8 %-points |

**Result.**
- Both sessions are inside the 10 % target: 7.3 and 7.8 %-points. In both, the Coulomb count is the higher value.
- The 12-04 check follows four driving runs (87 % → 54.7 %, about 1.1 Ah removed), so it is a check after dynamic
  loading.
- The voltage was still rising at 10 min (+8 mV between 5 and 10 min), so a longer rest would reduce the
  difference further.
- The difference can come from the start value (entered from a voltage read after a short rest), from the assumed
  3.5 Ah capacity, or from the uncalibrated OCV curve. These data cannot separate the three.

---

## 5. SOP limits

**Proposal.** Verify that the calculated SOP remains within the cell's allowable voltage and current limits.

**Method.** The discharge SOP is the smallest of three limits, recalculated on every sample:

    I_model   = (OCV(SOC − 2 %) − 0.05 V − 3.0 V) / 0.11 Ω        (Rint model, from SOC)
    I_guard   = I_now + (V_measured − 3.05 V) / 0.11 Ω            (measured-voltage guard)
    I_ceiling = 6.5 A (6A profile) or 10 A (10A profile)

The allowed cell current is converted back to an allowed motor power, and TORCS limits the propulsion to that
fraction of the 202 kW motor rating.

![SOP limit vs SOC](figures/final_results/r3_sop_limit_vs_soc.png)

**Result.**
- 10A profile: the model limit is 9.6 A at 87 % SOC and falls to 8.4 A at 70 %, 6.5 A at 48 % and 4.4 A at 21 %
  [model]. It is below the 10 A the profile asks for at full pedal, so 10A is limited over the whole SOC range.
- 6A profile: the 6.5 A ceiling applies down to about 48 % SOC, so full motor power is available. Below that the
  limit falls with SOC.
- Below about 44 % SOC the measured-voltage guard gave the lowest value and held the cell at its 3.05 V target:
  the minimum was 3.048 V in three runs [measured]. The 3.0 V bench limit was never reached (table in Section 2).
- Delivered motor power followed the allowed value in every SOC bin (Section 6).

---

## 6. Vehicle performance against SOC

**Proposal.** Show a quantitative difference in maximum power, maximum torque and lap times depending on the
battery's SOC and SOP. The driver should feel the difference.

### 6.1 Acceleration

![Acceleration vs SOC](figures/final_results/r4_acceleration_vs_soc.png)

| Run | Profile | SOC at launch | 0–100 km/h | Propulsion allowed by SOP |
|---|---|---|---|---|
| 12-04 R1 | 10A | 85.2 % | 6.06 s | 92 % |
| 12-04 R1 | 10A | 81.9 % | 5.94 s | 86 % |
| 12-04 R2 | 10A | 73.4 % | 5.78 s | 85 % |
| 12-04 R3 | 10A | 72.6 % | 6.58 s | 85 % |
| 12-04 R4 | 6A | 69.4 % | 6.26 s | 100 % |
| 12-02 R1 | 6A | 58.0 % | 5.98 s | 100 % |
| 12-02 R3 | 6A | 32.5 % | 6.64 s | 81 % |
| 12-02 R4 | 10A | 21.2 % | 18.46 s | 35 % |

From 85 % down to 33 % SOC the 0–100 km/h time stays between 5.8 and 6.6 s. At 21 % SOC with the 10A profile it
is 18.5 s, three times longer.

### 6.2 Maximum motor power and torque

![Max power and torque vs SOC](figures/final_results/r5_max_power_torque_vs_soc.png)

| SOC | 6A: motor power at full pedal | 10A: motor power at full pedal |
|---|---|---|
| 87 % | no data | 193 kW |
| 69 % | 202 kW (motor rating) | 170 kW |
| 55–65 % | 202 kW | no data |
| 47 % | no data | 131 kW |
| 33 % | 178 kW | 89 kW |
| 21 % | 85 kW | 76 kW |
| 15 % | no data | 16 kW |

- Motor power values are the 98th percentile of full-pedal samples in each 2 % SOC bin [calculated]. They equal the
  power allowed by SOP in every bin, within 3 kW.
- Peak torque at launch: 404 Nm (motor rating) with 6A at 58–69 % SOC and 357 Nm at 33 %; with 10A, 388 Nm at
  87 %, 344 Nm at 71 %, 262 Nm at 48 % and 155 Nm at 21 %.

### 6.3 Lap time

![Lap time vs SOC](figures/final_results/r6_lap_time_vs_soc.png)

| Profile | SOC (lap mean) | Estimated flat-out lap time |
|---|---|---|
| 6A | 56 % | 66.4 s |
| 6A | 29 → 22 % | 67.3 → 73.1 s (5 laps) |
| 10A | 42 → 34 % | 68.5 → 72.9 s (4 laps) |
| 10A | 19 → 15 % | 95.0 → 133.9 s (5 laps) |

Lap times are estimated from integrated speed and the track length, because the logs hold no lap data. A lap
counts as flat-out when the pedal is fully pressed for at least 90 % of it.

**Result.** Acceleration, maximum power, peak torque and lap time all change with SOC through SOP, and the change
is large enough for the driver to notice: at low SOC the car reaches less than a tenth of its rated power and a lap
takes twice as long.

---

## 7. Regeneration against SOC

**Proposal.** Test regenerative braking with the current-shifting method, and show that changes in SOP produce
corresponding changes in the vehicle.

**Method.** Regeneration charges the cell, so it has its own limit, the charge SOP. It keeps the cell below the
4.18 V bench maximum:

    I_charge = min( 1 A ,  (4.18 V − OCV(SOC + 2 %) − 0.05 V) / 0.11 Ω ,  measured-voltage guard )

TORCS scales the regeneration torque by the allowed fraction. The comparison uses one repeatable manoeuvre: the
accelerator fully released above motor base speed, where the vehicle model asks for its 60 kW regeneration cap
(+0.96 A on the cell). An event counts when this lasts at least 1 s and the measured current reaches the request.
There are 139 regeneration events in the eight runs, and 49 meet this definition.

![Regeneration limit vs SOC](figures/final_results/r7_regen_limit_vs_soc.png)

| SOC | Events | Charge SOP limit [model] | Measured peak charge current | Regeneration power at the motor | Limited by |
|---|---|---|---|---|---|
| 85–87.5 % | 5 | 0.06 A | 0.06–0.09 A | 5–6 kW | voltage ceiling |
| 82.5–85 % | 1 | 0.18 A | 0.20 A | 13 kW | voltage ceiling |
| 80–82.5 % | 9 | 0.32 A | 0.28–0.38 A | 18–24 kW | voltage ceiling |
| 77.5–80 % | 2 | 0.46 A | 0.46–0.50 A | 29–32 kW | voltage ceiling |
| 75–77.5 % | 6 | 0.62 A | 0.54–0.70 A | 34–44 kW | voltage ceiling |
| 72.5–75 % | 5 | 0.78 A | 0.71–0.83 A | 45–52 kW | voltage ceiling |
| 70–72.5 % | 2 | 0.96 A | 0.95 A | 60 kW | not limited |
| 45–70 % | 19 | 1.00 A | 0.95–0.96 A | 60 kW | not limited (PSU 1 A) |

The model limit is given at the centre of each SOC range. The limit changes inside a range, so the measured values
span it.

![The same manoeuvre at five SOC levels](figures/final_results/r8_regen_events_by_soc.png)

**Result.**
- At high SOC the cell accepts almost no regeneration: 0.06–0.09 A at 85–87 % SOC, which is 5–6 kW at the motor
  against the 60 kW the vehicle asks for.
- The accepted current rises as SOC falls and reaches the full request at about 71 % SOC. From there down to 45 %
  every full request was delivered in full (0.95–0.96 A, 60 kW).
- Measured peak currents match the logged limit within 0.012 A in all 49 events. The limit recalculated from the
  model matches the logged limit within 0.005 A [calculated].
- The highest cell voltage during any regeneration event was 4.08 V, below the 4.18 V maximum.
- The car still brakes at high SOC. Only the regeneration share is reduced, so less energy is returned to the cell.

---

## 8. Integrated demonstration

**Proposal.** Run a TORCS driving scenario containing acceleration, cruising and regenerative braking. Verify that
the measured cell response follows the requested profile and that changes in estimated SOP produce corresponding
changes in available vehicle power.

**Evidence.**
- Acceleration, full-power driving and braking in one stretch, with requested and measured current and the cell
  voltage: right half of the figure in Section 2 (12-04 R1, 10A, SOC 85 %).
- Propulsion, zero current and regeneration in one stretch: figure in Section 3 (12-04 R4, 6A, SOC 64 %).
- SOP changes the available propulsion power: Sections 5 and 6 (193 kW at 87 % SOC down to 16 kW at 15 % with 10A).
- SOP changes the available regeneration power: Section 7 (5 kW at 86 % SOC up to 60 kW from 71 % down).
- Video of the 2026-12-04 driving session: *to be linked by the team.*

**Result.** The closed loop works on the real cell in both directions. The driver's pedal sets the cell current,
the cell's state sets SOP, and SOP changes what the pedal can deliver, for propulsion and for regeneration.

---

## 9. Limitations

- **SOC start values were entered by hand** and the OCV curve is a literature curve, not calibrated on this cell.
  The rest before the final voltage reading was about 10 min.
- **Few repetitions.** Most points come from one or two drives by a human driver. Launch times at the same SOC
  differ by up to 0.8 s.
- **The two profiles rarely overlap in SOC.** They can be compared directly only near 70 %, 47 % and 21 %.
- **Lap times are estimates** from integrated speed, not timed laps.
- **Range was not evaluated.**
- **The 12-04 10A data are in three runs** because of one invalid TORCS packet, one 0.53 s ESP32 sample gap and an
  unplugged USB cable. In each case the bench went to its safe state and the SOC chain was continued.
- **Bench regeneration is capped at about 1 A** by the PSU, so charge currents above 0.96 A cannot be shown.
- **Below about 44 % SOC the voltage guard limited more than the Rint model predicted** (for example 2.6 A at 22 %
  against a model value of about 4.4 A). The guard covers this and the cell stayed at 3.05 V.
- These are results of the software and of the cell's response under it. They are not a test of the electrical
  protection of the bench.

---

## 10. Summary against the proposal

| Proposal test (Section 4.0) | Evidence | Result |
|---|---|---|
| Power profile: telemetry converted and scaled within the cell limits | Section 2 | Requests equal the scaling formula for all samples. Current and voltage stayed inside the bench limits in all eight runs |
| Bidirectional loading and current-tracking error | Sections 3 and 7 | Propulsion, zero current and regeneration all exercised. Tracking RMSE 6–24 mA at steady requests; 0.02–1.2 A over all cycles, set by the 5 A/s slew limit |
| SOC against OCV after dynamic loading, target below 10 % | Section 4 | 7.3 and 7.8 %-points in two sessions |
| SOP stays within voltage and current limits | Sections 2 and 5 | Cell held at or above 3.048 V and below 4.13 V; discharge at or below 9.56 A; charge at or below 0.96 A |
| Performance changes with SOC and SOP | Section 6 | 0–100 km/h from 6 s to 18.5 s; motor power from 202 kW to 16 kW; lap time from 66 s to 134 s |
| Integrated demonstration with acceleration, cruising and regeneration | Sections 7 and 8 | Measured current follows the request; SOP changes both propulsion and regeneration power |
