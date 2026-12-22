#!/usr/bin/env python3
"""Analyse a read-latency diagnostic run. Read-only.

Kept to re-check the evidence in results/blocks/c1_readlat_diag_20261128T153255Z. The runner
(scripts/run_c1_readlat_diag.sh) and the ftrace wrapper (scripts/readlat_trace_monitor.py) that made
it were removed on 2026-12-01; the run's inputs.sha256 still records their hashes.

For every traced arm (readlat_trace.txt.gz from the ftrace wrapper) it pairs each
block_rq_issue with its block_rq_complete (same device, sector and direction; oldest first) and
attributes each completed read to what its completion CPU was doing when the completion ran:
  inidle:<state>  completion ran inside the idle state (POLL, or IRQ-enabled states);
  woke:<state>    the CPU's last event was the exit from <state> at most WAKE_US earlier, i.e. the
                  completion interrupt (most likely) woke it, paying that state's exit latency;
  busy:<who>      the CPU was running a task: replay (the main read issuer), kworker, kswapd,
                  idle-task (between idle states), other; busy:untraced on CPUs without sched_switch.
It also counts the writes outstanding at the device when each read was issued, and records the
issuing (worker) CPU's state at completion: when the worker slept, the time from the completion to
the worker running again (wake-to-run) is part of the request time but not of device latency, and
grows with the worker CPU's idle depth. On tashi123 read completions run on the feeder CPU (the
NVMe read queue's IRQ), not on the worker CPU.

Per trace, arms are compared (shadow vs base; qshadow vs qbase with --idle-qos runs). The change in
mean read latency is split, for the completion classes and for the write-in-flight buckets, into
  mix    = sum over classes of (share_shadow - share_base) * latency_base, and
  within = sum over classes of share_shadow * (latency_shadow - latency_base),
which add up to the total change. Readings for the candidate causes:
  H1 interrupt delay on a busy CPU -> 'within' concentrated in busy:* classes;
  H2 deeper idle states            -> class 'mix' toward woke:<deep state> classes; with --idle-qos
                                      the gap mostly disappears in the q arms;
  H3 writes competing at the device-> 'mix' toward buckets with more writes in flight;
  device/other                      -> 'within' spread over all classes, including woke:<same state>.
Shares below are of the trace-measured change; with 2 runs per arm they are descriptive, not tests.
Arms whose trace lost events (readlat.json warnings) are reported but left out of the comparison.
"""
import argparse
import gzip
import json
from pathlib import Path
import re
import statistics as st
import sys

WAKE_US = 20
HEADER = re.compile(r'^\s*(?P<task>.*?)-(?P<pid>\d+)\s+\[(?P<cpu>\d+)\]\s+\S+\s+'
                    r'(?P<sec>\d+)\.(?P<usec>\d{6}):\s+(?P<event>\w+):\s?(?P<body>.*)$')
ISSUE = re.compile(r'^(\d+),(\d+) (\S+) (\d+) \((.*?)\) (\d+) \+ (\d+) \[(.*)\]$')
COMPLETE = re.compile(r'^(\d+),(\d+) (\S+) \((.*?)\) (\d+) \+ (\d+) \[(-?\d+)\]$')
IDLE = re.compile(r'^state=(\d+) cpu_id=(\d+)$')
SWITCH = re.compile(r'^prev_comm=(.*) prev_pid=(\d+) prev_prio=(-?\d+) prev_state=(\S+) ==> '
                    r'next_comm=(.*) next_pid=(\d+) next_prio=(-?\d+)$')
EXIT = 4294967295
WBUCKETS = [(0, 0, '0'), (1, 3, '1-3'), (4, 15, '4-15'), (16, 63, '16-63'), (64, 1 << 30, '64+')]
HIST = [25, 50, 75, 100, 150, 200, 400, 1000]
ARM_KINDS = ['base', 'shadow', 'qbase', 'qshadow']
PAIRS = [('base', 'shadow'), ('qbase', 'qshadow'), ('base', 'qbase'), ('shadow', 'qshadow')]


def pct(values, q):
    if not values:
        return None
    return values[min(len(values) - 1, int(q * len(values)))]


