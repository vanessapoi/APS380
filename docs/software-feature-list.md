# APS380 Software Feature List

Status of the software features for the final report, as of 2026-11-29. It is based on the code in
this repository, its automated tests and the recorded bench runs of 2026-11-25 (`.local/`, not
committed). Hardware, firmware, PCB and independent protection belong to other team members and
are listed only where the software depends on them.

## Status labels

| Label | Meaning |
|---|---|
| **Implemented** | The code exists in this repository and runs. |
| **Mock Tested** | Covered by automated tests or mock/offline runs without hardware (unit tests, `MockBench`, synthetic or replayed logs). |
| **Hardware Tested** | Exercised on the real bench (ESP32 + BK8500 + PSU + one 18650 cell, TORCS driven by a G29), with recorded logs. This means "ran correctly on hardware"; it does **not** mean the accuracy of a model or a sensor was validated. |
| **Experimental** | Works, but rests on unvalidated parameters or assumptions, or only part of it was exercised on hardware. |
| **Missing** | Not implemented. |

A feature can carry several labels (for example Implemented + Mock Tested + Hardware Tested). A
feature that has never run on hardware is never labelled Hardware Tested, even if it is fully
tested in mock.

Automated test suites (all passing on 2026-11-29): `aps380_torcs_starter` 299, `bench/battery`
154, `bench/bk8500` 110, `bench/esp32` 41. Native C++ tests live in `scripts/tests/` and were not
re-run in this period.

## Summary

| # | Feature | Status | Mock | Hardware |
|---|---|---|---|---|
| 1 | Reduced-order EV powertrain in TORCS | Implemented, Experimental | Yes | Used in HIL runs |
| 2 | Lift-off regenerative braking | Implemented | Yes | Yes (11/25) |
| 3 | Brake-pedal regenerative braking (blended, profile v3) | Implemented | Yes | No (simulation and mock only) |
| 4 | Reverse gear (D/R) | Implemented | Yes | No (simulation and keyboard mock only) |
| 5 | TORCS live telemetry (UDP 50 Hz) and report | Implemented | Yes | Yes (11/25) |
| 6 | Driver inputs (G29, keyboard, AI) | Implemented | Yes | G29 yes (11/25) |
| 7 | TORCS HUD overlay (compact) | Implemented | Yes | Old HUD shown in 11/25 runs; compact HUD mock only |
| 8 | Vehicle power to cell current scaling and demand gain | Implemented | Yes | Yes (11/25, gain 4.5) |
| 9 | Battery bench state machine and software safety checks | Implemented | Yes | Partly |
| 10 | Bench manual mode (`SET`) | Implemented | Yes | Yes |
| 11 | Bench TORCS current tracking (20 Hz e-load commands) | Implemented | Yes | Yes |
| 12 | E-load I/O retry and comm-error stop | Implemented | Yes | No |
| 13 | Live `control.jsonl` and extended `config.json` | Implemented | Yes | No |
| 14 | ESP32 serial monitor and `raw.log` | Implemented | Yes | Yes |
| 15 | ESP32 live plot (`esp32_plot.py`) | Implemented | Yes | Yes |
| 16 | Cell temperature measurement | **Missing** (RTD disabled) | – | – |
| 17 | Coulomb-counting cell SOC (measured current) | Implemented, Experimental | Yes | Yes (11/25) |
| 18 | Initial-SOC labelling | Implemented | Yes | No |
| 19 | `OCV CHECK` (CC-SOC vs OCV-SOC, record only) | Implemented | Yes | No |
| 20 | Run-to-run SOC continuity (`SOC_FINAL`, `--continue-from`) | Implemented | Yes | No |
| 21 | Rint discharge SOP | Implemented, Experimental | Yes | Yes (11/25) |
| 22 | SOP to TORCS propulsion limit | Implemented, Experimental | Yes | Onset only |
| 23 | Charge SOP / high-SOC regeneration limit | **Missing** | – | – |
| 24 | Temperature-dependent SOP | **Missing** | – | – |
| 25 | Offline run analysis (`analyze_bench_run.py`) | Implemented | Yes | On 11/25 logs |
| 26 | Live data layer for the dashboard (`bench_live.py`) | Implemented | Yes | 11/25 replay only |
| 27 | Main Battery Dashboard (GUI page 1, `bench_dashboard.py`) | Implemented | Yes | No (11/25 replay only) |
| 28 | Math/Validation GUI (GUI page 2, `bench_validation.py`) | Implemented | Yes | No (11/25 logs only) |
| 28a | Three-page dashboard (`bench_dashboard3.py`, `--layout 3page`) and run replay (`replay_run.py`) | Implemented | Yes | No (11/25 replay and mock bench only) |
| 28b | Unified battery SOC (cell SOC is the TORCS battery state) and one pack-to-cell scaling (`--unified-soc`, `--power-ratio`) | Implemented, opt-in | Yes | No (TORCS AI + mock bench only) |
| 29 | Existing Tk dashboard `LiveDisplay` (BK8500/mock path) | Implemented | Yes | No (not connected to the ESP32 bench) |
| 30 | BK8500 driver and BK8500-only live path | Implemented | Yes | Driver: replay tests only |
| 31 | BK8500 / PSU readback logging in the battery bench | **Missing** | – | – |
| 32 | Automatic OCV-based SOC correction | Not implemented by design | – | – |

