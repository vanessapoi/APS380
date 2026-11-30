# ESP32 sensing and supervised single-cell battery bench (work in progress)

Status as of 2026-11-28. This is **development code shared for team review**. It is
**not** a validated protection system. Nothing here authorizes unsupervised physical
operation. All hardware evidence below comes from supervised runs on 2026-11-25 with an
operator at the PSU switch.

| Folder | Content |
|---|---|
| [`firmware/esp32/`](../firmware/esp32/README.md) | ESP32 sensing firmware (teammate original + APS380 bench copy), teammate PC logger, provenance |
| `bench/esp32/` | PC-side ESP32 tools: listen-only monitor, live plot, display-only SOC/SOP |
| `bench/battery/` | Supervised battery bench: ESP32 sensing + BK8500 e-load + fixed hand-set PSU, manual or TORCS demand, optional SOC/SOP propulsion feedback |

## Relationship to existing code

- **No existing module was modified.** The SOC/SOP (`cell_soc.py`, `cell_sop.py`),
  Battery Bias (`battery_bias.py`, `bench/bk8500/battery_bias_runner.py`), TORCS
  (`external/torcs-1.3.10/`, `torcs_live.py`, `live_torcs.py`) and BK8500 code are unchanged.
  The new code only imports them:
  - `cell_soc.CoulombCounter`, `cell_soc.load_reference`
  - `cell_sop.RintEstimator`, `cell_sop.vehicle_mapping`
  - `vehicle_power_limit.PowerFeedback`
  - `torcs_live.LiveReceiver`, `instrument_control.LatestDemand`, `live_torcs.prepare_launch_profile`
  - `bench/bk8500/instrument.BK8500`
- `bench/battery/battery_bench.py` is a **separate, simpler bench program**. It does **not**
  use the `BatteryBiasCoordinator`. The unresolved High/Medium findings listed in
  [Battery Bias Mode](battery-bias.md) still apply to that coordinator and are **not**
  resolved by this work. The statement there that physical Battery Bias coordinator
  operation remains disabled is unchanged.

## Feature status

Legend:
- **Completed**: implemented as intended, with automated tests.
- **Tested (HW)**: also exercised on the real bench (supervised).
- **Experimental**: works in the runs listed, but has known gaps or unvalidated assumptions.
- **Incomplete**: missing, disabled or not yet exercised.

| Feature | Status | Evidence / notes |
|---|---|---|
| Firmware: 10 Hz `DATA`, 18 columns, `t_ms` after INA read | Tested (HW) | Monitor sessions: interval exactly 0.100 s, 0 gaps, 0 reboots, 0 malformed lines |
| Firmware: cell sign + = charging | Tested (HW) | Commanded ±0.25 A read +0.247 / −0.256 A; KCL error ≤ 10 mA |
| Firmware: bench current limits (WARN/CRIT) | Experimental | Compiled and flashed; not triggered on hardware with this build |
| Firmware: cell-voltage alarms (UV/OV/not connected) | Experimental | Compiled and flashed; not triggered on hardware |
| Firmware: temperature (MAX31865 + PT1000) | **Incomplete, disabled** | `ENABLE_RTD = false`; see Limitations |
| Firmware: SIM mode | Incomplete | Never sent `SIM` to the board |
| `esp32_monitor.py` listen-only monitor | Completed, Tested (HW) | 9 COM11 sessions (8 s–600 s, up to 1201 rows each) at 2 Hz and 10 Hz; 46 unit tests. Since 2026-11-30 the bench's session has no time limit (it previously stopped after 3600 s); unit tests only |
| `esp32_plot.py` live plot (`--port` or `--follow-log`) | Completed, Tested (HW) | Used live during bench runs; 11 unit tests (with session following) |
| `esp32_soc.py` display-only SOC/SOP | Experimental | Candidate OCV curve, assumed R0; display only |
| `PCLogger.py` (teammate, unchanged) | Tested (HW), known issue | 60 s run, 120 rows at 2 Hz; CSV header is 17 columns but rows have 19 fields |
| Bench manual mode (`SET`) | Tested (HW) | Session 2026-11-25 14:17: neutral −0.005 A, ±0.25 A tracked in 0.1–0.2 s |
| Bench TORCS mode, G29, gain 4.5, 20 Hz commands | Tested (HW), Experimental | 6 sessions, up to ~19 min; cell −4.152 to +0.952 A; commands every 0.05 s |
| Bench start/stop sequence, `SAFE_HOLD` → `OFF` | Tested (HW) | Every run ended `SAFE_HOLD` → PSU off → `OFF` |
| Bench fault `ESP32_STALE` | Tested (HW) | 2026-11-25 15:03 session: tripped `SAFE_HOLD` while at neutral; ended `OFF` |
| Bench fault `CELL_UNDERVOLTAGE` (bench window 3.0 V) | Tested (HW) | 2026-11-25 15:33 session: tripped at 3.00 V under −4.15 A; ended `OFF` |
| Bench faults: KCL, over-current, PSU, e-load comm error | Completed (mock / unit tests only) | Not triggered on hardware |
| E-load I/O retry + `ELOAD_COMM_ERROR` → `SAFE_HOLD` | Completed (unit tests) | Added after a real `ProtocolError` crash on 2026-11-25; not re-triggered on hardware since |
| Measured-SOC → Rint SOP → TORCS propulsion limit (`--propulsion-feedback`) | Experimental | Ran on hardware from a declared 38.6 % CC-SOC. In the 15:13 run the CC-SOC fell to ~31 % and the SOP request dropped to 0.996 (24 % of samples), so only the onset of the reduction was reached on hardware. Larger reductions have only been shown in mock/unit tests. In the 14:50 run, propulsion was cut to 0 for ~20 % of RUNNING samples by the `FAULT_STALE` latch, not by SOP (see "Offline run analysis") |
| Session config records feedback/initial-SOC options | Completed (unit/mock tests) | `config.json` stores gain, stale window, `propulsion_feedback`, SOC init method and value (marked `rest_qualified: false`), SOP config path, parameters and policy |
| Initial SOC qualification (`asserted` / `approximate` / `unqualified`) | Completed (unit/mock tests) | Recorded in `config.json`; an initial OCV is never `qualified` (rest current and temperature are not observed) |
| `OCV CHECK` (CC-SOC vs OCV-SOC, %p, record only) | Completed (unit/mock tests + offline replay) | Not yet used on hardware; see "SOC initialization and OCV CHECK" |
| SOC observer audit (missing samples, gap/reboot re-anchors, clamping) | Completed (unit tests) | Counters in the snapshot and `SOC_*` events in `control.jsonl`; SOC values unchanged |
| Live `control.jsonl` (append + flush per event) | Completed (unit/mock tests) | Can be followed during a run; a write error falls back to a full rewrite at exit. Not yet run on hardware |
| Shutdown/report errors logged | Completed (unit/mock tests) | `SHUTDOWN_ERROR` event with stage and traceback in `control.jsonl` |
| TORCS telemetry report in feedback runs | Fixed (unit tests + offline replay) | `live_profile.csv` now uses every key seen in any row (first-row order kept, new keys appended, missing cells empty). Runs 2026-11-25 14:50 and 15:33 had been truncated (307 and 27,440 rows missing, no `timing_report.md`/`live_profile.png`); regenerating from their complete `received.jsonl` restores all rows. Their saved files in `.local/` were not rewritten |
| `SOC_FINAL` at shutdown and `--continue-from` (run-to-run SOC continuity) | Completed (unit tests + mock multi-run chains) | Full-precision final CC-SOC, carried with provenance; refuses missing/damaged/incompatible/out-of-order/skipped runs. Not yet used on hardware; see "Run-to-run SOC continuity" |
| Math / Validation page (`bench_dashboard.py` page 2, `bench_validation.py`) | Completed (metric parity with the offline analysis on synthetic runs and all 2026-11-25 logs, Tk tests) | Live tracking, sensing/KCL, SOC/SOP and power-scaling metrics; optional second window. Not yet used beside a live hardware run. See "Dashboard" |
| Main Battery Dashboard (`bench_dashboard.py`, GUI page 1) | Completed (display-model tests, hidden-window Tk tests, 2026-11-25 replay) | Read-only Tk window beside the bench; not yet used beside a live hardware run. See "Dashboard" |
| Live data layer for a dashboard (`bench_live.py`) | Completed (mock log producer + chunked replay of the 2026-11-25 logs) | Follows the three run logs read-only from a separate process; not yet used beside a live hardware run. See "Live data layer" |
| Offline run analysis (`analyze_bench_run.py`) | Completed (unit tests + offline run on the 2026-11-25 logs) | CSV, `summary.json`, `report.md` and PNG per run; every metric labelled measured / commanded / simulated / computed / estimate / not available |
| Firmware sequence number / boot ID | Incomplete | A reboot shows only as `t_ms` restarting |
| Unified battery SOC (`--unified-soc`) and one scaling (`--power-ratio`) | Experimental (unit tests + TORCS AI with the MOCK bench only) | Opt-in. Not used with the real cell: unified SOC and current tracking are validated with mock hardware only; higher-current behaviour is not validated on a real cell. See "Unified battery SOC and one pack-to-cell scaling" |
| Three-page dashboard (`--layout 3page`) | Completed (Tk/model tests, 2026-11-25 replay, mock bench) | Not yet used beside a live hardware run; the two-page layout stays the default |
| Temperature-dependent SOP, literature-based candidate (`--temperature-sop-candidate`) | Experimental: unit tests + TORCS E2E with the MOCK bench only; refused with `--device hardware` | LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V. See "Temperature-dependent SOP candidate (mock only)" |
| Charge-side SOP and lift-off SOC taper (`--charge-sop`) | Experimental: unit tests + TORCS E2E with the MOCK bench only; refused with `--device hardware` | Caps TORCS regeneration so the charge request stays within the Rint voltage/current headroom. Not validated on the EVE cell. See "Charge-side SOP and lift-off SOC taper (mock only)" |
| SOP limited to the run's stage limits | Completed (unit tests + TORCS E2E, mock) | `--discharge-max-A` / `--v-min` tighten the SOP; recorded in `config.json`. No change with the lab settings |
| BK8500 measured-current readback vs ESP32 CH1 (`--eload-readback-hz`) | Experimental (unit tests + mock bench only) | Opt-in, off by default; analysis only, not a safety input. Not yet run with the BK8500. See "BK8500 measured-current readback" |

