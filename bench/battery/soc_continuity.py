"""Run-to-run SOC continuity for the battery bench: the SOC_FINAL record and --continue-from.

SOC_FINAL is written to control.jsonl when a propulsion-feedback run shuts down. It holds the
final Coulomb-counted SOC at full float precision (never a rounded display value), the time it
refers to, how the run was initialized, and the settings that give the SOC its meaning
(capacity, SOP parameters, OCV reference, device).

--continue-from <previous run folder> starts the next run from that SOC. The bench refuses to
start when the record is missing, damaged, incompatible or out of order, or when another run
connected the cell after the previous run ended (its charge would be lost from the chain).
Charge that flowed between runs, while nothing was logging, cannot be recovered: the bench
reports the unobserved interval as a warning and never corrects the SOC for it.

Pure functions plus file reads only; no ports, no instrument access.
"""
import datetime as dt
import hashlib
import json
import math
from pathlib import Path

SCHEMA = 1
METHOD = 'carried_from_previous_run'
CLEAN_EXIT_STATES = ('DISARMED', 'OFF')
# SOP parameters that change what an SOC fraction means; any difference refuses the continuation.
SOC_DEFINING = ('capacity_Ah',)
LONG_GAP_S = 24 * 3600.0


class ContinuationError(RuntimeError):
    """The previous run cannot be continued; the message says why and what to do instead."""


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _wall(text):
    try:
        return dt.datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def chain_origin(run_name, soc_init):
    """The first link of a chain: carried runs inherit it, every other method starts a new chain."""
    if soc_init.get('method') == METHOD and soc_init.get('chain_origin'):
        return soc_init['chain_origin']
    return {'run': run_name, 'method': soc_init.get('method'), 'qualification': soc_init.get('qualification'),
            'initial_soc': soc_init.get('initial_soc')}


def soc_final_record(observer, soc_init, *, run_dir, device, sop_parameters, ocv_reference_id, bench_state,
                     now_wall, now_perf):
    """Fields for the SOC_FINAL event, or (None, reason) when there is no valid final SOC.

    now_wall / now_perf are the wall clock and perf_counter read together at shutdown; the
    last sample's wall time is derived from them and the observer's last host time.
    """
    if observer is None:
        return None, 'no SOC observer (run without --propulsion-feedback)'
    with observer.lock:
        soc, samples, last_t_ms, last_host_s = observer.soc, observer.samples, observer.last_t_ms, observer.last_host_s
        counters = {'samples': samples, 'gaps': observer.gaps, 'reanchors': dict(observer.reanchors),
                    'clamped_samples': observer.clamped_samples, 'missing_samples': observer.missing_samples}
    if not samples or last_host_s is None:
        return None, 'the SOC observer integrated no ESP32 sample'
    if not (_finite(soc) and 0.0 <= soc <= 1.0):
        return None, f'final SOC is not a valid fraction: {soc!r}'
    last_wall = now_wall - dt.timedelta(seconds=max(0.0, now_perf - last_host_s))
    return {'schema': SCHEMA, 'soc': soc, 'last_t_ms': last_t_ms,
            'last_sample_wall_time': last_wall.isoformat(timespec='microseconds'),
            'end_wall_time': now_wall.isoformat(timespec='microseconds'),
            'bench_state_at_exit': bench_state, 'exit_clean': bench_state in CLEAN_EXIT_STATES,
            'initial_soc': soc_init.get('initial_soc'), 'soc_init_method': soc_init.get('method'),
            'soc_init_qualification': soc_init.get('qualification'),
            'chain_origin': chain_origin(Path(run_dir).name, soc_init),
            'capacity_Ah': sop_parameters.get('capacity_Ah'), 'sop_parameters': dict(sop_parameters),
            'ocv_reference_id': ocv_reference_id, 'device': device, 'run_dir': str(run_dir),
            'observer': counters}, None


def read_events(control_log):
    """All records of a control.jsonl; a line that is not JSON raises ContinuationError."""
    events = []
    with Path(control_log).open(encoding='utf-8') as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ContinuationError(f'{control_log} is damaged at line {number} ({exc.msg}).') from exc
    return events


def read_soc_final(run_dir):
    """(SOC_FINAL record or None, SOC_FINAL_UNAVAILABLE reason or None) of a run, lenient (for analysis)."""
    log = Path(run_dir) / 'control.jsonl'
    final = unavailable = None
    if log.exists():
        with log.open(encoding='utf-8') as stream:
            for line in stream:
                if '"SOC_FINAL' not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get('event') == 'SOC_FINAL':
                    final = record
                elif record.get('event') == 'SOC_FINAL_UNAVAILABLE':
                    unavailable = record.get('reason')
    return final, unavailable


