# APS380 Software Feature Report

Driver-in-the-loop battery test platform: a TORCS Tesla Model 3 model, driven with a Logitech G29, sets the
load of one EVE INR18650/35V cell on a bench (hand-set PSU 1 A, BK8500 e-load, ESP32 current/voltage
sensing). The measured cell state feeds back into the vehicle's available propulsion.

Status as of 2026-11-30, branch `feature/unified-soc` (commit `8883e5f` plus uncommitted work). Based on the
code and tests in this repository; the detailed per-feature record is `docs/software-feature-list.md`.

## Status labels

| Label | Meaning |
|---|---|
| **SW-tested** | Implemented; covered by automated Python/C++ tests or mock runs |
| **E2E (mock)** | Run end to end in TORCS with the mock bench: real simulator output, simulated battery side |
| **HW-run** | Exercised on the physical bench (2026-11-25). Means "ran correctly on hardware", not that a model or sensor was validated |
| **Needs HW** | Implemented, not yet run on the physical bench |
| **Mock-only** | Refused with `--device hardware`; simulation use only until reviewed |
| **Not implemented** | Not in the code |

Automated tests (2026-11-30, all passing): 737 Python tests and 388 native C++ checks; 20 Mock/TORCS runs for
the charge-side SOP and lift-off taper. **Passing software tests does not establish physical battery safety.**

## Feature table

