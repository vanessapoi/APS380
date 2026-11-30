"""Replay a recorded battery-bench run into a NEW folder, re-timed to this PC's clock (read-only source).

    python -B bench/battery/replay_run.py <recorded run> <new folder> [--start-s S] [--duration-s D]
    python -B bench/battery/bench_dashboard.py --layout 3page --run <new folder> --from-start

The dashboard can then be watched as if the run were happening now. The copy is marked as a replay:
REPLAY.json is written into the new folder first, so the 3-page dashboard shows RUN MODE "REPLAY ·
RECORDED", DATA "PLAYBACK" and measured values as "MEASURED (RECORDED)", never as live hardware.

  - The source run is only read. The destination must not exist and must not be inside the source.
    Use a scratch folder, not .local/battery-bench (that folder holds real experiment logs).
  - Records before --start-s (seconds after the first record) are written at once as history; the rest
    follow in real time. --duration-s stops the replay early (then the copy has no end marker).
  - Host timestamps are shifted (raw.log column 1, control host_s, telemetry received_qpc_s / host_qpc_s);
    every other field, sign and unit is copied unchanged. esp32/summary.json (the end marker) is copied only
    after the last record, as the bench writes it at the end of a run.
  - Nothing here talks to instruments, serial ports or TORCS.
"""
import argparse
import datetime as dt
import heapq
import json
import shutil
import sys
import time
from pathlib import Path

MARKER = 'REPLAY.json'


def load_events(src):
    """All records of the three logs as (host_s, stream, payload), merged by host time.

    Each log keeps its own file order (the bench may write a record with a slightly earlier host time after
    another, e.g. a cycle after a command); only the interleaving of the three logs follows the host time.
    """
    raw_events, control_events, telemetry_events = [], [], []
    raw = src / 'esp32' / 'raw.log'
    if raw.exists():
        with raw.open(encoding='utf-8') as fh:
            for line in fh:
                try:
                    raw_events.append((float(line.split('\t', 1)[0]), 'esp32', line))
                except ValueError:
                    pass
    control = src / 'control.jsonl'
    if control.exists():
        with control.open(encoding='utf-8') as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and isinstance(d.get('host_s'), (int, float)):
                    control_events.append((float(d['host_s']), 'control', d))
    telemetry = src / 'telemetry' / 'received.jsonl'
    if telemetry.exists():
        with telemetry.open(encoding='utf-8') as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict):
                    continue
                host = (d.get('row') or {}).get('received_qpc_s') if d.get('kind') == 'sample' else d.get('host_qpc_s')
                if isinstance(host, (int, float)):
                    telemetry_events.append((float(host), 'telemetry', d))
    # heapq.merge never reorders records within one input
    return list(heapq.merge(raw_events, control_events, telemetry_events, key=lambda e: e[0]))


def shifted(host, stream, payload, shift):
    new = host + shift
    if stream == 'esp32':
        return f'{new:.6f}' + payload[payload.index('\t'):]
    d = dict(payload)
    if stream == 'control':
        d['host_s'] = round(new, 4)
    elif d.get('kind') == 'sample':
        d['row'] = dict(d['row'], received_qpc_s=new)
    else:
        d['host_qpc_s'] = new
    return json.dumps(d) + '\n'


def replay(src, dst, start_s=0.0, duration_s=None, clock=time.perf_counter, sleep=time.sleep, log=print):
    """Copy src into dst re-timed to clock(); returns the number of records written."""
    src, dst = Path(src).resolve(), Path(dst).resolve()
    if not (src / 'control.jsonl').exists():
        raise ValueError(f'{src} is not a battery-bench run folder (no control.jsonl)')
    if dst.exists():
        raise ValueError(f'{dst} already exists; choose a new folder')
    if src == dst or src in dst.parents:
        raise ValueError('the destination must not be inside the recorded run')
    events = load_events(src)
    if not events:
        raise ValueError('no records to replay')
    config = {}
    if (src / 'config.json').exists():
        try:
            config = json.loads((src / 'config.json').read_text(encoding='utf-8'))
        except ValueError:
            config = {}
    (dst / 'esp32').mkdir(parents=True)
    (dst / 'telemetry').mkdir()
    marker = {'replay': True, 'tool': 'bench/battery/replay_run.py', 'source_run': src.name,
              'source_folder': str(src), 'source_started_wall_time': (config or {}).get('started_wall_time'),
              'replay_started_wall_time': dt.datetime.now().isoformat(timespec='seconds'),
              'start_s': start_s, 'note': 'recorded data re-timed to this PC clock; not a live bench'}
    (dst / MARKER).write_text(json.dumps(marker, indent=2), encoding='utf-8')
    # Run settings the dashboard reads (the vehicle profile and the receiver's scaling, for r / k_eff / E_virt).
    for rel in ('config.json', 'telemetry/vehicle_profile.json', 'telemetry/scaling_config.json',
                'telemetry/effective_current_config.json'):
        if (src / rel).exists():
            shutil.copy2(src / rel, dst / rel)
    paths = {'esp32': dst / 'esp32' / 'raw.log', 'control': dst / 'control.jsonl',
             'telemetry': dst / 'telemetry' / 'received.jsonl'}
    files = {k: p.open('w', encoding='utf-8', newline='') for k, p in paths.items()}
    t0 = events[0][0]
    start = t0 + max(0.0, start_s)
    shift = clock() - start
    stop = None if duration_s is None else start + duration_s
    written, i = 0, 0
    try:
        while i < len(events) and events[i][0] <= start:              # history, at once
            host, stream, payload = events[i]
            files[stream].write(shifted(host, stream, payload, shift))
            i += 1
        written = i
        for fh in files.values():
            fh.flush()
        log(f'{src.name}: {len(events)} records; {i} written as history, the rest in real time')
        while i < len(events) and (stop is None or events[i][0] <= stop):
            now = clock()
            while i < len(events) and events[i][0] + shift <= now and (stop is None or events[i][0] <= stop):
                host, stream, payload = events[i]
                files[stream].write(shifted(host, stream, payload, shift))
                i += 1
            for fh in files.values():
                fh.flush()
            sleep(0.05)
        written = i
    finally:
        for fh in files.values():
            fh.close()
    if i == len(events) and (src / 'esp32' / 'summary.json').exists():
        shutil.copy2(src / 'esp32' / 'summary.json', dst / 'esp32' / 'summary.json')
    log(f'replay finished: {written} of {len(events)} records')
    return written


def main(argv=None):
    ap = argparse.ArgumentParser(description='Replay a recorded battery-bench run into a new folder (read-only).')
    ap.add_argument('source', type=Path, help='recorded run folder (only read)')
    ap.add_argument('destination', type=Path, help='new folder for the re-timed copy (must not exist)')
    ap.add_argument('--start-s', type=float, default=0.0,
                    help='seconds after the first record where real-time playback starts (earlier records are '
                         'written at once)')
    ap.add_argument('--duration-s', type=float, default=None, help='stop after this many seconds of playback')
    args = ap.parse_args(argv)
    try:
        replay(args.source, args.destination, args.start_s, args.duration_s)
    except ValueError as exc:
        ap.error(str(exc))
    except KeyboardInterrupt:
        print('replay stopped')
    return 0


if __name__ == '__main__':
    sys.exit(main())