## Details

### Vehicle simulation (TORCS)

**1. Reduced-order EV powertrain**
- **Purpose:** an electric motor, battery and regeneration model replaces the combustion engine in
  TORCS, so vehicle power can be mapped to cell current.
- **Files:** `external/torcs-1.3.10/src/modules/simu/simuv2/aps380_ev.h`, `simu.cpp`;
  `scripts/configure_tesla.py`; `docs/tesla-experiment.md`.
- **Status:** Implemented, Experimental.
- **Tests:** `scripts/tests/ev_kernel_test.cpp`; `aps380_torcs_starter/validate_ev_drive.py`. It ran in
  every 2026-11-25 run.
- **Limitations:**
  - Reduced-order model, not calibrated to a real vehicle.
  - **Top speed:** since 2026-11-29 propulsion tapers linearly over the last 1 m/s below
    `maxSpeed` (`max speed taper mps`), so the 0 ↔ 202 kW switching of the 2026-11-25 runs no
    longer occurs. In a kernel simulation the car settles at about 222.7 km/h instead of
    chattering at 225 km/h.
  - **Evidence:** the taper is checked by C++ unit tests and by TORCS AI runs with a 10 m/s test
    limit. It has not yet been used in a hardware bench run, and no G29 run has reached top
    speed with it.
- **Remaining:** a bench run at top speed with the taper.

**2. Lift-off regenerative braking**
- **Purpose:** negative motor torque when the accelerator is released.
- **Files:** `aps380_ev.h` (regeneration branch).
- **Status:** Implemented.
- **Tests:** `ev_kernel_test.cpp`.
- **Hardware:** on 2026-11-25 regeneration reached the cell as charge requests up to about +0.96 A.
- **Limitations:**
  - 100 Nm / 60 kW, fading below 2 m/s.
  - On the bench, charging saturates near +1 A (PSU 1 A, `charge_max_A` 1 A).
  - Not limited at high SOC (see 23).
- **Remaining:** none for lift-off regeneration.

**3. Brake-pedal regenerative braking (blended)**
- **Purpose:** extra regeneration from the brake pedal that replaces part of the rear friction
  brake. Total braking stays the same.
- **Files:**
  - `aps380_ev.h`: kernel, request and compensation helpers.
  - `engine.cpp`: XML keys. `simu.cpp`: rear pressure compensation. `brake.cpp`: shared
    repartition.
  - `profiles/tesla_model3_rwd.json` (v3); `tesla_model3_rwd_v2.json` is the unchanged v2.
  - `configure_tesla.py`, `run_ev.py` (configuration audit), `run_tesla_ai.py` (blending gates).
- **Status:** Implemented (details in `docs/tesla-experiment.md`).
  - Lift-off regeneration is unchanged.
  - Absent key = disabled = the v2 behaviour.
- **Tests:**
  - `ev_kernel_test.cpp`: 66 brake-regeneration checks against a copy of the previous kernel.
  - `test_brake_blending.py`: 10 tests.
