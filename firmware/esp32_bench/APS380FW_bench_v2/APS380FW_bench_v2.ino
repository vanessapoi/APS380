/*
  battery_monitor.ino  -  APS380 battery test bench firmware (ESP32 DevKit)

  What it does
    - Reads cell temperature from a MAX31865 + PT1000 probe (2-wire, 10 kOhm Rref) over SPI
    - Reads current on 3 channels from an INA3221 over I2C
        CH1 = E-Load (5 mOhm), CH2 = PSU (20 mOhm), CH3 = Cell (5 mOhm)
    - Bidirectional current (sign shows direction), per-channel limits
    - Counts charge in/out of the cell (Ah) for capacity tests
    - Raises alarms: red LED + an EVENT line on serial
        WARN  = blinking LED, clears by itself when the condition goes away
        CRIT  = solid LED, LATCHED until you send RESET (or press EN on the ESP32)
    - Streams CSV lines to the PC over USB serial (115200 baud)

  Library needed (Arduino IDE > Library Manager):
    - "Adafruit MAX31865"  -> click "Install All" so Adafruit BusIO comes too
      (BusIO is also used here for the INA3221, so no INA library is needed)

  Wiring - Power Interface PCB (ESP32 DevKit in sockets J5/J6, Nov 25 schematic)
    MAX31865 (J1): +3.3V  GND  SCK->18  MISO->19  MOSI->23  CS->17  RDY->16 (not used)
    INA3221:       SDA->21  SCL->22  CRITICAL->4  WARNING->33  TC->32  PV->25
                   (TC and PV are not used; the firmware leaves 32 and 25 alone)
    GPIO 13, 14, 26, 27 go to other parts of the PCB - not used by this firmware yet.
    The onboard LED (GPIO 2) shows the alarm state (blink = warning, solid = critical).

  Serial output (one line each, comma separated)
    INFO,<t_ms>,<message>
    HDR,<column names>                      (header for the DATA lines)
    DATA,<t_ms>,<state>,<temp_C>,...        (one per sample, see printHeader())
    EVENT,<t_ms>,<WARN|CRIT|INFO>,<code>,<SET|CLEAR|RESET|STILL_ACTIVE>,<value>

  Commands you can type (Serial Monitor or pc_logger.py), then Enter:
    RESET   clear latched CRIT alarms (only clears ones whose condition is gone)
    STATUS  list the alarms that are currently active
    HDR     print the CSV header again
    AH RESET               zero the cell's charged / discharged Ah counters
    SIM ON / SIM OFF       fake sensor data on/off (see "Simulator" below)
    SIM TEMP 55            set the simulated temperature (C)
    SIM I 2 1.3            set the simulated current on channel 2 (A)
    SIM V 1 3.7            set the simulated voltage on channel 1 (V)
    SIM RTDOPEN / RTDOK    simulate the temperature sensor falling off / coming back
    SIM AUTO               go back to the built-in 180 s scenario

  DATA columns
    t_ms, state (OK/WARN/CRIT), temp_C, rtd_ohm, rtd_fault,
    i1_A, i2_A, i3_A, vbus1_V, vbus2_V, vbus3_V, vest1_V, vest2_V, vest3_V,
    ina_mask, src (HW = real sensors, SIM = simulated), cell_chg_Ah, cell_dis_Ah
*/

#include <Wire.h>
#include <SPI.h>
#include <math.h>
#include <Adafruit_MAX31865.h>
#include <Adafruit_I2CDevice.h>

// ============================== SETTINGS ==============================

// ---- Pins ----
const int PIN_SDA       = 21;
const int PIN_SCL       = 22;
const int PIN_INA_CRIT  = 4;    // INA3221 CRITICAL, open-drain, active LOW (PCB: J6-13)
const int PIN_INA_WARN  = 33;   // INA3221 WARNING,  open-drain, active LOW (PCB: J5-8)
const int PIN_MAX_CS    = 17;   // MAX31865 chip select (PCB: J6-11). SPI uses 18/19/23
const int PIN_ALARM_LED = -1;   // external red LED: -1 = none. (GPIO 25 is the INA's PV
                                //   line on the PCB, so it must NOT be driven)
const int PIN_BOARD_LED = 2;    // onboard LED on most ESP32 DevKits

// ---- Temperature sensor ----
// Probe: PT1000 (~1000 ohm at 0 C, measured ~1 kOhm). Board: MAX31865 whose
// reference resistor (Rref) is 10 kOhm (marked "103"). The board measures
// probe/Rref, so RREF must match the resistor actually on the board.
const bool  ENABLE_RTD = true;     // set false to test the INA side without the RTD board
const float RREF       = 10000.0;  // reference resistor on the board, ohms
const float RNOMINAL   = 1000.0;   // PT1000 = 1000 ohm at 0 C
const max31865_numwires_t RTD_WIRES = MAX31865_2WIRE;

// ---- Optional temperature calibration ----
// With the right RREF/RNOMINAL the standard PT1000 table is used. If readings
// are a few degrees off (a plain 5% "103" Rref can do that), turn this on and
// fill in two measured points: rtd_ohm at room temperature (with a thermometer
// reading) and rtd_ohm in ice water (0 C).
const bool  RTD_USE_CALIBRATION = false;  // false = standard PT1000 table
const float CAL_R1_OHM  = 1086.0;  // rtd_ohm at room temperature
const float CAL_T1_C    = 22.0;    // room temperature (from a thermometer)
const float CAL_R2_OHM  = 0.0;     // rtd_ohm in ice water - 0 means "not measured yet"
const float CAL_T2_C    = 0.0;     // ice water = 0 C
const float CAL_ASSUMED_SLOPE = 3.85;  // ohm per C for a PT1000, used until point 2 is measured

// ---- Temperature limits (18650 cell) ----
// High side
const float TEMP_WARN_C        = 45.0;  // warning on
const float TEMP_WARN_CLEAR_C  = 43.0;  // warning off (hysteresis)
const float TEMP_CRIT_C        = 60.0;  // critical, latched (upper limit)
// Low side
const float TEMP_LOW_WARN_C       = -5.0;   // warning on (getting cold)
const float TEMP_LOW_WARN_CLEAR_C = -3.0;   // warning off
const float TEMP_LOW_CRIT_C       = -10.0;  // critical, latched (lower limit)
// Readings outside this range can't be real -> treated as a broken sensor.
// Must stay outside the limits above. (A disconnected probe reads about -242 C.)
const float TEMP_MIN_VALID_C   = -40.0;
const float TEMP_MAX_VALID_C   = 100.0;
const float TEMP_MAX_RATE_C_S  = 5.0;   // faster change than this = sensor fault

// ---- INA3221 channels ----
// Physical wiring (confirmed Nov 20): CH1 = E-Load, CH2 = PSU, CH3 = Cell.
// The names below are used in alarm codes (e.g. CH3_CELL_OVERCURRENT) and messages.
const char* CH_NAME[3]    = {"ELOAD", "PSU", "CELL"};
const float SHUNT_OHMS[3] = {0.005, 0.020, 0.005};  // ohms. 5 mOhm: +/-32 A, 8 mA steps. 20 mOhm: +/-8.2 A, 2 mA steps

