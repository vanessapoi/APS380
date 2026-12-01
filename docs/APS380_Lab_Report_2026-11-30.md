# APS380 Lab Report: First Hardware-in-the-Loop Session (2026-11-30)

**Scope.** Six recorded runs on the physical battery bench with one EVE INR18650/35V cell, driven by TORCS
and a Logitech G29. This report checks the results reported on the day against the raw logs, explains the
propulsion faults, assesses the internal-resistance and SOP assumptions, and proposes the next session.

**How to read the numbers.** Every value is marked as one of:
- **[measured]**: read from the instruments (ESP32 CH1/CH2/CH3, BK8500 readback) or from TORCS telemetry.
- **[calculated]**: derived from measured values (Coulomb count, error statistics, resistance estimates).
- **[model]**: output of an assumed model (OCV curve, Rint SOP, propulsion mapping).
- **[assumption]**: a parameter that has not been validated on this cell.

Mathematical agreement between two calculations (for example live SOC against offline replay) shows that the
software is consistent. It does **not** show that the SOC or SOP is physically correct.

---

## 1. Objectives and setup

**Objectives**
1. Run the bench on real hardware: manual steps first, then TORCS-driven load.
2. Close the loop: the measured cell SOC drives the TORCS battery state (Unified SOC), and the discharge SOP
   limits vehicle propulsion.
3. See the SOP limit start on the real cell and compare it with the model prediction.

**Setup**

