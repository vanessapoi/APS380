# APS380

Vehicle telemetry and battery-demand modelling project, including the full TORCS 1.3.10 distribution for team development.

## Workspace layout

- `aps380_torcs_starter/`: Python telemetry processing, model, tests and project context.
- `external/torcs-1.3.10/`: version-controlled TORCS source, assets, dependencies, tests and upstream license notices. Make and commit simulator changes here.
- `scripts/setup_torcs.py`: optional upstream archive verification/recovery utility; normal clones already contain TORCS.
- `docs/torcs-setup.md`: source provenance, build boundaries and collaboration instructions.
- `APS380.code-workspace`: open this file in VS Code for the APS380 workspace.

## Get started

Clone this repository and open `APS380.code-workspace`. The full TORCS distribution is included; no separate source download is required. The repository includes approximately 2.4 GB of upstream files, so allow time and disk space for the first clone.

See [the Python project README](aps380_torcs_starter/README.md) for model setup and use, and [TORCS setup](docs/torcs-setup.md) for simulator build guidance. Source availability does not imply a validated simulator build or live telemetry integration.

For the candidate EVE cell OCV reference and offline SOC replay, see [cell SOC estimation](docs/cell-soc.md) and [the source-paper review](docs/ocv-paper-review.md). Mock checks verify the software; experimental cell calibration remains pending.

For the separate opt-in PSU–eLoad Battery Bias mock mode, qualified independent
mock sensing and source-aware isolation tests, see [Battery Bias Mode](docs/battery-bias.md).
Physical Battery Bias operation remains disabled; the existing PSU-only workflow is unchanged.

For native real-time telemetry, fixed cell scaling, the compact in-game driving HUD, the optional desktop monitor (cell current target and bounds) and paced AI/manual G29 trials, see [live TORCS setup and timing validation](docs/torcs-live.md). The live pipeline remains mock-only; separate physical eLoad bench tests are documented below.

For the experimental native Apple Silicon build, see [Mac TORCS setup](docs/torcs-macos.md).
The main menu opens, a console Tesla-reference AI course passed its protocol gates, and optional live telemetry feeds a side-by-side demand dashboard. Wheel support and physical closed-loop integration remain unvalidated.

## Collaborating

For separate keyboard pedal ramps and the unchanged G29 launch option, see
[keyboard and G29 driving](docs/keyboard-driving.md).

Create a feature branch, edit the Python project or `external/torcs-1.3.10/`, run the relevant checks, and push the branch for review. Keep generated build output and local environments out of commits. Preserve upstream license notices. Work in this repository's TORCS copy, rather than the separate copy in Downloads.

## Mock instrument integration

The live telemetry pipeline can optionally drive an explicitly armed, in-memory
PSU/eLoad coordinator. See [mock experiment and live launch instructions](docs/mock-instruments.md).
No physical instruments or battery are operated.

## Physical eLoad bench tests

See [BK 8500 bench bring-up](bench/bk8500/README.md) for opt-in USB/TTL checks,
synthetic and recorded TORCS profile replay, and October 27 measured evidence.
This is a separate manually powered PSU-to-eLoad test with no battery, not live
closed-loop battery integration. Hardware is never enabled by default.

## ESP32 sensing and supervised battery bench (work in progress)

See [ESP32 sensing and supervised single-cell battery bench](docs/esp32-battery-bench.md)
for the ESP32 firmware (`firmware/esp32/`), the PC-side ESP32 tools (`bench/esp32/`) and
the experimental cell bench (`bench/battery/`). That bench uses a fixed 1 A PSU, the BK8500
e-load and one 18650 cell, and follows manual or TORCS demand with optional SOC/SOP
propulsion feedback. It is separate from the Battery Bias coordinator, whose unresolved
findings remain open. Temperature sensing is currently disabled, and known safety issues are
listed in that document. It is supervised development code, not a protection system.
