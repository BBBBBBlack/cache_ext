#!/usr/bin/env python3
"""Analyse a C1 audit run (scripts/run_c1_shadow_audit.sh). Read-only.

For each trace, reads the S3FIFO audit build's policy.log and reports:
  - the 4-way matrix at the compiled window: FIFO ghost hit vs native-shadow rule hit;
  - why FIFO-ghost hits had no usable shadow (none at all, or foreign/stale memcg);
  - a window sweep over the histogram bucket boundaries, and the window that minimises
    disagreements with the FIFO ghost (fifo_only + shadow_only).

Histogram rule (policies/cache_ext_s3fifo.bpf.c, dist_bucket): bucket b < 4 holds distance b;
otherwise e = b // 4, q = b % 4, and the bucket covers [2^(e-2)*(4+q), 2^(e-2)*(5+q)).
Buckets 4..7 are always empty (distance 4 is bucket 8); bucket 143 also holds everything above.
Only adds with a usable shadow (SHADOW and SAME_MEMCG, not STALE) enter the histograms.
"""
import argparse
import glob
import json
from pathlib import Path
import re
import sys

PAGE = 4096
NBUCKETS = 144


def bucket_low(b):
    if b < 4:
        return b
    if b < 8:
        return 4   # buckets 4..7 are never used: distance 4 already maps to bucket 8
    e, q = divmod(b, 4)
    return (1 << (e-2))*(4+q)


def fields(line):
    return {k: int(v) for k, v in re.findall(r'(\w+)=(\d+)', line)}


def parse_log(path):
    audit = hist = None
    hists = {}
    backend_ok = False
    for line in Path(path).read_text(errors='replace').splitlines():
        if 'ghost_backend=kernel_fifo' in line and 'shadow_audit=1' in line:
            backend_ok = True
        if line.startswith('[S3FIFO shadow_audit] phase=final'):
            audit = fields(line)
        m = re.match(r'\[S3FIFO shadow_hist\] phase=final fifo=(hit|miss) buckets=(.*)$', line)
        if m:
            counts = [0]*NBUCKETS
            for item in filter(None, m[2].split(',')):
                b, c = item.split(':')
                counts[int(b)] += int(c)
            hists[m[1]] = counts
    if not backend_ok or audit is None or set(hists) != {'hit', 'miss'}:
        raise RuntimeError('Not a complete audit-build policy log: '+str(path))
    return audit, hists


