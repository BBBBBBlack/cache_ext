#!/usr/bin/env python3
"""Analyse a settle-delay run (scripts/run_settle_ab.sh): baseline vs C1 shadow with the same drive
idle time D between the backing rewrite and the replay, for each D. Read-only.

Per arm (validated with the same rules as analyze_c1_baseline_ab.py / analyze_c1_shadow_ab.py):
  - throughput, cgroup CPU per request, device reads (253:1);
  - settle.json: the delay actually reached at the worker release, the sleep, block I/O completed
    on the NVMe disk during the sleep, NVMe temperatures (when hwmon exposes them);
  - early/late replay time: replay.log progress up to a request count common to all arms
    (about the first third, i.e. the cache-filling phase on hm_0) and after it;
  - NVMe request-level (nvme0c0n1) and dm-1 read latency from the per-second host snapshots:
    seconds 1-EARLY_S after release ('early') and from LATE_FROM_S on ('late'), as total read time
    over total reads in each window.
Per trace and delay: shadow against base (mean of runs; positive = faster than base; exact
two-sided Mann-Whitney on run rates, 'ahead'/'behind' only when p < 0.05). Across delays, each arm
type against itself at the shortest delay. With more than one shadow-vs-base comparison, a closing
table lists them all, fastest first. The run's settings.txt (cgroup percent etc.) is echoed when
present; runs made before it existed used 50%. Traces whose cgroup was capped (cgroups.tsv, runs with
--max-cgroup-mib) say so in their header.
Global reclaim check: a cgroup limit the host cannot give never binds, reclaim is then done by kswapd for
the whole host and C1 shadow entries carry the root memcg, so the shadow ghost sees them as foreign.
A trace is flagged when kswapd did more than 1% of a baseline arm's reclaim (resources.jsonl
pgsteal_kswapd vs pgsteal_direct) or more than 1% of a shadow arm's shadow lookups were foreign.
"""
import argparse
import json
from pathlib import Path
import re
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_c1_baseline_ab as bab  # noqa: E402
import analyze_c1_shadow_ab as sab  # noqa: E402

ARM_RE = re.compile(r'^\d\d_(base|shadow)_d(\d+)$')
DISKS = ('nvme0c0n1', 'dm-1')
EARLY_S = 10
LATE_FROM_S = 15
MAX_DELAY_SPREAD_S = 0.5
GLOBAL_RECLAIM_SHARE = 0.01


def shadow_hash(run):
    for line in (run / 'inputs.sha256').read_text().splitlines():
        h, path = line.split(None, 1)
        if re.search(r'/shadow/policies/cache_ext_s3fifo\.out$', path):
            return h
    raise RuntimeError('inputs.sha256 lacks the shadow loader hash')


def artifact(arm_dir):
    found = list(arm_dir.glob('*/*/settle.json'))
    if len(found) != 1:
        raise RuntimeError(f'expected one settle.json, found {len(found)}')
    return found[0].parent


def progress(text):
    """{requests: elapsed seconds} from '[progress] requests=N, elapsed=Xs' lines."""
    return {int(m[1]): float(m[2]) for m in re.finditer(r'requests=(\d+), elapsed=([\d.]+)s', text)}


def disk_fields(snapshot, name):
    for line in snapshot['files'].get('diskstats', '').splitlines():
        p = line.split()
        if len(p) >= 14 and p[2] == name:
            return [int(x) for x in p[3:14]]
    return None


def per_second_reads(snapshots, name):
    """[(second, reads, read_ms)] between consecutive periodic snapshots (second = end of bin)."""
    rel = next((s for s in snapshots if s['kind'] == 'before_worker_release'), None)
    periodic = [s for s in snapshots if s['kind'] == 'periodic']
    out, prev = [], (0, rel)
    for s in periodic:
        a, b = disk_fields(prev[1], name) if prev[1] else None, disk_fields(s, name)
        if a is not None and b is not None:
            out.append((s['scheduled_second'], b[0] - a[0], b[3] - a[3]))
        prev = (s['scheduled_second'], s)
    return out


def window_latency(rows, lo, hi):
    reads = sum(r for s, r, ms in rows if lo <= s <= hi)
    ms = sum(ms for s, r, ms in rows if lo <= s <= hi)
    return 1000 * ms / reads if reads else None


def io_between(snapshots, name, first, second):
    a = next((s for s in snapshots if s['kind'] == first), None)
    b = next((s for s in snapshots if s['kind'] == second), None)
    if not a or not b:
        return None
    x, y = disk_fields(a, name), disk_fields(b, name)
    if x is None or y is None:
        return None
    return {'reads': y[0] - x[0], 'writes': y[4] - x[4]}