- **Verified (simulation and mock only):**
  - TORCS AI A/B v2 vs v3: same stop time and distance within 9 mm.
  - High-SOC runs: SOC 0.95 gives about half the extra regeneration; SOC 0.99 is identical
    to v2.
  - Keyboard mock stop from 17 km/h: same stop time and distance. ABS did not act; it works only
    above 10 m/s.
  - TORCS straight-line brake tests from 50 and 100 km/h, v2 vs v3 (test-only driver):
    - stop distance within 0.08 %;
    - with a test brake pressure that locks wheels, ABS activity, slip and stopping distance
      were identical.
  - The stock brake system cannot lock a wheel, so ABS does not intervene.
  - `validate_vehicle_power.py` PASS.
  - Mock bench replay: no charge request above +1 A.
- **Hardware:** not tested on the battery bench.
- **Limitations:**
  - Braking on a curve and G29 driving not yet tested.
  - No extra regeneration above about 80 km/h, because lift-off already uses the shared 60 kW.
  - The SOC taper uses the vehicle-model pack SOC, not the measured cell SOC.
  - The telemetry CSV has no separate brake-regeneration column. Brake-pedal regeneration is the
    negative motor torque while `brake > 0.05`.
- **Remaining:** a G29 drive and a hardware bench run.

**4. Reverse gear (D/R)**
- **Purpose:** drive/reverse selection and low-speed reversing.
  - Change only nearly stopped (< 0.5 m/s) with the brake pressed.
  - 15 km/h reverse limit with the shared 1 m/s taper.
  - 25 % reverse torque.
  - Friction-only braking in reverse.
- **Files:** `aps380_ev.h` (`selectEvGear`, reverse limits), `simu.cpp`, `engine.cpp`;
  `configure_keyboard.py` (keys).
- **Status:** Implemented. Details are in `docs/tesla-experiment.md`.
- **Input:**
  - Keyboard profile: `r` = reverse, `d` = drive (with the brake held); neutral unassigned.
  - G29: not mapped yet. In the saved G29 profile the driver section sets `reverse gear` to
    `-`, which binds the `-` key, not a wheel button. See the G29 checklist in
    `docs/keyboard-driving.md`.
- **Tests:**
  - `ev_kernel_test.cpp`: 30 reverse checks.
  - `test_keyboard_profile.py`.
  - TORCS:
    - AI course byte-identical to before;
    - scripted scenario stop → R → reverse at 14.75 km/h → stop → D → forward;
    - high-speed and no-brake requests rejected;
    - reverse with a 0.5 propulsion fraction;
    - keyboard mock drive with `r`/`d`.
- **Limitations:**
  - No gear field in the telemetry (the GUI shows gear NOT AVAILABLE). Reverse can be inferred
    while moving: motor speed > 0 with longitudinal speed < 0.
  - 15 km/h is a propulsion limit, not a speed hold: on a downhill slope gravity can carry the car
    above 15 km/h in reverse (no automatic brake; the forward top-speed limit behaves the same).
  - TORCS race rules may flag reversing on track (a STOP&GO penalty message was seen in
    Practice).
  - The HUD labels positive motor power as DRIVE in either direction.
- **Remaining:** G29 button mapping and a hardware run.

**5. TORCS live telemetry and report**
- **Purpose:** native UDP telemetry at 50 Hz to Python (`LiveReceiver`). It is logged to
  `telemetry/received.jsonl`, flushed per sample, with reports at shutdown.
- **Files:** `aps380_torcs_starter/torcs_live.py`; native publisher (`scripts/tests/live_publisher_test.cpp`).
- **Status:** Implemented.
- **Tests:** `test_torcs_live.py`, including the `live_profile.csv` fix.
- **Hardware:** all 2026-11-25 TORCS runs.
- **Limitations:** the report is written at shutdown. Runs before the CSV fix have truncated
  `live_profile.csv`; `received.jsonl` is complete.
- **Remaining:** none.

**6. Driver inputs**
- **Purpose:** drive TORCS with a Logitech G29, the keyboard or the TORCS AI.
- **Files:** `bench/bk8500/live_torcs.py` (launch profiles); `docs/g29-recording.md`, `docs/keyboard-driving.md`.
- **Status:** Implemented.
- **Tests:** keyboard tests (`scripts/tests/keyboard_*`), AI smoke runs.
- **Hardware:** G29 in all 2026-11-25 bench runs.
- **Limitations:** none known for the project scope.
- **Remaining:** none.

