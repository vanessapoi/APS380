# Temperature SOP candidate: simulation evidence (2026-11-30)

**LITERATURE-BASED CANDIDATE — NOT VALIDATED ON EVE INR18650/35V.** Everything here is simulation and
mock-bench output: TORCS 1.3.10 (modified) driven by the APS380 AI or a scratch test driver, with the battery
bench in `--device mock`. No instrument, serial port, battery or G29 was used. Model and sources:
`docs/rint-sop.md` ("Literature-based temperature candidate"); summary: `docs/esp32-battery-bench.md`.

## Contents

| File | What |
|---|---|
| `e2e_ai_analysis.json` | 12 TORCS AI runs (SOC 25 / 30 / 80 %, injected 5 / 25 / 40 C, candidate OFF at 25 and 30 %) and the fault run (25 → 5 C, NaN, RTD fault, RESET POWER): fraction, R_eff, SOP, torque check, 0→30 km/h |
| `e2e_full_pedal_analysis.json` | 6 full-pedal runs (SOC 25 %: 5 / 25 / 40 C / OFF; SOC 80 %: 5 / 25 C): pedal, torque / (available x fraction), max power, 35→95 km/h |
| `sweep/` | `temperature_sop_sweep.py` output: fraction and SOP vs SOC at 5 / 25 / 40 C (assumed cell share 30 mΩ), onset vs cell share 20–70 mΩ |
| `gui/` | three-page dashboard captures (1600x900, 1920x1080): candidate run, fault state (TEMPERATURE_NAN), BK8500 readback run |
| `run_configs/` | each run's `config.json` (user-specific path prefixes replaced by `<repo>` / `<home>`) |

## Conditions

- `battery_bench.py --device mock --demand torcs --torcs ai --power-ratio 0.27 --propulsion-feedback
  --unified-soc --initial-soc S [--temperature-sop-candidate --mock-temperature-C T]`, AI race profile in a
  scratch folder, `--command-hz 20 --discharge-max-A 5 --charge-max-A 1 --eload-max-A 6 --slew-A-per-s 5`.
- AI runs: the standard `aps380_ai` driver (about 24 % pedal at launch).
- Full-pedal runs: a scratch copy of `aps380_ai` (straight-line test driver, not committed) that follows the
  track at 30 km/h until a 300 m straight, then applies accelCmd = 1.0 up to 100 km/h, then brakes and exits.
  The runtime and Release driver DLLs were backed up, swapped for these runs only, and restored; their SHA-256
  matched afterwards.

## Key results

- TORCS torque = available x pedal x applied fraction in all runs (relative error 0.0000; full pedal:
  1.0000 ± 6e-8). Maximum motor power at full pedal = fraction x 202 kW.
- SOC 25 %: fraction 0.806 / 0.934 / 0.992 at 5 / 25 / 40 C; AI 0→30 km/h 9.60 / 8.14 / 7.62 s; full pedal
  35→95 km/h 4.20 / 3.63 / 3.43 s. Candidate OFF equals 25 C (0.934; 8.16 s; 3.63 s).
- SOC 80 %: fraction 1.000 at all temperatures (no temperature limitation; 3.40 s full pedal).
- Unusable temperature: fraction 0, FAULT_STALE within 0.5 s, recovery with RESET POWER after a valid value.

## Not shown by this evidence

Any property of the EVE INR18650/35V cell or of the physical bench: R(T) of the EVE cell, the real split of
the 0.1 Ω bench R0 into cell and fixed parts, a measured temperature (the RTD is disabled), OCV(T).

Full raw run folders (telemetry, control logs, consoles, driver logs, harness scripts) with SHA-256 manifests
were kept outside the repository: `APS380-main/artifacts/2026-11-30_software_validation/`.