def dist(values):
    values = sorted(values)
    if not values:
        return {'n': 0}
    hist, i = {}, 0
    for edge in HIST:
        n = 0
        while i < len(values) and values[i] < edge:
            n += 1
            i += 1
        hist[f'<{edge}'] = n
    hist[f'>={HIST[-1]}'] = len(values) - i
    return {'n': len(values), 'mean': st.fmean(values), 'p50': pct(values, .5), 'p90': pct(values, .9),
            'p99': pct(values, .99), 'p999': pct(values, .999), 'hist_us': hist}


def wbucket(n):
    return next(name for low, high, name in WBUCKETS if low <= n <= high)


def idle_names(readlat):
    """cpu -> {state index: (name, exit latency us)} from the enable snapshot."""
    cpus = readlat.get('snapshots', {}).get('enable', {}).get('cpuidle', {}).get('cpus', {})
    return {int(c[3:]): {s['index']: (s.get('name', str(s['index'])), s.get('latency'))
                         for s in states} for c, states in cpus.items()}


def parse_trace(path, worker_cpus, names):
    """One pass over the merged, time-ordered trace text."""
    pending = {}                       # (dev, sector, op) -> list of issue records, oldest first
    inflight = {'R': 0, 'W': 0}
    idle, last_exit, exit_last = {}, {}, {}
    current = {}                       # traced cpu -> (pid, comm)
    waiting = {}                       # pid -> (completion ts, worker-CPU state) of its read
    reads, writes, wake = [], [], []
    idle_time = {}
    counts, unmatched, start, stop = {}, 0, None, None
    opener = gzip.open if str(path).endswith('.gz') else open
    with opener(path, 'rt') as stream:
        for line in stream:
            if line.startswith('#') or not line.strip():
                continue
            m = HEADER.match(line)
            if not m:
                counts['unparsed'] = counts.get('unparsed', 0) + 1
                continue
            event, cpu = m['event'], int(m['cpu'])
            ts = int(m['sec']) * 1000000 + int(m['usec'])
            counts[event] = counts.get(event, 0) + 1
            body = m['body']
            after_exit = exit_last.get(cpu, False)    # this CPU's previous event was an idle exit
            if event != 'cpu_idle':
                exit_last[cpu] = False
            if event == 'block_rq_issue':
                b = ISSUE.match(body)
                if not b:
                    counts['bad_issue'] = counts.get('bad_issue', 0) + 1
                    continue
                rwbs = b[3]
                op = 'R' if 'R' in rwbs else 'W' if 'W' in rwbs else None
                if op is None:
                    continue
                key = (int(b[1]), int(b[2]), int(b[6]), op)
                pending.setdefault(key, []).append(
                    (ts, cpu, int(m['pid']), b[8], int(b[4]), 'A' in rwbs, inflight['W'], inflight['R']))
                inflight[op] += 1
            elif event == 'block_rq_complete':
                b = COMPLETE.match(body)
                if not b:
                    counts['bad_complete'] = counts.get('bad_complete', 0) + 1
                    continue
                rwbs = b[3]
                op = 'R' if 'R' in rwbs else 'W' if 'W' in rwbs else None
                if op is None:
                    continue
                key = (int(b[1]), int(b[2]), int(b[5]), op)
                queue = pending.get(key)
                if not queue:
                    unmatched += 1
                    continue
                its, icpu, ipid, icomm, nbytes, ahead, w_in, r_in = queue.pop(0)
                if not queue:
                    del pending[key]
                inflight[op] -= 1
                lat = ts - its
                if op == 'W':
                    writes.append(lat)
                    continue
                if cpu in idle:
                    state = idle[cpu][0]
                    cls, sleep = 'inidle:' + names.get(cpu, {}).get(state, (str(state),))[0], None
                elif after_exit and ts - last_exit[cpu][0] <= WAKE_US:
                    state = last_exit[cpu][1]
                    cls, sleep = 'woke:' + names.get(cpu, {}).get(state, (str(state),))[0], last_exit[cpu][2]
                elif cpu in current:
                    cls, sleep = ('busy-pid', current[cpu]), None
                else:
                    cls, sleep = 'busy:untraced', None
                if icpu in idle:
                    wstate = names.get(icpu, {}).get(idle[icpu][0], (str(idle[icpu][0]),))[0]
                else:
                    wstate = 'not-idle'
                reads.append((lat, cls, cpu, icpu, ipid, icomm, nbytes, ahead, w_in, r_in, sleep, wstate))
                running = any(p == ipid for p, _ in current.values())
                if not running and ipid not in waiting:
                    waiting[ipid] = (ts, wstate)
            elif event == 'cpu_idle':
                b = IDLE.match(body)
                state, c = int(b[1]), int(b[2])
                if state == EXIT:
                    if c in idle:
                        s, t0 = idle.pop(c)
                        last_exit[c] = (ts, s, ts - t0)
                        rec = idle_time.setdefault(c, {}).setdefault(s, [0, 0])
                        rec[0] += 1
                        rec[1] += ts - t0
                    exit_last[c] = True
                else:
                    idle[c] = (state, ts)
                    exit_last[c] = False
            elif event == 'sched_switch':
                b = SWITCH.match(body)
                if not b:
                    counts['bad_switch'] = counts.get('bad_switch', 0) + 1
                    continue
                pid = int(b[6])
                current[cpu] = (pid, b[5])
                if pid in waiting:
                    t0, wstate = waiting.pop(pid)
                    if ts - t0 <= 5000:
                        wake.append((ts - t0, wstate))
            elif event == 'tracing_mark_write':
                if body.startswith('readlat_start'):
                    start = ts
                elif body.startswith('readlat_stop'):
                    stop = ts
    return dict(reads=reads, writes=writes, wake=wake, idle_time=idle_time, counts=counts,
                unmatched_complete=unmatched, pending_issues=sum(len(v) for v in pending.values()),
                start=start, stop=stop)