// Which direction counts as POSITIVE current on each channel: +1 or -1.
// This only changes how readings are REPORTED. The INA's own CRITICAL/WARNING
// pins always trip on current flowing into IN+ (the boot message says which
// reported direction that is). To move the hardware pins to the other direction,
// swap that channel's two wires at the INA and flip its sign here.
//   CH1 E-Load: +1  (not checked yet - set so current INTO the e-load reads positive)
//   CH2 PSU:    -1  (read negative while the PSU was supplying current)
//   CH3 Cell:   -1  APS380 bench convention: CHARGING = positive, DISCHARGING = negative.
//               (Raw reading was negative while charging, so the sign is flipped.)
//               If you flip the cell's sign, also flip CELL_DISCHARGE_POSITIVE below.
const int CURRENT_SIGN[3] = {+1, -1, -1};

// Current limits per channel, in amps.                       E-Load  PSU   Cell
// E-Load and PSU: either direction. Cell: these are the DISCHARGE limits -
// its CHARGE limits are separate, just below.
// Keep each crit limit inside the channel's range (PSU ~8.2 A, others ~32 A).
// ---- Current-limit profiles (APS380 bench) ----
// Cell current = PSU - e-load (+ = charging). Each profile's limits sit just above its bench
// envelope so normal operation does not alarm.
//   5A  (default at every boot): PSU 1 A CC, e-load 0..6 A,  cell +1 A .. -5 A  (as flashed 2026-11-25)
//   6A  (select with PROFILE 6A):  PSU 1 A CC, e-load 0..7.5 A, cell +1 A .. -6.5 A (APS380 6A EV profile)
//   10A (select with PROFILE 10A): PSU 2 A CC, e-load 0..12 A, cell +2 A .. -10 A
// The selection is NOT stored: every reboot starts in 5A. Only the alarm limits change; the
// firmware still switches nothing off.
struct LimitProfile {
  const char* name;
  float psuA;                                   // PSU CC setting this profile is meant for
  float warn[3], warnClear[3], crit[3];         // E-Load, PSU, Cell (cell: DISCHARGE limits)
  float chgWarn, chgWarnClear, chgCrit;         // cell CHARGE limits
};
const LimitProfile PROFILES[] = {
  {"5A",  1.0f, { 6.2f, 1.05f,  5.2f}, { 6.1f, 1.02f,  5.1f}, { 6.6f, 1.2f,  5.6f}, 1.05f, 1.02f, 1.20f},
  {"6A",  1.0f, { 7.7f, 1.05f,  6.7f}, { 7.6f, 1.02f,  6.6f}, { 8.1f, 1.2f,  7.1f}, 1.05f, 1.02f, 1.20f},
  {"10A", 2.0f, {12.4f, 2.10f, 10.4f}, {12.2f, 2.04f, 10.2f}, {13.2f, 2.4f, 11.2f}, 2.10f, 2.04f, 2.40f},
};
const int PROFILE_COUNT = sizeof(PROFILES) / sizeof(PROFILES[0]);
int activeProfile = 0;                          // 0 = 5A at boot

// Active limits (initialised with the 5A profile; applyProfile() changes them)
float CURR_WARN_A[3]       = { 6.2, 1.05, 5.2};  // warning on
float CURR_WARN_CLEAR_A[3] = { 6.1, 1.02, 5.1};  // warning off
float CURR_CRIT_A[3]       = { 6.6, 1.2,  5.6};  // critical, latched

// Cell CHARGE limits (current going into the cell), amps
float CELL_CHG_WARN_A       = 1.05;  // warning on   (5A profile: charge limit +1 A = PSU current)
float CELL_CHG_WARN_CLEAR_A = 1.02;  // warning off
float CELL_CHG_CRIT_A       = 1.20;  // critical, latched

// ---- Charge counting (capacity tests) ----
// Adds up the cell's current over time: cell_chg_Ah = charge put in,
// cell_dis_Ah = charge taken out. Zero with AH RESET.
// Counters restart at 0 whenever the ESP32 reboots (the PC log keeps the history).
const int   CELL_CH           = 3;     // which channel (1-3) is the cell
const bool  CELL_DISCHARGE_POSITIVE = false; // false: cell reads + when charging, - when discharging (APS380 bench)
const float CHARGE_DEADBAND_A = 0.02;  // ignore smaller currents (noise) when counting

// ---- Perfboard test rig (resistors standing in for Cell / E-Load / PSU) ----
// Used only to ESTIMATE the regulator voltage from the measured current:
//   V_regulator ~= I * (R_load + R_shunt)
// If the three estimates disagree, the order below doesn't match how the
// perfboard is wired to CH1/CH2/CH3 - swap the numbers until they agree.
const bool  RIG_MODE              = false;  // true only with the perfboard resistor rig
const float RIG_LOAD_OHMS[3]      = {22.0, 10.0, 68.0};   // matches the perfboard as wired
const float RIG_RESISTOR_RATING_W = 0.25;  // typical small through-hole resistor

// ---- Timing ----
// APS380 bench: 10 Hz for the PC bench controller (was 500 ms / 3 samples = 1.5 s).
const uint32_t SAMPLE_PERIOD_MS = 100;  // one DATA line every 0.1 s
const uint8_t  DEBOUNCE_SAMPLES = 5;    // condition must hold this many samples in a row (0.5 s)
// The MAX31865 one-shot read blocks ~75 ms, so the RTD is read every Nth sample (2 Hz);
// the other DATA lines repeat the last temperature. Temperature alarms keep a 1.5 s debounce.
const uint8_t  RTD_EVERY_N      = 5;
const uint8_t  RTD_DEBOUNCE     = 3;    // RTD samples (3 x 0.5 s = 1.5 s)

// ---- Simulation mode ----
// Replaces the sensor readings with made-up ones so the PC software can be built
// and tested without hardware. Everything else (alarms, LED, CSV) runs as normal.
// Turn it on/off any time by typing SIM ON / SIM OFF - no re-upload needed.
const bool SIM_START_ON = false;   // true = boot straight into simulation mode

// ---- INA alert line(s) and red LED D1 on the sensing PCB ----
// On the sensing PCB the INA's WARNING and CRITICAL outputs share ONE line, with
// D1 on it. The INA pulls that line low by itself for its own warnings and
// criticals - but only for current, one direction per channel (on its own it
// lit D1 for the e-load, never for PSU charging, the cell or temperature).
// With D1_FOR_ALL_FLAGS on, the ESP32 also pulls the line low for every flag,
// so D1 = "something is wrong". Criticals are latched: D1 stays on until RESET.
// Because the line can't say WARNING vs CRITICAL, the firmware reads the INA's
// status register to find out which level (and which channel) tripped.
// Safe: the line is open-drain, so the ESP32 only ever pulls it low or lets go.
// NOTE: anything else on the PCB connected to that line sees it go low too.
const bool ALERT_LINES_SHARED   = true;   // true: WARNING + CRITICAL tied together (sensing PCB).
                                          //   The ESP32 watches/pulls both CRITICAL (GPIO 4)
                                          //   and WARNING (GPIO 33) lines.
const bool D1_FOR_ALL_FLAGS     = true;   // false: D1 only lights when the INA chip itself trips
const bool D1_ALSO_FOR_WARNINGS = true;   // false: D1 only for critical flags
const bool D1_ON_CRITICAL_LINE  = true;   // only used if ALERT_LINES_SHARED = false:
                                          //   true = D1 on CRITICAL (GPIO 4), false = on WARNING (GPIO 33)