**7. TORCS HUD overlay**
- **Purpose:** compact in-game box with driving essentials only:
  - the link state;
  - speed, and motor power labelled DRIVE / REGEN / COAST;
  - accelerator and brake pedal positions;
  - a pointer to the host dashboard.

  Battery and bench details are on the dashboard Pages 1 and 2 (items 26–28).
- **Files:** `external/.../ssggraph/grboard.cpp`, `aps380_hud.h`; `aps380_torcs_starter/driver_feedback.py`.
- **Status:** Implemented. Simplified on 2026-11-29: the box has at most 4 lines and sits at the top
  centre, clear of the TORCS track map.
- **Removed from the HUD:**
  - the static texts "Visual feedback only; no power derating." and "Physical cell V / I / T: NOT
    CONNECTED";
  - the prototype cell request, bounds, "Limit use" and limit alerts (pre-gain, −2/+1 A; not the
    bench values);
  - pack, energy, stream-statistics and damage lines.
- **Unchanged:** the `APS380HUD2` packet and the Python encoder. The packet still carries the
  removed fields for compatibility; the render acknowledgement reports alarm level 0.
- **Stale data:** values are shown only while LIVE; otherwise "No live data; values hidden."
- **Tests:** `scripts/tests/hud_feedback_test.cpp` (46 checks: parser and overlay text),
  driver-feedback tests.
- **Verified:** a mock keyboard drive in graphical TORCS (no bench hardware) with screenshots:
  - LIVE with DRIVE and REGEN;
  - STALE after the receiver stopped;
  - no overlap with the TORCS track map or race messages.
- **Limitations:**
  - The HUD shows no propulsion-limiter state (for example FAULT_STALE). The driver must look at
    the dashboard (Page 1 PROPULSION / TORCS LIMITER).
  - Not yet seen with the hardware bench or the G29 setup.

### Power scaling and bench control

**8. Vehicle power to cell current, demand gain**
- **Purpose:** map pack power to a signed cell current (charging positive). The bench multiplies
  it by `--demand-gain` and clamps it to the stage limits.
- **Files:** `aps380_torcs_starter/cell_scaling.py`, `torcs_live.py`; `bench/battery/battery_bench.py`
  (`start_torcs`, `current_request`, `eload_target`).
- **Status:** Implemented.
- **Tests:** starter tests; `test_battery_bench.py`.
- **Hardware:** 2026-11-25 with gain 4.5; the offline check found a gain ratio of 4.500.
- **Limitations:**
  - The e-load saturates when a charge request exceeds the PSU current (up to 17 % of RUNNING time
    in the 15:03 run).
  - The e-load slews at 5 A/s.
- **Remaining:** none.

**9. Bench state machine and software safety checks**
- **Purpose:** the bench moves through DISARMED → STARTING → RUNNING → SAFE_HOLD → OFF. It checks
  voltage window, charge/discharge current, PSU current, KCL residual, ESP32 stale data and CRIT state.
- **Files:** `bench/battery/battery_bench.py`.
- **Status:** Implemented.
- **Tests:** `test_battery_bench.py`.
- **Hardware:**
  - Stop sequence and `SAFE_HOLD` → `OFF` on every 2026-11-25 run.
  - `ESP32_STALE` (15:03 run) and `CELL_UNDERVOLTAGE` (15:33 run) were triggered.
- **Limitations:**
  - KCL, over-current and PSU faults were not triggered on hardware.
  - Software checks are not physical protection.
  - If the ESP32 link is lost, the e-load keeps its last setpoint (hardware side, to be confirmed
    with the owner).
- **Remaining:** none in software; the hardware protection is owned by the hardware team.

**10. Bench manual mode** (`SET <A>`)
- **Status:** Implemented.
- **Tests:** `test_battery_bench.py`.
- **Hardware:** Hardware Tested (2026-11-25 14:17, ±0.25 A tracked in 0.1–0.2 s).

