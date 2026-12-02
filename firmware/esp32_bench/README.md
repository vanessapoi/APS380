# ESP32 bench firmware (new PCB)

Firmware for the ESP32 sensing board on the **new PCB** used by `bench/battery/battery_bench.py`.
Do **not** flash `firmware/esp32/APS380FW.ino` on this board: that is the old-wiring build.

| Sketch | Profiles | Status | SHA-256 of the `.ino` |
|---|---|---|---|
| `APS380FW_bench/APS380FW_bench.ino` | 5A (boot default), 10A | Flashed on 2026-11-30 (byte-identical to the archived flashed copy). **Rollback version.** | `6747f8e4d09fc13dd81144c93a4cb0992f6243b7417b258c1fedd11caee1afc7` |
| `APS380FW_bench_v2/APS380FW_bench_v2.ino` | 5A (boot default), 6A, 10A | v1 plus one `6A` row in `PROFILES[]` and the matching help/boot text. Compiled, not yet flashed. | `115d7cf047ecd9733f54e3348afc28d32c26c2c471a9382bda1b8cd3ceddb22b` |

Both builds: cell current positive = charging, 10 Hz `DATA` (18 columns, including `temp_C`, `rtd_ohm`,
`rtd_fault`), PT1000 RTD read every 5th sample, temperature alarms 45/60 °C (warn/crit) and −5/−10 °C.
The 5A and 10A rows are identical in v1 and v2, so v2 behaves like v1 unless `PROFILE 6A` is sent.
Single-point RTD calibration only (1086 Ω at 22 °C; the ice-water point is not measured yet).

## Alarm-limit profiles (A, warn / crit)

The profile is selected with the serial command `PROFILE <name>`, is not stored, and every boot starts in 5A.
The firmware only reports alarms (a latched CRIT makes the bench go to SAFE_HOLD); it switches nothing off.

| Profile | PSU CC | E-load | Cell discharge | PSU | Cell charge | Python profile (bench ceilings) |
|---|---|---|---|---|---|---|
| 5A | 1 A | 6.2 / 6.6 | 5.2 / 5.6 | 1.05 / 1.2 | 1.05 / 1.2 | e-load 6, cell −5 / +1 |
| 6A (v2) | 1 A | 7.7 / 8.1 | 6.7 / 7.1 | 1.05 / 1.2 | 1.05 / 1.2 | e-load 7.5, cell −6.5 / +1 |
| 10A | 2 A | 12.4 / 13.2 | 10.4 / 11.2 | 2.1 / 2.4 | 2.1 / 2.4 | e-load 12, cell −10 / +1 (hardware disabled) |

`battery_bench.py --current-profile 6A` on hardware needs `--confirm-6A-hardware` and sends `PROFILE 6A`; ARM is
blocked until the reply matches the table (`bench/battery/firmware_profile.py`). v1 answers
`PROFILE: unknown '6A'`, which blocks ARM. 10A hardware stays disabled (`TEN_AMP_HARDWARE_ENABLED = False`).

An RTD fault is a latched CRIT alarm (`RTD_SENSOR_FAULT`): the bench goes to SAFE_HOLD. Recover by stopping the
bench, fixing the RTD, resetting the ESP32 (EN button) and starting a new bench run.

## Build and upload

Toolchain: arduino-cli 1.6.0, core `esp32:esp32` 4.0.0, board FQBN `esp32:esp32:esp32` (ESP32 Dev Module),
libraries **Adafruit MAX31865** (1.6.2) and **Adafruit BusIO** (INA3221 is driven over raw I2C). Upload 115200 baud.

```powershell
$CLI = 'C:\Program Files\Arduino CLI\arduino-cli.exe'
# one-time setup on a new PC
& $CLI core install esp32:esp32@4.0.0
& $CLI lib install "Adafruit MAX31865 library" "Adafruit BusIO"

# compile (run from the repository root)
& $CLI compile --fqbn esp32:esp32:esp32 firmware/esp32_bench/APS380FW_bench_v2 --output-dir .local/fw-build/v2
& $CLI compile --fqbn esp32:esp32:esp32 firmware/esp32_bench/APS380FW_bench --output-dir .local/fw-build/v1

# upload v2 (close every program that uses the ESP32 port first)
& $CLI upload -p COM7 --fqbn esp32:esp32:esp32:UploadSpeed=115200 --input-dir .local/fw-build/v2 firmware/esp32_bench/APS380FW_bench_v2
# rollback to v1
& $CLI upload -p COM7 --fqbn esp32:esp32:esp32:UploadSpeed=115200 --input-dir .local/fw-build/v1 firmware/esp32_bench/APS380FW_bench
```

Replace `COM7` with the actual ESP32 port. Compiled on 2026-12-02: v1 354,681 bytes, v2 354,797 bytes (27 %).

After an upload, check the boot lines (for example with `bench/esp32/esp32_monitor.py --port COM7 --duration 15`):
`Firmware: APS380 bench build v2 (cell + = charging, limit profiles 5A/6A/10A, 100 ms DATA, RTD every 5 samples)`
and `PROFILE 5A active at boot ...`. If the board stays silent, press EN/RST once.

## Provenance

Teammate source `APS380FW (3).ino` (new PCB pin map, RTD enabled) → bench changes (cell sign, 10 Hz, 5A limits,
boot line) → selectable 5A/10A profiles → flashed 2026-11-30 (= v1) → v2 adds the 6A row. The flashed v1 source,
its binary and the generator scripts are archived outside the repository (`artifacts/2026-11-30_lab/firmware`).