### Mock vs hardware evidence

- **Automated tests (no hardware, no ports opened):** `bench/esp32` 46 tests, `bench/battery`
  265 tests (2026-11-30). They use text fixtures, a fake clock and `MockBench` (simulated PSU CV/CC,
  cell and e-load). Passing them does not show physical safety.
- **Hardware runs (supervised, 2026-11-25):** real ESP32 (COM11), BK8500 at 38400 baud (COM10),
  a 1 A hand-set PSU and one 18650 cell. Logs stay in `.local/` and are not committed.
  The numbers in the table above come from those logs.
- **Firmware:** compiled with `arduino-cli`. Compiled again without upload for this commit.

## Limitations and unresolved safety issues

Read these before any hardware run.

1. **Temperature protection is off.** The RTD wiring read 0 Ω or open. The firmware has
   `ENABLE_RTD = false`, so `temp_C`/`rtd_ohm` are `nan` and the firmware raises no
   temperature alarms. The bench software has no temperature check either. An operator
   must watch the cell with a thermal camera. Fixing this is deferred.
2. **The software is not a protection device.** The ESP32 firmware only lights an LED and
   prints `EVENT` lines; it switches nothing off. The bench reacts in software only.
   A fuse in the cell path and a person ready to switch the PSU off are required.
   The CLI enforces this with `--confirm-fuse-and-operator`, but cannot check it.
3. **ESP32 data loss holds the last e-load setpoint.** When samples stop (`ESP32_STALE`),
   the bench enters `SAFE_HOLD`, but `_safe_hold()` has no fresh PSU reading to follow. It
   keeps the **last** e-load setpoint. If that happened during a large discharge (for
   example −4 A), the cell keeps discharging **with no voltage monitoring** until the
   operator acts. The console message ("e-load now follows the PSU") is misleading in this
   case. Switching the PSU off does **not** stop this discharge.
   - Operator action: switch the e-load input **OFF** at the front panel (press Local
     first). With the PSU still on, the cell then charges at no more than the PSU's 1 A CC
     limit and its ≤ 4.18 V voltage limit.
   - On hardware, the only `ESP32_STALE` so far happened at neutral.
   - Not fixed yet.
4. **E-load communication loss.** If the BK8500 stops answering, the bench cannot change
   the setpoint at all. It enters `SAFE_HOLD` and asks the operator to switch the PSU off,
   then the e-load input off by hand.
5. **The PSU is not controlled by software.** If the PSU output is on and the cell is
   connected before `ARM BATTERY`/`CONNECTED`, the cell charges at the PSU current limit
   with no software involvement. This happened once on 2026-11-25. Follow the start
   sequence: cell disconnected, PSU at 1 A CC with a voltage limit ≤ 4.18 V, then `ARM BATTERY`,
   then connect the cell.
6. **Charge limit equals the PSU limit.** With a 1 A PSU, an e-load dropout charges the
   cell at exactly the +1 A test maximum. The firmware cannot tell this apart from a
   commanded +1 A. Only the bench's e-load reading and KCL check catch it.
7. **Voltage sag under load.** At about 3.5 V rest, −4.15 A pulled the cell to the 3.0 V
   bench limit and tripped `CELL_UNDERVOLTAGE`. High-demand driving ends the run early as
   the cell discharges. This is the protection working, not a fault. Usable SOC at high
   current is limited.
8. **SOC/SOP is an estimate, not a measurement.**
   - The initial SOC comes from one voltage reading (`--initial-ocv-V`) on the candidate
     OCV curve, or from an operator-asserted `--initial-soc`.
   - `rint_sop_bench.json` (R0 0.1 Ω, 3.5 Ah, 10 % reserve + 2 % margin, 23–27 °C) holds
     unvalidated assumptions.
   - Temperature for the SOP model is assumed, not measured (see item 1).
   - Where the propulsion limit starts depends on `--demand-gain`. The table was computed by
     `MeasuredRintPolicy` with `rint_sop_bench.json` at a full-throttle row and is valid for
     these settings only.
     - Gain 4.5: availability first drops below 100 % at about 32.5 % SOC, because the voltage
       constraint takes over from the 5 A cap. It is 99 % at 29 %, 93 % at 25 %, 84 % at 20 %,
       73 % at 15 %, 66 % at 12.5 %, 27 % at 12.1 % and 0 at 12.0 % (reserve 10 % + 2 % margin).
     - Gain 1: availability stays at 100 % down to about 12.1 % and then falls to 0 at 12.0 %.
     The earlier statement "the reduction starts near 12.4 %" was wrong for gain 4.5.
   - With gain 4.5 a real-cell demonstration does not need an extreme discharge. Undervoltage
     protection (3.0 V under load) can still end a run first. A demo with
     `--initial-soc 0.13` is a **declared**, not measured, starting point.
   - See "SOC initialization and OCV CHECK" below for how the initial SOC is labelled and how
     it can be compared with an OCV reading during a run.
9. **TORCS power limiter latch.** The native limiter latches `FAULT_STALE` after 500 ms
   without feedback. In the bench console, `RESET POWER` re-arms it. The compact in-game HUD
   does not show the limiter state; Page 1 of `bench_dashboard.py` does. The old HUD text
   "no power derating" was removed on 2026-11-29.
10. **Current resolution.** The 5 mΩ channels resolve 8 mA per LSB; offsets of 1–2 LSB
    were seen at zero current.
11. **Firmware alarm thresholds were set by the software side.** The team and the firmware
    owner still need to confirm them.

The absolute ceilings in `battery_bench.py` (`ABS_ELOAD_MAX_A = 6`, `ABS_CHARGE_MAX_A = 1`,
`ABS_DISCHARGE_MAX_A = 5`, 2.8–4.2 V, PSU ≤ 1.1 A) cannot be raised from the CLI. The stage
defaults are tighter (±0.5 A, e-load 2 A, 3.0–4.18 V).

## SOC initialization and OCV CHECK

SOC is a Coulomb count of the ESP32 cell current (charging positive) from an initial value.
Neither the initial value nor the OCV comparison is a validated SOC measurement.

### Initial SOC (`config.json` → `feedback.soc_init`)

| Start option | `method` | `qualification` |
|---|---|---|
| `--initial-soc X` | `operator_asserted_soc` | `asserted`: a declared value, not derived from a voltage |
| `--initial-ocv-V V` | `ocv_lookup_single_voltage` | `unqualified` |
| `--initial-ocv-V V --initial-rest-s T`, with T ≥ `--ocv-min-rest-s` | `ocv_lookup_single_voltage` | `approximate` |

- **Why it is never `qualified`:** the cell is disconnected when the bench starts, so the bench
  cannot observe its rest current or temperature. `--initial-rest-s` is recorded as
  `operator_declared`, not verified.
- **What `rest_evidence` records:** the declared rest time, `rest_current: not_measured_by_bench`
  and `temperature: not_measured`.
- **Fixed fields:** `rest_qualified` is always `false`.
- **Console:** the startup line prints the method and qualification and calls the value an estimate.

### OCV CHECK (console command)

`OCV CHECK` records one comparison between:
- **CC-SOC:** the Coulomb-counted SOC.
- **OCV-SOC:** the SOC that the candidate EVE 35V OCV curve gives for the present ESP32 cell
  voltage, with no extrapolation outside 3.163–4.182 V.

The difference is reported as **CC-SOC − OCV-SOC in percentage points (%p)**. The check never
changes the SOC estimate (`correction_applied: false`).

Rest is tracked continuously by `RestTracker` (`bench/battery/ocv_check.py`):
- It uses measured cell current and voltage on the ESP32 clock.
- It does not use TORCS speed. A stopped car is not evidence of rest, since auxiliary load,
  regulation error and relaxation can remain.
- A rest period ends at:
  - any sample with |I_cell| > 10 mA;
  - a missing value;
  - a data gap over 1 s;
  - an ESP32 reboot.

| Qualification | Conditions |
|---|---|
| `qualified` | All of: rest ≥ 3600 s (the reference rest) with \|I\| ≤ 10 mA throughout; voltage settled (spread ≤ 8 mV, one INA3221 LSB, over the last 30 s); temperature measured within 25 ± 2 °C; fresh sample; cell connection confirmed; voltage inside the OCV table |
| `approximate` | Rest ≥ `--ocv-min-rest-s` (default 60 s) and voltage settled, but the reference rest time is not reached and/or temperature is not measured. This is the normal bench case while the RTD is disabled |
| `unqualified` | Any of: `NOT_AT_REST`, `REST_TOO_SHORT`, `VOLTAGE_NOT_SETTLED`, `ESP32_SAMPLE_STALE`, `CELL_CONNECTION_NOT_CONFIRMED`, `VOLTAGE_OUTSIDE_OCV_TABLE`, `TEMPERATURE_OUTSIDE_REFERENCE` |

**Cell connection** counts as confirmed only after `CONNECTED`, in STARTING, RUNNING or
SAFE_HOLD, and not while a disconnect probe is running. Before that, the ESP32 voltage is the
PSU node, not the cell.

**Each check is written to `control.jsonl` as an `OCV_CHECK` event with:**
- time (ESP32 `t_ms`, host and wall clock), bench state;
- voltage, current, temperature;
- rest time, rest maximum |I| and voltage spread;
- OCV-SOC, CC-SOC and the difference;
- qualification and reasons;
- CC integration status: gaps, re-anchors (gap/reboot), clamped samples, missing samples.

The SOC observer also logs these events once per episode:
- `SOC_SAMPLE_MISSING`;
- `SOC_REANCHOR`, where the unobserved interval is not integrated;
- `SOC_CLAMPED`, where SOC hit 0 or 1.