// ======================================================================

// INA3221 registers
const uint8_t INA_REG_CONFIG = 0x00;
const uint8_t INA_REG_MASK   = 0x0F;
const uint8_t INA_REG_MFG_ID = 0xFE;  // reads 0x5449 ("TI")
const uint8_t INA_REG_DIE_ID = 0xFF;  // reads 0x3220
// Config: CH1-3 on, 4-sample averaging, 1.1 ms bus + shunt conversion, continuous.
// Full 3-channel update = 3 x 4 x 2.2 ms = ~26 ms, inside the 100 ms sample period.
// (16 averages = 0x7527, ~106 ms, is too slow for 10 Hz.)
const uint16_t INA_CONFIG_VALUE = 0x7327;

Adafruit_MAX31865 rtd(PIN_MAX_CS);
Adafruit_I2CDevice* ina = nullptr;
uint8_t inaAddr = 0;
bool inaPresent = false;

// ---------------------------- Alarms ----------------------------
enum Level : uint8_t { LVL_OK = 0, LVL_WARN = 1, LVL_CRIT = 2 };

struct Alarm {
  const char* code;
  Level level;
  bool latched;
  uint8_t count;    // consecutive samples the condition has been true
  bool active;
  float lastValue;
};

enum AlarmId {
  A_TEMP_HIGH, A_TEMP_OVER, A_RTD_FAULT,
  A_INA_MISSING, A_INA_PIN_WARN, A_INA_PIN_CRIT,
  A_I_WARN_1, A_I_WARN_2, A_I_WARN_3,
  A_I_CRIT_1, A_I_CRIT_2, A_I_CRIT_3,
  A_SAT_1, A_SAT_2, A_SAT_3,
  A_RIG_PWR_1, A_RIG_PWR_2, A_RIG_PWR_3,
  A_TEMP_LOW, A_TEMP_UNDER,
  A_COUNT
};

Alarm alarms[A_COUNT] = {
  {"TEMP_HIGH",                LVL_WARN, false, 0, false, NAN},
  {"TEMP_OVER_LIMIT",          LVL_CRIT, true,  0, false, NAN},
  {"RTD_SENSOR_FAULT",         LVL_CRIT, true,  0, false, NAN},
  {"INA_NOT_RESPONDING",       LVL_CRIT, true,  0, false, NAN},
  {"INA_WARNING_PIN",          LVL_WARN, false, 0, false, NAN},
  {"INA_CRITICAL_PIN",         LVL_CRIT, true,  0, false, NAN},
  // Per-channel alarms: names are filled in by buildAlarmCodes() from CH_NAME
  {"", LVL_WARN, false, 0, false, NAN}, {"", LVL_WARN, false, 0, false, NAN}, {"", LVL_WARN, false, 0, false, NAN},
  {"", LVL_CRIT, true,  0, false, NAN}, {"", LVL_CRIT, true,  0, false, NAN}, {"", LVL_CRIT, true,  0, false, NAN},
  {"", LVL_CRIT, true,  0, false, NAN}, {"", LVL_CRIT, true,  0, false, NAN}, {"", LVL_CRIT, true,  0, false, NAN},
  {"", LVL_WARN, false, 0, false, NAN}, {"", LVL_WARN, false, 0, false, NAN}, {"", LVL_WARN, false, 0, false, NAN},
  {"TEMP_LOW",                 LVL_WARN, false, 0, false, NAN},
  {"TEMP_UNDER_LIMIT",         LVL_CRIT, true,  0, false, NAN},
};

// e.g. "CH3_CELL_OVERCURRENT" - so renaming a channel above renames its alarms too
char chAlarmCodes[12][40];
void buildAlarmCodes() {
  const char* fmt[4] = {"CH%d_%s_CURRENT_HIGH", "CH%d_%s_OVERCURRENT",
                        "CH%d_%s_SHUNT_SATURATED", "CH%d_%s_RIG_RESISTOR_OVERPOWER"};
  const int first[4] = {A_I_WARN_1, A_I_CRIT_1, A_SAT_1, A_RIG_PWR_1};
  for (int k = 0; k < 4; k++)
    for (int ch = 0; ch < 3; ch++) {
      snprintf(chAlarmCodes[k * 3 + ch], sizeof(chAlarmCodes[0]), fmt[k], ch + 1, CH_NAME[ch]);
      alarms[first[k] + ch].code = chAlarmCodes[k * 3 + ch];
    }
}

void checkAlertPins(bool commOk);   // defined further down
void handleInaFlags(uint16_t mask);

const char* levelName(Level l) {
  return l == LVL_CRIT ? "CRIT" : (l == LVL_WARN ? "WARN" : "OK");
}

void emitEvent(const Alarm& a, const char* action, float value) {
  Serial.printf("EVENT,%lu,%s,%s,%s,%.4f\n",
                (unsigned long)millis(), levelName(a.level), a.code, action, value);
}

void updateAlarm(int id, bool condition, float value, uint8_t needed = DEBOUNCE_SAMPLES) {
  Alarm& a = alarms[id];
  a.lastValue = value;
  if (condition) { if (a.count < 255) a.count++; }
  else           { a.count = 0; }

  if (!a.active && a.count >= needed) {
    a.active = true;
    emitEvent(a, "SET", value);
  } else if (a.active && !a.latched && !condition) {
    a.active = false;
    emitEvent(a, "CLEAR", value);
  }
}

Level overallLevel() {
  Level worst = LVL_OK;
  for (int i = 0; i < A_COUNT; i++)
    if (alarms[i].active && alarms[i].level > worst) worst = alarms[i].level;
  return worst;
}

void resetLatchedAlarms() {
  bool any = false;
  for (int i = 0; i < A_COUNT; i++) {
    Alarm& a = alarms[i];
    if (!a.active || !a.latched) continue;   // warnings clear by themselves
    any = true;
    if (a.count == 0) {           // condition is gone -> clear it
      a.active = false;
      emitEvent(a, "RESET", a.lastValue);
    } else {                      // still happening -> stays on
      emitEvent(a, "STILL_ACTIVE", a.lastValue);
    }
  }
  if (!any) Serial.printf("INFO,%lu,RESET: no latched alarms\n", (unsigned long)millis());
}

void printStatus() {
  Serial.printf("INFO,%lu,STATUS %s\n", (unsigned long)millis(), levelName(overallLevel()));
  Serial.printf("INFO,%lu,PROFILE %s (PSU %.1f A; crit e-load %.1f A, PSU %.2f A, cell discharge %.1f A, "
                "cell charge %.2f A)\n", (unsigned long)millis(), PROFILES[activeProfile].name,
                PROFILES[activeProfile].psuA, CURR_CRIT_A[0], CURR_CRIT_A[1], CURR_CRIT_A[2], CELL_CHG_CRIT_A);
  for (int i = 0; i < A_COUNT; i++) {
    if (alarms[i].active)
      Serial.printf("INFO,%lu,ACTIVE %s %s value=%.4f\n", (unsigned long)millis(),
                    levelName(alarms[i].level), alarms[i].code, alarms[i].lastValue);
  }
}