def analyse(trace_dir):
    logs = sorted(glob.glob(str(trace_dir/'direct_s3fifo'/'*'/'policy.log')))
    if len(logs) != 1:
        raise RuntimeError(f'Expected one policy.log under {trace_dir}, found {len(logs)}')
    a, h = parse_log(logs[0])
    window = a['window']
    fifo_hits = a['both']+a['fifo_only']
    adds = a['both']+a['fifo_only']+a['shadow_only']+a['neither']
    usable_hit, usable_miss = sum(h['hit']), sum(h['miss'])
    # Consistency: every FIFO hit is either usable (in the hit histogram) or unusable.
    unusable_fifo_hits = a['fifo_hit_no_shadow']+a['fifo_hit_foreign']
    checks = {
        'fifo_hits_partitioned': fifo_hits == usable_hit+unusable_fifo_hits,
        'adds_ge_usable': adds >= usable_hit+usable_miss,
    }
    # The compiled window lies inside one bucket; both must fall between the two edges.
    lo_edge = max(b for b in range(NBUCKETS) if bucket_low(b) <= window)
    below = sum(h['hit'][:lo_edge])
    checks['window_matrix_within_bucket'] = below <= a['both'] <= below+h['hit'][lo_edge]
    sweep = []
    cum_hit = cum_miss = 0
    for b in range(NBUCKETS+1):
        w = bucket_low(b) if b < NBUCKETS else None   # None: no upper limit
        both = cum_hit
        shadow_only = cum_miss
        sweep.append(dict(window_pages=w, both=both, fifo_only=fifo_hits-both,
                          shadow_only=shadow_only, disagree=fifo_hits-both+shadow_only))
        if b < NBUCKETS:
            cum_hit += h['hit'][b]
            cum_miss += h['miss'][b]
    finite = [s for s in sweep if s['window_pages'] is not None and s['window_pages'] > 0]
    best = min(finite, key=lambda s: (s['disagree'], s['window_pages']))
    out = dict(trace=trace_dir.name, policy_log=str(Path(logs[0]).relative_to(trace_dir.parent)),
               compiled_window_pages=window, adds=adds, fifo_hits=fifo_hits,
               matrix=dict(both=a['both'], fifo_only=a['fifo_only'],
                           shadow_only=a['shadow_only'], neither=a['neither']),
               fifo_hits_without_usable_shadow=dict(no_shadow=a['fifo_hit_no_shadow'],
                                                    foreign_or_stale=a['fifo_hit_foreign']),
               usable_shadow_adds=dict(fifo_hit=usable_hit, fifo_miss=usable_miss),
               best_window=best, checks=checks,
               histograms={k: {str(b): c for b, c in enumerate(v) if c} for k, v in h.items()})
    wss = trace_dir/'wss.json'
    if wss.is_file():
        cg = json.loads(wss.read_text())['cgroup_bytes']
        pages = cg//PAGE
        near = min(finite, key=lambda s: abs(s['window_pages']-pages))
        out['cgroup_pages'] = pages
        out['window_near_cgroup_pages'] = near
    res = trace_dir/'results.json'
    if res.is_file():
        r = json.loads(res.read_text())[0]['results']
        out['requests'] = r['requests']
        out['request_rate'] = r['request_rate']
    return out


def pct(n, d):
    return f'{100*n/d:.1f}%' if d else '-'


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run_dir', help='results/blocks/c1_shadow_audit_<id>')
    ap.add_argument('--output', help='write the full summary as JSON')
    a = ap.parse_args()
    run = Path(a.run_dir)
    traces = [p for p in sorted(run.iterdir()) if (p/'direct_s3fifo').is_dir()]
    if not traces:
        sys.exit('No trace results under '+str(run))
    rows, failed = [], []
    for t in traces:
        try:
            rows.append(analyse(t))
        except RuntimeError as e:
            failed.append(dict(trace=t.name, error=str(e)))
    print(f'{"trace":8} {"adds":>10} {"fifo_hit":>9} {"no_shadow":>9} {"foreign":>9} '
          f'{"agree@W":>8} {"best_W":>10} {"best_dis":>9} {"cg_pages":>10} {"dis@cg":>9} checks')
    for r in rows:
        f = r['fifo_hits']
        m = r['matrix']
        u = r['fifo_hits_without_usable_shadow']
        near = r.get('window_near_cgroup_pages', {})
        print(f'{r["trace"]:8} {r["adds"]:>10} {pct(f, r["adds"]):>9} {pct(u["no_shadow"], f):>9} '
              f'{pct(u["foreign_or_stale"], f):>9} {pct(m["both"]+m["neither"], r["adds"]):>8} '
              f'{r["best_window"]["window_pages"]:>10} {pct(r["best_window"]["disagree"], r["adds"]):>9} '
              f'{r.get("cgroup_pages", "-"):>10} {pct(near.get("disagree", 0), r["adds"]) if near else "-":>9} '
              f'{"ok" if all(r["checks"].values()) else r["checks"]}')
    for e in failed:
        print('FAILED', e['trace'], e['error'])
    print('fifo_hit, no_shadow and foreign are shares of adds / FIFO hits; agree@W is at the compiled '
          'window; best_W minimises fifo_only+shadow_only; dis@cg is that sum at the bucket edge '
          'nearest the cgroup size in pages.')
    if a.output:
        Path(a.output).write_text(json.dumps(dict(run=str(run), traces=rows, failed=failed), indent=2)+'\n')
    bad = failed or any(not all(r['checks'].values()) for r in rows)
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
