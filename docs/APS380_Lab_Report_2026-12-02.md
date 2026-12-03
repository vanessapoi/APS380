# APS380 Lab Report: 6A / 10A Driving Session (2026-12-02)

**Scope.** Four TORCS + Logitech G29 driving runs on the physical battery bench, with one EVE INR18650/35V cell,
alternating the 6A and 10A current profiles from 58 % to 15 % SOC. This report gives the key results of the
SOC → SOP → vehicle power chain as five figures, and records what the session does and does not show.

**How to read the numbers.** As in the 2026-11-30 report:
- **[measured]**: read from the instruments (ESP32, BK8500) or from TORCS telemetry.
- **[calculated]**: derived from measured values (Coulomb count, error statistics, lap estimates).
- **[model]**: output of an assumed model (OCV curve, Rint SOP, propulsion mapping).
- **[assumption]**: a parameter that has not been validated on this cell.

Software tests and agreement between calculations show that the software is consistent. They do **not** show
that the bench is physically or electrically safe.

---

## 1. Objectives and setup

**Objectives**
1. Run the 6A and 10A profiles on hardware with ESP32 firmware v2 (selectable profiles).
2. Drive across a wide SOC range and see how SOC-dependent SOP limits vehicle performance.
3. Collect data for the key figures: acceleration, motor power/torque, lap time, SOP limit and current tracking
   versus SOC.

**Setup**

| Item | Configuration |
|---|---|
| Cell | EVE INR18650/35V, capacity assumed 3.5 Ah [assumption] |
| Instruments | ESP32 (COM7, 115200 baud), BK8500 e-load (COM13, 38400 baud only), PSU hand-set to 1 A CC / 4.18 V |
| ESP32 firmware | `firmware/esp32_bench/APS380FW_bench_v2` flashed and verified on the board: `PROFILE 6A` and `PROFILE 10A` replies confirmed |
| Software | Branch `feature/unified-soc` at `58b48e3`, plus `TEN_AMP_HARDWARE_ENABLED = True` (committed with this report). Each 10A run still needs `--confirm-10A-hardware` and the ESP32 `PROFILE 10A` handshake before ARM |
| Scaling | 6A: `--power-ratio 0.39`; 10A: `--power-ratio 0.65`; regeneration 0.27 for both. Nominal-voltage basis (3.65 V) |
| SOP | Profile Rint files (`rint_sop_bench_6a.json`, `rint_sop_bench_10a.json`) plus the measured-voltage guard (target 3.05 V). Temperature SOP in shadow mode (logged only) |
| Track | TORCS e-speedway, 6-lap practice sessions; centre-line length 4,103.8 m (from `tracks/oval/e-speedway.xml`) |

**Charging before the runs.** Rested OCV before charging was 3.54 V [measured, DMM]. The cell was charged with the
PSU only, at about +1.19 A for about 53 min: 1,073 mAh [measured, ESP32 counter]. The start SOC was asserted as
58 % (`--initial-soc 0.58`): the 2026-11-30 final SOC of 27.23 % plus 1,073 mAh [calculated].

Raw data: `.local/battery-bench/20261202_*` (not committed). Copies with checksums (`MANIFEST.sha256`) are kept in
`artifacts/2026-12-02_lab/`, outside the repository.

---

## 2. The four runs

The runs were chained with `--continue-from`, so each run starts from the previous run's final SOC.

| Run | ID | Profile | SOC [calculated] | Propulsion (median, ACTIVE) | SOP allowed current | Limited by | Notes |
|---|---|---|---|---|---|---|---|
| 1 | 140036 | 6A | 58.0 → 47.8 % | 100 % (min 94 %) | 6.5 A (profile ceiling) | none | max 223 km/h, cell −6.0 A, min 3.30 V |
| 2 | 141411 | 10A | 47.8 → 32.6 % | 62 → 43 % | 6.2 → 4.3 A | Rint model, then the voltage guard below about 44 % | 34 s FAULT_STALE at race start (cleared with RESET POWER); cell max −6.48 A; min 3.048 V |
| 3 | 143010 | 6A | 32.6 → 21.3 % | 74 → 44 % | 4.5 → 2.6 A | voltage guard | min 3.048 V |
| 4 | 144226 | 10A | 21.2 → 14.8 % | about 25 → 4 % | 3.9 → 0.4 A | voltage guard | min 3.048 V |