def reclaim_steal(art):
    """Pages reclaimed from the test cgroup during the arm, {'kswapd': n, 'direct': n}, from the first
    and last memory.stat in resources.jsonl; None when the file or the counters are absent."""
    path = art / 'resources.jsonl'
    if not path.exists():
        return None
    stats = [json.loads(line).get('values', {}).get('memory.stat') for line in path.read_text().splitlines()
             if line.strip()]
    stats = [s for s in stats if s and 'pgsteal_kswapd' in s and 'pgsteal_direct' in s]
    if not stats:
        return None
    return {k: stats[-1][f'pgsteal_{k}'] - stats[0][f'pgsteal_{k}'] for k in ('kswapd', 'direct')}


def global_reclaim(rows):
    """Per-arm notes showing the cgroup limit did not bind (see the module docstring)."""
    notes = []
    for r in rows:
        steal = r.get('steal')
        total = steal['kswapd'] + steal['direct'] if steal else 0
        if r['arm'] == 'base' and total and steal['kswapd'] > GLOBAL_RECLAIM_SHARE * total:
            notes.append(f"{r['name']} kswapd did {steal['kswapd'] / total:.0%} of reclaim")
        lookups = sum(r.get(k) or 0 for k in ('shadow_hit', 'shadow_far', 'shadow_foreign'))
        foreign = r.get('shadow_foreign') or 0
        if r['arm'] == 'shadow' and lookups and foreign > GLOBAL_RECLAIM_SHARE * lookups:
            notes.append(f"{r['name']} {foreign / lookups:.0%} of shadow entries foreign")
    return notes


def arm_row(arm_dir, kind, delay, want_hash):
    m = bab.base_metrics(arm_dir) if kind == 'base' else sab.arm_metrics(arm_dir, 'shadow', want_hash)
    art = artifact(arm_dir)
    settle = json.loads((art / 'settle.json').read_text())
    if settle.get('status') != 'complete' or settle.get('errors') or settle.get('target_s') != delay:
        raise RuntimeError(f"settle record not complete for a {delay} s target: status "
                           f"{settle.get('status')}, target {settle.get('target_s')}, errors {settle.get('errors')}")
    snaps = [json.loads(line) for line in (art / 'host_snapshots.jsonl').read_text().splitlines()]
    seconds = {d: per_second_reads(snaps, d) for d in DISKS}
    row = dict(name=arm_dir.name, arm=kind, delay=delay, **m)
    row.update(
        wall_us_req=1e6 / m['rate'],
        achieved_delay_s=settle['achieved_s'], sleep_s=settle['sleep_s'],
        elapsed_at_start_s=settle['elapsed_at_start_s'],
        io_during_sleep=settle.get('io_during_sleep', {}).get('nvme0c0n1'),
        io_cleanup_to_gate=io_between(snaps, 'nvme0c0n1', 'after_backing_cleanup', 'before_worker_release'),
        temperature_c=settle.get('temperature_c', {}),
        steal=reclaim_steal(art),
        progress=progress((art / 'replay.log').read_text()),
        read_us={d: {'early': window_latency(seconds[d], 1, EARLY_S),
                     'late': window_latency(seconds[d], LATE_FROM_S, 10**6)} for d in DISKS},
        read_us_per_second={d: [(s, round(1000 * ms / r, 1) if r else None) for s, r, ms in seconds[d]]
                            for d in DISKS})
    return row


def mean_of(rows, f):
    vals = [f(r) for r in rows]
    vals = [v for v in vals if v is not None]
    return st.mean(vals) if vals else None


def phase_times(rows, mark, last):
    return {'early_s': mean_of(rows, lambda r: r['progress'].get(mark)),
            'late_s': mean_of(rows, lambda r: r['progress'][last] - r['progress'][mark]
                              if mark in r['progress'] and last in r['progress'] else None)}


def group_summary(rows, mark, last):
    return dict(runs=[r['name'] for r in rows],
                rate=mean_of(rows, lambda r: r['rate']),
                run_rates=[r['rate'] for r in rows],
                cpu_us_req=mean_of(rows, lambda r: r['cpu_us_req']),
                dev_read_gib=mean_of(rows, lambda r: r['dev_read_gib']),
                achieved_delay_s=mean_of(rows, lambda r: r['achieved_delay_s']),
                nvme_read_us={w: mean_of(rows, lambda r: r['read_us']['nvme0c0n1'][w]) for w in ('early', 'late')},
                dm1_read_us={w: mean_of(rows, lambda r: r['read_us']['dm-1'][w]) for w in ('early', 'late')},
                **phase_times(rows, mark, last))