**11. Bench TORCS current tracking**
- **Purpose:** e-load commands at 20 Hz follow the gain-applied TORCS demand.
- **Status:** Implemented.
- **Tests:** mock tests.
- **Hardware:** Hardware Tested (six runs on 2026-11-25, up to ~19 min). Offline analysis:
  - Steady-state error: MAE 4–9 mA.
  - Lag: about 0.20–0.25 s.
  - Whole-run RMSE: 0.27–0.91 A.
- **Limitations:** large transient errors at request steps, caused by the 5 A/s slew and the
  top-speed toggling (see 1).
- **Remaining:** none required.

**12. E-load I/O retry and `ELOAD_COMM_ERROR` → `SAFE_HOLD`**
- **Status:** Implemented. Added after a real `ProtocolError` on 2026-11-25.
- **Tests:** Mock Tested (unit tests).
- **Hardware:** not triggered on hardware since.

**13. Live `control.jsonl` and extended `config.json`**
- **Contents:**
  - events are appended and flushed live;
  - `config.json` holds the gain, feedback settings, SOC init, SOP parameters, OCV-check policy
    and start time;
  - shutdown and report errors are logged.
- **Status:** Implemented.
- **Tests:** Mock Tested.
- **Hardware:** not yet used on hardware (added after 2026-11-25).

### ESP32 sensing (software side)

**14. ESP32 serial monitor and `raw.log`**
- **Files:** `bench/esp32/esp32_monitor.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
- **Hardware:** Hardware Tested (monitor sessions with 0 gaps and 0 malformed lines; all bench runs).
- **Limitations:** 8 mA current LSB; 1–2 LSB offsets.

**15. ESP32 live plot**
- **Files:** `bench/esp32/esp32_plot.py`, run with `--port` or `--follow-log`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
- **Hardware:** Hardware Tested (used during bench runs).
- **Limitations:** shows ESP32 values only.

**16. Cell temperature — Missing**
- The RTD is disabled in the firmware (`ENABLE_RTD = false`). `temp_C` is NaN, and every SOP uses
  25 °C.
- **Remaining:** RTD fix (hardware/firmware owner). The software already passes the measured value
  through and shows NOT AVAILABLE while it is missing.

### SOC and SOP

**17. Coulomb-counting cell SOC**
- **Purpose:** SOC from ESP32 CH3 current on the ESP32 clock. Gaps over 1 s and reboots re-anchor
  without integrating the missing time.
- **Files:** `bench/battery/battery_feedback.py` (`MeasuredSocObserver`), `aps380_torcs_starter/cell_soc.py`.
- **Status:** Implemented, Experimental.
- **Tests:** Mock Tested.
- **Hardware:** Hardware Tested (2026-11-25). The offline replay equals the live value, and the
  net charge agrees with the firmware counters within 0.3 %.
- **Limitations:**
  - The absolute SOC is not validated.
  - Capacity (3.5 Ah) and the initial value are assumptions.
  - On 2026-11-25 every run restarted from the same declared 38.6 %.
  - CC vs OCV disagreement over that day was about 7 %p.
- **Remaining:** anchor the first run from a rested voltage, then chain the later runs (20).

**18. Initial-SOC labelling**
- **Purpose:** each run records how its SOC was initialized, as `asserted`, `approximate`,
  `unqualified` or `carried`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
- **Hardware:** not yet used on hardware.

**19. `OCV CHECK`**
- **Purpose:** compare CC-SOC with the candidate OCV curve at a rest, record only.
- **Files:** `bench/battery/ocv_check.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested, plus an offline replay of the 2026-11-25 logs.
- **Hardware:** not yet used on hardware.
- **Limitations:**
  - The OCV curve comes from the literature and is not measured on our cell.
  - Short rests under-read the OCV after discharge.
  - No `qualified` result is possible without a 1 h rest and a temperature reading.

**20. Run-to-run SOC continuity**
- **Purpose:** carry the final SOC of one run into the next.
  - `SOC_FINAL` is written at shutdown.
  - `--continue-from` reads it and refuses missing, damaged, incompatible, out-of-order or skipped
    runs.