- All runs ended cleanly, with the final SOC written and no SAFE_HOLD.
- The 10A profile never drew 10 A from the cell: the maximum was 6.48 A [measured], at 47 % SOC.

---

## 3. Key results

Figures and the script that makes them are in `docs/figures/lab_2026-12-02/`
(`python make_figures.py <artifacts/2026-12-02_lab> <out_dir>`). The CSV tables behind each figure are in the same folder.
Blue circles show 6A runs and orange squares show 10A runs. Every point comes from one drive (n = 1).

### 3.1 Acceleration time vs SOC

![Acceleration vs SOC](figures/lab_2026-12-02/fig1_acceleration_vs_soc.png)

| Launch | Profile | SOC | Propulsion fraction | 0–100 km/h [measured] |
|---|---|---|---|---|
| Run 1 | 6A | 58.0 % | 1.00 | 5.98 s |
| Run 3 | 6A | 32.5 % | 0.81 | 6.64 s |
| Run 4 | 10A | 21.2 % | 0.35 | 18.46 s |

Acceleration slows as SOC falls. Run 2 is excluded because it started in FAULT_STALE. With one launch per point,
and with both profiles in one curve, this figure shows the trend only, not a 6A vs 10A comparison.

### 3.2 Maximum motor power and torque vs SOC

![Power and torque vs SOC](figures/lab_2026-12-02/fig2_max_power_torque_vs_soc.png)

- **Power.** The figure plots the 98th-percentile motor power at full pedal, above 54 km/h, per 2 % SOC bin.
  Delivered power equals SOP-allowed power in every bin, for example 178.1 / 178.3 kW (6A, 33 %),
  130.6 / 130.7 kW (10A, 47 %) and 16.0 kW (10A, 15 %) [measured / model]. Full pedal could not exceed the limit.
- **Torque.** Peak torque can only be reached below base speed, so the figure uses only full-pedal launches below
  60 km/h, moving forward, with no brake. Results: 404 Nm at 58 %, 262 Nm at 48 %, 357 Nm at 33 % and 155 Nm at 21 %
  (allowed 154 Nm) [measured].
- There is no 6A data between 33 and 48 % SOC, because the 10A profile was driven over that range.

### 3.3 Lap time vs SOC

![Lap time vs SOC](figures/lab_2026-12-02/fig3_lap_time_vs_soc.png)

TORCS lap times were not logged. Each lap is therefore estimated by integrating speed and dividing by the
4,103.8 m track length [calculated]. The first lap of each run and laps with stops or faults are excluded.

| Run | Profile | SOC | Flat-out lap times |
|---|---|---|---|
| 2 | 10A | 42 → 34 % | 68.5 → 72.9 s |
| 3 | 6A | 29 → 22 % | 67.3 → 73.1 s |
| 4 | 10A | 19 → 15 % | 95.0 → 133.9 s |

Run 1 laps (84 / 77 / 77 s) were driven at part throttle (full-pedal share 0 %). They are shown hollow and are not
comparable.

### 3.4 SOP power limit vs SOC

![SOP limit vs SOC](figures/lab_2026-12-02/fig4_sop_limit_vs_soc.png)

- **Right panel (battery side).** The SOP cell discharge current limit falls from 6.5 A (the 6A profile ceiling,
  58–48 %) to about 0.5 A at 15 % [model + measured guard].