**How to take a useful check:**
1. Hold the cell at ~0 A:
   - `NEUTRAL` in TORCS mode;
   - `SET 0` in manual mode;
   - or `STOP`, since SAFE_HOLD keeps the cell at ~0 A.
2. Wait at least 60 s; longer is better. `STATUS` shows the current rest time.
3. Type `OCV CHECK`.

For the proposal's "< 10 % SOC error" target, report the %p difference together with its
qualification. Do not report an `unqualified` check as an error measurement.

**Limitations:**
- **Relaxation:** a lithium-ion cell keeps relaxing for tens of minutes after load, so a
  60–300 s rest underestimates the OCV after discharge (overestimates after charge).
- **Flat curve:** the OCV curve is flat around 3.6–3.7 V, where 8 mV is roughly 1 %p of SOC.
- **Candidate curve:** it comes from the literature, is not fitted to our cell, has no hysteresis
  or temperature correction, and assumes a 3.5 Ah capacity.
- **Current threshold:** the 10 mA rest threshold is close to the 8 mA current LSB and the observed
  1–2 LSB offsets. Persistent offsets break rest periods, and the counter integrates them.
- **Without feedback:** without `--propulsion-feedback` there is no Coulomb counter. `OCV CHECK` then
  reports OCV-SOC and rest only.

**When the OCV curve file is loaded** (`aps380_torcs_starter/profiles/eve_35v_ocv_candidate.json`):
- **With `--propulsion-feedback`:** loaded at startup, before any port or output file is opened,
  because the initial SOC and the SOP model need it. If the file is missing or invalid, the bench
  exits with an error naming the file and starts nothing.
- **Plain bench run:** never loaded unless `OCV CHECK` is typed, so the bench runs without the file.
  - Rest is tracked from the start with the default criteria. These equal the shipped reference
    values (10 mA, 3600 s, 25 ± 2 °C), and a test pins that equality.
  - The curve is loaded on the first `OCV CHECK`. If loading fails, the console prints
    `OCV CHECK unavailable: ...` and an `OCV_CHECK_ERROR` event is logged. The bench keeps running
    and no check is recorded.
  - If an edited reference has different rest criteria, rest tracking restarts with the reference
    criteria (event `OCV_REST_TRACKING_RESTARTED`).
- **`config.json` → `ocv_check_policy.source`:** says which case applied
  (`ocv_reference` or `bench_defaults_until_first_ocv_check`).

**Offline replay of the 2026-11-25 logs (control.jsonl cycles, scratch analysis, not committed):**
- **Rests found:**
  - Natural rests in those drives lasted 35–570 s. There were 8 checks that would have been
    `approximate` and 4 `unqualified` (rest too short or voltage still moving).
  - None was `qualified`, because no rest reached 3600 s and no temperature was measured.
- **Within single runs:** the CC-SOC change was smaller in magnitude than the OCV-SOC change:
  - 15:13 run: −7.5 %p vs −9.2 %p.
  - 14:50 run: −1.7 %p vs −4.9 %p.

**Correction (2026-11-28): the earlier "−0.0 to −10.7 %p" figure was a replay error.**
- **What went wrong:** the replay anchored the Coulomb counter at the first connected-cell
  voltage. At that moment the cell was discharging at about −0.96 A, because it was connected
  before the PSU was on, so the e-load drew from the cell. That reading was a loaded terminal
  voltage, not an OCV.
- **Size of the error:** with R0 ≈ 0.1 Ω the IR drop was about 96 mV. For example, the 14:34 run
  started at 3.608 V under load. 3.608 V + 96 mV = 3.704 V, which matches the preceding 318 s rest
  at 3.704 V. Near 3.6–3.7 V that drop is roughly 10 %p of SOC, so the replay's start SOC, and
  every absolute difference after it, was off by about that much.
- **Live runs:** the live bench runs used `--initial-ocv-V 3.70` and did not use this anchor, so
  the error was only in the replay. **Never pass a voltage measured under load as
  `--initial-ocv-V`.**
- **What is still valid:** the within-run changes and the rest counts above do not depend on the
  anchor.

**Corrected comparison over the whole day (2026-11-25):** this comparison is anchor-free. It runs
from the first rest of ≥ 60 s at |I| ≤ 10 mA to the last one, across all runs.

| Quantity | First rest → last rest | Change |
|---|---|---|
| Coulomb count (ESP32 CH3, cell connected) | −567 mAh | about −16.2 %p at 3.5 Ah |
| OCV-SOC (candidate curve) | 3.704 V, 39.1 % → 3.496 V, 16.0 % | about −23.1 %p |
| Disagreement between the two | | about 7 %p |

**This 7 %p is a disagreement between two estimates, not a validated SOC error.** Neither
estimate is a verified reference.
- **Current measurement:** offset is not a plausible cause.
  - ESP32 CH3 agreed with PSU − commanded e-load within about 0.2 % over a whole run (15:13 run:
    −264.3 vs −263.9 mAh).
  - ESP32 CH1 agreed with the e-load setpoint within 0.2 % above 2 A.
  - An 8–16 mA offset over the ~65 min of connected time is at most about 0.5 %p.
- **The likely causes are on the OCV side.** These are limitations of this comparison:
  - **Voltage not fully relaxed:**
    - In the last rest (569 s, after discharge) the voltage was 3.416 V at 10 s, 3.464 V at
      60 s, 3.480 V at 120 s and 3.496 V at 569 s, and it was still rising. The end-of-day
      OCV-SOC is therefore probably too low.
    - Before the first rest the cell had been charged by the PSU, so that reading may be
      slightly high.
    - Together these exaggerate the OCV-SOC drop.
  - **OCV–SOC curve:** the candidate curve is from the literature (EVE INR18650/35V, 25 °C,
    1 h rest). It is not measured on our cell, and the cell's model and age are not verified.
    Near 3.5–3.8 V one 8 mV voltage LSB is about 0.7–1.0 %p. The INA3221 bus-voltage accuracy
    (about ±0.5 %, about ±18 mV) can shift the OCV-SOC by about ±2 %p.
  - **Capacity:** the 3.5 Ah used to turn mAh into %p is the datasheet value, not measured.
    Taken at face value, these rest points imply about 2.5 Ah. That figure is biased low by the
    relaxation error above and is not a capacity measurement. The true effective capacity is
    uncertain, somewhere between about 2.5 and 3.5 Ah.

These effects cannot be separated with the 2026-11-25 data. Doing so would need:
- longer rests;
- a measured temperature;
- a cell-specific OCV and capacity characterization.

No automatic SOC correction is applied. The SOC calculation, OCV curve and capacity are unchanged.

## Offline run analysis