// ----------------------------- LEDs -----------------------------
void updateLeds() {
  bool on;
  switch (overallLevel()) {
    case LVL_CRIT: on = true; break;                         // solid
    case LVL_WARN: on = (millis() / 250) % 2; break;          // blink 2 Hz
    default:       on = false; break;
  }
  if (PIN_ALARM_LED >= 0) digitalWrite(PIN_ALARM_LED, on ? HIGH : LOW);
  digitalWrite(PIN_BOARD_LED, on ? HIGH : LOW);
}

// ---------------------------- RTD ----------------------------
// Resistance -> temperature (Callendar-Van Dusen, same method as Adafruit's library)
float rtdTempFromOhms(float r) {
  const float A = 3.9083e-3, B = -5.775e-7;
  float disc = A * A - 4 * B + (4 * B / RNOMINAL) * r;
  float t = NAN;
  if (disc >= 0) t = (-A + sqrtf(disc)) / (2 * B);
  if (!isnan(t) && t >= 0) return t;

  // Below 0 C: polynomial fit, normalized to a PT100
  float rp = r * 100.0f / RNOMINAL;
  float rpoly = rp;
  t = -242.02f;
  t += 2.2228f * rpoly;      rpoly *= rp;
  t += 2.5859e-3f * rpoly;   rpoly *= rp;
  t -= 4.8260e-6f * rpoly;   rpoly *= rp;
  t -= 2.8183e-8f * rpoly;   rpoly *= rp;
  t += 1.5243e-10f * rpoly;
  return t;
}

bool calHasTwoPoints() {
  return CAL_R2_OHM > 0 && fabsf(CAL_T2_C - CAL_T1_C) > 1.0f &&
         fabsf(CAL_R2_OHM - CAL_R1_OHM) > 0.05f;
}

float calSlopeOhmPerC() {
  return calHasTwoPoints() ? (CAL_R2_OHM - CAL_R1_OHM) / (CAL_T2_C - CAL_T1_C)
                           : CAL_ASSUMED_SLOPE;
}

// Ohms -> C using the calibration line (or the standard PT100 table)
float ohmsToTemp(float r) {
  if (!RTD_USE_CALIBRATION) return rtdTempFromOhms(r);
  return CAL_T1_C + (r - CAL_R1_OHM) / calSlopeOhmPerC();
}

float lastGoodTemp = NAN;
uint32_t lastGoodTempMs = 0;

// C -> ohms (the reverse of ohmsToTemp), used by the simulator
float tempToOhms(float t) {
  if (!RTD_USE_CALIBRATION) return RNOMINAL * (1.0f + 3.9083e-3f * t);
  return CAL_R1_OHM + (t - CAL_T1_C) * calSlopeOhmPerC();
}

// ---------------------------- Simulator ----------------------------
// AUTO runs a 180 s scenario that walks through every flag, then repeats:
//   0-30 s    normal
//   30-70 s   cell heats to 50 C         -> WARN TEMP_HIGH
//   70-100 s  cell heats to 62 C         -> CRIT TEMP_OVER_LIMIT (latched)
//   100-130 s cools to 25 C; PSU between its warn and crit limits at 110-120 s -> WARN CH2_PSU current
//   130-140 s e-load pulls just over its crit limit -> CRIT overcurrent on CH1_ELOAD and CH3_CELL
//             + INA critical pin (latched)
//   140-150 s temperature sensor open    -> CRIT RTD_SENSOR_FAULT (latched)
//   150-180 s normal
// Latched CRITs stay until RESET, so the PC software can test sending RESET.
bool simOn = SIM_START_ON;
bool simAuto = true;
float simTemp = 25.0f, simTempTarget = 25.0f;
float simI[3] = {0.50f, 0.30f, -0.20f};   // A, as reported: E-Load, PSU, Cell (cell current = PSU - e-load, + = charging)
float simV[3] = {3.88f, 3.92f, 3.90f};    // V
bool simRtdOpen = false;
uint32_t simStartMs = 0;
uint32_t simRng = 12345;

float simNoise(float amplitude) {          // small random wobble so data looks real
  simRng ^= simRng << 13; simRng ^= simRng >> 17; simRng ^= simRng << 5;
  return amplitude * (((int32_t)(simRng % 2001) - 1000) / 1000.0f);
}

void simStep() {
  if (simAuto) {
    float t = fmodf((millis() - simStartMs) / 1000.0f, 180.0f);
    float eload = 0.50f, psu = 0.30f;                  // A
    float vcell = 4.10f - 0.40f * (t / 180.0f);        // cell slowly discharging
    simV[0] = vcell - 0.02f; simV[1] = vcell + 0.02f; simV[2] = vcell;
    simRtdOpen = false;
    if      (t < 30)  simTempTarget = 25;
    else if (t < 70)  simTempTarget = 50;
    else if (t < 100) simTempTarget = 62;
    else              simTempTarget = 25;
    if (t >= 110 && t < 120) psu   = (CURR_WARN_A[1] + CURR_CRIT_A[1]) / 2;  // PSU: between warn and crit
    if (t >= 130 && t < 140) eload = CURR_CRIT_A[0] * 1.07f;                 // e-load: just over crit
    if (t >= 140 && t < 150) simRtdOpen = true;
    float intoCell = psu - eload;                            // what goes in minus what comes out
    simI[0] = eload; simI[1] = psu;
    simI[2] = CELL_DISCHARGE_POSITIVE ? -intoCell : intoCell;
  }
  // Temperature moves toward the target at 1 C/s (slow enough to pass the rate check)
  float maxStep = 1.0f * SAMPLE_PERIOD_MS * RTD_EVERY_N / 1000.0f;  // simStep runs once per RTD read
  float d = simTempTarget - simTemp;
  simTemp += (d > maxStep) ? maxStep : (d < -maxStep ? -maxStep : d);
}

void resetChargeCounters(const char* why);

void startSim(bool on) {
  simOn = on;
  simStartMs = millis();
  lastGoodTemp = NAN;      // don't let the jump between real and fake look like a fault
  resetChargeCounters(on ? "simulation started" : "simulation stopped");  // never mix real and fake Ah
  Serial.printf("INFO,%lu,Simulation %s\n", (unsigned long)millis(),
                on ? (simAuto ? "ON (auto scenario)" : "ON (manual)") : "OFF - real sensors");
}