def classify(reads):
    """Replace busy-pid tuples with categories; replay = the pid that issued most reads."""
    issuers = {}
    for r in reads:
        issuers[r[4]] = issuers.get(r[4], 0) + 1
    replay = max(issuers, key=issuers.get) if issuers else None
    out = []
    for r in reads:
        cls = r[1]
        if isinstance(cls, tuple):
            pid, comm = cls[1]
            cls = ('busy:replay' if pid == replay else 'busy:idle-task' if pid == 0 else
                   'busy:kworker' if comm.startswith('kworker') else
                   'busy:kswapd' if comm.startswith('kswapd') else
                   'busy:' + (re.split(r'[/:]', comm)[0][:16] or 'other'))
        out.append((r[0], cls) + r[2:])
    return out, replay


def group(reads, key):
    groups = {}
    for r in reads:
        groups.setdefault(key(r), []).append(r[0])
    n = len(reads)
    return {k: {'n': len(v), 'share': len(v) / n, 'mean': st.fmean(v), 'p50': pct(sorted(v), .5)}
            for k, v in sorted(groups.items())}


def sysfs_delta(readlat, a='enable', b='trace_stop'):
    snaps = readlat.get('snapshots', {})
    if a not in snaps or b not in snaps:
        return {}
    out = {}
    for cpu, states in snaps[b]['cpuidle']['cpus'].items():
        before = {s['index']: s for s in snaps[a]['cpuidle']['cpus'].get(cpu, [])}
        out[cpu] = {s.get('name', str(s['index'])): {
            k: s[k] - before[s['index']][k] for k in ('usage', 'time', 'above', 'below', 'rejected')
            if isinstance(s.get(k), int) and isinstance(before.get(s['index'], {}).get(k), int)}
            for s in states}
    return out


def interrupts_delta(readlat, a='enable', b='trace_stop'):
    snaps = readlat.get('snapshots', {})
    if a not in snaps or b not in snaps:
        return {}

    def parse(text):
        lines = text.splitlines()
        cpus = lines[0].split()
        out = {}
        for line in lines[1:]:
            if 'nvme' not in line:
                continue
            parts = line.split()
            name = parts[-1]
            out[f'{parts[0].rstrip(":")} {name}'] = [int(x) for x in parts[1:1 + len(cpus)]]
        return cpus, out
    cpus, x = parse(snaps[a]['interrupts'])
    _, y = parse(snaps[b]['interrupts'])
    return {k: {c: y[k][i] - v[i] for i, c in enumerate(cpus) if y[k][i] - v[i]}
            for k, v in x.items() if k in y}