`bench/battery/analyze_bench_run.py` analyzes recorded run folders offline. It never opens a port.
The input files are only read, and every output goes to a separate folder.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/analyze_bench_run.py              # every run under .local/battery-bench
& .\.venv-bench\Scripts\python.exe -B bench/battery/analyze_bench_run.py <run folder> --output-dir <folder> [--no-plots]
```

Every `report.md` starts with the data source from `config.json`: `DEVICE: MOCK` (simulated bench;
"simulated" replaces "measured" in the report, `summary.json` bases and figure legends), `DEVICE: HARDWARE`
or `DEVICE: UNKNOWN`. Figure titles carry the same label; temperature-candidate and charge-SOP runs are
marked and grouped apart in `runs_overview.csv`.

**Inputs:**
- `config.json`, `control.jsonl` (cycles, commands, events);
- `esp32/raw.log` (parsed with `esp32_monitor.parse_line`) and `esp32/summary.json`;
- `telemetry/received.jsonl`.

Older runs lack some `config.json` fields. The tool then infers the value and labels it as
inferred, for example the feedback setting from `measured_soc` in the telemetry.

**Time alignment:**
- All host timestamps are the same `perf_counter` clock, so they are joined directly.
- The 10 Hz grid is the bench cycles, one per ESP32 sample.
- The latest 20 Hz command and the latest 50 Hz telemetry are joined "as of" each cycle, with their
  ages kept.
- A command older than 0.2 s, or telemetry older than 0.5 s, counts as missing.

**Quantities kept apart:**
- **TORCS pre-gain cell current:** telemetry `cell_current_unclamped_A`.
- **Gain-applied demand:** `demand_raw_A`.
- **Requested:** `request_A`, after the stage clamp.
- **Applied:** PSU current minus the e-load setpoint sent, i.e. after the e-load clamp and slew.
- **Measured:** ESP32 CH3.

The gain is checked as the median of `demand_raw_A` / pre-gain current.

**Outputs per run** (default `.local/battery-analysis/<run>/`):

| File | Content |
|---|---|
| `timeline.csv` | 10 Hz aligned grid: ESP32 channels, KCL residual, command and telemetry fields with ages and fresh flags, replayed CC-SOC |
| `commands.csv` | Every command with the matched pre-gain TORCS current and gain ratio |
| `tracking_metrics.csv` | MAE, RMSE, max, p95 and bias for measured − requested, measured − applied, applied − requested. Split into all, steady request (held within 50 mA for 1 s), propulsion, regen, near zero, and unclamped |
| `rest_points.csv` | Live `OCV_CHECK` events and offline checks at the end of each connected rest (record only) |
| `events.csv` | Bench events and ESP32 firmware events |
| `summary.json` | All metrics with a `basis`, input file hashes, settings (recorded or inferred), assumptions and limitations |
| `report.md` | One-page summary table |
| `*.png` | Power profile, current tracking, sensing/KCL, SOC/SOP/fraction, vehicle |

`runs_overview.csv` / `.json` compares runs:
- **`config_group`:** runs with the same device, demand, gain, limits and feedback setting.
- **`continuity`:** the SOC class of each run start (see "Run-to-run SOC continuity").
- **`continuity_note`:** explains the class.
- **`same_initial_soc_as_previous_run`:** flags a run that restarted from the same declared SOC.
- **`final_soc`:** `SOC_FINAL` when recorded, else the offline replay end. `final_soc_source` says which.
- **`unobserved_since_previous_run_s`:** time between runs. Start and end times are recorded for new
  runs and approximated from folder timestamps for older ones.

Each `summary.json` adds:
- **`soc_sop.soc_final`:** the recorded value and its difference from the replay end.
- **Wall-clock start and end** of the run, with their basis (recorded or approximate).

**Reused code:**
- `error_metrics` (`bench/bk8500/analyze_session.py`);
- `kcl_error`, `Sample` and `load_ocv_reference` (`battery_bench.py`);
- `MeasuredSocObserver` (`battery_feedback.py`);
- `RestTracker` and `ocv_check` (`ocv_check.py`);
- `phase_summary` (`aps380_torcs_starter/validate_ev_drive.py`).

**Checks on the 2026-11-25 logs (offline):**
- **ESP32 data:** every bench cycle matched its `raw.log` line by `t_ms`, with the same CH3 value and sign.
- **KCL sign:** the logged `kcl_error_A` equals −residual exactly.
- **Gain:** median gain ratio 4.500.
- **SOC replay:** the replayed CC-SOC equals the live `measured_soc` (maximum difference 0.0 %p).
- **Firmware counters:** the firmware Ah counters agree with the bench integration within 0.3 %.
- **Independent integration:** the 15:13 run's net charge is −264.2 mAh, against −264.3 mAh from
  `esp32/data.csv`.

**Findings from the 2026-11-25 logs** (6 driven runs; 14:32 has no cycles):

| Finding | Basis |
|---|---|
| Steady-state tracking (request held for 1 s): MAE 4–9 mA, bias −3 to −7 mA in every run | measured vs commanded |
| Whole-run RMSE 0.27–0.91 A, max error up to ~5 A. The cause is transients: the e-load slews at 5 A/s. At the TORCS top speed (~225 km/h) the motor power toggles between 0 and 202 kW, so the request toggles between 0 and −4.15 A faster than the e-load can follow. In the 15:13 run those 21 s were 3 % of the samples but 45 % of the squared error. Since 2026-11-29 the EV model tapers propulsion below top speed (see `docs/tesla-experiment.md`); not yet run on hardware | measured vs commanded |
| Estimated lag between request and measured cell current: 0.20–0.25 s | estimate |
| ESP32 CH1 vs commanded e-load setpoint (steady): slope 0.992–0.996, offset +8 to +12 mA. No BK8500 readback was recorded, so this is consistency only | measured vs commanded |
| KCL residual: median within ±4 mA, p95 4–14 mA. Pre-arm readings CH1 +8, CH2 −6, CH3 −16 mA | computed |
| E-load saturation in 15:03 (17 % of RUNNING) and 15:33 (8 %): with the PSU at 0.91–0.95 A, a +1 A charge request cannot be reached with the e-load at 0 A | commanded |
| 14:50: the limiter was in `FAULT_STALE` for 20 % of RUNNING samples, so propulsion was 0 until reset. This was not caused by SOP | commanded |
| 15:13: SOP request fell to 0.996 below ~32.5 % CC-SOC | estimate |
| Each feedback run restarted from the same declared 38.6 % (3.70 V) although the cell had been discharged. The 15:33 run started 7.6 %p above the previous run's final CC-SOC. Absolute SOC values are therefore not comparable across runs. Continuity classes: 14:50 `START`, after three runs without CC used the cell (−76 mAh in total); 15:03, 15:13 and 15:33 `REDECLARED` | computed |

## Live data layer

`bench/battery/bench_live.py` is the data source for the planned two-page dashboard. It runs as
a separate process and only reads the files the bench already flushes line by line:
- `esp32/raw.log`;
- `control.jsonl`;
- `telemetry/received.jsonl`.

It never opens a serial port, an instrument or a UDP socket, and never writes to the run folder.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_live.py              # newest run, one status line per 0.5 s
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_live.py --run <run folder> --once   # JSON snapshot
```

**Reading:**
- **Bounded reads:** each poll opens each file, reads at most 2 MB of new bytes, and closes it
  again. A slow reader cannot block the bench.
- **Incomplete lines:** a line is parsed only once its newline has arrived.
- **File restarts:** a truncated or replaced file is read again from the start.
- **Run changes:** with `--root`, the layer switches to a newer run folder when one appears.
- **Long runs:** on the first attach to a long run, only the last 4 MB of each file are read.

**Memory:** bounded buffers.
- 10 min of ESP32 samples, bench cycles and commands.
- 2 min of TORCS samples (selected fields only).
- 500 events.
- On the largest 2026-11-25 run (160 MB of telemetry) the layer held about 34 MB.

**Snapshot (`BenchLive.snapshot()`):** groups `cell`, `channels`, `currents`, `soc`, `sop`,
`propulsion`, `vehicle`, `bench`, `derived`, `readback`, `health`.
- **Each value** comes with its unit, kind, source, timestamp, age and stale flag.
  - Kind is one of: `measured`, `mock`, `commanded`, `simulated`, `computed`, `estimate`,
    `not_available`.
  - Source is the ESP32 `raw.log`, the bench log, the TORCS telemetry or derived.
- **Not recorded values stay `NOT AVAILABLE`:** temperature (RTD disabled, faulted or outside
  −20…80 °C), PSU readback, gear, and the BK8500 readback unless the run enabled
  `--eload-readback-hz`. Nothing is filled in for them; a setpoint is never shown as a reading.
- **Alignment:** requested/applied/measured current and the tracking error use the latest command
  "as of" the latest bench cycle, as in the offline analysis.
- **`propulsion.limited_by`:** separates SOP limiting from the limiter state (`FAULT_STALE` /
  `WAITING`).
- **Histories:** `BenchLive.history(series, window_s)` returns bounded time series for plots.

**Limits:**
- Ages use the bench PC's `perf_counter`, so the reader must run on the bench PC.
- The layer was checked by replaying every 2026-11-25 run in chunks: no parse errors, and final
  values equal to the source. It has not yet followed a live hardware run.

## Dashboard (page 1: Main Battery Dashboard, page 2: Math / Validation)

`bench/battery/bench_dashboard.py` is a read-only Tk window that runs as its own process beside
the bench. It reads the run logs through the live data layer.
- It sends nothing to the bench, the instruments or TORCS.
- Closing it, or a crash in it, does not affect the bench.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py                       # newest run under .local/battery-bench
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --run <run folder>
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --geometry 1920x1080+1920+0   # second monitor
```

Options:
- `--refresh-ms`: display refresh, 150 ms by default (100–1000).
- `--plot-ms`: plot redraw, 500 ms by default.
- `--window-s`: plot window, 120 s by default.

The logs are polled on a background thread every 100 ms.

**Layout (1600×900 or larger):**
- **Header:** run name, device, demand and gain, feedback setting, and the data status chip:
  - `LIVE`: bench data is current.
  - `STALE`: no new data, or timestamps from another clock.
  - `ENDED`: `SOC_FINAL` or the ESP32 summary was written.
  - `WAITING`: no data yet.
- **Large numbers:**
  - Battery SOC (Coulomb counting, with its start value and method).
  - Available propulsion, applied, with the SOP request below it.
  - Cell voltage and cell current (+ = charge).
- **Status chips**, kept apart:
  - **BENCH:** state, faults, `SAFE_HOLD` reason.
  - **ESP32:** OK/WARN/CRIT, active firmware alarms, fresh data.
  - **TORCS LIMITER:** `ACTIVE` / `WAITING` / `FAULT_STALE` / `FAULT_INVALID`, with the recovery hint.
  - **PROPULSION:**
    - `FULL PROPULSION`.
    - `LIMITED BY SOP` (amber): the SOP model asks for less than 100 %.
    - `BLOCKED BY LIMITER (...)` (red): cut by a fault or communication state, not by the SOP.
    - `NO FEEDBACK`.
  - **VEHICLE:** `DRIVE`, `REGEN · <source>` or `COAST` of the simulated car. Details are below.
- **Values:** SOP maximum discharge, requested cell current, temperature (NOT AVAILABLE while the
  RTD is disabled), speed, motor torque, accelerator / brake.
  - Each value shows its kind (MEASURED / MOCK / COMMANDED / SIMULATED / COMPUTED / ESTIMATE), its
    source and its age.
  - Cell power is in the comparison panel; motor power is in the VEHICLE chip and the power plot.
- **Simulated pack vs physical cell** (panel above the plots): one column per quantity, with the
  SIMULATED Tesla reference pack in one row and the physical cell in the other.
  - **Quantities:** power, voltage, current, SOC, and the energy regenerated / charged in this run.
  - **Pack row:** TORCS reduced-order model with Tesla-reference parameters, not measured on a real
    car.
  - **Cell row:** MEASURED (ESP32), or MOCK for a mock run.
  - **Signs:** each value also says *charging / discharging / idle*, because the conventions differ.
    The pack is + = discharging (TORCS); the cell is + = charging (bench).
  - **Voltage:** the pack voltage is the model's constant nominal value, not a measurement.
  - **SOC:** the two SOCs belong to different batteries and models, so their difference is not an
    SOC estimation error.
  - **Energy:** the pack energy is vehicle scale. The cell energy is one cell driven by the scaled,
    gain-multiplied demand after clamps and slew, so the two are not proportional; Page 2 shows the
    scaling chain.
- **Plots:**
  - cell current (measured and requested), cell voltage, SOC, and propulsion fraction (requested by
    SOP and applied by TORCS), over the last 120 s;
  - **power:** simulated pack and motor power (kW, left axis) and the cell (W, right axis). Both are
    drawn "+ = discharging", so the cell is drawn as −V × I. The zeros are aligned and REGEN
    intervals are shaded.

**Vehicle state** (`bench_live.classify_drive`):
- **DRIVE / REGEN / COAST** come from the TORCS motor power, with a ±50 W COAST band (the same as
  the in-game HUD).
- **REGEN is split using the motor torque and the vehicle profile, never the brake pedal alone:**
  - `LIFT-OFF`: no brake pressed, a profile without brake regeneration, or reverse.
  - `BRAKE-BLENDED`: brake pressed with the accelerator at the neutral point.
  - `LIFT-OFF + BRAKE-BLENDED`: torque above the lift-off share.
  - `UNKNOWN`: profile or fields missing.
- **Direction:** inferred from the signs of motor and vehicle speed, and labelled INFERRED (there
  is no gear telemetry). It is not inferred below 0.3 m/s.
- **Missing or stale telemetry:** the state shows `NOT AVAILABLE` or the last state marked
  stale/last, never a guess.

**Run energy totals** (`bench_live.EnergyTotals`): every record is integrated once, in file order.
- **Simulated pack:**
  - `charge_Wh` / `discharge_Wh` are the native cumulative counters, integrated every 2 ms physics
    step. They already hold energy at the first logged sample.
  - The run total is the last minus the first value seen, per TORCS session.
  - A counter decrease is a reset: the segment is closed and a new one starts. Sessions are summed.
  - Lost packets lose no energy.
- **Cell:**
  - V × I from the bench cycles (10 Hz), held to the next cycle.
  - Steps longer than 0.5 s, or with a missing value or a voltage outside 2.5–4.5 V, are skipped
    and reported as gaps.
  - Currents below 0.02 A count as zero.
  - On the 2026-11-25 15:13 run, the same rule in Ah agrees with the ESP32 firmware's coulomb
    counters within 0.06 %.
- **Scope:** the totals follow the run scope of Page 2 (FULL RUN, or PARTIAL RUN when the
  dashboard attached without `--from-start`).
- **Resets:** a restarted log file resets the matching total.

**Display rules:**
- A value is drawn as a live measurement only while it is fresh.
- A stale value is dimmed and labelled `STALE` with its age.
- A value of an ended run is labelled `LAST VALUE`.
- A value that is not recorded shows `NOT AVAILABLE` with the reason.
- When the data is not live, the plots end at the last data time and are dimmed, so old data is
  never drawn as current.
- When a newer run appears, everything from the previous run is cleared at once and a banner
  names the new run.

**Structure:**
- `MainPageModel` turns a snapshot into texts and status roles. It is plain Python and is tested
  without a window.
- `LiveSource` polls the logs on a thread.
- `PAGES` lists the pages: Page 1 Main Battery Dashboard and Page 2 Math / Validation.

### Page 2: Math / Validation

An engineering page for the final tests. It shares the one log reader with Page 1.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --page2-window --geometry2 1920x1080+1920+0
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --run <run folder> --from-start
```