void sampleRtd(float& tempC, float& ohms, uint8_t& fault) {
  tempC = NAN; ohms = NAN; fault = 0;
  if (simOn) {
    simStep();
    ohms = simRtdOpen ? 0.0f : tempToOhms(simTemp + simNoise(0.05f));
  } else {
    if (!ENABLE_RTD) return;
    uint16_t raw = rtd.readRTD();
    ohms  = RREF * (raw / 32768.0f);
    fault = rtd.readFault();
    if (fault) rtd.clearFault();
  }
  tempC = ohmsToTemp(ohms);

  bool implausible = isnan(tempC) || tempC < TEMP_MIN_VALID_C || tempC > TEMP_MAX_VALID_C;
  bool tooFast = false;
  uint32_t now = millis();
  if (!implausible && !isnan(lastGoodTemp)) {
    float dt = (now - lastGoodTempMs) / 1000.0f;
    if (dt > 0 && fabsf(tempC - lastGoodTemp) / dt > TEMP_MAX_RATE_C_S) tooFast = true;
  }
  bool sensorBad = fault || implausible || tooFast;

  updateAlarm(A_RTD_FAULT, sensorBad, tempC, RTD_DEBOUNCE);

  if (!sensorBad) {
    lastGoodTemp = tempC;
    lastGoodTempMs = now;
    bool warnCond = alarms[A_TEMP_HIGH].active ? (tempC > TEMP_WARN_CLEAR_C)
                                               : (tempC > TEMP_WARN_C);
    updateAlarm(A_TEMP_HIGH, warnCond, tempC, RTD_DEBOUNCE);
    updateAlarm(A_TEMP_OVER, tempC >= TEMP_CRIT_C, tempC, RTD_DEBOUNCE);
    bool lowCond = alarms[A_TEMP_LOW].active ? (tempC < TEMP_LOW_WARN_CLEAR_C)
                                             : (tempC < TEMP_LOW_WARN_C);
    updateAlarm(A_TEMP_LOW, lowCond, tempC, RTD_DEBOUNCE);
    updateAlarm(A_TEMP_UNDER, tempC <= TEMP_LOW_CRIT_C, tempC, RTD_DEBOUNCE);
  }
}

// ---------------------------- Current limits ----------------------------
// Is this reported cell current charging the cell?
bool cellIsCharging(float reportedAmps) {
  return CELL_DISCHARGE_POSITIVE ? (reportedAmps < 0) : (reportedAmps > 0);
}

// Limits that apply to this channel for current flowing this way
void limitsFor(int ch, float reportedAmps, float& warn, float& warnClear, float& crit) {
  warn = CURR_WARN_A[ch]; warnClear = CURR_WARN_CLEAR_A[ch]; crit = CURR_CRIT_A[ch];
  if (ch == CELL_CH - 1 && cellIsCharging(reportedAmps)) {
    warn = CELL_CHG_WARN_A; warnClear = CELL_CHG_WARN_CLEAR_A; crit = CELL_CHG_CRIT_A;
  }
}

// The INA's own limits only apply to raw-positive current (into IN+).
// This finds which limits match that direction on each channel.
void hwLimitsFor(int ch, float& warn, float& crit) {
  float warnClear;
  float reportedForRawPositive = (float)CURRENT_SIGN[ch];   // +1 A raw, as reported
  limitsFor(ch, reportedForRawPositive, warn, warnClear, crit);
}

// ---------------------------- INA3221 ----------------------------
bool inaRead(uint8_t reg, uint16_t& out) {
  if (!ina) return false;
  uint8_t buf[2];
  if (!ina->write_then_read(&reg, 1, buf, 2)) return false;
  out = ((uint16_t)buf[0] << 8) | buf[1];
  return true;
}

bool inaWrite(uint8_t reg, uint16_t value) {
  if (!ina) return false;
  uint8_t buf[3] = {reg, (uint8_t)(value >> 8), (uint8_t)(value & 0xFF)};
  return ina->write(buf, 3);
}

// SHUNT_OHMS must be a real resistor value (0.5 mOhm .. 1 ohm). A 0 or a typo
// would make the current infinite and trip every alarm, so such a channel is skipped.
bool shuntOk(int ch) { return SHUNT_OHMS[ch] >= 0.0005f && SHUNT_OHMS[ch] <= 1.0f; }

// Current limit (A) -> INA3221 limit register value (shunt voltage, 40 uV/LSB, bits 15..3)
uint16_t currentToLimitReg(float amps, float shuntOhms) {
  if (!(shuntOhms > 0)) return 0x7FF8;            // bad shunt setting: never trip
  long lsb = lroundf(amps * shuntOhms / 40e-6f);
  if (lsb < 0) lsb = 0;
  if (lsb > 4095) lsb = 4095;
  return (uint16_t)(lsb << 3);
}

bool findIna() {
  for (uint8_t addr = 0x40; addr <= 0x43; addr++) {
    Adafruit_I2CDevice* dev = new Adafruit_I2CDevice(addr, &Wire);
    if (dev->begin()) {
      ina = dev;
      uint16_t mfg = 0, die = 0;
      if (inaRead(INA_REG_MFG_ID, mfg) && inaRead(INA_REG_DIE_ID, die) &&
          mfg == 0x5449 && die == 0x3220) {
        inaAddr = addr;
        return true;
      }
      ina = nullptr;
    }
    delete dev;
  }
  return false;
}

bool configureIna() {
  bool ok = inaWrite(INA_REG_CONFIG, INA_CONFIG_VALUE);
  for (uint8_t ch = 0; ch < 3; ch++) {
    float hwWarn, hwCrit;
    hwLimitsFor(ch, hwWarn, hwCrit);
    ok &= inaWrite(0x07 + 2 * ch, currentToLimitReg(hwCrit, SHUNT_OHMS[ch]));  // critical
    ok &= inaWrite(0x08 + 2 * ch, currentToLimitReg(hwWarn, SHUNT_OHMS[ch]));  // warning
  }
  return ok;
}

