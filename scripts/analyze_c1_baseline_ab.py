#!/usr/bin/env python3
"""Analyse a same-boot baseline vs C1 run (scripts/run_c1_baseline_ab.sh). Read-only.

Arms on the -c1 kernel: base (native reclaim, no policy), shadow (S3FIFO with the C1
native-shadow ghost) and fifo (S3FIFO with F1's kernel FIFO ghost). S3FIFO arms are validated with
analyze_c1_shadow_ab.arm_metrics; base arms with the same replay rules plus policy_mode
'baseline'. Request counts and cgroup sizes must be equal across all arms of a trace.

Per trace it reports:
  - throughput of shadow and fifo against base: mean, per cycle (6 arms), and an exact two-sided
    Mann-Whitney test of shadow vs base run rates. "ahead"/"behind" only when p < 0.05; with 4 runs
    per arm that needs every shadow run to beat (or lose to) every base run;
  - device reads (miss proxy, 253:1) and refaults against base;
  - wall time per request against base, split into the CPU-per-request difference and the rest.
"""
import argparse
from itertools import combinations
import json
from math import comb, erf, sqrt
from pathlib import Path
import re
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_c1_shadow_ab as ab  # noqa: E402

ARMS = ['base', 'shadow', 'fifo']
KEYS = ['rate', 'wall_us_req', 'cpu_us_req', 'sys_us_req', 'dev_read_gib', 'refault', 'moved_req', 'psi_full']


def base_metrics(path):
    entries = json.loads((path/'results.json').read_text())
    if len(entries) != 1:
        raise RuntimeError('expected one baseline entry')
    c, r = entries[0]['config'], entries[0]['results']
    w = r['resource_window']
    arts = list((path/'baseline').glob('*/run.json'))
    if len(arts) != 1:
        raise RuntimeError('expected one baseline artifact directory')
    if (c['policy_mode'] != 'baseline' or c['workers'] != 1 or c['cpus'] != 1 or
            c['perf_mode'] != 'none' or c['replay_dispatch'] != 'async-single' or
            r['max_outstanding_requests'] != 64 or w['errors'] or
            any(w['memory_events']['delta'].get(k, 0) for k in ['oom', 'oom_kill']) or
            json.loads(arts[0].read_text())['status'] != 'success'):
        raise RuntimeError('baseline arm validation failed')
    m, ce, cpu = w['memory_stat_delta'], w['cache_ext_reclaim_stat']['delta'], w['cpu_stat']['delta']
    io = w['io_stat'].get(ab.DEV, {}).get('delta', {})
    req = r['requests']
    return dict(requests=req, cgroup_size=c['cgroup_size'], rate=r['request_rate'],
                elapsed=r['elapsed_seconds'], cpu_us_req=cpu['usage_usec']/req,
                sys_us_req=cpu['system_usec']/req, dev_read_gib=io.get('rbytes', 0)/2**30,
                refault=m['workingset_refault_file'],
                moved_req=(m['pgsteal']+ce.get('reclaimed_pages', 0))/req,
                psi_full=w['memory_psi']['full']['stall_fraction'])


def mann_whitney_p(x, y):
    """U = pairs with x > y (a tie counts 1/2) and its exact two-sided p: every split of the pooled
    midranks into groups of len(x) and len(y). Normal approximation when there are more than
    200,000 splits."""
    n1, n2 = len(x), len(y)
    u = sum(1 if a > b else 0.5 if a == b else 0 for a in x for b in y)
    pooled = sorted(x+y)
    first = {}
    for i, v in enumerate(pooled):
        first.setdefault(v, i)
    midrank = {v: first[v]+(pooled.count(v)-1)/2 for v in first}
    ranks = [midrank[v] for v in pooled]
    centre = n1*sum(ranks)/(n1+n2)
    observed = abs(sum(midrank[v] for v in x)-centre)
    if comb(n1+n2, n1) <= 200000:
        extreme = sum(1 for c in combinations(ranks, n1) if abs(sum(c)-centre) >= observed-1e-9)
        return u, extreme/comb(n1+n2, n1)
    mu, sd = n1*n2/2, sqrt(n1*n2*(n1+n2+1)/12)
    z = abs(u-mu)/sd
    return u, 2*(1-0.5*(1+erf(z/sqrt(2))))