def diskstats(path):
    """dm-1 and nvme0c0n1 read/write latency over before_worker_release..after_arm_cache_cleanup."""
    snaps = [json.loads(line) for line in path.open()]
    try:
        a = next(s for s in snaps if s['kind'] == 'before_worker_release')
        b = next(s for s in snaps if s['kind'] == 'after_arm_cache_cleanup')
    except StopIteration:
        return {}

    def disk(s, name):
        for line in s['files']['diskstats'].splitlines():
            p = line.split()
            if p[2] == name:
                return [int(x) for x in p[3:14]]
    out = {}
    for name in ('dm-1', 'nvme0c0n1'):
        if disk(a, name) is None or disk(b, name) is None:
            continue
        x = [q - p for p, q in zip(disk(a, name), disk(b, name))]
        out[name] = dict(reads=x[0], read_us=1000 * x[3] / max(x[0], 1),
                         writes=x[4], write_us=1000 * x[7] / max(x[4], 1))
    return out


def arm_summary(arm_dir):
    kind = arm_dir.name.split('_', 1)[1]
    res = json.loads((arm_dir / 'results.json').read_text())
    if len(res) != 1:
        raise RuntimeError(f'{arm_dir}: expected one results entry')
    r = res[0]['results']
    found = list(arm_dir.glob('*/*/readlat.json'))
    if len(found) != 1:
        raise RuntimeError(f'{arm_dir}: expected one readlat.json, found {len(found)}')
    art = found[0].parent
    readlat = json.loads(found[0].read_text())
    out = {'arm': arm_dir.name, 'kind': kind, 'rate': r['request_rate'], 'elapsed_s': r['elapsed_seconds'],
           'requests': r['requests'], 'policy_mode': res[0]['config']['policy_mode'],
           'status': readlat.get('status'), 'warnings': readlat.get('warnings', []),
           'errors': readlat.get('errors', []), 'idle_qos': readlat.get('idle_qos'),
           'window': readlat.get('window'), 'buffer_stats': readlat.get('buffer_stats'),
           'diskstats': diskstats(art / 'host_snapshots.jsonl') if (art / 'host_snapshots.jsonl').exists() else {},
           'cpuidle_sysfs_delta': sysfs_delta(readlat), 'nvme_interrupts_delta': interrupts_delta(readlat)}
    trace = art / readlat.get('trace_file', 'readlat_trace.txt.gz')
    out['trace_ok'] = (readlat.get('status') == 'complete' and not out['warnings'] and trace.exists())
    if not trace.exists():
        return out, None
    names = idle_names(readlat)
    p = parse_trace(trace, readlat.get('worker_cpus', [0]), names)
    reads, replay = classify(p['reads'])
    out.update(
        trace_counts=p['counts'], unmatched_complete=p['unmatched_complete'], pending_issues=p['pending_issues'],
        trace_window_s=(p['stop'] - p['start']) / 1e6 if p['start'] and p['stop'] else None,
        replay_pid=replay,
        reads=dist([x[0] for x in reads]), writes=dist(p['writes']),
        wake_to_run_us=dist([d for d, _ in p['wake']]),
        wake_by_worker_state=group(p['wake'], lambda x: x[1]) if p['wake'] else {},
        read_by_worker_state=group(reads, lambda x: x[11]),
        device_read_us_per_req=sum(x[0] for x in reads) / r['requests'],
        wake_us_per_req=sum(d for d, _ in p['wake']) / r['requests'],
        wakes_per_req=len(p['wake']) / r['requests'],
        read_by_class=group(reads, lambda x: x[1]),
        read_by_writes_inflight=group(reads, lambda x: wbucket(x[8])),
        read_by_issuer=group(reads, lambda x: 'replay' if x[4] == replay else
                             'kworker' if x[5].startswith('kworker') else 'other'),
        read_by_flag=group(reads, lambda x: 'RA' if x[7] else 'R'),
        read_by_completion_cpu=group(reads, lambda x: f'cpu{x[2]}'),
        woke_sleep_us={cls: st.fmean(v) for cls, v in _sleep(reads).items()},
        idle_trace={f'cpu{c}': {names.get(c, {}).get(s, (str(s),))[0]: {
            'entries': n, 'time_s': t / 1e6, 'mean_us': t / n} for s, (n, t) in sorted(v.items())}
            for c, v in sorted(p['idle_time'].items())})
    return out, reads