void sampleIna(float amps[3], float vbus[3], float vest[3], uint16_t& mask) {
  for (int ch = 0; ch < 3; ch++) { amps[ch] = NAN; vbus[ch] = NAN; vest[ch] = NAN; }
  mask = 0;

  if (!ina && !simOn) {                           // try to (re)connect
    if (findIna() && configureIna())
      Serial.printf("INFO,%lu,INA3221 found at 0x%02X\n", (unsigned long)millis(), inaAddr);
  }

  bool commOk = simOn || (ina != nullptr);
  for (int ch = 0; ch < 3 && commOk; ch++) {
    uint16_t rs, rb;
    if (simOn) {
      // Build the same raw register values the real chip would return
      // simI is in "reported" direction; the chip sees the raw direction
      long s = lroundf((simI[ch] + simNoise(0.002f)) * CURRENT_SIGN[ch] * SHUNT_OHMS[ch] / 40e-6f);
      long b = lroundf((simV[ch] + simNoise(0.004f)) / 0.008f);
      s = s > 4095 ? 4095 : (s < -4095 ? -4095 : s);
      b = b > 4095 ? 4095 : (b < 0 ? 0 : b);
      rs = (uint16_t)(int16_t)(s * 8);
      rb = (uint16_t)(int16_t)(b * 8);
    } else if (!inaRead(0x01 + 2 * ch, rs) || !inaRead(0x02 + 2 * ch, rb)) {
      commOk = false; break;
    }

    int16_t shuntLsb = (int16_t)rs / 8;             // 40 uV per LSB
    int16_t busLsb   = (int16_t)rb / 8;             // 8 mV per LSB
    float shuntV = shuntLsb * 40e-6f;
    vbus[ch] = busLsb * 0.008f;
    if (!shuntOk(ch)) continue;                     // bad SHUNT_OHMS: current = nan, no alarms
    amps[ch] = CURRENT_SIGN[ch] * shuntV / SHUNT_OHMS[ch];   // sign = direction (see CURRENT_SIGN)

    float absI = fabsf(amps[ch]);
    bool saturated = (shuntLsb >= 4095 || shuntLsb <= -4095);
    updateAlarm(A_SAT_1 + ch, saturated, amps[ch]);

    float limWarn, limClear, limCrit;
    limitsFor(ch, amps[ch], limWarn, limClear, limCrit);   // cell: charge vs discharge limits
    bool warnCond = alarms[A_I_WARN_1 + ch].active ? (absI > limClear) : (absI > limWarn);
    updateAlarm(A_I_WARN_1 + ch, warnCond, amps[ch]);
    updateAlarm(A_I_CRIT_1 + ch, absI >= limCrit, amps[ch]);

    if (RIG_MODE && !simOn) {          // rig estimates mean nothing for fake data
      vest[ch] = absI * (RIG_LOAD_OHMS[ch] + SHUNT_OHMS[ch]);
      float watts = absI * absI * RIG_LOAD_OHMS[ch];
      updateAlarm(A_RIG_PWR_1 + ch, watts > RIG_RESISTOR_RATING_W, watts);
    }
  }
  if (!simOn && commOk && !inaRead(INA_REG_MASK, mask)) commOk = false;

  if (!commOk && ina) {                           // lost it: drop and retry next sample
    delete ina;
    ina = nullptr;
  }
  updateAlarm(A_INA_MISSING, !commOk, NAN);

  if (simOn) {
    // Imitate the INA's own alert pins: CRITICAL on any reading over the critical
    // limit, WARNING on the (averaged) reading over the warning limit.
    // Like the real chip, only current into IN+ (raw positive) trips them.
    bool crit = false, warn = false;
    for (int ch = 0; ch < 3; ch++) {
      if (isnan(amps[ch])) continue;
      float raw = amps[ch] * CURRENT_SIGN[ch];
      float hwWarn, hwCrit;
      hwLimitsFor(ch, hwWarn, hwCrit);
      if (raw >= hwCrit) crit = true;
      if (raw >  hwWarn) warn = true;
    }
    inaPresent = false;                           // ignore the real pins while simulating
    updateAlarm(A_INA_PIN_CRIT, crit, crit, 1);
    updateAlarm(A_INA_PIN_WARN, warn, warn, 1);
  } else if (ALERT_LINES_SHARED) {
    inaPresent = commOk;
    if (commOk) handleInaFlags(mask);
    else { updateAlarm(A_INA_PIN_CRIT, false, 0, 1); updateAlarm(A_INA_PIN_WARN, false, 0, 1); }
  } else {
    checkAlertPins(commOk);
  }
}

// ------------------------ INA alert pins ------------------------
// The INA3221 compares every conversion against the limits we programmed and
// pulls CRITICAL / WARNING low by itself. An interrupt catches every falling
// edge, so even a pulse that's over before the next 0.5 s sample is not missed.
volatile bool critEdgeSeen = false;
volatile bool warnEdgeSeen = false;
void IRAM_ATTR onCritFalling() { critEdgeSeen = true; }
void IRAM_ATTR onWarnFalling() { warnEdgeSeen = true; }

// D1's line, and the alarm that reports the INA's own signal on it
// (separate-lines mode only; in shared mode the ESP32 drives both pins)
const int D1_PIN       = D1_ON_CRITICAL_LINE ? PIN_INA_CRIT : PIN_INA_WARN;
const int D1_PIN_ALARM = D1_ON_CRITICAL_LINE ? A_INA_PIN_CRIT : A_INA_PIN_WARN;
bool espHoldingD1 = false;   // true while the ESP32 holds D1's line low

// Shared line: the INA's status register (Mask/Enable, 0Fh) says what tripped.
//   bits 9,8,7 = CF1-3: critical on CH1-3 (any single reading over the critical limit)
//   bits 5,4,3 = WF1-3: warning on CH1-3 (averaged reading over the warning limit)
// The INA clears these flags each time the register is read, and sets them again
// on its next measurement if the condition is still there.
// Alarm value = which channel (1-3) tripped, lowest channel first.
void handleInaFlags(uint16_t mask) {
  int critCh = 0, warnCh = 0;
  for (int ch = 0; ch < 3; ch++) {
    if (!critCh && (mask & (1u << (9 - ch)))) critCh = ch + 1;
    if (!warnCh && (mask & (1u << (5 - ch)))) warnCh = ch + 1;
  }
  updateAlarm(A_INA_PIN_CRIT, critCh > 0, critCh, 1);   // act immediately, no debounce
  updateAlarm(A_INA_PIN_WARN, warnCh > 0, warnCh, 1);
}

// The line just went low: read the status register now instead of waiting
// for the next 0.5 s sample, so a short critical spike is caught.
void pollInaFlagsNow() {
  critEdgeSeen = warnEdgeSeen = false;
  uint16_t mask;
  if (ina && inaRead(INA_REG_MASK, mask)) handleInaFlags(mask);
}

// Read one INA alert line. While the ESP32 holds it low itself, it says nothing
// about the INA, so it's skipped; the firmware's own current checks (same
// limits) still run, and the line is read again as soon as the ESP32 lets go.
void readAlertLine(int pin, volatile bool& edgeSeen, int alarmId, bool commOk) {
  bool pulse = edgeSeen;  edgeSeen = false;
  if (espHoldingD1 && pin == D1_PIN) { updateAlarm(alarmId, false, 0, 1); return; }
  bool now = digitalRead(pin) == LOW;
  // Only trust the pins while the INA is talking to us (an unpowered module
  // can leave the lines low); INA_NOT_RESPONDING covers that case.
  bool on = commOk && (now || pulse);
  updateAlarm(alarmId, on, on, 1);              // no extra debounce: act immediately
}

void checkAlertPins(bool commOk) {
  inaPresent = commOk;
  readAlertLine(PIN_INA_CRIT, critEdgeSeen, A_INA_PIN_CRIT, commOk);
  readAlertLine(PIN_INA_WARN, warnEdgeSeen, A_INA_PIN_WARN, commOk);
}

// Light D1 for every flag, not just the ones the INA chip catches itself.
// The INA's own alarm for D1's line is left out of the decision, otherwise the
// ESP32 would keep the line low because of a signal it caused itself.
void holdLineLow(int pin) {
  detachInterrupt(digitalPinToInterrupt(pin));
  digitalWrite(pin, LOW);
  pinMode(pin, OUTPUT_OPEN_DRAIN);               // can only pull low, never drive high
  digitalWrite(pin, LOW);
}

void releaseLine(int pin) {
  pinMode(pin, INPUT_PULLUP);                    // let go: the INA controls the line again
  if (pin == PIN_INA_CRIT) { critEdgeSeen = false; attachInterrupt(digitalPinToInterrupt(pin), onCritFalling, FALLING); }
  else                     { warnEdgeSeen = false; attachInterrupt(digitalPinToInterrupt(pin), onWarnFalling, FALLING); }
}

void updateD1() {
  if (!D1_FOR_ALL_FLAGS) return;
  Level minLevel = D1_ALSO_FOR_WARNINGS ? LVL_WARN : LVL_CRIT;
  bool on = false;
  for (int i = 0; i < A_COUNT; i++) {
    // Separate lines: the INA's alarm for D1's own line is read from that line, so
    // it's left out (otherwise the ESP32 would keep D1 on because of itself).
    // Shared line: INA alarms come from the status register, so they count.
    if (!ALERT_LINES_SHARED && i == D1_PIN_ALARM) continue;
    if (alarms[i].active && alarms[i].level >= minLevel) on = true;
  }
  if (on == espHoldingD1) return;
  espHoldingD1 = on;

  if (ALERT_LINES_SHARED) {
    if (on) { holdLineLow(PIN_INA_CRIT); holdLineLow(PIN_INA_WARN); }
    else    { releaseLine(PIN_INA_CRIT); releaseLine(PIN_INA_WARN); }
  } else {
    if (on) holdLineLow(D1_PIN); else releaseLine(D1_PIN);
  }
}