def compare(a, b):
    """b against a."""
    def diff(key):
        return None if a[key] is None or b[key] is None else b[key] - a[key]
    return dict(rate_pct=sab.delta(a['rate'], b['rate']),
                cpu_us_req=diff('cpu_us_req'),
                dev_read_pct=sab.delta(a['dev_read_gib'], b['dev_read_gib']),
                early_s=diff('early_s'), late_s=diff('late_s'),
                nvme_read_us={w: None if a['nvme_read_us'][w] is None or b['nvme_read_us'][w] is None
                              else b['nvme_read_us'][w] - a['nvme_read_us'][w] for w in ('early', 'late')})


def analyse_trace(tdir, want_hash):
    rows, errors = [], []
    for p in sorted(x for x in tdir.iterdir() if x.is_dir()):
        m = ARM_RE.fullmatch(p.name)
        if not m:
            continue
        try:
            rows.append(arm_row(p, m[1], int(m[2]), want_hash))
        except (RuntimeError, OSError, KeyError, ValueError, StopIteration) as e:
            errors.append(dict(name=p.name, error=str(e)))
    out = dict(trace=tdir.name, arms=rows, errors=errors, problems=[])
    if not errors and len({(r['requests'], r['cgroup_size']) for r in rows}) > 1:
        errors.append(dict(name='*', error='request count or cgroup size differs between arms'))
    if errors or not rows:
        return out
    notes = global_reclaim(rows)
    if notes:
        out['global_reclaim'] = True
        out['problems'].append('global reclaim, the cgroup limit did not bind: ' + '; '.join(notes))
    marks = sorted(set.intersection(*[set(r['progress']) for r in rows]))
    if len(marks) < 3:
        errors.append(dict(name='*', error='replay.log progress marks missing'))
        return out
    mark, last = marks[len(marks) // 3], marks[-1]
    out.update(early_mark_requests=mark, last_mark_requests=last)
    delays = sorted({r['delay'] for r in rows})
    groups = {}
    for d in delays:
        for kind in ('base', 'shadow'):
            g = [r for r in rows if r['delay'] == d and r['arm'] == kind]
            if g:
                groups[f'{kind}_d{d}'] = group_summary(g, mark, last)
        spread = [r['achieved_delay_s'] for r in rows if r['delay'] == d]
        if max(spread) - min(spread) > MAX_DELAY_SPREAD_S:
            out['problems'].append(f'd{d}: reached delays spread {min(spread):.2f}-{max(spread):.2f} s')
    out['groups'] = groups
    comps = {}
    for d in delays:
        b, s = groups.get(f'base_d{d}'), groups.get(f'shadow_d{d}')
        if b and s:
            c = compare(b, s)
            u, p = bab.mann_whitney_p(s['run_rates'], b['run_rates'])
            n = len(s['run_rates']) * len(b['run_rates'])
            c['rate_test'] = dict(u=u, pairs=n, p=p,
                                  verdict='not resolved' if p >= 0.05 else ('ahead' if u > n / 2 else 'behind'))
            comps[f'shadow_vs_base_d{d}'] = c
    for kind in ('base', 'shadow'):
        first = groups.get(f'{kind}_d{delays[0]}')
        for d in delays[1:]:
            g = groups.get(f'{kind}_d{d}')
            if first and g:
                comps[f'{kind}_d{d}_vs_d{delays[0]}'] = compare(first, g)
    out['comparisons'] = comps
    return out


def fmt(x, spec):
    return 'n/a' if x is None else format(x, spec)


def read_settings(run):
    """key=value lines of the run's settings.txt; {} when the file is absent."""
    path = run / 'settings.txt'
    if not path.exists():
        return {}
    pairs = (line.split('=', 1) for line in path.read_text().splitlines() if '=' in line)
    return {k.strip(): v.strip() for k, v in pairs}


def read_cgroups(run):
    """The run's cgroups.tsv (scripts/settle_cgroup_plan.py) as {trace: row}; {} when absent."""
    path = run / 'cgroups.tsv'
    if not path.exists():
        return {}
    lines = [line.split('\t') for line in path.read_text().splitlines() if line.strip()]
    return {row[0]: dict(zip(lines[0], row)) for row in lines[1:]}


def summary_rows(res):
    """(trace, comparison name, comparison) for every shadow-vs-base result, fastest shadow first."""
    rows = [(r['trace'], name, c) for r in res for name, c in r.get('comparisons', {}).items()
            if name.startswith('shadow_vs_base_')]
    return sorted(rows, key=lambda x: -x[2]['rate_pct'])


def report(res, settings=None, cgroups=None):
    if settings:
        print('settings: ' + ' '.join(f'{k}={v}' for k, v in settings.items()))
    for r in res:
        sizes = {a['cgroup_size'] for a in r.get('arms', [])}
        size = f"  cgroup {sizes.pop() / 2**20:.0f} MiB" if len(sizes) == 1 else ''
        plan = (cgroups or {}).get(r['trace'], {})
        if plan.get('capped') == 'yes':
            size += f" (capped; {plan['pct']}% of WSS = {plan['uncapped_mib']} MiB)"
        print(f"== {r['trace']}{size}")
        for e in r['errors']:
            print(f"  ! {e['name']}: {e['error']}")
        for p in r.get('problems', []):
            print(f"  ! {p}")
        if 'groups' not in r:
            continue
        print(f"  early = first {r['early_mark_requests']:,} requests; late = up to {r['last_mark_requests']:,}; "
              f"NVMe read us over seconds 1-{EARLY_S} / {LATE_FROM_S}+ after release")
        for name, g in r['groups'].items():
            print(f"  {name:11} runs {len(g['runs'])}  rate {g['rate']:8.0f} ({', '.join(f'{x:.0f}' for x in g['run_rates'])})"
                  f"  delay {g['achieved_delay_s']:5.2f}s  early {fmt(g['early_s'], '5.2f')}s late {fmt(g['late_s'], '5.2f')}s"
                  f"  NVMe read {fmt(g['nvme_read_us']['early'], '5.1f')}/{fmt(g['nvme_read_us']['late'], '5.1f')} us"
                  f"  CPU/req {g['cpu_us_req']:.3f} us  dev reads {g['dev_read_gib']:.2f} GiB")
        for name, c in r['comparisons'].items():
            t = c.get('rate_test')
            test = f"  U {t['u']}/{t['pairs']} p {t['p']:.3f} {t['verdict']}" if t else ''
            print(f"  -- {name}: rate {c['rate_pct']:+.2f}%{test}; early {fmt(c['early_s'], '+.2f')}s "
                  f"late {fmt(c['late_s'], '+.2f')}s; NVMe read early {fmt(c['nvme_read_us']['early'], '+.1f')} "
                  f"late {fmt(c['nvme_read_us']['late'], '+.1f')} us; CPU/req {fmt(c['cpu_us_req'], '+.3f')} us; "
                  f"dev reads {c['dev_read_pct']:+.1f}%")
        for a in r['arms']:
            io = a['io_during_sleep'] or {}
            temps = a['temperature_c']
            t0 = list(temps.get('sleep_start', {}).values())[:1]
            t2 = list(temps.get('replay_exit', {}).values())[:1]
            print(f"     {a['name']:14} delay {a['achieved_delay_s']:6.2f}s (slept {a['sleep_s']:5.2f}s); NVMe I/O "
                  f"during sleep r{io.get('reads', '?')}/w{io.get('writes', '?')}; temp "
                  f"{t0[0] if t0 else 'n/a'} -> {t2[0] if t2 else 'n/a'} C")
    rows = summary_rows(res)
    if len(rows) > 1:
        print('== summary: shadow vs base, fastest shadow first (rate +: shadow faster; CPU/req and dev '
              'reads: shadow minus base)')
        print(f"  {'trace':10} {'delay':>5} {'rate':>7} {'p':>6}  {'verdict':12} {'CPU/req us':>10} {'dev reads':>9}")
        for trace, name, c in rows:
            t = c.get('rate_test') or {}
            p = t.get('p')
            print(f"  {trace:10} {name.rsplit('_d', 1)[1]:>5} {c['rate_pct']:+6.2f}% {fmt(p, '6.3f')}  "
                  f"{t.get('verdict', 'n/a'):12} {fmt(c['cpu_us_req'], '+10.3f')} {c['dev_read_pct']:+8.1f}%")
    unbound = [r['trace'] for r in res if r.get('global_reclaim')]
    if unbound:
        print(f"== cgroup limit did not bind (global reclaim; the shadow ghost sees foreign entries): "
              f"{', '.join(unbound)}")
    failed = [r['trace'] for r in res if r['errors'] or 'comparisons' not in r]
    if failed:
        print(f"== traces with errors or no comparison: {', '.join(failed)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('run_dir', type=Path)
    ap.add_argument('--output', type=Path)
    a = ap.parse_args()
    run = a.run_dir.resolve()
    want = shadow_hash(run)
    settings = read_settings(run)
    cgroups = read_cgroups(run)
    res = [analyse_trace(t, want) for t in sorted(p for p in run.iterdir() if p.is_dir())]
    report(res, settings, cgroups)
    if a.output:
        a.output.write_text(json.dumps(dict(run=str(run), settings=settings, cgroups=cgroups, traces=res),
                                       indent=1, default=str) + '\n')
    bad = any(r['errors'] or 'comparisons' not in r for r in res)
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