def _sleep(reads):
    groups = {}
    for x in reads:
        if x[10] is not None:
            groups.setdefault(x[1], []).append(x[10])
    return groups


def decompose(ga, gb):
    """Split mean(b) - mean(a) over classes (dicts of share/mean whose shares sum to 1)."""
    rows = {}
    for k in sorted(set(ga) | set(gb)):
        sa, sb = ga.get(k, {}).get('share', 0), gb.get(k, {}).get('share', 0)
        la, lb = ga.get(k, {}).get('mean'), gb.get(k, {}).get('mean')
        if la is None:
            la = lb
        if lb is None:
            lb = la
        rows[k] = {'share_a': sa, 'share_b': sb, 'lat_a': la, 'lat_b': lb,
                   'mix': (sb - sa) * la, 'within': sb * (lb - la)}
    mix, within = sum(r['mix'] for r in rows.values()), sum(r['within'] for r in rows.values())
    return {'total': mix + within, 'mix': mix, 'within': within, 'classes': rows}


def pool(arms):
    """Pool the read-level groups of several runs of one arm kind (weighted by reads)."""
    if not arms:
        return None
    out = {'runs': [x['arm'] for x in arms], 'rate': st.fmean(x['rate'] for x in arms),
           'run_read_means': [x['reads']['mean'] for x in arms]}
    n = sum(x['reads']['n'] for x in arms)
    out['reads'] = {'n': n, 'mean': sum(x['reads']['mean'] * x['reads']['n'] for x in arms) / n}
    for field in ('read_by_class', 'read_by_writes_inflight', 'read_by_issuer', 'read_by_flag',
                  'read_by_completion_cpu', 'read_by_worker_state', 'wake_by_worker_state'):
        g = {}
        for x in arms:
            for k, v in x[field].items():
                e = g.setdefault(k, [0, 0.0])
                e[0] += v['n']
                e[1] += v['mean'] * v['n']
        total = sum(c for c, _ in g.values())
        out[field] = {k: {'n': c, 'share': c / total, 'mean': s / c} for k, (c, s) in sorted(g.items())}
    for key in ('device_read_us_per_req', 'wake_us_per_req', 'wakes_per_req'):
        out[key] = st.fmean(x[key] for x in arms)
    w = [x['writes']['mean'] for x in arms if x['writes']['n']]
    k = [x['wake_to_run_us']['mean'] for x in arms if x['wake_to_run_us']['n']]
    out['writes_mean'] = st.fmean(w) if w else float('nan')
    out['wake_to_run_mean'] = st.fmean(k) if k else float('nan')
    idle = {}
    for x in arms:
        for cpu, states in x['idle_trace'].items():
            for name, v in states.items():
                e = idle.setdefault(cpu, {}).setdefault(name, [0, 0.0])
                e[0] += v['entries']
                e[1] += v['time_s']
    out['idle_per_read'] = {cpu: {name: {'entries_per_read': c / n, 'mean_us': 1e6 * t / c}
                                  for name, (c, t) in sorted(v.items())} for cpu, v in sorted(idle.items())}
    for dev in ('dm-1', 'nvme0c0n1'):
        vals = [x['diskstats'][dev]['read_us'] for x in arms if dev in x['diskstats']]
        if vals:
            out[f'{dev}_read_us'] = st.fmean(vals)
    return out


def share(part, total):
    return part / total if abs(total) > 1e-9 else float('nan')