def analyse_trace(tdir, hashes):
    arms = sorted(p for p in tdir.iterdir() if p.is_dir() and re.fullmatch(r'\d\d_(base|shadow|fifo)', p.name))
    rows, errors = [], []
    for p in arms:
        arm = p.name[3:]
        try:
            m = base_metrics(p) if arm == 'base' else ab.arm_metrics(p, arm, hashes[arm])
            m['wall_us_req'] = 1e6/m['rate']
            rows.append(dict(name=p.name, arm=arm, **m))
        except (RuntimeError, OSError, KeyError, ValueError) as e:
            errors.append(dict(name=p.name, error=str(e)))
    if not errors and len({(r['requests'], r['cgroup_size']) for r in rows}) != 1:
        errors.append(dict(name='*', error='request count or cgroup size differs between arms'))
    out = dict(trace=tdir.name, arms=rows, errors=errors)
    by = {a: [r for r in rows if r['arm'] == a] for a in ARMS}
    if errors or not all(by.values()):
        return out
    mean = {a: {k: st.mean(r[k] for r in by[a]) for k in KEYS} for a in ARMS}
    out['mean'] = mean
    out['vs_base_pct'] = {a: {k: ab.delta(mean['base'][k], mean[a][k]) for k in KEYS} for a in ['shadow', 'fifo']}
    out['shadow_vs_fifo_pct'] = {k: ab.delta(mean['fifo'][k], mean['shadow'][k]) for k in KEYS}
    out['cv_rate_pct'] = {a: 100*st.pstdev([r['rate'] for r in by[a]])/mean[a]['rate'] for a in ARMS}
    cyc = []
    for i in range(0, len(rows), 6):
        g = rows[i:i+6]
        r = {a: [x['rate'] for x in g if x['arm'] == a] for a in ARMS}
        if all(r.values()):
            cyc.append({a: ab.delta(st.mean(r['base']), st.mean(r[a])) for a in ['shadow', 'fifo']})
    out['cycle_rate_vs_base_pct'] = cyc
    tests = {}
    for a in ['shadow', 'fifo']:
        u, p = mann_whitney_p([r['rate'] for r in by[a]], [r['rate'] for r in by['base']])
        n = len(by[a])*len(by['base'])
        verdict = 'not resolved' if p >= 0.05 else ('ahead' if u > n/2 else 'behind')
        tests[a] = dict(u=u, pairs=n, p=p, verdict=verdict)
    out['rate_test_vs_base'] = tests
    # Wall time per request against base: the CPU-per-request difference and what remains
    # (device waits, stalls). Means of per-run values.
    out['wall_split_us_req'] = {a: dict(wall=mean[a]['wall_us_req']-mean['base']['wall_us_req'],
                                        cpu=mean[a]['cpu_us_req']-mean['base']['cpu_us_req'])
                                for a in ['shadow', 'fifo']}
    for a in out['wall_split_us_req'].values():
        a['rest'] = a['wall']-a['cpu']
    out['shadow_counters'] = {k: round(st.mean(r[k] for r in by['shadow'])) for k in
                              ['shadow_hit', 'shadow_far', 'shadow_foreign']}
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run_dir', help='results/blocks/c1_baseline_ab_<id>')
    ap.add_argument('--output', help='write the full summary as JSON')
    a = ap.parse_args()
    run = Path(a.run_dir)
    hashes = ab.loader_hashes(run)
    traces = [p for p in sorted(run.iterdir()) if p.is_dir()]
    res = [analyse_trace(t, hashes) for t in traces]
    bad = False
    print(f'{"trace":8} {"arms":>4} {"C1 vs base":>10} {"per cycle":>13} {"U/pairs":>8} {"p":>6} {"verdict":>12} '
          f'{"fifo vs base":>12} {"C1 vs fifo":>10} {"cv b/C1/fifo %":>15}')
    for r in res:
        if r['errors'] or 'mean' not in r:
            bad = True
            print(f'{r["trace"]:8} FAILED {r["errors"] or "missing arm"}')
            continue
        v, t = r['vs_base_pct'], r['rate_test_vs_base']['shadow']
        cyc = ','.join(f'{c["shadow"]:+.1f}' for c in r['cycle_rate_vs_base_pct'])
        cv = r['cv_rate_pct']
        print(f'{r["trace"]:8} {len(r["arms"]):>4} {v["shadow"]["rate"]:>+9.2f}% {cyc:>13} '
              f'{t["u"]:>3}/{t["pairs"]:<4} {t["p"]:>6.3f} {t["verdict"]:>12} {v["fifo"]["rate"]:>+11.2f}% '
              f'{r["shadow_vs_fifo_pct"]["rate"]:>+9.2f}% {cv["base"]:>4.1f}/{cv["shadow"]:.1f}/{cv["fifo"]:.1f}')
    print('Throughput, means of runs; positive = faster than the baseline. U = shadow/base run pairs where '
          'shadow was faster; p = exact two-sided Mann-Whitney.')
    print()
    print(f'{"trace":8} {"dev reads C1/fifo":>18} {"refaults C1/fifo":>17} {"CPU/req base->C1":>17} '
          f'{"wall/req base->C1":>18} {"d wall = d CPU + rest (us/req)":>31} {"C1 ghost hit/far/foreign":>25}')
    for r in res:
        if r['errors'] or 'mean' not in r:
            continue
        v, m, w, c = r['vs_base_pct'], r['mean'], r['wall_split_us_req']['shadow'], r['shadow_counters']
        print(f'{r["trace"]:8} {v["shadow"]["dev_read_gib"]:>+8.1f}/{v["fifo"]["dev_read_gib"]:<+8.1f}% '
              f'{v["shadow"]["refault"]:>+8.1f}/{v["fifo"]["refault"]:<+7.1f}% '
              f'{m["base"]["cpu_us_req"]:>7.2f}->{m["shadow"]["cpu_us_req"]:<7.2f} '
              f'{m["base"]["wall_us_req"]:>8.2f}->{m["shadow"]["wall_us_req"]:<8.2f} '
              f'{w["wall"]:>+9.3f} = {w["cpu"]:>+7.3f} {w["rest"]:>+8.3f}    '
              f'{c["shadow_hit"]:>9}/{c["shadow_far"]}/{c["shadow_foreign"]}')
    print('Device reads on 253:1 (miss proxy) and refaults against the baseline. "rest" is wall time not '
          'explained by the CPU difference: fewer or more device waits, stalls.')
    if a.output:
        Path(a.output).write_text(json.dumps(dict(run=str(run), traces=res), indent=2)+'\n')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