**Options:**
- **`--page2-window`:** shows Page 2 in its own window, e.g. on a second monitor. Closing that
  window leaves the main window and the bench running.
- **`--from-start`:** reads the run from its beginning, so the metrics cover the whole run.
  Without it, only the last 4 MB of each log are read on attach.

**Metric scope chip** (top of Page 2):
- **`FULL RUN`:** the metrics cover the run from its first record.
- **`FULL RUN (READING HISTORY)`:** the history is still being read, about 2 MB per log per poll,
  and the metrics are incomplete until then.
- **`PARTIAL RUN`:** the dashboard attached to a running bench without `--from-start`. Older data
  was skipped and the metrics cover only the part read since then.

The note below the panels repeats the scope ("since the start of the run" or "since the
dashboard attached"). After a log restart or a run change, the new log is read from its first
byte.

**Panels:**

| Panel | Content |
|---|---|
| Current tracking [mA] | N, MAE, RMSE, max, P95 and bias of measured − requested for all valid samples, steady request (held within 50 mA for 1 s) and transient samples. Also measured − applied and applied − requested. Estimated delay (shown only when the best lag is not at the 0/1 s search edge). Labelled a tracking error, not instrument accuracy |
| Power scaling | Latest valid sample, one row per stage with the change it caused (see below). Plus gain check (median ratio vs configured gain), stage-clamp, e-load-saturation and slew-limited fractions |
| Battery sensing / KCL | ESP32 CH1/CH2/CH3 and cell voltage (MEASURED, or MOCK in mock runs); KCL residual now and over the run (median, p95); CH1 vs the commanded setpoint (slope, offset; consistency only); pre-arm offsets. BK8500 and PSU readback are NOT AVAILABLE |
| SOC / SOP validation | CC-SOC; last `OCV CHECK` (difference in %p and qualification, marked an independent estimate, not ground truth); SOP maximum discharge power and current; voltage and SOC-budget constraints; SOP model validity (VALID / NOT VALID) and limiting reason (Rint model, SOC RESERVE, VOLTAGE FLOOR, TEMP. RANGE; the `cell_sop.py` code in the detail); candidate OCV, labelled MODEL EST. (the OCV curve at the CC-SOC, not a rested OCV measurement); requested and applied propulsion; share of samples limited by SOP vs by the limiter state; limiter and propulsion chips as on Page 1 |

**Power-scaling stages:**
1. TORCS raw demand: simulated, aligned to the command time.
2. × gain: commanded.
3. Stage clamp: commanded.
4. E-load saturation: computed from the logged e-load target.
5. Slew limit: computed from the logged setpoint.
6. Measured: ESP32 CH3.

**Plots:**
- Current chain: TORCS raw, × gain, clamped, setpoint, measured.
- Tracking error (mA).
- KCL residual (mA).
- CC-SOC with `OCV CHECK` points.
- SOP current limits.
- Propulsion fraction.

**How the metrics are computed:**
- `bench_validation.ValidationAccumulator` is registered on the live reader with
  `BenchLive.add_listener`. It receives every control record and TORCS sample once, in file order.
- It keeps running sums and fixed-size histograms, so nothing is re-analysed per refresh and memory
  does not grow with run length. A summary takes about 4 ms on the largest 2026-11-25 run.
- The metrics are reset when the run changes or a log is restarted.

**Definitions:** the same as the offline analysis (`analyze_bench_run.py`):
- valid sample;
- "as of" command alignment (0.2 s);
- steady-request rule;
- delay search (0–1 s, 10 ms);
- KCL residual;
- CH1 steady-setpoint rule and fit;
- stage clamp, e-load saturation, gain check;
- SOP-vs-limiter split.

**Agreement with the offline analysis:** checked on every 2026-11-25 run.
- **Exact:** sample counts, MAE, RMSE, maximum, bias, delay (best lag and RMSE), CH1 slope and
  intercept, clamp, saturation and limit fractions.
- **Within a quarter of a milliampere:** P95, medians and offsets, which use 0.5 mA histogram bins.
- **Within 5×10⁻⁴:** the gain median.

**OCV CHECK display rule (both layouts, 2026-11-29):** only `qualified` and `approximate` checks are
shown as an OCV-based SOC. An `unqualified` check (not at rest, rest too short, stale, ...) is not
an SOC check: it is not plotted, and its row reads "not an SOC check" with the reasons in the detail.
Display only; `ocv_check.py` and the recorded `OCV_CHECK` events are unchanged.

## Three-page dashboard (`--layout 3page`)

The same read-only dashboard with a three-page layout for driving and the demo video
(`bench/battery/bench_dashboard3.py`). The two-page layout above stays the default and the fallback.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --layout 3page --from-start
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --layout 3page --run <run folder> --from-start
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --layout 3page --geometry 1920x1080+0+0
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --layout 3page --page2-window --geometry2 1920x1080+1920+0
```

- All two-page options work. With `--layout 3page`, `--page2-window` shows Pages 2 and 3 in a second
  window (its own tabs) that shares the one log reader.
- The window is DPI-aware: `--geometry 1600x900` means 1600×900 physical pixels on a 125 % display.
  Text and plots scale with the window size given (1.0 at 1600×900, 1.2 at 1920×1080).
- **Fallback:** close the window and start `bench_dashboard.py` without `--layout`. Both layouts
  only read the logs, so they can also run side by side, and closing or restarting either does not
  affect the bench (checked with the mock bench, see below).

**Header (all pages):** RUN MODE and DATA are separate indicators.
- RUN MODE: `HARDWARE`, `MOCK BENCH` (`--device mock`), or `REPLAY · RECORDED` when the run folder
  holds `REPLAY.json` (written by `replay_run.py`).
- DATA: `LIVE` / `STALE` / `WAITING` / `ENDED`. In a replay `LIVE` reads `PLAYBACK` and `STALE`
  reads `PAUSED`, and measured values are labelled `MEASURED (RECORDED)`.
- Run name and run time (since the first control record).

**Page 1 — Main** (large numbers for driving and video):
- Tiles: cell SOC (`CELL SOC (CC ESTIMATE)`: the Coulomb-counted cell SOC, not the pack), available
  propulsion with the cell SOP in W, speed with the inferred direction, cell temperature (NOT
  AVAILABLE without a sensor), accelerator/brake bars, DRIVE / REGEN / COAST with the regen source.
- Simulated Tesla pack and physical test cell cards: power, current and SOC (pack) or voltage
  (cell), run energy totals. Values are magnitudes with a CHARGING / DISCHARGING / IDLE badge from
  each source's own sign rule (pack + = discharging, cell + = charging); display only, the logs and
  the bench keep their signs.
- Graphs: available propulsion (applied fraction, SOP request, accelerator, limited shading); pack
  and cell power (+ = discharging, REGEN bands) with accelerator/brake strips on the same time axis.
- One warning line (the most severe status; the replay notice when there is none) and short status
  chips (ESP32, TORCS, BENCH, PROPULSION, metrics scope).

**Page 2 — Modeling & Estimation:**
- CC-SOC, initial SOC and method, last `OCV CHECK` (values only when qualified or approximate),
  SOC history (cell CC-SOC, simulated pack SOC, OCV points: filled = qualified, hollow =
  approximate; no corrected curve, no SOC correction).
- SOP: cell SOP W, requested/applied fraction, share of samples limited by SOP.
- "Allowed current = min of three": `I_max`, `I_V` (voltage floor), `I_SOC` (reserve budget) as
  bars. **BINDING** is the smallest of the logged currents (when the run config has no `I_max`, an
  SOP current below both `I_V` and `I_SOC` is the `I_max` ceiling). The model's own `sop_reason` is
  shown separately: it says VOLTAGE_FLOOR / SOC_RESERVE only when that constraint is 0 A.
- The SOP temperature is the configured assumption (25 °C on the bench), not a measurement.
- Graphs: cell voltage with `V_min` (SOP config; the bench `v_min` limit for older configs) and the
  model OCV(CC-SOC); SOP current limits; propulsion fraction.
- The equations as implemented (`cell_soc.CoulombCounter`, `ocv_check.py`, `cell_sop.RintEstimator`,
  `vehicle_mapping`, `battery_feedback`) and their variables from this run's config (NOT AVAILABLE
  when the run did not record them, e.g. the 2026-11-25 runs).

**Page 3 — Bench & Electrical:**
- Current chain of the latest valid sample: TORCS raw → × gain → stage clamp → e-load saturation →
  slew (setpoint) → measured CH3, with the change per stage and gain/clamp/saturation/slew counters.
- Graphs: requested / setpoint / measured cell current (+ the TORCS raw and × gain traces), tracking
  error, KCL residual with the configured tolerance.
- Tracking metrics (N, MAE, RMSE, P95, max, bias): all valid samples, steady request, transient,
  discharge request and charge request (split by the request sign, not by the vehicle drive state),
  measured − applied, applied − requested; delay estimate; metrics scope.
- ESP32 sensing (CH1 e-load, CH2 PSU, CH3 cell, voltage, CH1 vs setpoint), KCL residual
  `I_PSU − I_e-load − I_cell`, pre-arm offsets.
- Instruments: BK8500 setpoint (COMMANDED); BK8500 readback (MEASURED, or NOT AVAILABLE when the
  run did not enable it); BK8500 − CH1 steady mean offset and RMSE with a status line (readback
  state, steady and all-pair metrics, sign check); PSU CC setting from the run config (CONFIG: set by
  hand, not commanded); PSU readback NOT AVAILABLE.
- Graph: BK8500 − ESP32 CH1 [mA] per readback (steady pairs coloured, pairs during a setpoint change
  grey), or a note that the run has no readback.
- Page 1 also has a cell temperature graph that plots only valid sensor readings and otherwise reads
  NOT AVAILABLE.
- Data sources: age and LIVE / STALE / PLAYBACK of each stream, bytes skipped at open, invalid lines,
  reader errors.

**Structure:** `bench_dashboard3.py` reuses `bench_live` (one reader), `bench_validation` (the metrics),
and the two-page display models (`MainPageModel`, `MathPageModel`). It adds display rules only
(`run_mode`, `directed`, `binding_constraint`, the OCV rule, `SocEventCounter` for SOC re-anchor and
clamp events in the control log). Plot histories and the metrics summary are read only when the plots
are redrawn (every `--plot-ms`), so the 3-page window uses less CPU than the two-page one.

**Replaying a recorded run** (`bench/battery/replay_run.py`): copies a run into a new folder,
re-timed to this PC's clock, and writes `REPLAY.json` first. The source is only read; the
destination must be new and outside the source (use a scratch folder, not `.local/battery-bench`).
Each log keeps its own record order; only host timestamps change. `esp32/summary.json` is copied
after the last record, so the copy ends as ENDED like the bench.

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/replay_run.py .local/battery-bench/<run> <scratch folder> --start-s 150
& .\.venv-bench\Scripts\python.exe -B bench/battery/bench_dashboard.py --layout 3page --run <scratch folder> --from-start
```

**Checked without hardware (2026-11-29):**
- Unit and hidden-window Tk tests: `test_bench_dashboard3.py` (models, run mode, OCV rule on both
  layouts, binding constraint, config values, replay tool, tabs, second window, reader error and
  recovery, run change, memory over 240 s of data).
- Real-time replay of the 2026-11-25 15:13 run at 1600×900 and 1920×1080: all pages update; values
  as recorded.
- Mock bench (`--device mock --demand manual`) with the 3-page window as its own process: killed
  and restarted while RUNNING, the bench kept running and logging; the two-page fallback ran beside
  it; the bench exited normally.
- CPU on the replay (one core, Tk thread and reader together): about 34–37 % for 3 pages versus
  51–58 % for the two-page window; about 390 MB private memory with `--from-start` on the 19-minute run.

**Not yet checked:** beside a live hardware run (real ESP32 timing, BK8500), on the lab PC's display
scale, and with TORCS + bench + dashboard on one PC at the same time.

## Unified battery SOC and one pack-to-cell scaling

Opt-in (`--unified-soc`, `--power-ratio`); without them the bench behaves as on 2026-11-25.

**One scaling** (`bench/battery/power_scaling.py`, `--power-ratio r`). It replaces experiment scale
0.06 × `--demand-gain` with one ratio, applied once by the TORCS receiver (bench gain 1):

```
r      = P_cell / (P_pack · E_cell / E_pack)      fraction of the energy-equivalent load
k_eff  = r · E_cell / E_pack                      cell W per Tesla pack W
I_req  = −P_pack · k_eff / V_nom                  cell current request (+ = charging)
E_virt = E_pack / r                               Tesla battery energy one cell represents
```

- E_cell = 3.65 V × 3.5 Ah = 12.775 Wh, E_pack = 50 kWh. r = 0.27 gives k_eff = 6.90×10⁻⁵ and
  E_virt = 185 kWh, the same currents as 0.06 × 4.5: 220 kW → −4.16 A, 100 kW → −1.89 A,
  −51 kW regeneration → +0.96 A.
- r = 0.27 is the largest ratio within the approved envelope: maximum regeneration stays below the
  +1 A charge limit set by the 1 A PSU, full propulsion stays below 5 A, and the cell SOP at the 5 A
  ceiling still allows full Tesla power at mid and high SOC.
- The receiver's cell bounds become the bench stage limits, so the telemetry `cell_current_command_A`
  and the HUD frame use the same ratio and limits as the bench (before, they used 0.06 and −2/+1 A
  while the bench used × 4.5 and −5/+1 A). E-load saturation and slew are still applied by the bench
  only; the dashboard shows them in the current chain.
- The Tesla vehicle model is unchanged (mass, drag, motor, pack power). Only the battery energy is
  scaled: one cell SOC point is E_virt / 100 = 1.85 kWh of Tesla energy, so the range reads about
  3.7 times longer than a 50 kWh pack. Because the request uses the nominal voltage, the cell's
  Coulomb-counted SOC is proportional to the Tesla pack energy (2026-11-25 15:13: predicted −7.2 %p,
  measured −7.5 %p).

**Unified SOC** (`--unified-soc`, needs `--propulsion-feedback` and `--power-ratio`): the measured cell
CC-SOC is the single source of truth for the vehicle battery.
- Each feedback packet is `APS380POWER2` and carries the observer SOC; TORCS runs with
  `APS380_CELL_SOC=1` and uses the latest valid SOC for the propulsion energy gate, regeneration
  headroom, the brake-regen SOC taper and its own battery SOC (`docs/vehicle-power-limiting.md`).
- TORCS never integrates the cell (no double counting); it echoes the SOC it used (`battery_soc`),
  recorded as `vehicle_limit_battery_soc`, with `battery_state_source` = `cell`.
- SOP → propulsion fraction → motor torque is unchanged; with r = 0.27 the fraction falls below 1 at
  about 32 % SOC (0.84 at 20 %, 0.73 at 15 %, 0 at the 12 % reserve).
- Stale or invalid feedback: unchanged (`FAULT_STALE` after 0.5 s, `FAULT_INVALID`, `RESET POWER`).
  TORCS keeps the last valid SOC; propulsion is zero while latched.
- Not covered on hardware: the charge-side SOP (`--charge-sop`, mock only). Without it, full regeneration
  (+0.96 A) predicts more than 4.18 V from about SOC 0.81 (Rint, candidate OCV), so regeneration tests on the
  real bench should start below about 75 % SOC. Temperature is assumed, R0/OCV are unvalidated assumptions.

**Checked in TORCS (AI driver + MOCK bench, 2026-11-30; no real cell):** TORCS `soc` = echo = observer SOC
(difference ≤ 3×10⁻⁶) at initial SOC 0.80 / 0.15 / 0.95 / 0.50; propulsion fraction 0.73 at SOC 0.15 with
motor torque = available × pedal × fraction (relative error < 10⁻⁶) and 0→30 km/h in 10.8 s instead of
7.5 s (torque derating at launch, not the power ceiling; see `docs/rint-sop.md`); `FAULT_STALE` after `STOP` with the SOC held. Friction stop (brake 0.35, accelerator neutral):
motor regeneration −35.17 Nm at cell SOC 0.50 and −14.26 Nm at 0.95 (taper 0.405 → 14.25 Nm expected),
same stop time (4.08 s, friction makes up the difference). With the options off, the 11/25 path
(`--demand-gain 4.5`, independent pack model) runs unchanged.

**Not validated on hardware; unresolved safety issues remain.** This feature does not change any
protection and is not a hardware-validated or unrestricted-use mode:
- Unified SOC and current tracking have been validated with mock hardware only (MockBench cell, TORCS AI).
- Higher-current behaviour (about −4 A at full propulsion) has not been validated on a real cell with
  this feature.
- The e-load may retain its last setting after ESP32 communication loss (limitation 3 above, not fixed).
- Temperature protection is disabled (limitation 1 above): an operator must watch the cell temperature.
- The approved limits are unchanged (discharge 5 A, charge 1 A, e-load 6 A, PSU 1 A CC); nothing here
  prepares or enables a 10 A test.

## Run-to-run SOC continuity

A final driving test spans several bench runs. The Coulomb-counted SOC only continues across
them if each run starts where the previous one ended.

**`SOC_FINAL` (written at shutdown):**
- **When:** every `--propulsion-feedback` run writes one `SOC_FINAL` event to `control.jsonl`. It
  happens after the devices are closed and before the log is saved, so no sample can follow it.
- **Contents:**
  - the final CC-SOC at full float precision (never a rounded display value);
  - the last sample's `t_ms` and wall time, and the end wall time;
  - the bench state at exit;
  - the initial SOC, its method and qualification, and the chain origin;
  - capacity, SOP parameters, OCV reference id, device;
  - the observer counters.
- **Console:** prints the value and the next command, e.g.
  `Next run: --continue-from "<run folder>" (same as --initial-soc 0.3100012345)`.
- **No valid value:** with no observer, no integrated sample, or a non-finite SOC, the bench writes
  `SOC_FINAL_UNAVAILABLE` with the reason instead of a value. A run without propulsion feedback
  writes neither. For example, a run quit with the PSU off and no cell attached sees only 0 V and
  has no valid sample. Such a run did not use the cell, so continue from the run before it.
- **Which value:** the observer changes only on a valid ESP32 sample, so the recorded SOC is the
  value after the last valid sample. Its time is `last_sample_wall_time`.
- **Exit states:** every normal exit ends in OFF or DISARMED, because `QUIT` is only accepted there.
  - OFF after STOP and PSU off.
  - OFF after STOP and a confirmed `DISCONNECTED` probe.
  - OFF after a fault stop and PSU off.
  - DISARMED if the bench was never armed.
  
  A forced exit (second Ctrl+C) or a crash outside these states is recorded with
  `exit_clean: false`. The e-load may still hold its setpoint then.
- **Errors:** an error while writing the record is logged as `SHUTDOWN_ERROR` (stage `SOC_FINAL`).
  It does not stop the shutdown or the saving of `control.jsonl`.

**`--continue-from <previous run folder>`** starts the next run from that `SOC_FINAL`:
- It is mutually exclusive with `--initial-soc` and `--initial-ocv-V`, and needs `--propulsion-feedback`.
- `config.json` records:
  - `feedback.soc_init.method = carried_from_previous_run` and `qualification = carried`;
  - the previous run name, folder, `control.jsonl` path and SHA-256;
  - the previous final SOC and end time;
  - the unobserved interval;
  - the inherited chain origin (the run where the chain was first anchored, with its method);
  - the warnings.
- Every run now also records `started_wall_time` in `config.json`.
- All checks run before any port or output file is opened. **The bench refuses to start when:**
  - **Missing or unusable record:**
    - the folder or its `control.jsonl` is missing;
    - a line is not valid JSON;
    - there is no `SOC_FINAL`, or there are several;
    - ESP32 samples follow `SOC_FINAL`;
    - the schema is unknown;
    - the SOC is outside [0, 1];
    - the end or last-sample time is invalid, or the last sample is after the end.
  - **Unclean exit:** the previous run exited in a state other than OFF/DISARMED, so current may
    have kept flowing.
  - **Incompatible setup:** device, `capacity_Ah` or OCV reference differ. Other SOP parameter
    differences are only warnings: the SOC carries over, the SOP limit behaves differently.
  - **Time order:** the previous run ends in the future, or `--continue-from` names the folder of the
    run being started.
  - **Skipped run:** another run in the same parent folder started after the previous run ended and
    connected the cell. This includes a second run continuing from the same run, and continuing
    from an older run. The error names the run(s) and says whether to continue from the latest
    one or re-initialize.
- **Warnings (start allowed):**
  - Always: the unobserved interval, counted from the previous run's last valid ESP32 sample, not
    from its program exit. Charge in that time is not recorded, and the SOC is not corrected for it.
  - Also when:
    - more than 24 h have passed;
    - the previous run ran more than 2 s past its last valid sample (link lost or invalid values);
    - the previous run had ESP32 gaps or reboots;
    - its SOC hit the 0/1 clamp, so the carried value is a bound;
    - another run's start time cannot be determined.

**Recommended procedure for a test day:**
1. Anchor the first run from a measured rest voltage: `--initial-ocv-V <V> --initial-rest-s <s>`.
2. Start every following run with `--continue-from <previous run folder>`.
3. Keep every run that touches the cell in feedback mode; a run without CC breaks the chain.
4. Start the bench before connecting the cell. Leave the cell disconnected between runs.
5. Use `OCV CHECK` at rests to compare CC-SOC and OCV-SOC (record only).

**Continuity classes in `runs_overview`** (`analyze_bench_run.py`):

| Class | Meaning |
|---|---|
| `START` | First run with a CC-SOC; earlier runs without CC that used the cell are listed |
| `CHAINED` | Starts exactly where the previous CC-SOC run ended: carried from it, or a typed value within 0.05 %p (link not recorded) |
| `REANCHORED_OCV` | Re-initialized from an OCV reading; the jump is a CC vs OCV disagreement, not an error |
| `REDECLARED` | Started from a value that does not match the previous final SOC |
| `BROKEN_CHAIN` | A run without CC used the cell in between, or the carried link skips a run |
| `NO_SOC` / `NO_DATA` | The run has no CC-SOC, or no ESP32 cycles |

A chain is never shown as verified across a run without a CC-SOC that connected the cell.

**Limits:**
- Carrying the SOC preserves the Coulomb count, not its accuracy. Offsets and the capacity
  assumption accumulate along the chain, so `OCV CHECK` comparisons remain necessary.
- Charge between runs and before the bench starts is unknown.
- Older runs (before this feature) have no `SOC_FINAL` and cannot be continued.

## Charge-side SOP and lift-off SOC taper (mock only)

**Mock/simulation only; not validated on the EVE cell; refused with `--device hardware` until reviewed.**
`--charge-sop` (needs `--propulsion-feedback`) adds a Rint charge limit to the propulsion feedback: the charge
current that keeps OCV + I x R below V_max with the discharge SOP's margins, I_chg = min(I_max, voltage
ceiling, SOC headroom), with I_max = min(1 A, `--charge-max-A`) and V_max = min(4.18 V, `--v-max`). It is sent
to TORCS as a charge availability (APS380POWER3/4, `APS380_CHARGE_LIMIT=1`) that caps the regeneration shaft
power of lift-off and brake-pedal regeneration alike; when the feedback is not ACTIVE no regeneration is
allowed. Equations, mapping and assumptions: `docs/rint-sop.md` ("Charge-side SOP"). The lift-off
regeneration now also follows the existing 0.90-0.98 SOC taper (independent of `--charge-sop`).

