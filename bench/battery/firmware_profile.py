"""ESP32 firmware current-profile handshake for the bench (--current-profile 6A / 10A on hardware).

The APS380 bench firmware (new-PCB build with selectable limit profiles) boots in PROFILE 5A. The bench sends
`PROFILE 6A` / `PROFILE 10A` when it opens the ESP32 link; the firmware answers with one INFO line (printProfile).
PROFILE 6A exists only in the v2 bench build (APS380FW_bench_v2.ino); the build flashed on 2026-11-30 answers
"PROFILE: unknown '6A'", which blocks ARM. Example (10A):

    INFO,<t_ms>,PROFILE 10A selected: PSU 2.0 A | warn/crit e-load 12.40/13.20 A, PSU 2.10/2.40 A,
                cell discharge 10.40/11.20 A, cell charge 2.10/2.40 A

Anything else blocks ARM: no answer within the timeout, an unknown/unsupported command reply, a different
profile, "selected (INA limit write FAILED)", alarm limits that differ from the expected table, a lost link,
or an ESP32 reboot / profile report other than the expected one after verification (the firmware does not
store the selection; a reboot returns to 5A). The firmware version on the board is never assumed: only the
reply is trusted, and only when it matches exactly.
"""
import math
import re
import threading
import time

# Alarm limits the bench firmware source (APS380FW_bench_v2.ino, PROFILES[]) reports for each profile.
# (warn, crit) in A, in the order the firmware prints them.
#   6A: envelope PSU 1 A, e-load 0..7.5 A, cell +1 / -6.5 A (battery_bench CURRENT_PROFILES['6A']); same margins as
#       the 5A row (warn +0.2 A, crit +0.6 A); PSU and charge limits equal the 5A ones.
EXPECTED_LIMITS = {
    '6A': {'psu_nominal_A': 1.0, 'eload': (7.70, 8.10), 'psu': (1.05, 1.20),
           'cell_discharge': (6.70, 7.10), 'cell_charge': (1.05, 1.20)},
    '10A': {'psu_nominal_A': 2.0, 'eload': (12.40, 13.20), 'psu': (2.10, 2.40),
            'cell_discharge': (10.40, 11.20), 'cell_charge': (2.10, 2.40)},
}
LIMIT_TOLERANCE_A = 0.005
DEFAULT_TIMEOUT_S = 3.0

_NUM = r'(-?\d+(?:\.\d+)?)'
PROFILE_LINE = re.compile(
    r'^PROFILE (\S+) (selected(?: \(INA limit write FAILED\))?|active(?: at boot.*)?): '
    r'PSU ' + _NUM + r' A \| warn/crit e-load ' + _NUM + '/' + _NUM + r' A, PSU ' + _NUM + '/' + _NUM +
    r' A, cell discharge ' + _NUM + '/' + _NUM + r' A, cell charge ' + _NUM + '/' + _NUM + r' A$')
STATUS_PROFILE_LINE = re.compile(r'^PROFILE (\S+) \(PSU ')          # printStatus(): "PROFILE 5A (PSU 1.0 A; ..."


def parse_profile_message(message):
    """Parse one printProfile() INFO message; None if it is not one."""
    m = PROFILE_LINE.match(message.strip())
    if not m:
        return None
    v = [float(x) for x in m.groups()[2:]]
    return {'name': m.group(1), 'what': m.group(2), 'psu_nominal_A': v[0], 'eload': (v[1], v[2]),
            'psu': (v[3], v[4]), 'cell_discharge': (v[5], v[6]), 'cell_charge': (v[7], v[8])}


def limits_match(parsed, expected):
    for key in ('eload', 'psu', 'cell_discharge', 'cell_charge'):
        if any(abs(a - b) > LIMIT_TOLERANCE_A for a, b in zip(parsed[key], expected[key])):
            return False, f'{key} warn/crit {parsed[key]} A, expected {expected[key]} A'
    if abs(parsed['psu_nominal_A'] - expected['psu_nominal_A']) > LIMIT_TOLERANCE_A:
        return False, f"PSU {parsed['psu_nominal_A']} A, expected {expected['psu_nominal_A']} A"
    return True, ''