- **Left panel (vehicle side).** The same current maps to less motor power with 10A: 1 A is worth about 34 kW with
  6A (r = 0.39) and about 20 kW with 10A (r = 0.65). Near 33 % SOC, 6A allowed 178 kW and 10A allowed 86 kW.
- **Thin downward spikes** are short voltage dips during launches, where the guard lowers the limit for a moment.
- **Steps at 33 % and 21 %** are at run boundaries. The cell voltage recovered while resting between runs, so the
  guard allowed more current at the start of the next run. The limit formula is the same for both profiles. Its
  value depends on the measured voltage, and therefore on the recent load.
- At about the same SOC, the cell delivered about the same current in both profiles. For example, ~4.4 A gave 43 %
  propulsion with 10A and 74 % with 6A. The cell limit is a current, not a percentage.

### 3.5 Requested vs measured battery current

![Current tracking](figures/lab_2026-12-02/fig5_requested_vs_measured_current.png)

| Run | Profile | RMSE [calculated] | MAE [calculated] |
|---|---|---|---|
| 1 | 6A | 305 mA | 52 mA |
| 2 | 10A | 256 mA | 31 mA |
| 3 | 6A | 61 mA | 23 mA |
| 4 | 10A | 20 mA | 13 mA |

RMSE is largest in the high-SOC runs, where requests are larger and change faster (launches and regeneration). At
low SOC, SOP keeps the requests small. The error is therefore not directly comparable between runs.

---

## 4. Protection behaviour observed (software level)

- The measured-voltage guard held the cell at the 3.05 V target. The minimum in runs 2–4 was 3.048 V [measured], and
  the 3.0 V bench under-voltage trip was never reached.
- The 10A profile was limited by SOP throughout. It did not exceed 6.48 A.
- One FAULT_STALE at the start of run 2 (34 s) latched propulsion as designed and was cleared with RESET POWER.
- These observations show that the software limits acted as intended. They are not a test of the electrical
  protection, which other team members are verifying.

---

## 5. SOC accuracy check

- **Before charging:** the rested OCV of 3.54 V corresponds to 19.9 % on the candidate OCV curve [model]. Adding the
  1,073 mAh charge gives 50.6 %, against the asserted 57.9 % [calculated]. The difference is 7.3 %-points, within
  the proposal's 10 % SOC accuracy target. This is one point, and it depends on the uncalibrated OCV curve.
- **After run 4:** the cell read 3.160 V 1.6 min after the run, and was still rising. The ESP32 was disconnected
  before a rested reading, so the final SOC is not checked. A rested OCV at the tabs is needed at the next session.

---

## 6. Limitations

- One session and one drive per point. Each SOC range was driven with only one profile, so 6A and 10A cannot be
  compared at the same SOC.
- No data above 58 % SOC.
- Lap times are distance-based estimates, not timed laps.
- Below about 44 % SOC, the voltage guard limited more than the Rint model predicted (for example 2.6 A at about
  22 % against a model value of about 4.3 A). The guard covers this, so the cell stayed at 3.05 V. This is recorded
  as a known model limitation; the nominal-voltage scaling and the SOP implementation are unchanged.
- The cell was left near empty (about 7–15 % SOC) and must be recharged before the next session.

---

## 7. Conclusions

**Shown in this session**
- The SOC → SOP → vehicle power chain works on the real cell for both the 6A and 10A profiles. As SOC fell, the
  allowed power fell, and delivered motor power followed the allowed value.
- The driver sees the effect: 0–100 km/h went from 5.98 s to 18.46 s, and flat-out laps slowed as SOC fell.
- Firmware v2 profile selection and the 6A / 10A hardware gates (operator confirmation + ESP32 handshake) worked on
  the real board.

**Open**
- Repeated launches and laps with the same profile at several SOC levels, for a like-for-like comparison.
- A rested-OCV check of the final SOC.
- Logged lap times from TORCS instead of distance-based estimates.
