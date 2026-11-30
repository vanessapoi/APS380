# APS380 Software Feature List

Driver-in-the-loop battery test platform: a Tesla Model 3 model in TORCS, driven with a Logitech G29, sets
the load of one EVE INR18650/35V cell on a bench (PSU + BK8500 e-load + ESP32 sensing), and the measured cell
state limits the vehicle's available power. Status as of 2026-11-30.

| Validation status | Meaning |
|---|---|
| **HW tested** | Ran on the physical battery bench (2026-11-25 sessions). Shows the function works on hardware, not that model parameters are validated |
| **Mock/TORCS tested** | Run end to end in TORCS with the simulated (mock) bench |
| **SW tested** | Automated unit/integration tests |
| **Mock-only** | Simulation only; refused in hardware mode; not validated on the real battery |

| Feature | Description | Validation status |
|---|---|---|
| **1. TORCS / Logitech G29 integration** | | |
| EV powertrain model | Tesla Model 3 RWD reference (404 Nm / 202 kW, 50 kWh) with energy accounting and top-speed taper | HW tested |
| G29 driving | Bench launches TORCS with the calibrated G29 profile | HW tested |
| Reverse gear (D/R) | Gear change at standstill with the brake; 15 km/h, 25 % torque in reverse | Mock/TORCS tested (G29 button not yet mapped) |
| Live telemetry and HUD | 50 Hz vehicle data to Python; compact in-game status box | Telemetry HW tested; HUD Mock/TORCS tested |
| **2. Vehicle-to-battery power scaling** | | |
| Pack-to-cell scaling | Converts vehicle battery power to cell current with one ratio (`--power-ratio 0.27`: 220 kW → 4.16 A discharge, 51 kW regen → 0.96 A charge) | Gain-based path HW tested; ratio option Mock/TORCS tested |
| E-load current tracking | Sets the BK8500 at 20 Hz so the cell follows the requested current, within stage limits | HW tested |
| **3. Battery monitoring and Unified SOC** | | |
| Cell measurement | ESP32 reads cell voltage and e-load, PSU and cell currents at 10 Hz | HW tested |
| Coulomb-counting SOC | Cell SOC from the integrated measured current | HW tested |
| Unified SOC | The measured cell SOC becomes the vehicle's battery state in TORCS | Mock/TORCS tested |
| Initial SOC, OCV check, run continuity | Labelled initial SOC, OCV comparison, SOC carried between runs | SW tested |
| **4. Discharge SOP and propulsion limiting** | | |
| Discharge SOP | Allowed discharge power from SOC, internal resistance, voltage floor and current limit | HW tested (computed live); parameters not yet validated |
| Propulsion limiting | SOP sets an available-power fraction that scales the motor torque (torque derating, not a strict power cap); full pedal cannot bypass it | Mock/TORCS tested; onset seen on HW |
| Feedback fault handling | Lost or invalid battery feedback sets propulsion to zero until reset | Mock/TORCS tested; seen on HW |
| **5. Regenerative braking and charge-side SOP** | | |
| Lift-off regeneration | Motor braking when the accelerator is released | HW tested |
| Brake-pedal regeneration | Motor regen replaces part of the friction braking; total braking unchanged | Mock/TORCS tested |
| High-SOC regen taper | Brake and lift-off regen reduced between 90 % and 98 % SOC | Mock/TORCS tested |
| Charge-side SOP | Limits regen so cell charging stays within voltage/current headroom | **Mock-only** |
| **6. Temperature-dependent SOP candidate** | | |
| Literature-based R(T) model | Temperature-dependent resistance in the SOP from published 18650 data (5–40 °C) | **Mock-only**; literature-based, not validated on the EVE cell |
| **7. ESP32, PSU and BK8500 communication** | | |
| ESP32 serial link and logging | Listen-only reader with raw log for every run | HW tested |
| BK8500 e-load control | Binary protocol control with retries and communication-error stop | HW tested |
| BK8500 readback vs ESP32 | Compares the e-load's own current reading with the ESP32 (analysis only) | SW tested; not yet run on hardware |
| PSU | Set manually (1 A); measured by the ESP32 | Not software-controlled |
| **8. Real-time GUI and monitoring** | | |
| Battery dashboard | Three-page live view (also a two-page layout): vehicle, SOC/SOP model, bench electrical; values marked measured/mock/not available | SW tested with recorded and mock data; first live HW use pending |
| ESP32 live plot | Live current/voltage plot from the bench log | HW tested |
| **9. Data logging and offline analysis** | | |
| Run logging | Configuration, control events, ESP32 and TORCS data saved per run | HW tested |
| Offline analysis | Tracking error, SOC/SOP, limiter cause, run comparison; reports marked MOCK or HARDWARE | SW tested; applied to HW logs |
| **10. Safety monitoring and fault handling** | | |
| Bench state machine and checks | Armed start/stop sequence; voltage, current, KCL and data-freshness checks enter a safe hold | HW tested (stop sequence, stale-data and undervoltage faults) |
| Firmware alarms | ESP32 LED and event messages for current/voltage limits | Implemented; not yet triggered on HW |

**Safety note.** The software is not a protection device. If the ESP32 link is lost or the program exits
abnormally, the e-load keeps its last setting, and cell temperature is not measured (RTD disabled). A fuse in
the cell path and operators who switch the e-load and PSU off by hand remain required.

**Main hardware validation still needed:** Unified SOC and the 0.27 power ratio with the real cell;
propulsion limiting at lower SOC; BK8500 readback; brake-pedal regen and the high-SOC taper on the bench;
G29 reverse mapping. The charge-side and temperature SOP models stay simulation-only until measured EVE cell
data and a review are available.