- **Files:** `bench/battery/soc_continuity.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested (multi-run mock chains, every normal shutdown path).
- **Hardware:** not yet used on hardware.
- **Limitations:** charge between runs is unknown and is not corrected.

**21. Rint discharge SOP**
- **Purpose:** the maximum discharge power and current from the OCV(SOC), R0, the 3.0 V floor, the
  5 A cap and the SOC reserve.
- **Files:** `aps380_torcs_starter/cell_sop.py`, `bench/battery/rint_sop_bench.json`.
- **Status:** Implemented, Experimental.
- **Tests:** Mock Tested.
- **Hardware:** computed live on 2026-11-25 (Hardware Tested as software).
- **Limitations:** R0 = 0.1 Ω, the OCV curve and the temperature (25 °C) are unvalidated assumptions.

**22. SOP to TORCS propulsion limit**
- **Purpose:** the SOP gives an available propulsion fraction. It goes to TORCS over UDP to the
  native limiter, which scales motor torque. Full throttle cannot bypass it.
- **Files:** `aps380_torcs_starter/vehicle_power_limit.py`, `bench/battery/battery_feedback.py`,
  `external/.../simuv2/aps380_power_limit.h`.
- **Status:** Implemented, Experimental.
- **Tests:** Mock Tested (`test_vehicle_power_limit.py`, `scripts/validate_vehicle_power.py`).
- **Hardware:**
  - **Only the onset** was reached on hardware: the 15:13 run's request fell to 0.996 below
    ~32.5 % CC-SOC.
  - In the 14:50 run the `FAULT_STALE` latch cut propulsion to 0 for ~20 % of RUNNING samples until
    `RESET POWER`. The SOP did not cause this.
- **Limitations:** regeneration is not limited; the latch needs a manual reset.
- **Remaining:** demonstrate a real reduction by chaining runs to lower SOC (20).

**23. Charge SOP / high-SOC regeneration limit — Missing**
- Regeneration is limited only when the simulated pack is full.

**24. Temperature-dependent SOP — Missing**
- Needs a measured temperature (16).

### Analysis and user interface

**25. Offline run analysis**
- **Purpose:** analyze a recorded run.
  - Power profile and current tracking.
  - Sensing consistency and KCL residual.
  - SOC/SOP and limiter cause, vehicle data and data quality.
  - Run-to-run continuity classes.
- **Outputs:** CSV, `summary.json`, `report.md` and PNG figures.
- **Files:** `bench/battery/analyze_bench_run.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested (synthetic runs).
- **Hardware:** run on all 2026-11-25 logs, with cross-checks against `raw.log`, the live SOC,
  `esp32/data.csv` and the firmware counters.
- **Limitations:** without readback, ESP32-vs-setpoint is a consistency check only.

**26. Live data layer**
- **Purpose:** follows `esp32/raw.log`, `control.jsonl` and `telemetry/received.jsonl` read-only
  from a separate process. It gives one state in which every value is labelled measured, mock,
  commanded, simulated, computed, estimate or not available, with age and stale flag, plus bounded
  histories.
- **Files:** `bench/battery/bench_live.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested with a mock log producer, plus a chunked replay of all 2026-11-25 runs.
- **Hardware:** not yet followed a live hardware run.
- **Limitations:** ages need the reader on the bench PC.

**27. Main Battery Dashboard (GUI page 1)**
- **Purpose:** the main monitoring screen for the final demonstration.
  - Large numbers for SOC, available propulsion, cell voltage and current.
  - Status chips for bench, ESP32, TORCS limiter, propulsion, and the vehicle state (DRIVE / REGEN ·
    lift-off or brake-blended / COAST; direction INFERRED).
  - Simulated Tesla reference pack vs physical single cell, side by side: power, voltage, current,
    SOC, and the energy regenerated / charged in this run.
    - The SIMULATED / MEASURED (or MOCK) rows and the charging/discharging words make the different
      sign conventions explicit.
  - SOP, requested current, temperature, speed, torque and pedals.
  - Plots of current, voltage, SOC, propulsion fraction, and a power plot (simulated pack/motor kW
    vs cell W, + = discharging, REGEN shaded).
- **How it runs:** as a separate, read-only Tk process on top of the live data layer (26).
- **Files:** `bench/battery/bench_dashboard.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
  - The display model is tested without Tk.
  - The Tk app is tested with a hidden window: run change, close, a 240 s memory run.
  - A chunked replay of the 2026-11-25 14:50 run shows the `FAULT_STALE` block and then full
    propulsion.
  - `test_bench_comparison.py` (14 tests):
    - energy totals (first value, counter reset, sessions, gaps);
    - DRIVE/REGEN classification;
    - signs and labels, stale / NOT AVAILABLE / PARTIAL RUN;
    - Tk widgets and memory;
    - a read-only 2026-11-25 replay, where the pack totals equal the counters.
  - The cell energy rule agrees with the ESP32 firmware coulomb counters within 0.06 %.
  - Screens reviewed at 1600×900: live REGEN and DRIVE moments, and an ended run.
