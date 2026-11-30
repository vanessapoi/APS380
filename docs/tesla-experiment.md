# Tesla Model 3 RWD experiment

This experiment targets a 2019 Standard Range Plus RWD reference with a 3D1
motor. It is a reduced-order model, **not a validated Tesla digital twin**.
The old G29 CSV has no car identity or pack-energy measurements and cannot
be relabeled as a Tesla recording. A new drive is required.

## Evidence and outstanding calibration

The single profile in
`aps380_torcs_starter/profiles/tesla_model3_rwd.json` drives both TORCS setup
and Python validation. It separates published values from reference choices
and unvalidated settings, with source links and limitations.

Tesla's [motor specifications](https://www.tesla.cn/ownersmanual/2017_2023_model3/en_cn/GUID-E414862C-CFA1-4A0B-9548-BE21C32CAA58.html)
list a 3D1 rating of 202 kW and 404 Nm, and state that the motor varies by
manufacture date. The precise year/trim/motor pairing still needs confirmation;
these ratings do not supply a complete torque or efficiency map.

Tesla's [subsystem specifications](https://www.tesla.com/ownersmanual/2017_2023_model3/en_us/GUID-E414862C-CFA1-4A0B-9548-BE21C32CAA58.html)
document the single-speed 9:1 reduction, 355 V nominal Li-ion pack, and
320/335 mm non-Performance brake rotors. The motor table's 320 V entry is
not used as the nominal battery voltage. Tesla also documents
[body dimensions](https://www.tesla.com/ownersmanual/2017_2023_model3/en_us/GUID-56562137-FC31-4110-A13C-9A9FC6657BF0.html).

The 1,611 kg curb mass plus 75 kg driver, 18-inch tire choice, 50 kWh working
energy capacity, constant efficiencies, auxiliary load, regeneration limits,
road-load/handling values, and initial 80% SOC are **not validated for a
particular physical car**. SOC is an energy fraction with constant nominal
voltage; there is no electrochemical, temperature, or OEM BMS model. No
thermal derating or measured efficiency map is available. Motor losses at
zero speed are not represented by the constant-efficiency approximation.

The visible body is the existing GPL TORCS `kc-2000gt` asset, identified in the
car selection name as a proxy. Its graphics are not a Tesla model. Dimensions,
motor, gearing, and other configured parameters are replaced for the experiment;
the donor suspension/tire solver and remaining template parameters are not
a certified Tesla handling model. Engine audio is replaced with silence;
road and tire sounds remain.

## Simulator behavior

The EV branch is opt-in via `Electric Powertrain/enabled=yes`; existing
combustion cars retain the original engine path. The experimental EV uses:

- A torque/power-limited electric motor, with no combustion idle or fuel burn.
- One permanently coupled forward gear (D) and a reverse gear (R); there is no
  neutral. The generic simulator retains a 0.001 kg fuel sentinel, compensated
  in configured base mass, for compatibility with its race logic.
  - **Selection:** each step, `selectEvGear` turns the driver's gear command into D or R.
    - D → R needs an explicit reverse request (gear ≤ −1). A sequential down-shift or a
      neutral request does not count.
    - R → D accepts any request ≥ 0.
    - Either change happens only with |longitudinal speed| < 0.5 m/s and the brake pedal
      above 0.05. Otherwise the request is ignored and the gear is kept.
    - A held request changes the gear once.
  - **Mechanics:** reverse uses the TORCS gearbox ratio −1 (overall −9). The motor speed is
    therefore positive while the car moves backwards, and the EV kernel's motor-frame rules
    (propulsion, lift-off, propulsion limiter, energy) apply unchanged. Backward drive
    discharges the pack; reverse lift-off recovers energy.
  - **Reverse limits** (modelling values, not Tesla specifications):
    - `reverse max speed mps`: default 15 km/h, with the same 1 m/s taper as the forward top
      speed, so it settles near 14.7 km/h without on/off switching on flat ground.
    - `reverse torque fraction`: default 25 % of the forward torque, i.e. 101 Nm.
    - 0 for either disables reverse.
    - The 15 km/h value is a **propulsion** speed limit: above it the motor gives no reverse
      drive torque, but nothing brakes the car. On a downhill slope gravity can therefore
      carry the car above 15 km/h in reverse (18.3 km/h was seen in a keyboard trial). The
      forward top-speed limit behaves the same way. No automatic speed-holding brake is
      implemented; the driver brakes.
    - Limit order: torque cap × pedal × taper × propulsion fraction (SOP limiter) × energy limit.
  - **Brake pedal in reverse:** friction only (no brake regeneration).
  - **Defaults and profiles:** the defaults apply without XML keys, so profiles v2/v3 are
    unchanged. A drive that never requests reverse (the AI course) is byte-identical to before.
  - **Telemetry:** no gear field. TORCS shows R on its own gear indicator.
- Lift-off regeneration, fading below 2 m/s, with a shaft power cap. This is an
  explicit simplified control law, not Tesla's actual firmware or a claim to
  reproduce its pedal calibration.
- Blended brake-pedal regeneration (profile v3). The brake pedal still commands
  the friction brakes. Part of the **rear** friction request is replaced by extra
  motor regeneration, so the total braking torque is unchanged.
  - **How:** each physics step:
    1. The rear-axle friction torque the pedal asks for is converted to motor torque
       (÷ 9:1 ratio).
    2. The kernel adds regeneration up to that amount, on top of unchanged lift-off.
    3. The rear brake pressure is then reduced by exactly the torque the motor
       **actually** applied, after every limit.
    - Front friction is never changed. Requires a rear-wheel-drive car.
  - **Limits on the extra torque:**
    - 100 Nm configured cap.
    - Motor torque rating, and the **60 kW combined** regen shaft cap shared with lift-off.
      Above about 80 km/h lift-off alone already uses 60 kW, so the brake adds no regeneration.
    - Pack energy headroom.
    - Forward rotation only.
    - A low-speed hand-over: zero at or below 1 m/s, full from 2 m/s, so friction
      alone holds the car and finishes the stop.
    - A pack-SOC taper: full to 90 %, zero from 98 % (lift-off is not tapered).
  - **Wherever regeneration is limited, friction supplies the rest.** Braking does
    not depend on SOC or speed limits.
  - **SOC:** the vehicle model's pack energy fraction, not the cell SOC measured on the
    battery bench. The 100 Nm cap and the 90–98 % band are modelling choices, not Tesla
    calibration.
  - **XML keys:** `brake regen max torque Nm` (absent or 0 disables it: the v2 behaviour),
    `brake regen soc taper start` / `end`, and optionally `brake regen zero speed mps` /
    `full speed mps`.
  - **Verified so far (simulation and mock only):**
    - C++ kernel tests against a verbatim copy of the previous kernel:
      - disabled, or pedal 0: identical;
      - total braking torque equal for the same accelerator, brake, speed and SOC
        (worst difference 5e-13 Nm);
      - the 60 kW cap, the SOC taper, the hand-over and the energy limit all hold.
    - TORCS AI course, v2 vs v3 car XML:
      - identical up to the first braking above 1 m/s;
      - in the 20 km/h friction stop: the same stop time, distance within 9 mm, mean
        deceleration within 0.1 %;
      - +1.8 Wh recovered.
    - A v2 car XML with the new simulator DLL is byte-identical to the old DLL.
    - Keyboard mock stop from 17 km/h: same stop time and distance. ABS was enabled, but the
      human driver's ABS acts only above 10 m/s, so it did not intervene.
    - Mock battery-bench replay: no new charge request above the +1 A bench clamp.
    - TORCS straight-line brake tests, v2 vs v3 under identical inputs (2026-11-29).
      - **Setup:** a test-only copy of `aps380_ai` with the same steering, plus the ABS block
        copied from `human.cpp`. It braked from 50 and 100 km/h on the 353 m straight of
        g-track-1. The driver copy was not committed.
      - **Stock brakes** (pedal 0.35–1.0, with and without lift-off):
        - stop distance within 0.03 m (≤ 0.08 %);
        - deceleration per speed band identical above 2 m/s;
        - recovered energy +28 % to +36 % with lift-off, 0 → 15–58 Wh with the accelerator
          at neutral;
        - peak combined regen exactly 60 kW.
      - **The stock brake system cannot lock a wheel:** about 0.4 g at full pedal. ABS never
        intervened, even at full pedal from 100 km/h.
      - **ABS stress test:** the brake pressure was raised to 18,000 kPa in a test XML, equally
        for v2 and v3.
        - With the human ABS logic: ABS active in 73 % of samples, rear wheels locked 27 % of
          the time.
        - Without ABS: rear wheels locked 90 % of the time.
        - v2 and v3 had identical ABS activity, slip, lock fraction and stopping distance
          (to the millimetre).
      - **Below about 0.5 m/s:** the existing lift-off regeneration (unchanged, also in v2)
        alternates sign as the motor speed crosses zero. The final creep can then differ by
        about 0.1 s / 3 cm between runs.
  - **Not yet verified:**
    - G29 driving;
    - braking on a curve;
    - the hardware battery bench.
  - **Found during validation:** the TORCS car structure is `calloc`'ed, so new kernel
    parameters must be set explicitly in `engine.cpp`; struct defaults alone do not apply
    in the simulator.
- A brake override that prevents positive motor torque with significant brake.
- A top-speed limit with a linear taper. Propulsion torque is unchanged up to
  `max speed mps − max speed taper mps`. It then falls linearly to zero at `max speed mps`
  (62.5 m/s, 225 km/h); above that it is cut, as before.
  - **Default:** `max speed taper mps` is 1.0 m/s when the car XML does not set it. 0 restores the
    original hard cut.
  - **Why:** the hard cut alone switched full power on and off every few physics steps at top
    speed. The native telemetry samples instantaneous values, so it showed 0 ↔ 202 kW and made
    the battery-bench current request alternate between 0 and −4.15 A (2026-11-25).
  - **Effect:** with the taper the car settles where the tapered drive force equals the road
    load. In a kernel simulation with the 2026-11-25 road load that is about 61.86 m/s
    (222.7 km/h) at about 129 kW, with no on/off switching. On a track, the top speed reached
    also depends on grade and the road load of that track.
  - **Applies to:** propulsion torque only. Shaft and pack power, energy and the cell current
    request follow from it. The external propulsion fraction still multiplies the result.
    Regeneration, braking and energy accounting are unchanged.
  - **Verified so far:**
    - C++ unit tests, including a closed-loop kernel simulation at 62.5 m/s.
    - TORCS AI drives with a 10 m/s test limit: no on/off chatter; with the key absent the result
      equals an explicit 1.0.
    - Unchanged TORCS AI drives below the band: identical row for row.
    - `scripts/validate_vehicle_power.py`.
  - **Not yet verified:** a TORCS drive that actually reaches 225 km/h with the taper, and
    battery-bench current tracking at top speed.
- Physics-step electrical energy integration, pack depletion/full-charge
  bounds, and signed shaft work for a vehicle rolling backwards.

Regeneration is derived from motor torque and angular velocity. An impact
can reduce speed without being counted as recovered battery energy. These
are simulated electrical quantities, not measurements from a physical Tesla.

Each race creates a new `runtime/telemetry/aps380_ev_N_carM.csv` and effective
car-parameter XML. An adjacent profile JSON is addressed by ID and content
hash. CSV fields include longitudinal/lateral/vertical speed, damage, latched
collision flags, motor torque/speed/power, pack power/current/energy, SOC, and
cumulative discharge/recovery. The older four-column human recorder remains
available, but it is not the input to this EV analysis.

## Setup and driving

From the repository root, after building Release/x64:

```powershell
& .\aps380_torcs_starter\.venv\Scripts\python.exe scripts\configure_tesla.py
.\scripts\launch_tesla.ps1
```

Setup copies the current calibrated G29 preferences into `.local/tesla-profile`
on first use. It configures human player 1 with automatic transmission, no
auto-reverse, ABS/ASR enabled, and pro skill; Practice has one human driver,
CG Road Circuit 1, no fuel consumption or tire wear, and damage enabled.
The existing Windows user profile and stock car definitions are preserved.
Generated car assets live under the ignored runtime directory and can be
recreated with the setup script. A new permissive EV category avoids the
combustion category's idle/gear limits.

The launcher sets `APS380_TORCS_PROFILE` to the workspace profile; opening
`wtorcs.exe` directly uses the ordinary Windows profile instead.
Choose **Race > Practice**, then start with the configured human driver.
For initial checks, accelerate gently to 20–40 km/h, hold near-steady speed
for at least 10 seconds on a straight, release the accelerator, and then
test friction braking. Avoid impacts; steering is still required at corners.
Finish or pause the race before processing so the file is stable.

```powershell
.\scripts\process_tesla.ps1
```

Processing selects the newest native EV CSV and its captured profile. It
rejects a mismatched car/profile, missing effective parameter XML, invalid
timestamps or numbers, inconsistent electrical quantities, and broken energy
counters. It audits the effective mass, reduction and electrical settings.
It does not clamp or scale to an 18650 cell. Outputs are vehicle-level pack
profiles and energy summaries, with collision/lateral-motion/speed-jump flags.
Energy totals use cumulative physics-step counters, avoiding sampling losses.
Old illustrative cell limits remain confined to the older offline workflow.

## Validation completed

- Release/x64 native simulator and Windows launcher built successfully.
- 14 standalone EV kernel checks cover torque/power limits, positive and
  negative shaft work, battery boundaries, neutral, brake override and low-speed
  regeneration. 10 existing combustion-engine tests pass.
- 25 Python tests pass, including native profile identity, power/current/SOC
  consistency, energy conservation, counter reset detection, and collision
  deceleration without invented recovery.
- A headless AI race created 3,302 native samples over 66.02 seconds; the
  Python processor accepted their profile, effective configuration and energy
  accounting. This AI drive had impacts and lateral motion and is an integration
  smoke test, not performance calibration or human G29 data.

To establish real-car fidelity, obtain a year/trim-specific homologation or
VIN-backed specification and measured coastdown, acceleration, pack-voltage,
efficiency, and regenerative-limit data. Match the controlled TORCS drive to
those observations before describing the result as validated Tesla behavior.

## Automated course validation and profile v2

The current profile uses the continuous neutral-pedal law added for low-load
steady driving. Historical recordings retain their captured v1 profiles.
See [the autonomous validation instructions](tesla-ai-validation.md) to run
the new `aps380_ai` driver, collect repeated 30/50 km/h speed holds, test
lift-off and friction braking separately, stop, and complete the course.