class FirmwareProfileCheck:
    """Verifies that the ESP32 switched to the expected profile; arm_error() is None only when verified.

    Fed from the ESP32 reader thread (on_line); read from the bench thread (arm_error / snapshot).
    States: PENDING -> VERIFIED or FAILED. FAILED is final (restart the bench after fixing the cause).
    """

    def __init__(self, profile='10A', timeout_s=DEFAULT_TIMEOUT_S, clock=time.perf_counter, on_change=None):
        if profile not in EXPECTED_LIMITS:
            raise ValueError(f'no firmware handshake defined for profile {profile!r}')
        if not (isinstance(timeout_s, (int, float)) and math.isfinite(timeout_s) and timeout_s > 0):
            raise ValueError('timeout_s must be positive')
        self.profile, self.expected = profile, EXPECTED_LIMITS[profile]
        self.command = f'PROFILE {profile}'
        self.timeout_s, self.clock, self.on_change = timeout_s, clock, on_change
        self.lock = threading.Lock()
        self.state, self.reason = 'PENDING', 'waiting for the firmware reply to ' + self.command
        self.started = None
        self.reply = None
        self.last_t_ms = None

    # -------------------------------------------------------------------- state
    def _set(self, state, reason):
        changed = False
        with self.lock:
            if self.state == 'FAILED' or (self.state == state and self.reason == reason):
                return
            self.state, self.reason = state, reason
            changed = True
        if changed and self.on_change is not None:
            self.on_change(state, reason)

    def start(self, now=None):
        """The command was (about to be) sent: the timeout runs from here."""
        with self.lock:
            self.started = self.clock() if now is None else now

    def snapshot(self):
        with self.lock:
            return {'profile': self.profile, 'command': self.command, 'state': self.state, 'reason': self.reason,
                    'reply': self.reply}

    # -------------------------------------------------------------------- input
    def on_line(self, kind, payload, text):
        if kind == 'DATA' and isinstance(payload, dict):
            t_ms = payload.get('t_ms')
            if isinstance(t_ms, (int, float)):
                if self.last_t_ms is not None and t_ms <= self.last_t_ms:
                    self._set('FAILED', 'ESP32 rebooted (time went backwards): it is back in PROFILE 5A')
                self.last_t_ms = t_ms
            return
        if kind != 'INFO' or not isinstance(payload, dict):
            return
        message = str(payload.get('message', '')).strip()
        upper = message.upper()
        if upper.startswith('UNKNOWN COMMAND') and 'PROFILE' in upper:
            self._set('FAILED', f'firmware does not support {self.command!r}: {message[:120]}')
            return
        if upper.startswith('PROFILE: UNKNOWN'):
            self._set('FAILED', f'firmware rejected {self.command!r}: {message[:120]}')
            return
        parsed = parse_profile_message(message)
        if parsed is None:
            m = STATUS_PROFILE_LINE.match(message)
            if m and m.group(1) != self.profile:
                self._set('FAILED', f'firmware reports PROFILE {m.group(1)} (STATUS)')
            elif upper.startswith('PROFILE'):
                self._set('FAILED', f'unrecognised profile reply: {message[:120]}')
            return
        if parsed['what'].startswith('active at boot'):
            self._set('FAILED', f"ESP32 rebooted: firmware reports PROFILE {parsed['name']} at boot")
            return
        if parsed['name'] != self.profile:
            self._set('FAILED', f"profile mismatch: firmware reports PROFILE {parsed['name']}, expected {self.profile}")
            return
        if parsed['what'] != 'selected' and self.state != 'VERIFIED':
            if 'FAILED' in parsed['what']:
                self._set('FAILED', 'firmware selected the profile but could not write the INA3221 alarm limits')
            else:
                self._set('FAILED', f"unexpected profile reply ({parsed['what']}) before the selection")
            return
        ok, why = limits_match(parsed, self.expected)
        if not ok:
            self._set('FAILED', f'firmware PROFILE {self.profile} limits differ from the expected table: {why}')
            return
        with self.lock:
            self.reply = message
        self._set('VERIFIED', f'firmware confirmed PROFILE {self.profile} with the expected alarm limits')

    # -------------------------------------------------------------------- gate
    def arm_error(self, link_stop_reason=None):
        """None when ARM may proceed; otherwise the reason ARM is blocked."""
        if link_stop_reason:
            self._set('FAILED', f'ESP32 link lost before/while verifying the firmware profile: {link_stop_reason}')
        with self.lock:
            state, reason, started = self.state, self.reason, self.started
        if state == 'PENDING' and started is not None and self.clock() - started > self.timeout_s:
            self._set('FAILED', f'no firmware reply to {self.command!r} within {self.timeout_s:g} s')
            with self.lock:
                state, reason = self.state, self.reason
        if state == 'VERIFIED':
            return None
        prefix = 'firmware profile check pending: ' if state == 'PENDING' else 'firmware profile check FAILED: '
        return prefix + reason + ('' if state == 'PENDING' else '. Fix it and restart the bench.')