def verdicts(dc_class, dc_w):
    """total = class mix (H2: what the completion CPU was doing) + within busy classes (H1)
    + within idle classes (residual: device or exit-latency variation). H3 comes from the separate
    writes-in-flight decomposition and overlaps the other three."""
    total = dc_class['total']
    busy_within = sum(r['within'] for k, r in dc_class['classes'].items() if k.startswith('busy'))
    idle_within = sum(r['within'] for k, r in dc_class['classes'].items() if not k.startswith('busy'))
    out = {'total_us': total,
           'H1_busy_within_us': busy_within, 'H1_share': share(busy_within, total),
           'H2_class_mix_us': dc_class['mix'], 'H2_share': share(dc_class['mix'], total),
           'H3_write_mix_us': dc_w['mix'], 'H3_share': share(dc_w['mix'], total),
           'idle_within_us': idle_within, 'idle_within_share': share(idle_within, total)}

    def word(x):
        return 'n/a' if x != x else 'most' if x >= .5 else 'part' if x >= .2 else 'little'
    out['reading'] = (f"H1 busy-CPU delay explains {word(out['H1_share'])} ({out['H1_share']:.0%}); "
                      f"H2 completion-state mix {word(out['H2_share'])} ({out['H2_share']:.0%}); "
                      f"H3 write mix {word(out['H3_share'])} ({out['H3_share']:.0%}); "
                      f"slower reads within idle-woken classes {out['idle_within_share']:.0%} "
                      f"(device or exit-latency variation)")
    return out


def analyse(out_dir):
    summary = {'run': str(out_dir), 'wake_window_us': WAKE_US, 'traces': {}}
    for tdir in sorted(p for p in out_dir.iterdir() if p.is_dir()):
        arms = {}
        problems = []
        for arm_dir in sorted(p for p in tdir.iterdir() if p.is_dir() and re.match(r'\d\d_', p.name)):
            kind = arm_dir.name.split('_', 1)[1]
            if kind not in ARM_KINDS:
                continue
            try:
                arm, _ = arm_summary(arm_dir)
            except (OSError, RuntimeError, KeyError, ValueError, json.JSONDecodeError) as error:
                problems.append(f'{arm_dir.name}: {error}')
                continue
            if not arm['trace_ok']:
                problems.append(f"{arm_dir.name}: trace excluded ({arm['status']}; {arm['warnings'] or arm['errors']})")
            arms.setdefault(kind, []).append(arm)
        pooled = {k: pool([a for a in v if a['trace_ok'] and a.get('reads', {}).get('n')])
                  for k, v in arms.items()}
        comparisons = {}
        for a, b in PAIRS:
            if pooled.get(a) and pooled.get(b):
                dc = decompose(pooled[a]['read_by_class'], pooled[b]['read_by_class'])
                dw = decompose(pooled[a]['read_by_writes_inflight'], pooled[b]['read_by_writes_inflight'])
                comp = {'read_class': dc, 'writes_inflight': dw, 'verdicts': verdicts(dc, dw),
                        'rate_change': pooled[b]['rate'] / pooled[a]['rate'] - 1,
                        'wake_to_run': decompose(pooled[a]['wake_by_worker_state'], pooled[b]['wake_by_worker_state']),
                        'per_request_us_change': {k: pooled[b][k] - pooled[a][k] for k in
                                                  ('device_read_us_per_req', 'wake_us_per_req')}}
                for dev in ('dm-1', 'nvme0c0n1'):
                    k = f'{dev}_read_us'
                    if k in pooled[a] and k in pooled[b]:
                        comp[f'{dev}_read_us_change'] = pooled[b][k] - pooled[a][k]
                comparisons[f'{b}_vs_{a}'] = comp
        if 'shadow_vs_base' in comparisons and 'qshadow_vs_qbase' in comparisons:
            g, q = comparisons['shadow_vs_base'], comparisons['qshadow_vs_qbase']
            removed = {'read_latency': (g['read_class']['total'], q['read_class']['total']),
                       'rate': (g['rate_change'], q['rate_change'])}
            for k in ('device_read_us_per_req', 'wake_us_per_req'):
                removed[k] = (g['per_request_us_change'][k], q['per_request_us_change'][k])
            comparisons['idle_qos_gap_removed'] = {
                k: {'gap_without_qos': x, 'gap_with_qos': y, 'removed': 1 - y / x if abs(x) > 1e-9 else None}
                for k, (x, y) in removed.items()}
        summary['traces'][tdir.name] = {'arms': arms, 'pooled': pooled, 'comparisons': comparisons,
                                        'problems': problems}
    return summary