Run (mock bench + TORCS AI):

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/battery_bench.py --device mock --demand torcs --torcs ai `
  --power-ratio 0.27 --propulsion-feedback --unified-soc --initial-soc 0.80 --charge-sop `
  --torcs-profile-dir <scratch folder> --command-hz 20 --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6
```

Results (2026-11-30, simulation and mock only):

- **TORCS E2E (mock bench, 2026-11-30), r = 0.27, unified SOC, 1 A charge stage.** A straight-line test driver
  (scratch, not committed) accelerated to 100 km/h, then released the accelerator (lift-off) or released it and
  braked at 0.35 until stopped. MockBench does not model the OCV, so the terminal voltage below is the Rint
  prediction OCV(SOC) + I x 0.1 ohm on the candidate curve, from the logged charge request.

  | Scenario | SOC | Charge SOP | Allowed I | Max charge request | Max regen | Predicted V max | Stop from 100 km/h |
  |---|---|---|---|---|---|---|---|
  | brake 0.35 | 0.50 | on / off | 1.00 A / – | 0.958 / 0.958 A | 60.0 / 60.0 kW | 3.90 / 3.90 V | 129.40 / 129.43 m |
  | brake 0.35 | 0.80 | on / off | 0.394 A / – | **0.394** / 0.958 A | 24.9 / 60.0 kW | **4.11** / 4.17 V | 163.4 / 129.4 m |
  | brake 0.35 | 0.95 | on / off | 0 / – | **0** / 0.535 A | 0.35 / 33.7 kW | **4.16** (OCV) / **4.21** V | 243.2 / 181.8 m |
  | lift-off | 0.50 | on | 1.00 A | 0.958 A | 60.0 kW | 3.90 V | 222.75 m (off at 0.80: 222.76 m) |
  | lift-off | 0.80 | on / off | 0.392 A / – | **0.394** / 0.958 A | 24.9 / 60.0 kW | **4.11** / 4.17 V | 365.8 / 222.8 m |
  | lift-off | 0.95 | on / off | 0 / – | **0** / 0.373 A | 0.35 / 23.6 kW | **4.16** (OCV) / 4.19 V | 1330 / 480 m |

  - With the charge SOP on, every regenerating sample's charge request stayed at the allowed current (largest
    excess 2e-5 A, one 20 ms packet of SOC lag); the recovered power sat exactly at the native cap
    (charge availability x 60 kW). Where the SOP does not bind (SOC 0.50) the run equals the OFF run.
  - Without it, SOC 0.95 regeneration predicts 4.19-4.21 V: the lift-off/brake SOC taper alone does not keep
    the cell below 4.18 V; at 0.80 the 4.17 V prediction leaves no margin.
  - **Deceleration changes.** Friction braking is unchanged (the pedal's friction request and the existing
    compensation of the brake-pedal regeneration share), but the removed **lift-off** regeneration is not
    replaced by friction. With the brake at 0.35 the stop from 100 km/h grew from 129 m to 163 m at SOC 0.80
    and 243 m at 0.95 (charge SOP on), and to 182 m at 0.95 with only the lift-off taper. A real EV at a full
    battery also loses lift-off regeneration; blending friction for that shortfall is not implemented.
  - Discharge side unchanged: AI runs at SOC 0.25 with the charge SOP on gave propulsion fraction 0.934 (same as
    before); the AI runs (SOC 0.50/0.80/0.95, 120 s) braked too little to exercise regeneration.

Relation to the open safety items: the charge SOP runs only while the bench is RUNNING with fresh ESP32 data,
and it limits what TORCS asks for, not what the e-load holds. It does not address the e-load keeping its
last setpoint after an ESP32 loss (limitation 3) or the program exit path; both remain open.

## Temperature-dependent SOP candidate (mock only)

**LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V.** Opt-in and refused with `--device
hardware`: it is not connected to physical battery control. The model and its sources are in
`docs/rint-sop.md` ("Literature-based temperature candidate").

- R(T) = R_fixed + R_cell,25 · k(T) in the Rint SOP; k(5 C) = 1.58, k(25 C) = 1, k(40 C) = 0.74 from Zatta et
  al., Batteries 2024, 10, 248 (four comparable NMC 18650 cells, not the EVE cell); supported 5–40 C.
- R_cell,25 = 30 mΩ of the 0.1 Ω bench R0 is an assumption (`--candidate-cell-resistance-ohm` changes it);
  wiring, shunt and contacts stay fixed. At 25 C the SOP equals the existing one.
- The temperature is injected on the mock bench (`--mock-temperature-C`, console `MOCK TEMP <C>|NAN|FAULT|OK`)
  and shown as INJECTED (MOCK). An unusable temperature (NaN, RTD fault flag, older than 2 s, outside 5–40 C)
  makes the SOP invalid with its reason: no substitute temperature, fraction 0, FAULT_STALE, then RESET POWER.

Run (mock bench + TORCS AI, scratch AI profile):

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/battery_bench.py --device mock --demand torcs --torcs ai `
  --power-ratio 0.27 --propulsion-feedback --unified-soc --initial-soc 0.25 `
  --temperature-sop-candidate --mock-temperature-C 5 --torcs-profile-dir <scratch folder> `
  --command-hz 20 --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 --slew-A-per-s 5