| # | Feature | What it does | Implementation | Validation | Key limitations |
|---|---|---|---|---|---|
| | **1. TORCS / Logitech G29 integration** | | | | |
| 1.1 | Reduced-order EV powertrain | Tesla Model 3 RWD reference in TORCS: 404 Nm / 202 kW motor, 9:1 reducer, 50 kWh pack model, linear torque taper below top speed | Implemented | SW-tested, E2E (mock), HW-run (11/25) | Reduced-order; efficiencies and auxiliary load are assumptions |
| 1.2 | G29 driving | Bench launches TORCS with the saved, calibrated G29 profile | Implemented | HW-run (11/25) | Profile lives in `.local/tesla-profile` (machine-specific) |
| 1.3 | Keyboard and AI drivers | Keyboard pedal ramps; scripted AI driver for repeatable mock runs | Implemented | SW-tested, E2E (mock) | AI uses ~24 % pedal at launch |
| 1.4 | Reverse gear (D/R) | Gear change only when nearly stopped with the brake; 15 km/h, 25 % torque in reverse | Implemented | SW-tested, E2E (keyboard/AI mock) | **G29 reverse button not mapped/validated**; no gear field in telemetry |
| 1.5 | Live telemetry | 50 Hz UDP from the simulator to Python, logged per sample | Implemented | HW-run (11/25) | Reports written at shutdown |
| 1.6 | In-game HUD | Link state, speed, motor power (DRIVE/REGEN/COAST), pedals | Implemented | SW-tested, mock only | Shows no limiter state (use the dashboard) |
| | **2. Vehicle-to-battery power scaling** | | | | |
| 2.1 | Single pack-to-cell ratio (`--power-ratio 0.27`) | One scaling k = 0.27 x (cell energy / 50 kWh): +220 kW -> -4.16 A, -51 kW regen -> +0.96 A | Implemented | SW-tested, E2E (mock) | Needs HW; same currents as the 11/25 gain-4.5 path |
| 2.2 | Legacy gain path (`--demand-gain`) | Standard scale x gain (4.5 used on 11/25) | Implemented | HW-run (11/25) | Kept for reproducing 11/25 |
| 2.3 | Current request to e-load | E-load target = I_PSU - I_cell, clamped to stage limits, 5 A/s slew, 20 Hz | Implemented | HW-run (11/25) | Charge saturates when request > PSU current; transient lag ~0.2 s |
| | **3. Battery monitoring and Unified SOC** | | | | |
| 3.1 | ESP32 cell measurement | V and three currents (CH1 e-load, CH2 PSU, CH3 cell, charging positive) at 10 Hz | Implemented | HW-run (11/25) | 8 mA LSB; 1-2 LSB offsets not corrected |
| 3.2 | Coulomb-counted cell SOC | Integrates measured cell current on the ESP32 clock; gaps/reboots re-anchored, never integrated | Implemented | SW-tested, HW-run (11/25) | Capacity (3.5 Ah) and initial SOC are estimates |
| 3.3 | Unified SOC (`--unified-soc`) | The measured cell SOC is the TORCS battery state (no double integration) | Implemented, opt-in | SW-tested, E2E (mock) | Needs HW |
| 3.4 | Initial SOC and `OCV CHECK` | Initial SOC asserted / from one rested voltage / carried over; OCV check records CC-SOC vs OCV-SOC | Implemented | SW-tested | Candidate OCV curve unvalidated; no automatic correction (by design) |
| 3.5 | Run-to-run SOC continuity | `SOC_FINAL` at exit; `--continue-from` refuses broken chains | Implemented | SW-tested, mock chains | Needs HW |
| 3.6 | Cell temperature measurement | — | **Not implemented** (RTD disabled in firmware) | — | Temperature is assumed (25 C), not measured |
| | **4. Discharge-side SOP and propulsion limiting** | | | | |
| 4.1 | Rint discharge SOP | Max discharge current/power from OCV(SOC), R0 0.1 ohm, 3.0 V floor, 5 A cap, SOC reserve | Implemented | SW-tested, HW-run (computed live 11/25) | R0, OCV and temperature are unvalidated assumptions |
| 4.2 | SOP tied to run limits | SOP uses the tighter of its file and `--discharge-max-A` / `--v-min`; recorded in `config.json` | Implemented | SW-tested, E2E (mock) | Needs HW |
| 4.3 | Propulsion limiting in TORCS | SOP -> availability fraction -> native limiter. **Applied as torque derating** (pedal torque x fraction at every speed), not a true maximum-power cap; full pedal cannot bypass it | Implemented | SW-tested, E2E (mock, incl. full pedal), HW-run onset only | Car is also slower at launch/part pedal where power is below the SOP ceiling |
| 4.4 | Feedback fault handling | Stale (> 0.5 s) or invalid feedback latches propulsion to 0 until `RESET POWER` | Implemented | SW-tested, E2E (mock), HW-run (latch seen 11/25) | TORCS pause / > 0.25 s hitch also latches |
| | **5. Regenerative braking and charge-side SOP** | | | | |
| 5.1 | Lift-off regeneration | 100 Nm / 60 kW when the accelerator is released | Implemented | HW-run (11/25) | Bench charge clamped at `--charge-max-A` (<= 1 A) and PSU 1 A |
| 5.2 | Brake-pedal regeneration (blended) | Extra regen replaces part of rear friction braking; total pedal braking unchanged | Implemented | SW-tested, E2E (mock) | Needs HW |
| 5.3 | High-SOC regen taper | Brake **and (since 2026-11-30) lift-off** regen fall linearly from SOC 0.90 to 0.98 | Implemented | SW-tested, E2E (mock) | Taper alone does not keep the cell below 4.18 V; lift-off taper needs HW |
| 5.4 | Charge-side SOP (`--charge-sop`) | Rint charge limit (voltage ceiling 4.18 V, current limit, SOC headroom) caps TORCS regen shaft power (lift-off and brake) | Implemented, opt-in | SW-tested, E2E (mock) | **Mock-only; not validated on the EVE cell**; PSU CC/CV not modelled; reduced lift-off regen lengthens braking (not compensated by friction) |
| | **6. Temperature-dependent SOP candidate** | | | | |
| 6.1 | Literature R(T) candidate (`--temperature-sop-candidate`) | R(T) = R_fixed + R_cell,25 x k(T), k from published NMC 18650 data (5-40 C); invalid temperature -> propulsion 0, no substitution | Implemented, opt-in | SW-tested, E2E (mock) | **Mock-only; LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V**; cell share of R0 assumed |
| | **7. ESP32, PSU and BK8500 communication** | | | | |
| 7.1 | ESP32 serial monitor / `raw.log` | Listen-only reader; bench session runs until the bench stops it | Implemented | HW-run (11/25); no-time-limit change SW-tested | Port COM10 is refused for the ESP32 |
| 7.2 | BK8500 control | Binary protocol, CC mode, setpoint writes with retry; comm error -> SAFE_HOLD | Implemented | HW-run (11/25, 38400 baud) | Comm-error path not triggered on HW |
| 7.3 | BK8500 readback vs ESP32 CH1 (`--eload-readback-hz`) | Low-rate measured-current query in free serial slots; analysis only, self-disabling | Implemented, opt-in | SW-tested, mock | **Needs HW; never run with the BK8500**; not a safety input |
| 7.4 | PSU | Set by hand (1 A CC, voltage limit); measured via ESP32 CH2 | Not software-controlled | HW-run | No PSU readback/control (not implemented) |
| | **8. Real-time GUI and monitoring** | | | | |
| 8.1 | Three-page dashboard (`--layout 3page`) | Main / Modeling & Estimation / Bench & Electrical; follows the newest run read-only | Implemented | SW-tested, 11/25 replay, mock bench | Not yet used beside a live HW run |
| 8.2 | Two-page fallback | Main + Math/Validation page | Implemented | SW-tested, 11/25 replay | Default layout |
| 8.3 | Data-source labels | MEASURED / MOCK / INJECTED (MOCK) / NOT AVAILABLE per value | Implemented | SW-tested | Replay in 2-page layout not labelled as replay |
| 8.4 | ESP32 live plot | Plot from the bench's `raw.log` (no port opened) | Implemented | HW-run | — |
| | **9. Data logging, validation and offline analysis** | | | | |
| 9.1 | Run logging | `config.json`, live-flushed `control.jsonl`, `esp32/raw.log`, `telemetry/received.jsonl` per run | Implemented | SW-tested, HW-run | Logs stay in `.local/` (not committed) |
| 9.2 | Offline analysis (`analyze_bench_run.py`) | Tracking, KCL, SOC/SOP, limiter cause, readback comparison, run overview; CSV, JSON, report, plots | Implemented | SW-tested, run on 11/25 logs | One truncated log line stops the batch |
| 9.3 | MOCK / HARDWARE labelling | Report and figures state `DEVICE: MOCK/HARDWARE`; mock values called simulated | Implemented | SW-tested | — |
| 9.4 | Run replay | Re-timed copy of a run for the dashboard | Implemented | SW-tested | — |
| | **10. Safety monitoring and fault handling** | | | | |
| 10.1 | Bench state machine | DISARMED -> STARTING -> RUNNING -> SAFE_HOLD -> OFF; typed `ARM BATTERY`; confirmation flags | Implemented | SW-tested, HW-run (11/25) | Software is not a protection device |
| 10.2 | Software checks | Voltage window, charge/discharge/PSU over-current, KCL, ESP32 stale/CRIT/source; absolute ceilings 6 / 1 / 5 A, 2.8-4.2 V | Implemented | SW-tested; HW-run for STALE and undervoltage | KCL, over-current, PSU faults not triggered on HW |
| 10.3 | Firmware alarms | LED + EVENT lines (WARN/latched CRIT); switch nothing | Implemented (firmware) | Flashed; not triggered on HW | Alarms only |
| 10.4 | Known open items | ESP32 loss or program exit leaves the e-load at its last setpoint; no temperature protection | **Not implemented** in software | — | Mitigated by operators switching the e-load / PSU off by hand |

## Remaining physical validation

1. Unified SOC and `--power-ratio 0.27` with the real cell (TORCS + G29), including run-to-run continuity.
2. Propulsion limiting beyond the onset seen on 11/25 (lower-SOC runs chained with `--continue-from`).
3. BK8500 readback vs ESP32 CH1 on the real e-load (query time, agreement).
4. Brake-pedal regeneration and the lift-off SOC taper on the bench; regen tests should start below about
   75 % SOC (higher SOC can exceed 4.18 V without the charge-side SOP).
5. G29 reverse button mapping and a reverse test.
6. Firmware alarms and the remaining software faults (KCL, over-current) under supervision.
7. Before any hardware use of the Mock-only models: measured EVE R0 (charge and discharge), OCV near full
   charge and R(T), a working RTD, PSU CC/CV behaviour, and a review/approval.
