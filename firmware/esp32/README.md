# ESP32 battery sensing firmware (APS380 copy)

> **Old-wiring build. Do not flash it on the new-PCB bench board.** The firmware for the current bench
> (5A/6A/10A profiles, RTD enabled) is in [`../esp32_bench`](../esp32_bench/README.md).

Copy of the teammate's ESP32 battery-monitor firmware, received on 2026-11-25.
The `DATA` header of this source matches the 18-column `HDR` reported by the board that day.

| File | Origin |
|---|---|
| `APS380FW.ino` | Teammate firmware, with the changes listed below (the build flashed on 2026-11-25) |
| `PCLogger.py` | Teammate PC logger, unchanged (byte-identical) |
| `teammate_original/` | Teammate originals, byte-identical, for reference and diffing. See [PROVENANCE.md](PROVENANCE.md) |

> **Current limitation: temperature sensing is OFF.** `ENABLE_RTD = false` in
> `APS380FW.ino`. The MAX31865/PT1000 wiring read 0 Ω or open on 2026-11-25, so
> the RTD read and **all temperature alarms (`TEMP_HIGH`, `TEMP_OVER_LIMIT`,
> `RTD_SENSOR_FAULT`) are disabled**. `temp_C` and `rtd_ohm` stream as `nan`.
> Cell temperature is currently watched by an operator with a thermal camera.
> Fix the wiring (F+↔RTD+, F−↔RTD−; expect about 1085 Ω / 22 °C), then set
> `ENABLE_RTD = true` and re-verify. This is deferred, not resolved.

## Battery bench envelope (2026-11-25)
Cell current = PSU − e-load, positive = charging.

| Quantity | Test limit | WARN / CRIT in firmware |
|---|---|---|
| PSU (CH2) | 1 A fixed, CC, voltage limit ≤ 4.2 V | 1.05 / 1.2 A |
| E-load (CH1) | 0–6 A | 6.2 / 6.6 A |
| Cell charge (CH3) | +1 A (e-load 0 A) | 1.05 / 1.2 A |
| Cell discharge (CH3) | −5 A (e-load 6 A) | 5.2 / 5.6 A |
| Cell voltage (vbus3) | 2.8–4.2 V | below 3.00 / 2.80 V; above 4.15 / 4.20 V |

The 1 A PSU caps charging at 1 A. An e-load dropout therefore charges at exactly the test maximum, so the firmware cannot tell it apart from a commanded +1 A. The PC bench software (`bench/battery`) detects it through the e-load reading and the KCL check.

All thresholds were proposed by the APS380 software side. Confirm them with the team.
The firmware only annunciates (LED + `EVENT`); it does not switch anything off.

## Additional changes from the teammate original
- Current limits per the table above (teammate original: e-load 4.0/5.0, PSU 1.0/1.2, cell discharge 3.7/4.6 A, cell charge 0.65/0.80 A).
- New cell-voltage alarms on the cell channel bus voltage:
  - `CELL_VOLTAGE_LOW` (WARN)
  - `CELL_UNDERVOLTAGE` (CRIT, latched)
  - `CELL_VOLTAGE_HIGH` (WARN)
  - `CELL_OVERVOLTAGE` (CRIT, latched)
  - `CELL_NOT_CONNECTED` (WARN): below 1.0 V the cell is treated as absent, so the board can run without a cell.
- **RTD corrected:** the probe is a **PT1000** (~1.0–1.1 kΩ at room temperature, multimeter) and the MAX31865 board's reference resistor is **10 kΩ**.
  - Settings: `RREF = 10000`, `RNOMINAL = 1000`, `RTD_USE_CALIBRATION = false` (standard Callendar–Van Dusen).
  - The earlier "47 Ω at room temperature" was the PT100/430 Ω assumption: 1085 × 430 / 10000 ≈ 46.7 Ω.
  - Accuracy depends on the 10 kΩ tolerance (about ±0.3 °C for 0.1 %, ±2.6 °C for 1 %). Cross-check once against a thermometer or the camera.