- **Hardware:** not yet used beside a live hardware run.
- **Limitations:**
  - Needs to run on the bench PC.
  - Sized for 1600×900 or larger; at 1600×900 the plots are compact.
  - The pack-vs-cell and energy additions (2026-11-29) use fields already in `received.jsonl`; no
    new logging.
  - The REGEN source split depends on the run's `vehicle_profile.json`; without it the source is
    UNKNOWN.
  - Motor rpm is in the snapshot but not shown.

**28. Math/Validation GUI (GUI page 2)**
- **Purpose:** live engineering validation in the dashboard app, as a tab or its own window
  (`--page2-window`):
  - current tracking with steady/transient split and delay;
  - power scaling stages (gain, clamp, saturation, slew);
  - ESP32 sensing and KCL residual, CH1 vs setpoint;
  - SOC/SOP with `OCV CHECK` points, SOP constraints, and SOP-vs-limiter limiting.
  - SOP model validity, the SOP limiting reason, and the candidate OCV (labelled MODEL EST.: the OCV
    curve at the CC-SOC, not a rested measurement).
- **How it works:** the metrics are computed incrementally by `bench_validation.py` from the one
  log reader, with the offline-analysis definitions.
- **Files:** `bench/battery/bench_validation.py`, `bench/battery/bench_dashboard.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
  - Metrics agree with `analyze_bench_run.py` on synthetic runs and on all 2026-11-25 runs: exact,
    or within half a 0.5 mA histogram bin for P95 and medians.
  - Tk tests cover the shared reader, two windows and closing.
- **Hardware:** not yet used beside a live hardware run.
- **Limitations:**
  - Metrics cover the data read since the dashboard attached, unless `--from-start` is used. Page 2
    shows the scope: FULL RUN, FULL RUN (READING HISTORY) or PARTIAL RUN.
  - No instrument readback, so ESP32-vs-command is not instrument accuracy.
  - Since 2026-11-29 an `unqualified` `OCV CHECK` is not plotted and its row reads "not an SOC
    check" (display only).

**28a. Three-page dashboard and run replay**
- **Purpose:** the dashboard in three pages for driving and the demo video: Main (large numbers,
  pack vs cell, propulsion and power graphs), Modeling & Estimation (SOC, OCV CHECK, SOP constraints
  and binding limit, voltage vs V_min, equations), Bench & Electrical (current chain, tracking,
  sensing, KCL, setpoint vs readback, data sources). RUN MODE (HARDWARE / MOCK BENCH / REPLAY) is
  shown apart from DATA (LIVE / STALE / ENDED, PLAYBACK in a replay).
- **How it works:** `bench_dashboard.py --layout 3page` loads `bench_dashboard3.py`, which reuses
  `bench_live`, `bench_validation` and the two-page display models and adds display rules only.
  `replay_run.py` copies a recorded run into a new folder re-timed to the PC clock and marks it with
  `REPLAY.json`.
- **Files:** `bench/battery/bench_dashboard3.py`, `bench/battery/replay_run.py`,
  `bench/battery/bench_dashboard.py` (`--layout`), `bench/battery/test_bench_dashboard3.py`.
- **Status:** Implemented. The two-page layout stays the default.
- **Tests:** Mock Tested (unit and hidden-window Tk tests; real-time replay of the 2026-11-25 15:13
  run; mock bench run with the dashboard killed and restarted while RUNNING).
- **Hardware:** not yet used beside a live hardware run.
- **Limitations:**
  - SOP parameters and the assumed temperature are shown only for runs whose config records them;
    the 2026-11-25 configs do not, so those variables read NOT AVAILABLE.
  - The pack-vs-cell cards show magnitudes with direction badges; the signed values are on Page 3
    and in the logs.
  - Without `--from-start` the metrics cover only the data read since the window opened (scope chip).

**28b. Unified battery SOC and one pack-to-cell scaling**
- **Purpose:** the measured cell CC-SOC is the single battery state of the simulated Tesla: TORCS uses
  it for the propulsion energy gate, regeneration headroom, the brake-regen SOC taper and its reported
  SOC. One documented ratio r (fraction of the energy-equivalent load) replaces 0.06 × demand gain.
- **How it works:** `APS380POWER2` feedback packets carry the observer SOC; native
  `aps380_power_limit.h` stores the latest valid one, `simu.cpp` passes it to `electricStep()` and
  discards the step's own integration (`batteryEnergyForStep` / `batteryEnergyAfterStep` in
  `aps380_ev.h`), and the telemetry echoes it. `power_scaling.py` gives the receiver r once with the
  bench limits as its bounds.
- **Files:** `aps380_power_limit.h`, `aps380_live.h`, `aps380_ev.h`, `simu.cpp`,
  `vehicle_power_limit.py`, `torcs_live.py`, `bench/battery/power_scaling.py`, `battery_bench.py`,
  `bench_live.py`, `bench_dashboard3.py`, `bench/bk8500/live_torcs.py` (scratch AI profile option).
- **Status:** Implemented, opt-in (`--unified-soc`, `--power-ratio 0.27`). Default off: unchanged.
- **Tests:** native `vehicle_power_test` (v1/v2, invalid SOC, SOC while latched, loopback echo) and
  `ev_kernel_test` (no double integration, cell SOC drives the gate and the brake-regen taper);
  Python `test_unified_soc_feedback.py`, `test_unified_soc.py`; TORCS AI + mock bench runs at
  initial cell SOC 0.80 / 0.15 / 0.95.
- **Hardware:** not yet used with the real cell.
- **Limitations:** E_virt = 185 kWh at r = 0.27 (range reads about 3.7× a 50 kWh pack); SOP limiting
  starts near 32 % SOC; no charge-side SOP; temperature assumed.
- **Not hardware-validated; unresolved safety issues** (see `docs/esp32-battery-bench.md`):
  - unified SOC and current tracking validated with mock hardware only;
  - higher-current behaviour not validated on a real cell;
  - the e-load may retain its last setting after ESP32 communication loss;
  - temperature protection is disabled.

**29. Existing `LiveDisplay`**
- **Purpose:** Tk dashboard for the BK8500/mock workflows (`--dashboard`).
- **Files:** `aps380_torcs_starter/live_display.py`.
- **Status:** Implemented.
- **Tests:** Mock Tested.
- **Hardware:** not connected to the ESP32 battery bench. It shows the cell V/I/T as NOT CONNECTED.

**30. BK8500 driver and BK8500-only live path**
- **Files:** `bench/bk8500/`.
- **Status:** Implemented.
- **Tests:** Mock Tested (110 tests).
- **Hardware:**
  - The driver ran on hardware in ~1 Hz replay tests (`bench/bk8500/LOW_CURRENT_LIVE_LAB.md`).
  - Through the battery bench it ran at 38400 baud and 20 Hz on 2026-11-25.
  - The BK8500-only live TORCS path was not run on hardware.

**31. BK8500 / PSU readback logging — Missing**
- The battery bench does not record instrument readback, so ESP32 accuracy cannot be claimed
  against the instruments.

**32. Automatic OCV-based SOC correction — Not implemented by design**
- The OCV reference is not accurate enough to correct the Coulomb count. `OCV CHECK` records the
  comparison instead.

## Related documents

- `docs/esp32-battery-bench.md`: bench operation, limitations, SOC/OCV, continuity, analysis.
- `docs/dashboard.md`: existing `LiveDisplay`.
- `docs/vehicle-power-limiting.md`, `docs/rint-sop.md`, `docs/cell-soc.md`: models and limits.
- `docs/tesla-experiment.md`: vehicle setup.