// ---------------------------- Serial ----------------------------
void printHeader() {
  Serial.println("HDR,t_ms,state,temp_C,rtd_ohm,rtd_fault,"
                 "i1_A,i2_A,i3_A,vbus1_V,vbus2_V,vbus3_V,"
                 "vest1_V,vest2_V,vest3_V,ina_mask,src,cell_chg_Ah,cell_dis_Ah");
}

// ---------------------------- Charge counting ----------------------------
double cellChgAh = 0, cellDisAh = 0;
uint32_t lastChargeMs = 0;

void resetChargeCounters(const char* why) {
  cellChgAh = cellDisAh = 0;
  lastChargeMs = 0;
  Serial.printf("INFO,%lu,Cell Ah counters zeroed (%s)\n", (unsigned long)millis(), why);
}

void updateCharge(float cellAmps, uint32_t now) {
  if (isnan(cellAmps)) { lastChargeMs = 0; return; }       // no reading: don't guess
  if (lastChargeMs != 0) {
    uint32_t dtMs = now - lastChargeMs;
    if (dtMs <= 5000) {                                    // skip big gaps (e.g. INA unplugged)
      double ah = fabs(cellAmps) * dtMs / 3600000.0;
      float intoCell = CELL_DISCHARGE_POSITIVE ? -cellAmps : cellAmps;   // + = charging
      if (intoCell >  CHARGE_DEADBAND_A) cellChgAh += ah;
      if (intoCell < -CHARGE_DEADBAND_A) cellDisAh += ah;
    }
  }
  lastChargeMs = now;
}

// Simulation commands:  SIM ON | SIM OFF | SIM AUTO | SIM TEMP <C> |
//                       SIM I <ch 1-3> <A> | SIM V <ch 1-3> <V> | SIM RTDOPEN | SIM RTDOK
void handleSimCommand(const char* c) {
  int ch; float val;
  if (!strcmp(c, "SIM ON"))        { simAuto = true;  startSim(true); }
  else if (!strcmp(c, "SIM OFF"))  { startSim(false); }
  else if (!strcmp(c, "SIM AUTO")) { simAuto = true;  startSim(true); }
  else if (!strcmp(c, "SIM RTDOPEN")) { simAuto = false; if (!simOn) startSim(true); simRtdOpen = true; }
  else if (!strcmp(c, "SIM RTDOK"))   { simAuto = false; if (!simOn) startSim(true); simRtdOpen = false; }
  else if (sscanf(c, "SIM TEMP %f", &val) == 1) {
    simAuto = false; if (!simOn) startSim(true);
    simTempTarget = val;
    Serial.printf("INFO,%lu,SIM temperature -> %.1f C (moves 1 C/s)\n", (unsigned long)millis(), val);
  } else if (sscanf(c, "SIM I %d %f", &ch, &val) == 2 && ch >= 1 && ch <= 3) {
    simAuto = false; if (!simOn) startSim(true);
    simI[ch - 1] = val;
    Serial.printf("INFO,%lu,SIM CH%d current -> %.3f A\n", (unsigned long)millis(), ch, val);
  } else if (sscanf(c, "SIM V %d %f", &ch, &val) == 2 && ch >= 1 && ch <= 3) {
    simAuto = false; if (!simOn) startSim(true);
    simV[ch - 1] = val;
    Serial.printf("INFO,%lu,SIM CH%d voltage -> %.3f V\n", (unsigned long)millis(), ch, val);
  } else {
    Serial.printf("INFO,%lu,SIM commands: ON OFF AUTO | TEMP <C> | I <1-3> <A> | V <1-3> <V> | RTDOPEN RTDOK\n",
                  (unsigned long)millis());
  }
}

// ---------------------------- Limit profiles ----------------------------
void applyProfile(int idx) {
  const LimitProfile& p = PROFILES[idx];
  for (int ch = 0; ch < 3; ch++) {
    CURR_WARN_A[ch] = p.warn[ch]; CURR_WARN_CLEAR_A[ch] = p.warnClear[ch]; CURR_CRIT_A[ch] = p.crit[ch];
  }
  CELL_CHG_WARN_A = p.chgWarn; CELL_CHG_WARN_CLEAR_A = p.chgWarnClear; CELL_CHG_CRIT_A = p.chgCrit;
  activeProfile = idx;
}

void printProfile(const char* what) {
  const LimitProfile& p = PROFILES[activeProfile];
  Serial.printf("INFO,%lu,PROFILE %s %s: PSU %.1f A | warn/crit e-load %.2f/%.2f A, PSU %.2f/%.2f A, "
                "cell discharge %.2f/%.2f A, cell charge %.2f/%.2f A\n", (unsigned long)millis(), p.name, what,
                p.psuA, p.warn[0], p.crit[0], p.warn[1], p.crit[1], p.warn[2], p.crit[2], p.chgWarn, p.chgCrit);
}

// PROFILE            -> report the active profile
// PROFILE 5A | 6A | 10A -> switch; the INA3221 alert limits are re-programmed
void handleProfileCommand(const char* c) {
  const char* arg = c + 7;
  while (*arg == ' ') arg++;
  if (!*arg) { printProfile("active"); return; }
  for (int i = 0; i < PROFILE_COUNT; i++) {
    if (!strcmp(arg, PROFILES[i].name)) {
      applyProfile(i);
      bool inaOk = ina ? configureIna() : true;
      printProfile(inaOk ? "selected" : "selected (INA limit write FAILED)");
      return;
    }
  }
  Serial.printf("INFO,%lu,PROFILE: unknown '%s' (use PROFILE 5A, PROFILE 6A or PROFILE 10A); still %s\n",
                (unsigned long)millis(), arg, PROFILES[activeProfile].name);
}

String cmdBuf;

void handleSerialCommands() {
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n' || c == '\r') {
      cmdBuf.trim();
      cmdBuf.toUpperCase();
      if (cmdBuf == "RESET")       resetLatchedAlarms();
      else if (cmdBuf == "STATUS") printStatus();
      else if (cmdBuf == "HDR")    printHeader();
      else if (cmdBuf == "AH RESET" || cmdBuf == "AHRESET") resetChargeCounters("AH RESET command");
      else if (strncmp(cmdBuf.c_str(), "PROFILE", 7) == 0) handleProfileCommand(cmdBuf.c_str());
      else if (strncmp(cmdBuf.c_str(), "SIM", 3) == 0) handleSimCommand(cmdBuf.c_str());
      else if (cmdBuf.length())
        Serial.printf("INFO,%lu,Unknown command '%s' (use RESET, STATUS, HDR, AH RESET, SIM)\n",
                      (unsigned long)millis(), cmdBuf.c_str());
      cmdBuf = "";
    } else if (cmdBuf.length() < 32) {
      cmdBuf += c;
    }
  }
}