| Item | Configuration |
|---|---|
| Cell | EVE INR18650/35V, capacity assumed 3.5 Ah [assumption]; stayed connected all day |
| Current path | I_cell = I_PSU − I_e-load, charging positive. PSU hand-set to about 1 A CC (about 4 V); BK8500 e-load set at 20 Hz |
| Sensing | ESP32, 10 Hz: CH1 e-load, CH2 PSU, CH3 cell. CH1/CH3 use a 5 mΩ shunt (8 mA steps); CH2 uses 20 mΩ (2 mA steps); bus voltage resolution 8 mV |
| ESP32 firmware | Bench build flashed on the day (teammate's new-PCB firmware with bench limits, 10 Hz, cell + = charging). **Not yet in the repository.** The archived source matches the working copy (SHA-256), and the board's boot message (`PROFILE 5A`, same limits) exists only in this build. The firmware has no version string, so the deployed binary is not confirmed byte for byte |
| Temperature | 2-wire PT1000 RTD on the cell's positive-terminal side, uncalibrated |
| Software | Branch `feature/unified-soc` at `bcb8284`; vehicle scaling `--power-ratio 0.27` (220 kW → −4.16 A, −51 kW → +0.96 A) |
| Bench limits | Discharge 5 A, charge 1 A, under-voltage trip 3.0 V, over-voltage 4.18 V, ESP32 data stale after 0.5 s |
| Default SOP | Rint, R0 0.10 Ω + 0.01 Ω margin, floor 3.0 V, 5 A cap, OCV from a literature polynomial [assumption] |

Raw data: `.local/battery-bench/20261130_*` (not committed). Copies with checksums are kept in
`artifacts/2026-11-30_lab/`, outside the repository.

---

## 2. The six runs

| Run | ID | Purpose / settings | RUNNING | SOC [calculated] | Cell current [measured] | Min V [measured] | Limiter |
|---|---|---|---|---|---|---|---|
| R1 | 152834 | Manual ±0.25 A steps | 194 s | not tracked | −0.256 / +0.240 A | 3.712 V | not used |
| R2 | 153525 | TORCS + G29, ±0.5 A stage, no feedback | 672 s | not tracked | −0.512 / +0.488 A | 3.688 V | not used |
| R3 | 155351 | Unified SOC + propulsion feedback, default SOP | 985 s | 43.60 → 35.37 % | −4.16 / +0.952 A | 3.176 V | Never limited; **232 s unexpected FAULT_STALE** |
| R4 | 162021 | Continued, default SOP | 556 s | 35.37 → 28.45 % | −4.16 / +0.952 A | 3.032 V | **Onset 32.17 %**; fraction down to 0.9876 |
| R5 | 163902 | Continued, R0 0.13 Ω (demonstration) | 129 s | 28.45 → 27.69 % | −3.22 / +0.952 A | 3.184 V | Fraction 0.766–0.78 (about 155 kW at full pedal) |
| R6 | 164553 | Continued, R0 0.13 Ω, floor 3.35 V (demonstration) | 137 s | 27.69 → 27.23 % | −1.27 / +0.952 A | 3.384 V | Fraction 0.297–0.30 (about 60 kW); **26 s unexpected FAULT_STALE** |

- The R5 and R6 settings were run-only demonstration files. The default SOP configuration was not changed.
- Net charge removed in R3–R6 was 572.8 mAh [calculated], which equals the 16.37 %-point SOC drop at 3.5 Ah.

---

## 3. Corrections to the results reported on the day

Re-checking the raw logs changed four statements. The figures and tables in this report use the corrected values.

| Reported on the day | Corrected |
|---|---|
| R3 FAULT_STALE 24 % of samples | 23 % (232 s) was an unexpected fault. The remaining 3.5 % is the intended latch 0.5 s after the operator STOP (Section 8) |
| R4 FAULT_STALE about 8 s; R6 22.9 % | R4: this was only the intended latch after STOP, not a fault. R6: 26 s unexpected, plus 5 s after STOP |
| ESP32 "gaps > 0.15 s" (54–89 per run) and "skipped samples" | **No ESP32 sample was lost**: `t_ms` advances by exactly 100 ms in every run. The counts were (a) USB arrival jitter, up to 0.18 s, and (b) samples missing only from the control-cycle log, because the 10 Hz control loop uses the newest sample when two arrive together. The SOC observer integrated every sample |
| BK8500 − CH1 offset −8.4 mA (n ≈ 570) as an under-load comparison | 1,635 of 1,646 pairs were taken with the **e-load input OFF** (BK8500 reads 0.000 A). Only **11 pairs** were taken under load, all at about 0.96 A (Section 7) |

---

## 4. Current tracking

![Measured vs requested cell current](figures/lab_2026-11-30/fig2_current_tracking.png)

| Run | MAE, all | RMSE, all | RMSE after best time shift | Steady-state bias (5–95 %) |
|---|---|---|---|---|
| R1 | 8 mA | 15 mA | — | −7.9 mA (−10 to −6) |
| R2 | 12 mA | 34 mA | — | −9.1 mA |
| R3 | 126 mA | 525 mA | 382 mA (0.3 s) | −9.3 mA |
| R4 | 54 mA | 224 mA | 159 mA (0.2 s) | −7.1 mA |
| R5 | 19 mA | 114 mA | 63 mA (0.2 s) | −8.9 mA |
| R6 | 23 mA | 124 mA | 83 mA (0.2 s) | −7.6 mA |

All values are [calculated] from ESP32 CH3 against the requested current. Steady state means the request had been constant for at least 1 s.

**Findings**
- Almost all of the large RMSE comes from transients. The e-load slews at 5 A/s, so a full −4.16 → +0.95 A
  step takes about 1.2 s. Shifting the request by 0.2–0.3 s removes 30–45 % of the RMSE.
- Steady state is very close in every run, but with a consistent bias of about −8 mA, which is one 8 mA step
  of CH3. Possible causes (Section 7): the CH2/CH3 zero offsets, the 20 mA firmware deadband (counter only),
  or resolution. A reference measurement is needed to tell them apart.
- **Regen tracking**: the charge request was capped at +0.958 A and the measured maximum was +0.952 A.
  - The e-load cannot sink less than 0 A, so cell charge current cannot exceed the PSU current
    (0.956–0.990 A [measured]).
  - In R4–R6, 77, 154 and 64 samples hit this floor (request > I_PSU − 20 mA). The shortfall stayed within
    about 10–20 mA.
  - The large R3 charge-side RMSE (1.04 A) comes from drive-to-regen transitions, not from steady regen.

---

## 5. SOC continuity and Coulomb counting

![SOC vs time](figures/lab_2026-11-30/fig1_soc_vs_time.png)

| Check | Result |
|---|---|
| Offline replay of ESP32 CH3 (midpoint rule, gap > 1 s not integrated) vs `SOC_FINAL` | Within 0.0005 %-points in every run [calculated] |
| Live SOC sent to TORCS vs offline replay at the same sample | Max 0.00056 %-points [calculated] |
| ESP32 firmware Ah counter vs host Coulomb count | −569.7 vs −572.8 mAh over R3–R6 (−0.5 %). The firmware ignores \|I\| < 20 mA (`CHARGE_DEADBAND_A`), so the idle CH3 reading (−16 mA) is counted by the host but not by the firmware; this shows as the constant slope while R3 sat idle |
| Run-to-run continuity | Each run started from the previous run's `SOC_FINAL` (R3 → R4 → R5 → R6); all exits clean |

**What this does and does not prove**
- The SOC arithmetic, the handover between runs and the TORCS battery state are consistent: the same current
  integral appears everywhere.
- The absolute SOC is still uncertain. The main contributors:
  1. **Starting point**: R3 started from a single-voltage OCV lookup (3.744 V → 43.60 %, qualification
     "approximate") after only about 9 minutes of rest. At 8.3 mV per %-point, a 10–20 mV error in the rested
     voltage moves the start by 1.2–2.4 %-points.
  2. **Capacity**: 3.5 Ah is a datasheet value [assumption]. If the real capacity were 3.3 Ah, the 16.4 %-point
     drop would be 17.4 %-points.
  3. **Current offset**: an 8–16 mA offset over the 2,111 s integrated today gives 4.7–9.4 mAh, that is 0.13–0.27 %-points.
- The final value of 27.23 % should therefore be read as "27 % ± a few %-points" until the rested-OCV check in
  Section 11 is done.

---

## 6. Terminal voltage, internal resistance and SOP

![Cell voltage vs time](figures/lab_2026-11-30/fig3_cell_voltage.png)

The diamond at the start of R3 matches the voltage by construction: the R3 starting SOC was itself obtained
from that voltage with the OCV curve. The diamonds before R4–R6 are independent comparisons (Section 11).

### 6.1 How "0.142 Ω" was obtained and what it represents
- **How it was calculated**: at the R4 voltage minimum, 3.032 V at −4.112 A [measured], with the CC-SOC at
  28.59 % [calculated], the literature OCV gives 3.617 V [model].
  R_eff = (3.617 − 3.032) / 4.112 = **0.142 Ω** [calculated].
- **What it contains**: it is the most pessimistic point of the day, reached after a long, nearly continuous
  ~4 A discharge. It mixes the ohmic resistance with diffusion polarisation, any OCV-curve error at low SOC,
  and contact/wiring drops up to the CH3 sense node.

**Resistance estimates by method** [calculated]

| Method | Data | Result |
|---|---|---|
| Fast step ΔV/ΔI (1.2 s transition) | 10 steps of 2–5 A in R3, R4, R6 | **0.083–0.086 Ω**, unchanged from 44 % to 27 % SOC |
| Same steps, 3 s after the transition | 5 steps | 0.087–0.092 Ω |
| OCV-based, sustained ≈ 4 A (≥ 2 s steady), R3 | SOC 43–45 / 39–41 / 35–37 % | 0.096 / 0.108 / 0.119 Ω |
| OCV-based, sustained ≈ 4 A, R4 | SOC 33–35 / 31–33 / 29–31 / 27–29 % | 0.108 / 0.121 / 0.130 / 0.141 Ω |
| OCV-based, R5 at ≈ 3.2 A | SOC 27.6–28.4 % | 0.123 Ω |
| Manual ±0.25 A plateaus (R1) | 3.712 V at −0.256 A, 3.768 V at +0.240 A | 0.113 Ω (includes charge/discharge hysteresis) |
| Path between the CH1 and CH3 sense nodes | slope of (vbus1 − vbus3) vs e-load current | about 0.010 Ω of wiring/contact |

**Interpretation**
- The short-time resistance (R0 plus fast polarisation) is about 0.085–0.09 Ω and does not depend on SOC
  over the tested range.
- Under sustained load the effective resistance relative to the model OCV grows from about 0.10 to 0.14 Ω as
  the discharge continues and SOC falls. Diffusion polarisation and a possible OCV-curve error both point the
  same way and cannot be separated with today's data.
- The CH3 voltage is taken on the PCB, not at the cell tabs. The cell-only resistance is therefore lower than
  every value above by the unknown lead and contact resistance; the 10 mΩ measured between two PCB nodes
  shows this part is not negligible.
- This is a property of the whole **bench path** (cell + holder + leads + PCB). For predicting the bench
  terminal voltage, that is the right quantity; for describing the cell alone it is not.

### 6.2 How well the default SOP predicted the voltage floor

**Model residual** = measured V − (OCV_model(SOC) − |I| × R), over the sustained ≈ 4 A samples [calculated]:

| R assumed | R3 mean (5 %) | R4 mean (5 %) | R5 mean (5 %) |
|---|---|---|---|
| 0.10 Ω (R0 only) | −37 mV (−80) | −62 mV (−168) | −73 mV (−99) |
| 0.11 Ω (R0 + margin, the SOP value) | +5 mV (−39) | −21 mV (−127) | −41 mV (−67) |
| 0.13 Ω | +88 mV (+45) | +61 mV (−44) | +23 mV (−3) |
| 0.14 Ω | +129 mV (+86) | +102 mV (−3) | +55 mV (+29) |

A negative residual means the cell sagged more than the model predicted.

- At 0.11 Ω the model was about right at 35–45 % SOC but optimistic at the end of R4, by up to 127 mV.
- Even with the SOP's own guards (OCV taken at SOC − 2 %-points, minus 0.05 V, R0 + 0.01 Ω), the model
  predicted 3.099 V at the R4 minimum (4.112 A). The cell measured 3.032 V, so the guarded model was 67 mV
  optimistic [model vs measured].
- **Why 3.0 V was still never crossed**:
  1. The SOP limit is a power limit computed at the floor voltage: 4.997 A × 3.0 V = 15.0 W.
  2. The bench converts power to cell current at the nominal 3.65 V. The largest current actually requested
     was therefore 15.0 W / 3.65 V ≈ 4.11 A, not 4.997 A.
  3. At 4.11 A the cell reached 3.032 V. Extrapolated to 4.997 A with R ≈ 0.09–0.14 Ω, it would have been
     about 2.91–2.95 V, below the floor.
  4. In short, the floor held because of the 3.65 V conversion basis and the bench's own 3.0 V trip, **not
     because 0.11 Ω was accurate**.
- In R5 and R6 the requested current stayed below the SOP current (3.22 A against 3.87 A; 1.27 A against
  1.35 A), so the floor prediction itself was not reached. At the R6 minimum (3.384 V at 1.248 A), the guarded
  model (R0 0.13 + 0.01 Ω) predicted 3.364 V, so it was 20 mV conservative there.

### 6.3 Is 0.13 Ω physically justified?
- **Partly.** 0.13 Ω + 0.01 Ω margin = 0.14 Ω kept the residual at or above zero in R5 (≈ 3.2 A, SOC ≈ 28 %)
  and nearly so at the end of R4 (5th percentile −3 mV).
- However:
  - it is a bench-path value at low SOC after sustained discharge, not a cell R0;
  - the step data show about 0.085 Ω for short pulses, so 0.13 Ω is conservative at higher SOC and for
    short pulses;
  - it rests on one cell, one day, one temperature range (25–31 °C), one discharge history, and the
    unvalidated literature OCV curve.
- **Recommendation**: keep the default (0.10 Ω + 0.01 Ω) unchanged for now. Treat 0.13–0.14 Ω as a candidate
  "sustained-load bench-path resistance" and decide only after the measurements in Section 12 (P3, P4).

![SOP and propulsion fraction vs SOC](figures/lab_2026-11-30/fig4_sop_fraction_vs_soc.png)

**Effect of the resistance choice on the predicted SOP** [model, same formula as the bench]

| SOC | R0 0.10 (+0.01) | R0 0.13 (+0.01) | R0 0.142 (+0.01) |
|---|---|---|---|
| Limiting onset | 32 % | 49 % | 55 % |
| Fraction at 40 % | 1.000 | 0.911 | 0.839 |
| Fraction at 30 % | 0.993 | 0.795 | 0.732 |
| Fraction at 25 % | 0.934 | 0.734 | 0.676 |
| Fraction at 20 % | 0.844 | 0.663 | 0.611 |

The fraction is exactly linear in SOP power for this scaling: fraction = 0.066021 × P_W − 0.00137, with a
residual below 1e-15 over 17,189 limited samples.

---

## 7. Measurement agreement (CH1/CH2/CH3, BK8500)

![BK8500 readback vs CH1](figures/lab_2026-11-30/fig5_bk8500_vs_ch1.png)

| Check | Result [calculated from measured] |
|---|---|
| KCL: CH3 − (CH2 − CH1), RUNNING | Mean within ±2 mA, p95 ≤ 6 mA in all runs; up to 0.10 A only during fast transients (channel sampling skew) |
| Idle readings (DISARMED, no commanded current) | CH1 +8 mA, CH2 −6 mA, CH3 −16 mA, constant in every run. This is 1–2 LSB of the 8 mA channels |
| BK8500 vs CH1, e-load input OFF | BK8500 0.000 A, CH1 +8 mA (n = 1,635) → CH1 zero offset ≈ +8 mA |
| BK8500 vs CH1, under load | Only 11 pairs, all at ≈ 0.96 A: BK8500 − CH1 = −10 to −12 mA |
| BK8500 readback reliability | 1,742 polls, 0 errors, 0 invalid, 1 late command; max query 84 ms |
| BK8500 voltage vs CH3 | BK8500 reads 34–36 mV lower (different sense point and resolution: 10 mV vs 8 mV) |
| ESP32 vbus2 vs vbus3 | +16 to +24 mV, independent of load (sense-node offset) |

- Under-load readback is missing because the readback runs only in free time slots of the 20 Hz command loop.
  While driving there were almost none (`skipped_no_slot` up to 134,412).
- BK8500-vs-CH1 agreement is therefore shown at **0 A and ≈ 0.96 A only**. Gain and offset over the 0–5 A
  range are not validated.
- **The offsets matter for the OCV check**: `ocv_check` treats |I_cell| ≤ 10 mA as rest, but CH3 reads
  −16 mA with no commanded current, so an automatic rest qualification would always fail. Whether −16 mA is
  a sensor offset or a real small current (for example into the PSU output) cannot be decided from these
  logs alone.

---

## 8. FAULT_STALE investigation

![FAULT_STALE intervals](figures/lab_2026-11-30/fig6_fault_stale.png)

### 8.1 What happened

| # | Run, time | Trigger [measured] | Vehicle | Duration | Recovery |
|---|---|---|---|---|---|
| 1 | R3, 98.9 s | Telemetry gap 0.773 s; sender gap 0.773 s; sim time advanced 0.02 s, then a 41-sample catch-up burst | Standing (0.004 km/h) | 231.9 s | RESET POWER at 330.9 s → ACTIVE |
| (2) | R3, 171.5 s | Second gap 0.824 s, during fault 1 | Standing | — | — |
| 3 | R6, 94.3 s | Telemetry gap 1.421 s; sender gap 1.421 s; 74-sample catch-up | 30 km/h | 26.1 s, until operator STOP | none (run stopped) |
| — | R3, R4, R5, R6 ends | No gap. The bench entered SAFE_HOLD at STOP, Python stopped sending, and the native timeout fired exactly 0.50 s later | — | until exit | intended |

- **Unexpected latched time**: 258 s of 1,745 s of feedback-run telemetry (15 %). TORCS stalls longer than
  0.5 s: 3 in 1,745 s; none in R2, R4 or R5.

### 8.2 Root cause: confirmed vs hypothesis

**Confirmed from the logs**
- **The pause happened inside the TORCS process.**
  - The TORCS send timestamps (`sender_qpc_s`) show the same gap as the Python receive times, so TORCS did
    not send.
  - TORCS simulation time did not advance during the gap, then caught up 0.84–1.5 s of simulation in a few
    milliseconds (real-time pacing).
  - Python receive delay was at most 70 ms all day, and ESP32 sampling continued without loss (max host gap
    0.24 s) → network, Python and ESP32 are excluded.
- **The latch follows by design.**
  - Python sends a feedback packet only in reply to a telemetry packet, so a TORCS pause also stops the
    feedback.
  - On the first step after the pause, the native limiter sees its last packet older than 0.5 s and latches
    FAULT_STALE (`aps380_power_limit.h:78`).
  - The packets that follow are fresh but carry no reset, so the latch holds until RESET POWER.
- **The 0.25 s threshold played no part**: there was no FAULT_INVALID; packet age at receipt was < 1 ms.
  **The 0.5 s threshold did**: every stall (0.77–1.42 s) exceeded it.
- **RESET POWER restored propulsion** (R3, once). The 232 s duration was mostly the time before the operator
  noticed.
- **Battery measurements stayed valid during the faults.**
  - ESP32 state OK, no lost samples, KCL normal.
  - The bench demand went stale 0.5 s after the last telemetry and the request fell to 0 A, then resumed;
    this is the bench's own, independent protection working as intended.
  - While latched, cell current was about 0 A (R3), or regen only (R6, up to +0.41 A, because regen is not
    latched without the charge-side SOP).

**Not confirmed (hypotheses for the TORCS pause)**

| Hypothesis | Evidence so far |
|---|---|
| H1. A window or focus event (operator switching to the dashboard or another window) blocking the TORCS main loop | Both R3 stalls happened with the car standing, which fits operator interaction. Not recorded |
| H2. GPU, driver or rendering hitch | No TORCS log entries; frame times are not logged |
| H3. Windows scheduling or CPU contention (bench, dashboard, TORCS and the G29 on one laptop) | Python processing stayed below 50 ms, which argues against system-wide starvation, but it is a different process |
| H4. Blocking file I/O or input-device polling inside the TORCS loop | Not instrumented |

### 8.3 Reducing unnecessary faults without weakening protection (proposals only, nothing changed)
1. **Measure first.**
   - Add TORCS frame/step wall-clock gap logging, with the stall start, its duration and the foreground window.
   - Repeat a 20-minute drive with TORCS alone (no bench, mock feedback) to see whether the stalls are
     intrinsic to TORCS on this laptop.
2. **Operational.**
   - Keep the TORCS window focused and avoid Alt-Tab while driving.
   - Close other applications; use the high-performance power plan on AC power; disable overlays and recording.
3. **Faster recovery, same protection.** Keep the latch and the explicit reset, but make the latch obvious:
   an on-screen alarm, and RESET POWER on a G29 button. That would have cut the 232 s to a few seconds.
4. **Design option for review only.**
   - Tell "simulator paused" apart from "battery feedback lost". For example, if TORCS itself did not step
     during the gap, hold propulsion at zero until a fresh packet arrives, instead of latching.
   - Packets lost while TORCS keeps running must still latch, exactly as now.
   - This changes safety behaviour and needs a written review before any implementation. **Raising the
     0.5 s timeout is not recommended**: a 1.0 s timeout would still have latched on the 1.42 s stall and
     would weaken detection of a real loss.

---

## 9. Propulsion limiting and vehicle response

| Check | Result |
|---|---|
| SOP formula vs logged values | Voltage-constrained current, guarded OCV and power reproduce exactly from the logged SOC and parameters (residual 0) [calculated] |
| Limiting onset | R4: 32.17 % measured SOC; same formula predicted 32.2 %. This confirms that the implementation matches the model, **not** that the model matches the cell |
| Requested vs applied fraction (TORCS ACK) | \|difference\| < 5e-5 while ACTIVE |
| Motor power at full pedal above base speed vs fraction × 202 kW | Never exceeded (max ratio 1.000 in every run). R5 ≈ 155 kW at 0.77, R6 ≈ 61 kW at 0.30 |
| Torque below base speed | ≤ 404 Nm × fraction for all forward-rotation samples. Five samples (R5/R6) with the car rolling backwards in D reached up to 404 Nm with negative battery power; the fraction is intentionally not applied to negative shaft work (`aps380_ev.h:137-141`) |
| R4 limited range | Fraction 0.9876–1.0 (≈ 1 % torque derating), so the driver would hardly feel it. This matches the model at this SOC |
| Vehicle | R3 13.5 km, top speed 224 km/h, motor −60 to +202 kW. R2: G29 reverse D → R → D worked (reverse later moved to the left paddle) |

**ESP32 firmware warning (R5)**: `CH2_PSU_CURRENT_HIGH` SET at 1.052 A, CLEAR at 1.010 A [measured].
- This is the first firmware alarm seen on hardware.
- The PSU current knob is set by hand, so the setting drifted close to the warning level.
- R5 also has one corrupted raw-log line (serial noise, one sample); it was not parsed as data.

---

## 10. Temperature

| Run | RTD reading [measured, uncalibrated] |
|---|---|
| R1 | 24.6–24.9 °C |
| R2 | 24.6–26.0 °C |
| R3 | 25.6–30.8 °C (above 27 °C from 281 s) |
| R4 | 28.1–31.5 °C |
| R5 | 27.9–28.6 °C |
| R6 | 27.8–28.9 °C |

- Reference at the start: thermal camera 25.8–26.0 °C on the cell; room 23.9 °C. The RTD read about 1 °C
  lower than the camera; camera emissivity was not set.
- Resolution 0.07–0.08 °C; no RTD fault flags.
- The probe sits on the positive-terminal side, so it also sees contact heating. It is not a cell-core or
  surface-centre temperature.
- **SOP impact**: the SOP used a fixed 25 °C. The cell exceeded the SOP parameter range (23–27 °C) for 72 % of
  R3 and all of R4–R6, without any effect on the SOP. This is acceptable only because the temperature SOP is
  not in use. It is a reason to keep the temperature SOP mock-only until the sensor is calibrated.

---

## 11. Resting-OCV check of the final SOC (procedure, not yet measured)

**Expected value [model]**: final CC-SOC 27.23 % → literature OCV **3.606 V**.

**Short-rest voltages from today**: the last idle voltage before R4, R5 and R6 (rest of only 4–10 min) was 41,
64 and 66 mV below the model at the carried SOC (for example 3.544 V vs 3.610 V before R6). These rests were
much too short to judge SOC; the gap is an example of the size of error the procedure below must resolve.

**Procedure**
1. **Make the cell idle.** No current in either direction: e-load input OFF, PSU current knob at 0, bench in
   DISARMED or OFF.
2. **Record the time the load stopped and the temperature.** The literature OCV curve is defined at 25 °C after
   3,600 s of rest.
3. **Measure the voltage at the cell tabs** with a calibrated 4½–5½-digit DMM, not only with ESP32 CH3.
   - CH3 has 8 mV steps (≈ 1 %-point of SOC at 27 %) and includes lead and PCB drops.
   - Also record CH3 and the BK8500 voltage at the same moment, to calibrate those against the DMM.
4. **Log the relaxation curve**, not one value: readings at 1, 5, 10, 20, 30, 45 and 60 min, then until the change is below
   about 1 mV per 10 min.
   - Relaxation after discharge raises the voltage for tens of minutes. A reading after 5 minutes is
     typically still tens of mV low.
5. **Convert the final voltage to SOC** with the same OCV curve; compare with 27.23 %.
   - Sensitivity: 8.3 mV per %-point near 27 %, so ±5 mV of uncertainty means about ±0.6 %-points.
6. **Record the current reading during rest.** CH3 shows −16 mA with no commanded current. If the real
   current is near zero, this is an offset that would bias the CC-SOC by about −0.46 %-points per hour;
   if real, it slowly discharges the cell.
7. **Interpret with care.** One OCV point checks consistency at one SOC.
   - It cannot separate an initial-SOC error, a capacity error, an offset error and an OCV-curve error, which
     all move the comparison the same way.
   - The literature curve itself is not validated on this cell and has no hysteresis model.
   - Two or more rested points at clearly different SOCs (for example before and after a known Ah
     throughput) are needed to separate capacity from offset.

---

## 12. Conclusions and next steps

**Demonstrated on hardware today**
- The closed loop works end to end on the real cell: TORCS → current demand → e-load → measured cell →
  Coulomb-counted SOC → TORCS battery state and propulsion limit.
- SOC is consistent across live, replayed and carried-over values and across four consecutive runs.
- The SOP implementation behaves exactly as designed. The limit started at the predicted SOC, TORCS applied
  the requested fraction, and full pedal could not bypass it.
- Bench protections behaved correctly: the demand-stale fallback, the latch on lost feedback, clean stop
  sequences and the first firmware warning.

**Not demonstrated / open**
- The SOP parameters, the OCV curve and the absolute SOC are not physically validated.
- The default SOP was optimistic at the low-SOC, sustained-load end of R4. The floor held because of the
  power-to-current basis and the bench trip.
- TORCS pauses longer than 0.5 s latch propulsion; 3 occurred in 29 minutes of feedback driving.
- BK8500 readback under dynamic load: no data yet.
- Temperature: uncalibrated, terminal-mounted, outside the SOP's stated range.

### Prioritised plan for the next session
No new hardware commands, setpoints or safety-limit changes are proposed. Every step uses the existing
procedure in the lab guide.

**P1. Resting OCV before any charging** (highest priority; the cell is now at about 27 %)
- *Objective*: check the final CC-SOC against an independent estimate.
- *Measure*: as in Section 11, with a DMM at the tabs.
- *Graphs*: voltage relaxation vs time (log time axis); OCV-implied SOC vs CC-SOC.
- *Success*: a relaxation curve that flattens (< 1 mV/10 min) and a documented difference with its
  uncertainty.
- *Assumptions to validate*: literature OCV curve; 25 °C reference; zero current during rest.

**P2. Current zero offset and gain**
- *Objective*: separate sensor offset from real current; quantify the −8 mA steady bias.
- *Measure*:
  - CH1/CH2/CH3 with the e-load input OFF and the PSU at 0;
  - a calibrated DMM or clamp in series, or the BK8500 as reference, at several fixed currents within the
    existing 5 A stage;
  - BK8500 readback at those plateaus (the readback gets slots during steady holds).
- *Graphs*: reading vs reference per channel (gain and offset fit); residual vs current.
- *Success*: offsets and gains known to ±2 mA / ±0.5 %; the KCL residual explained.
- *Assumptions to validate*: zero idle current; BK8500 accuracy.

**P3. SOP at higher SOC** (after charging per the guide, starting at about 60–80 %)
- *Objective*: test the SOP and voltage prediction where the default and the 0.13 Ω candidate differ most
  (model onset 32 % vs 49 %).
- *Measure*: the same TORCS feedback runs from high SOC down through 50–30 %; keep the default parameters for
  the main run.
- *Graphs*: Figure 4 and Figure 3 style; model residual vs SOC and vs discharge time.
- *Success*: residual statistics per SOC band; onset at the predicted SOC for whichever parameter set is used.
- *Assumptions to validate*: OCV curve at 50–80 %; R independent of SOC.

**P4. Resistance comparison**
- *Objective*: separate cell R0, polarisation and wiring.
- *Measure*:
  - step responses at several SOCs, using current changes the driving already produces;
  - DMM voltage at the cell tabs vs CH3 during a steady current (lead/contact drop);
  - rest after a sustained discharge (polarisation time constant).
- *Graphs*: R_step and R_sustained vs SOC; tab-vs-PCB voltage drop vs current.
- *Success*: a documented R0 (cell) and an effective bench-path R with a stated time scale, before any change
  to `rint_sop_bench.json`.
- *Assumptions to validate*: Rint adequacy for 10–60 s loads.

**P5. FAULT_STALE investigation**
- *Objective*: find what pauses TORCS.
- *Measure*:
  - a TORCS-only 20-minute drive with telemetry gap logging;
  - the same with the dashboard open and the operator switching windows (controlled);
  - note the foreground window at each stall.
- *Graphs*: Figure 6 style timeline with annotated events; stall-duration histogram.
- *Success*: stalls reproduced or excluded under each condition; a proposal on the design option in 8.3,
  item 4, for written review.
- *Assumptions to validate*: stalls are not caused by the bench software.

**P6. Temperature calibration**
- *Objective*: make the RTD usable as a reference.
- *Measure*: RTD vs a calibrated contact thermometer at room temperature and after a warm run; record probe
  position; compare the terminal side and the cell body.
- *Graphs*: RTD vs reference; temperature vs time with current.
- *Success*: offset known to ±0.5 °C; location effect documented.
- *Assumptions to validate*: 2-wire lead resistance; thermal contact.

**Decisions needed from the team**
1. Whether to adopt a sustained-load bench-path resistance (≈ 0.13–0.14 Ω) for the default SOP after P3–P4,
   or keep 0.10 Ω for short-pulse behaviour.
2. Whether to review the design option for TORCS pauses (8.3, item 4) and the G29 RESET POWER button.
3. Whether the SOP should convert power to current at the measured terminal voltage instead of the nominal
   3.65 V (a scaling-semantics change, to be reviewed before any implementation).
4. Committing the flashed ESP32 bench firmware to the repository, so that the hardware state is reproducible.

---

*Analysis: read-only scripts over the raw logs (no raw data modified). Plotted values are measured or
calculated as labelled. Model curves use the bench's own SOP formula and are not physical validation.*