```

Results (2026-11-30, simulation and mock only):

- **TORCS E2E (mock bench + TORCS AI, scratch profiles, 2026-11-30), r = 0.27, unified SOC, assumed cell
  share 30 mΩ.** TORCS motor torque equalled available x pedal x applied fraction in every run (median and
  p95 relative error 0.0000).

  | SOC | Injected T | R_eff | Cell SOP | Fraction | Binding | AI launch 0→30 km/h | Full pedal 35→95 km/h |
  |---|---|---|---|---|---|---|---|
  | 25 % | 5 C | 117.5 mΩ | 12.2 W | 0.806 | voltage floor | 9.60 s | 4.20 s |
  | 25 % | 25 C | 100.0 mΩ | 14.2 W | 0.934 | voltage floor | 8.14 s | 3.63 s |
  | 25 % | 40 C | 92.3 mΩ | 15.0 W | 0.992 | current ceiling | 7.62 s | 3.43 s |
  | 25 % | candidate OFF | 100 mΩ | 14.2 W | 0.934 | – | 8.16 s | 3.63 s |
  | 30 % | 5 / 25 / 40 C | 117.5 / 100 / 92.3 mΩ | 13.2 / 15.1 / 15.3 W | 0.873 / 0.993 / 1.000 | – | 8.78 / 7.62 / 7.56 s | – |
  | 80 % | 5 / 25 / 40 C | – | 16.9–17.5 W | 1.000 | current ceiling | 7.54 s (all) | 3.40 s (5 and 25 C) |

  - The AI launch used about 24 % pedal. The full-pedal runs used a scratch test driver (accelCmd = 1.0 from
    30 to 100 km/h on a long straight; not committed): pedal 1.000 in all 200–248 samples, maximum motor
    power = fraction x 202 kW, torque / (available x fraction) = 1.0000 ± 6e-8. A fully pressed accelerator
    does not bypass the limit.
  - Launch and part-pedal time differences come from the native **torque derating** (the fraction scales
    the pedal torque at every speed), not from reaching the cell's maximum-power ceiling: at launch the
    motor power is far below fraction x 202 kW. See `docs/rint-sop.md` ("Torque derating, not a
    maximum-power cap").
  - A 25 → 5 C switch changed the fraction (0.993 → 0.873) without a latch. NaN or an RTD fault flag cut propulsion to 0
    (FAULT_STALE within 0.5 s); after a valid temperature, RESET POWER restored it.

Offline sweep: `bench/battery/temperature_sop_sweep.py --output-dir <dir>` (fraction and SOP vs SOC at 5/25/40 C,
onset vs assumed cell share). Preserved outputs: `bench/battery/evidence/2026-11-30_temperature_sop/` (summaries,
figures) and, outside the repository, `APS380-main/artifacts/2026-11-30_software_validation/` (all raw run
folders, SHA-256 manifests).

## BK8500 measured-current readback

Optional (`--eload-readback-hz`, default 0 = off): the bench polls the BK8500's own measured
current and logs it as `eload_readback` records in `control.jsonl`, so the e-load branch has two
measurements: the BK8500 and ESP32 CH1. It exists for analysis only. **It is not a safety
mechanism**: control and safety never read it, and it changes nothing in the e-load command path.

- **Scheduling:** one 0x5F query per poll, no retry. In RUNNING a query starts only if the time left
  before the next scheduled e-load command is longer than the expected query time, and the serial
  timeout is capped to that slot (at most 0.1 s). Polled in RUNNING, DISARMED and OFF; never in
  STARTING or SAFE_HOLD, where the e-load follows each ESP32 sample.
- **What it can delay:** the bench loop is single-threaded, so an ESP32 sample that arrives during a
  query is checked when the query returns: at most one slot (under one command period, 50 ms at
  20 Hz; the ESP32 stale limit is 0.5 s). E-load commands keep their schedule.
- **Self-stop:** a timed-out query (its late reply could reach the next command), three consecutive
  errors, or three commands made late stop the readback for the rest of the run
  (`ELOAD_READBACK_DISABLED`, with the reason). The run continues unchanged.
- **Serial budget:** commands + readbacks may use at most half of the line time and the readback
  rate at most half of `--command-hz` (≤ 10 Hz). With `--command-hz 20` this needs
  `--eload-baud 38400`; the 9600 default is refused.
- **Signs and time:** both readings are positive for current into the e-load;
  difference = BK8500 − CH1. A readback is stamped at the midpoint of its query (± query time / 2)
  and paired with the nearest ESP32 sample within 75 ms. Steady pairs (setpoint unchanged for 0.5 s)
  carry the offset statements; other pairs also contain timing differences.
- **Outputs:** live (`bench_live` `readback` group; Page 3 rows and graph), `bench_validation`
  (`bk8500_vs_ch1`), and the offline analysis (`instrument_readback` in `summary.json`,
  `readback_pairs.csv`, `readback_vs_ch1.png`, a line in `report.md`). Runs without readback say
  so; the commanded setpoint is never used in its place.
- **Status:** unit tests and mock bench runs only. With readback at 5 Hz the mock bench had the same
  command intervals as without it (median 49.1 ms, max 55.1 vs 54.8 ms). **Not yet run with the
  BK8500**: its real query time, its sampling inside a query and the agreement with CH1 are unknown.
  Neither instrument is a calibrated reference, so the difference is agreement, not absolute error.

Example (supervised hardware run, readback at 5 Hz; everything else as below):

```
... --eload-baud 38400 --command-hz 20 --eload-readback-hz 5 ...
```

Check `STATUS` (readback counts, max query time, STOPPED reason) during the first minutes.

## Running

The default run is mock mode (no ports):

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/battery_bench.py --device mock
```