def report(summary):
    for trace, t in summary['traces'].items():
        print(f'== {trace}')
        for p in t['problems']:
            print(f'  ! {p}')
        for kind, v in t['pooled'].items():
            if not v:
                continue
            extra = ''.join(f" {d} {v[f'{d}_read_us']:.1f}" for d in ('dm-1', 'nvme0c0n1') if f'{d}_read_us' in v)
            print(f"  {kind:8} runs {len(v['runs'])} rate {v['rate']:.0f}  trace read mean {v['reads']['mean']:.1f} us "
                  f"(per run {', '.join(f'{x:.1f}' for x in v['run_read_means'])}); diskstats read us:{extra}; "
                  f"write mean {v['writes_mean']:.0f}; wake-to-run {v['wake_to_run_mean']:.1f}")
            print("           completion CPU: " + ', '.join(f"{k} {e['share']:.0%} ({e['mean']:.0f} us)"
                                                       for k, e in v['read_by_completion_cpu'].items())
                  + f"; per request: device read wait {v['device_read_us_per_req']:.3f} us, "
                  f"wake-to-run {v['wake_us_per_req']:.3f} us ({v['wakes_per_req']:.3f} wakes)")
            for cpu, states in v['idle_per_read'].items():
                print(f"           {cpu} idle entries per read: " + ', '.join(
                    f"{name} {e['entries_per_read']:.2f} (mean {e['mean_us']:.0f} us)" for name, e in states.items()))
        for name, c in t['comparisons'].items():
            if name == 'idle_qos_gap_removed':
                print('  -- idle QoS (no state deeper than C1): gap without -> with QoS')
                for k, v in c.items():
                    rem = 'n/a' if v['removed'] is None else f"{v['removed']:.0%} removed"
                    print(f"     {k:24} {v['gap_without_qos']:+.4g} -> {v['gap_with_qos']:+.4g} ({rem})")
                continue
            print(f"  -- {name}: rate {c['rate_change']:+.2%}; read latency {c['read_class']['total']:+.2f} us "
                  f"(dm-1 {c.get('dm-1_read_us_change', float('nan')):+.2f}, NVMe {c.get('nvme0c0n1_read_us_change', float('nan')):+.2f})")
            for field in ('read_class', 'writes_inflight'):
                d = c[field]
                print(f"     by {field}: mix {d['mix']:+.2f}  within {d['within']:+.2f}")
                for k, r in d['classes'].items():
                    print(f"       {k:18} share {r['share_a']:6.1%} -> {r['share_b']:6.1%}  lat {r['lat_a']:7.1f} -> {r['lat_b']:7.1f}"
                          f"  mix {r['mix']:+6.2f} within {r['within']:+6.2f}")
            print(f"     {c['verdicts']['reading']}")
            pr = c['per_request_us_change']
            print(f"     per request: device read wait {pr['device_read_us_per_req']:+.3f} us, "
                  f"completion->worker running {pr['wake_us_per_req']:+.3f} us")
            d = c['wake_to_run']
            print(f"     wake-to-run by worker-CPU state: mean {d['total']:+.2f} us (mix {d['mix']:+.2f}, within {d['within']:+.2f})")
            for k, r in d['classes'].items():
                print(f"       {k:18} share {r['share_a']:6.1%} -> {r['share_b']:6.1%}  lat {r['lat_a']:7.1f} -> {r['lat_b']:7.1f}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('run_dir', type=Path)
    ap.add_argument('--output', type=Path)
    a = ap.parse_args()
    summary = analyse(a.run_dir.resolve())
    report(summary)
    if a.output:
        a.output.write_text(json.dumps(summary, indent=1, default=str) + '\n')
    if not any(t['comparisons'] for t in summary['traces'].values()):
        print('no complete arm pair to compare', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