- Boot `INFO` lines report the voltage limits and identify this build as the APS380 copy.
- **10 Hz DATA** (was 2 Hz):
  - `SAMPLE_PERIOD_MS = 100`.
  - INA3221 averaging 16 → 4 (`0x7327`, ~26 ms per 3-channel update).
  - `DEBOUNCE_SAMPLES = 5` (0.5 s, was 1.5 s).
  - `t_ms` is now taken right after the INA read.
  - The RTD is read every 5th sample (2 Hz) because a MAX31865 one-shot read blocks ~75 ms. Other lines repeat the last temperature, and temperature alarms keep a 1.5 s debounce.

## Cell sign change from the teammate original

The cell channel (CH3, `i3_A`) now uses the APS380 Python convention:
**positive = charging, negative = discharging**.

The original reported discharge as positive. The change is two constants:
- `CURRENT_SIGN[2]`: `+1` → `-1`
- `CELL_DISCHARGE_POSITIVE`: `true` → `false`

The manual-simulation default for the cell was also flipped to keep the same physical meaning.

All cell-sign logic derives from these two constants, so the following are physically unchanged:
- charge/discharge alarm limits
- the INA hardware alert-pin direction (still the discharge limit, now shown as `NEGATIVE` in the boot message)
- the `cell_chg_Ah` / `cell_dis_Ah` counters
- the simulator scenario

## Not changed / known limitations
- Channel map: CH1 = e-load (5 mOhm), CH2 = PSU (20 mOhm), CH3 = cell (5 mOhm).
  - The e-load sign is marked "not checked yet" in the source.
- The 5 mOhm channels resolve 8 mA per LSB. Small offsets of 1-2 LSB were observed with no load.
- There is no sequence number or boot ID; a reboot shows only as `t_ms` restarting.
- Alarms only drive LEDs and `EVENT` lines; nothing is switched off.
- The teammate's `SERIAL_PROTOCOL.md` and `decisions.txt` (in `teammate_original/`) describe an older revision (0.1 ohm shunts, CH1 = cell, 2 Hz, PT100). Where they disagree with this README, this README and `APS380FW.ino` describe the flashed build.
- The RTD is disabled (see the limitation at the top). The RTD settings above are untested on hardware because the probe never read a valid resistance.
- SIM mode and the new cell-voltage alarms (UV/OV) have not been exercised on hardware.

## Status (2026-11-25)
| Item | Status | Evidence |
|---|---|---|
| Compile | Tested | `arduino-cli` 1.6.0, core `esp32:esp32` 4.0.0, FQBN `esp32:esp32:esp32`; also re-compiled (no upload) before the 2026-11-28 commit: 348,945 bytes (26 %) |
| Flash | Done once | Uploaded at 115200 baud to the bench ESP32 on 2026-11-25 |
| 10 Hz `DATA`, 18 columns | Tested on hardware | Listen sessions: `t_ms` interval exactly 0.100 s, no gaps, no reboots, no malformed lines |
| Cell sign (+ = charging) | Tested on hardware | Bench run: commanded +0.25 A read +0.247 A, −0.25 A read −0.256 A; KCL within 10 mA |
| Current alarm limits | Compiled, not triggered on hardware | Only `CH3_CELL_CURRENT_HIGH` WARN was seen (older build) |
| Cell-voltage alarms | Compiled, not triggered on hardware | |
| Temperature / RTD | **Disabled** | See the limitation at the top |

The Arduino IDE requires the sketch folder name to match the `.ino` name. Copy
`APS380FW.ino` into a folder named `APS380FW` before compiling. Flashing must be
coordinated with the firmware owner, and never while a cell is connected to the
bench. After any reflash, check with a known current direction that a charging
current reads positive on `i3_A` before using the data.