Hardware mode refuses to start without explicit ports, both confirmation flags and the
typed phrase `ARM BATTERY`. Run it only under supervision, following the limitations above.
The command used on 2026-11-25 was:

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/battery_bench.py --device hardware `
  --esp32-port COM11 --eload-port COM10 --eload-baud 38400 --command-hz 20 `
  --demand torcs --torcs g29 --demand-gain 4.5 `
  --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 `
  --propulsion-feedback --initial-ocv-V 3.70 `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

`--initial-ocv-V 3.70` was reused for every run that day, which reset the SOC each time (see
"Run-to-run SOC continuity"). For later runs on the same cell, replace it with
`--continue-from <previous run folder>`.

With the unified battery SOC and the single scaling (same currents as `--demand-gain 4.5`; see
"Unified battery SOC and one pack-to-cell scaling"). This combination has not been run with the real
cell yet; run it only under supervision, with the limitations above still in force:

```
& .\.venv-bench\Scripts\python.exe -B bench/battery/battery_bench.py --device hardware `
  --esp32-port COM11 --eload-port COM10 --eload-baud 38400 --command-hz 20 `
  --demand torcs --torcs g29 --power-ratio 0.27 `
  --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 `
  --propulsion-feedback --unified-soc --initial-ocv-V <rested voltage> `
  --confirm-psu-1A-vlimit --confirm-fuse-and-operator
```

Dashboard beside it: `bench_dashboard.py --layout 3page --from-start` (or without `--layout` for the
two-page fallback).

Console commands:
- Start and stop: `ARM BATTERY`, `CONNECTED`, `STOP`, `DISCONNECTED`, `QUIT`
- Control: `SET <A>` (manual mode), `NEUTRAL`
- Info and feedback: `STATUS`, `OCV CHECK`, `RESET POWER`

Live plot from the bench log (no serial port opened):

```
& .\.venv-bench\Scripts\python.exe -B bench/esp32/esp32_plot.py --follow-log
```

Standalone ESP32 check (listen-only; COM10 is refused):

```
& .\.venv-bench\Scripts\python.exe -B bench/esp32/esp32_monitor.py --port COM11 --duration 60
```

Outputs go to `.local/battery-bench/<timestamp>/` and `.local/esp32-sessions/<timestamp>/`
(git-ignored).

## Tests

```
& .\.venv-bench\Scripts\python.exe -B -m unittest discover -s bench/esp32 -p 'test*.py'
& .\.venv-bench\Scripts\python.exe -B -m unittest discover -s bench/battery -p 'test*.py'
```

## Next steps (not done)

- Fix the RTD wiring and re-enable `ENABLE_RTD`. Add a temperature check to the bench.
- In `ESP32_STALE`, drive the e-load to a safe value instead of holding the last setpoint
  (limitation 3), and correct the console message.
- Trigger the firmware current and voltage alarms on hardware. Add a firmware sequence number or boot ID.
- Confirm the firmware thresholds with the firmware owner.