def run_start_wall(run_dir):
    """(start wall time, basis): config.json started_wall_time, else the folder's YYYYMMDD_HHMMSS stamp."""
    config = Path(run_dir) / 'config.json'
    if config.exists():
        try:
            started = _wall(json.loads(config.read_text(encoding='utf-8')).get('started_wall_time'))
        except (json.JSONDecodeError, AttributeError):
            started = None
        if started is not None:
            return started, 'recorded (config.json started_wall_time)'
    try:
        return dt.datetime.strptime(Path(run_dir).name[:15], '%Y%m%d_%H%M%S'), 'approximate (folder timestamp)'
    except ValueError:
        return None, 'unknown'


def connected_cell(run_dir):
    """True if the run's control.jsonl records a CELL_CONNECTED event."""
    log = Path(run_dir) / 'control.jsonl'
    if not log.exists():
        return False
    with log.open(encoding='utf-8', errors='replace') as stream:
        return any('"CELL_CONNECTED"' in line for line in stream)


def _validated_final(previous, events):
    finals = [k for k, e in enumerate(events) if e.get('event') == 'SOC_FINAL']
    if not finals:
        reasons = [e.get('reason') for e in events if e.get('event') == 'SOC_FINAL_UNAVAILABLE']
        if reasons:
            raise ContinuationError(f'{previous.name} has no final SOC: {reasons[-1]}. If it never used the cell, '
                                    'continue from the run before it.')
        raise ContinuationError(
            f'{previous.name} has no SOC_FINAL record. It ran without --propulsion-feedback, predates this feature, '
            'or did not shut down normally. Start from a measured rest voltage (--initial-ocv-V) or an explicit '
            '--initial-soc instead.')
    if len(finals) > 1:
        raise ContinuationError(f'{previous.name} has {len(finals)} SOC_FINAL records; the log is ambiguous.')
    k = finals[0]
    if any(e.get('event') == 'cycle' for e in events[k + 1:]):
        raise ContinuationError(f'{previous.name}: ESP32 samples follow SOC_FINAL; the record is not final.')
    final = events[k]
    problems = []
    if final.get('schema') != SCHEMA:
        problems.append(f"unsupported schema {final.get('schema')!r}")
    if not (_finite(final.get('soc')) and 0.0 <= final['soc'] <= 1.0):
        problems.append(f"soc {final.get('soc')!r} is not a fraction in [0, 1]")
    if not (_finite(final.get('capacity_Ah')) and final['capacity_Ah'] > 0):
        problems.append(f"capacity_Ah {final.get('capacity_Ah')!r} is invalid")
    end, last = _wall(final.get('end_wall_time')), _wall(final.get('last_sample_wall_time'))
    if end is None:
        problems.append(f"end_wall_time {final.get('end_wall_time')!r} is not a timestamp")
    if last is None:
        problems.append(f"last_sample_wall_time {final.get('last_sample_wall_time')!r} is not a timestamp")
    elif end is not None and last > end:
        problems.append('the last sample is later than the end of the run')
    if not isinstance(final.get('sop_parameters'), dict):
        problems.append('sop_parameters missing')
    if problems:
        raise ContinuationError(f'{previous.name}: SOC_FINAL is damaged: ' + '; '.join(problems) + '.')
    if not final.get('exit_clean'):
        raise ContinuationError(
            f"{previous.name} exited in {final.get('bench_state_at_exit')}, not OFF/DISARMED: current may have kept "
            'flowing after its last record. Re-initialize from a measured rest voltage instead.')
    return final