// ---------------------------- Main ----------------------------
void setup() {
  Serial.begin(115200);
  delay(300);

  if (PIN_ALARM_LED >= 0) pinMode(PIN_ALARM_LED, OUTPUT);
  pinMode(PIN_BOARD_LED, OUTPUT);
  pinMode(PIN_INA_CRIT, INPUT_PULLUP);   // module has pull-ups too; these stop floating if unplugged
  pinMode(PIN_INA_WARN, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_INA_CRIT), onCritFalling, FALLING);
  attachInterrupt(digitalPinToInterrupt(PIN_INA_WARN), onWarnFalling, FALLING);

  // Quick LED self-test so you know the LED works
  if (PIN_ALARM_LED >= 0) digitalWrite(PIN_ALARM_LED, HIGH);
  digitalWrite(PIN_BOARD_LED, HIGH);
  delay(300);
  if (PIN_ALARM_LED >= 0) digitalWrite(PIN_ALARM_LED, LOW);
  digitalWrite(PIN_BOARD_LED, LOW);

  buildAlarmCodes();
  Serial.printf("INFO,%lu,APS380 battery monitor starting\n", (unsigned long)millis());

  for (int ch = 0; ch < 3; ch++)
    if (!shuntOk(ch))
      Serial.printf("INFO,%lu,ERROR: SHUNT_OHMS for CH%d is %.6f - must be the shunt resistor "
                    "value in ohms (e.g. 0.005). CH%d current disabled.\n",
                    (unsigned long)millis(), ch + 1, SHUNT_OHMS[ch], ch + 1);

  Wire.begin(PIN_SDA, PIN_SCL);
  if (findIna() && configureIna())
    Serial.printf("INFO,%lu,INA3221 found at 0x%02X\n", (unsigned long)millis(), inaAddr);
  else
    Serial.printf("INFO,%lu,INA3221 NOT found at 0x40-0x43 - check wiring\n", (unsigned long)millis());

  if (ENABLE_RTD) {
    rtd.begin(RTD_WIRES);
    rtd.enable50Hz(false);   // 60 Hz mains filter (North America)
    rtd.clearFault();
    Serial.printf("INFO,%lu,MAX31865 started (2-wire, Rref %.0f ohm, R0 %.0f ohm)\n",
                  (unsigned long)millis(), RREF, RNOMINAL);
    if (!RTD_USE_CALIBRATION)
      Serial.printf("INFO,%lu,RTD: standard PT%.0f table\n", (unsigned long)millis(), RNOMINAL);
    else if (calHasTwoPoints())
      Serial.printf("INFO,%lu,RTD: 2-point calibration, %.4f ohm/C\n",
                    (unsigned long)millis(), calSlopeOhmPerC());
    else
      Serial.printf("INFO,%lu,RTD: 1-point calibration only - slope ASSUMED, hot readings "
                    "may be wrong. Measure ice water and set CAL_R2_OHM.\n", (unsigned long)millis());
  } else {
    Serial.printf("INFO,%lu,RTD disabled in settings\n", (unsigned long)millis());
  }

  Serial.printf("INFO,%lu,Limits: temp high warn %.0fC crit %.0fC | low warn %.0fC crit %.0fC\n",
                (unsigned long)millis(), TEMP_WARN_C, TEMP_CRIT_C, TEMP_LOW_WARN_C, TEMP_LOW_CRIT_C);
  Serial.printf("INFO,%lu,Firmware: APS380 bench build v2 (cell + = charging, limit profiles 5A/6A/10A, "
                "%lu ms DATA, RTD every %u samples)\n", (unsigned long)millis(),
                (unsigned long)SAMPLE_PERIOD_MS, (unsigned)RTD_EVERY_N);
  printProfile("active at boot (default; PROFILE 6A / PROFILE 10A select the others)");
  for (int ch = 0; ch < 3; ch++) {
    float rangeA = shuntOk(ch) ? 0.1638f / SHUNT_OHMS[ch] : NAN;
    Serial.printf("INFO,%lu,CH%d %s: shunt %.1f mOhm, range +/-%.1f A, warn %.2f A, crit %.2f A%s, "
                  "INA alert pins trip on %s readings\n",
                  (unsigned long)millis(), ch + 1, CH_NAME[ch], SHUNT_OHMS[ch] * 1000, rangeA,
                  CURR_WARN_A[ch], CURR_CRIT_A[ch], ch == CELL_CH - 1 ? " (discharging)" : "",
                  CURRENT_SIGN[ch] > 0 ? "POSITIVE" : "NEGATIVE");
    if (ch == CELL_CH - 1)
      Serial.printf("INFO,%lu,CH%d %s charging limits: warn %.2f A, crit %.2f A "
                    "(the discharge limits above apply when discharging)\n",
                    (unsigned long)millis(), ch + 1, CH_NAME[ch], CELL_CHG_WARN_A, CELL_CHG_CRIT_A);
    if (shuntOk(ch) && CURR_CRIT_A[ch] > rangeA)
      Serial.printf("INFO,%lu,WARNING: CH%d crit limit %.1f A is above its %.1f A range - "
                    "SHUNT_SATURATED will trip first\n",
                    (unsigned long)millis(), ch + 1, CURR_CRIT_A[ch], rangeA);
  }
  if (RIG_MODE)
    Serial.printf("INFO,%lu,Rig mode: vest = estimated regulator voltage per channel\n",
                  (unsigned long)millis());
  printHeader();
  if (simOn) startSim(true);
}

uint32_t lastSampleMs = 0;

void loop() {
  handleSerialCommands();
  if (simOn) { critEdgeSeen = warnEdgeSeen = false; }               // real pins ignored in sim
  else if (critEdgeSeen || warnEdgeSeen) {                            // react right away
    if (ALERT_LINES_SHARED) pollInaFlagsNow();
    else                    checkAlertPins(inaPresent);
  }
  updateLeds();
  updateD1();

  uint32_t now = millis();
  if (now - lastSampleMs < SAMPLE_PERIOD_MS) return;
  lastSampleMs = now;

  // Currents/voltages first, then stamp the sample right after the INA read.
  float amps[3], vbus[3], vest[3]; uint16_t mask;
  sampleIna(amps, vbus, vest, mask);
  uint32_t tSample = millis();
  updateCharge(amps[CELL_CH - 1], tSample);

  // Temperature at RTD_EVERY_N x SAMPLE_PERIOD_MS; other lines repeat the last reading.
  static float tempC = NAN, ohms = NAN; static uint8_t rtdFault = 0;
  static uint8_t rtdCounter = 0;
  if (rtdCounter == 0) sampleRtd(tempC, ohms, rtdFault);
  rtdCounter = (rtdCounter + 1) % RTD_EVERY_N;

  Serial.printf("DATA,%lu,%s,%.2f,%.3f,%u,%.4f,%.4f,%.4f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%u,%s,%.5f,%.5f\n",
                (unsigned long)tSample, levelName(overallLevel()),
                tempC, ohms, rtdFault,
                amps[0], amps[1], amps[2],
                vbus[0], vbus[1], vbus[2],
                vest[0], vest[1], vest[2],
                mask, simOn ? "SIM" : "HW", cellChgAh, cellDisAh);
}