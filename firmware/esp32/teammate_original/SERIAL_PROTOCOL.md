# ESP32 battery monitor: serial protocol

How the PC software talks to the ESP32 firmware (`battery_monitor.ino`). `pc_logger.py` is a working reference implementation.

## Connection
- USB serial, **115200 baud**, 8N1, lines end in `\n` (ignore any `\r`).
- Open the port with **DTR and RTS off**; otherwise opening it may reset the ESP32.
- Only one program can hold the port. Close the Arduino Serial Monitor first.
- Ignore any line that doesn't start with `INFO,` `HDR,` `DATA,` or `EVENT,` (the ESP32 prints boot text on reset).

## Line types

| Prefix | Meaning |
|---|---|
| `INFO,<t_ms>,<text>` | Human-readable status. Display it, don't parse it. |
| `HDR,<col>,<col>,...` | Column names for `DATA` lines. Sent at boot and when you send `HDR`. Map columns **by name**, since columns may be added later. |
| `DATA,<values...>` | One measurement, every 0.5 s. |
| `EVENT,<t_ms>,<level>,<code>,<action>,<value>` | An alarm changed. |

`t_ms` is milliseconds since the ESP32 started (it resets to 0 on reboot). Use the PC clock for real timestamps.

## DATA columns

| Column | Unit | Meaning |
|---|---|---|
| t_ms | ms | Time since boot |
| state | | Worst active alarm: `OK`, `WARN` or `CRIT` |
| temp_C | °C | Cell temperature |
| rtd_ohm | Ω | Raw sensor resistance (for calibration) |
| rtd_fault | | MAX31865 fault bits, 0 = none |
| i1_A, i2_A, i3_A | A | Current: CH1 Cell, CH2 E-Load, CH3 PSU. Positive = into IN+ |
| vbus1_V, vbus2_V, vbus3_V | V | Voltage at each channel's IN− (reads ~0 V if the channel is wired low-side) |
| vest1_V … vest3_V | V | Test-rig estimate only. Ignore; `nan` in simulation |
| ina_mask | | INA3221 status register (3 = normal) |
| src | | `HW` = real sensors, `SIM` = simulated data |

Missing values are sent as `nan` (e.g. INA unplugged, or RTD disabled).

## EVENT fields
- **level:** `WARN` or `CRIT`
- **action:**
  - `SET`: the alarm turned on
  - `CLEAR`: a warning turned off by itself
  - `RESET`: a critical alarm was cleared by the RESET command
  - `STILL_ACTIVE`: RESET was sent, but the cause is still present, so it stays on
- **value:** the reading that caused it

| Code | Level | Latched* | Trigger |
|---|---|---|---|
| TEMP_HIGH | WARN | no | > 45 °C (clears < 43 °C) |
| TEMP_OVER_LIMIT | CRIT | yes | ≥ 60 °C |
| RTD_SENSOR_FAULT | CRIT | yes | Sensor fault, outside 0–100 °C, or > 5 °C/s change |
| INA_NOT_RESPONDING | CRIT | yes | INA3221 not answering on I²C |
| INA_WARNING_PIN | WARN | no | INA's own WARNING pin (averaged current > 1.2 A) |
| INA_CRITICAL_PIN | CRIT | yes | INA's own CRITICAL pin (any reading ≥ 1.5 A) |
| CH1_CELL_CURRENT_HIGH / CH2_ELOAD_… / CH3_PSU_… | WARN | no | \|I\| > 1.2 A (clears < 1.1 A) |
| CH1_CELL_OVERCURRENT / CH2_ELOAD_… / CH3_PSU_… | CRIT | yes | \|I\| ≥ 1.5 A |
| CHx_SHUNT_SATURATED | CRIT | yes | Current beyond the INA's range (~1.64 A) |
| CHx_RIG_RESISTOR_OVERPOWER | WARN | no | Test rig only |

\*Latched alarms stay on until the PC sends `RESET` and the cause is gone. Conditions must hold for 3 samples (1.5 s) before triggering, except the INA pin alarms, which trigger immediately.

## Commands (PC → ESP32)
Send as text ending in `\n`. Case doesn't matter.

| Command | Effect |
|---|---|
| `RESET` | Clear latched critical alarms whose cause is gone |
| `STATUS` | Lists active alarms as `INFO` lines |
| `HDR` | Re-sends the column header |
| `SIM ON` / `SIM AUTO` | Simulated data, running the built-in 180 s scenario |
| `SIM OFF` | Back to real sensors |
| `SIM TEMP <°C>` | Set simulated temperature (moves at 1 °C/s) |
| `SIM I <1-3> <A>` | Set simulated current on a channel |
| `SIM V <1-3> <V>` | Set simulated voltage on a channel |
| `SIM RTDOPEN` / `SIM RTDOK` | Simulate the temperature sensor disconnecting / reconnecting |

Any manual `SIM` command switches off the auto scenario.

## Auto scenario (SIM ON), repeats every 180 s
| Time | What happens | Flags |
|---|---|---|
| 0–30 s | Normal (cell ~4.1 V falling to ~3.7 V over the cycle; 0.5 / 0.3 / 0.2 A) | none |
| 30–70 s | Heats to 50 °C | WARN TEMP_HIGH |
| 70–100 s | Heats to 62 °C | CRIT TEMP_OVER_LIMIT |
| 100–130 s | Cools; CH2 at 1.3 A during 110–120 s | WARN current + INA_WARNING_PIN |
| 130–140 s | CH3 at 1.6 A | CRIT overcurrent + INA_CRITICAL_PIN |
| 140–150 s | Temperature sensor open | CRIT RTD_SENSOR_FAULT |
| 150–180 s | Normal | (latched CRITs remain until RESET) |