def load_continuation(previous_dir, current_out, *, device, sop_parameters, ocv_reference_id, now_wall):
    """Validate a previous run for --continue-from; returns the continuation dict or raises ContinuationError."""
    previous = Path(previous_dir)
    if not previous.is_dir():
        raise ContinuationError(f'previous run folder {previous} does not exist.')
    if current_out is not None and previous.resolve() == Path(current_out).resolve():
        raise ContinuationError('--continue-from points at the output folder of the run being started.')
    log = previous / 'control.jsonl'
    if not log.is_file():
        raise ContinuationError(f'{log} is missing.')
    final = _validated_final(previous, read_events(log))

    # Compatibility: the SOC fraction only means the same charge with the same capacity and setup.
    errors, warnings = [], []
    if final.get('device') != device:
        errors.append(f"device differs ({final.get('device')} -> {device})")
    for key in SOC_DEFINING:
        old, new = final['sop_parameters'].get(key), sop_parameters.get(key)
        if not (_finite(old) and _finite(new) and math.isclose(old, new, rel_tol=1e-12, abs_tol=0.0)):
            errors.append(f'{key} differs ({old} -> {new})')
    if final.get('ocv_reference_id') != ocv_reference_id:
        errors.append(f"OCV reference differs ({final.get('ocv_reference_id')} -> {ocv_reference_id})")
    if errors:
        raise ContinuationError(f'{previous.name} is not compatible with this run: ' + '; '.join(errors) + '.')
    for key in sorted(set(final['sop_parameters']) | set(sop_parameters)):
        if key not in SOC_DEFINING and final['sop_parameters'].get(key) != sop_parameters.get(key):
            warnings.append(f"SOP parameter {key} differs ({final['sop_parameters'].get(key)} -> "
                            f"{sop_parameters.get(key)}): the SOC carries over, the SOP limit behaves differently.")

    # Time order.
    end = _wall(final['end_wall_time'])
    if end > now_wall:
        raise ContinuationError(f"{previous.name} ends at {final['end_wall_time']}, after now ({now_wall.isoformat()}): "
                                'the clock or the folder is wrong.')
    # The SOC is only known up to the last valid ESP32 sample: a link that died, or invalid values,
    # before the program ended leave current unobserved from that sample on, not from the program exit.
    last_sample = _wall(final['last_sample_wall_time'])
    elapsed = (now_wall - last_sample).total_seconds()
    tail = (end - last_sample).total_seconds()

    # Another run that connected the cell after the previous run ended breaks the chain (also catches
    # continuing twice from the same run, and continuing from an older run).
    intervening, unordered = [], []
    for other in sorted(p for p in previous.parent.iterdir() if p.is_dir()):
        if other.resolve() == previous.resolve() or (current_out is not None and other.resolve() == Path(current_out).resolve()):
            continue
        if not (other / 'control.jsonl').exists():
            continue
        start, _basis = run_start_wall(other)
        if start is None:
            unordered.append(other.name)
        elif end <= start <= now_wall and connected_cell(other):
            intervening.append(other)
    if intervening:
        names = ', '.join(p.name for p in intervening)
        latest = intervening[-1]
        hint = (f'continue from {latest.name} instead' if read_soc_final(latest)[0] is not None
                else 're-initialize from a measured rest voltage (--initial-ocv-V) or an explicit --initial-soc')
        raise ContinuationError(f'run(s) {names} connected the cell after {previous.name} ended; their charge is not '
                                f'in its SOC_FINAL. Do not skip them: {hint}.')
    if unordered:
        warnings.append('could not determine the start time of ' + ', '.join(unordered) +
                        '; check by hand that none of them used the cell after the previous run.')

    warnings.insert(0, f"unobserved interval of {elapsed:.0f} s since {previous.name}'s last valid ESP32 sample: "
                       'any charge or discharge in that time is not recorded and the SOC is not corrected for it.')
    if tail > 2.0:
        warnings.append(f'{previous.name} ran {tail:.0f} s past its last valid ESP32 sample (link lost or invalid '
                        'values); that time is part of the unobserved interval.')
    if elapsed > LONG_GAP_S:
        warnings.append('the previous run ended more than 24 h ago; self-discharge and handling in between are '
                        'unknown. Consider re-initializing from a measured rest voltage.')
    observer = final.get('observer') or {}
    if observer.get('gaps'):
        warnings.append(f"{previous.name} had {observer['gaps']} ESP32 data gap(s) or reboot(s); the charge in "
                        'those gaps is already missing from its SOC.')
    if observer.get('clamped_samples'):
        warnings.append(f"{previous.name}'s SOC hit the 0/1 limit in {observer['clamped_samples']} sample(s); the "
                        'carried value is a bound, not an estimate. Re-initializing from a rest voltage is advised.')
    data = log.read_bytes()
    return {'soc': final['soc'], 'previous_run': previous.name, 'previous_run_dir': str(previous.resolve()),
            'previous_control_log': str(log.resolve()), 'previous_control_log_sha256': hashlib.sha256(data).hexdigest(),
            'previous_end_wall_time': final['end_wall_time'],
            'previous_last_sample_wall_time': final['last_sample_wall_time'],
            'unobserved_interval_s': elapsed, 'unobserved_interval_basis': 'since the last valid ESP32 sample', 'chain_origin': final.get('chain_origin'),
            'previous_soc_init_method': final.get('soc_init_method'), 'warnings': warnings}


def carried_soc_init(continuation):
    """config.json feedback.soc_init for a carried SOC."""
    return {'method': METHOD, 'initial_soc': continuation['soc'], 'qualification': 'carried',
            'previous_run': continuation['previous_run'], 'previous_run_dir': continuation['previous_run_dir'],
            'previous_control_log': continuation['previous_control_log'],
            'previous_control_log_sha256': continuation['previous_control_log_sha256'],
            'previous_final_soc': continuation['soc'],
            'previous_end_wall_time': continuation['previous_end_wall_time'],
            'unobserved_interval_s': continuation['unobserved_interval_s'],
            'chain_origin': continuation['chain_origin'], 'warnings': continuation['warnings'],
            'rest_evidence': None, 'rest_qualified': False,
            'note': ('Carried Coulomb-counted SOC: it inherits the uncertainty of the chain origin and of every run '
                     'in the chain. Charge between runs is not recorded and not corrected.')}
