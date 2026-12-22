#!/usr/bin/env python3
"""Analyse a C1 same-boot A/B run (scripts/run_c1_shadow_ab.sh). Read-only.

Arms: "fifo" (S3FIFO, F1 kernel FIFO ghost) and "shadow" (S3FIFO, C1 native-shadow ghost),
both built by one native_shadow_c1.py build-policies run and both on the -c1 kernel.

Every arm is validated first:
  - loader hash matches inputs.sha256;
  - one success result, the replay settings expected, no errors, OOMs or node-allocation failures;
  - the ghost backend line for the arm, final accounting, and zero accounting failure counters;
  - the request count and cgroup size are equal across all arms of a trace.
Per trace it then reports shadow vs fifo for throughput, CPU, device reads and refaults, the
per-cycle throughput ratio (cycle = one ABBA or BAAB group), and the C1 shadow counters.
Miss proxy = read bytes on the backing device (253:1), as in the F1 MSR analysis.
"""
import argparse
import glob
import json
from pathlib import Path
import re
import statistics as st
import sys

DEV = '253:1'
ACCOUNTING_FAIL = ['add_fail_total', 'pre_add_node_missing', 'accessed_node_missing',
                   'small_negative_updates', 'main_negative_updates']


def fields(line):
    return {k: int(v) for k, v in re.findall(r'(\w+)=(-?\d+)', line)}


def loader_hashes(run):
    out = {}
    for line in (run/'inputs.sha256').read_text().splitlines():
        h, path = line.split(None, 1)
        m = re.search(r'/(fifo|shadow)/policies/cache_ext_s3fifo\.out$', path)
        if m:
            out[m[1]] = h
    if set(out) != {'fifo', 'shadow'}:
        raise RuntimeError('inputs.sha256 lacks the fifo/shadow loader hashes')
    return out


def check_log(text, arm):
    lines = text.splitlines()
    if arm == 'fifo':
        ok = ('S3FIFO ghost_key=folio_g3' in lines and
              'S3FIFO ghost_backend=kernel_fifo capacity=4000000 (effective records)' in lines)
    else:
        ok = any(re.fullmatch(r'S3FIFO ghost_backend=native_shadow_c1 window=\d+ \(pages, native clock\)', l)
                 for l in lines) and any(l.startswith('[S3FIFO shadow] phase=final') for l in lines)
    if not ok:
        raise RuntimeError('wrong or incomplete ghost backend lines for arm '+arm)
    acc = [fields(l) for l in lines if l.startswith('[S3FIFO accounting]')]
    if not any('phase=final' in l for l in lines if l.startswith('[S3FIFO accounting]')):
        raise RuntimeError('missing final accounting (detach)')
    for a in acc:
        for k in ACCOUNTING_FAIL:
            if a.get(k, -1) != 0:
                raise RuntimeError('accounting failure: '+k)
    final = fields([l for l in lines if l.startswith('[S3FIFO accounting]') and 'phase=final' in l][-1])
    out = dict(small=final['small'], main=final['main'])
    sh = [l for l in lines if l.startswith('[S3FIFO shadow] phase=final')]
    if sh:
        f = fields(sh[-1])
        out.update(window=f['window'], shadow_hit=f['shadow_hit'], shadow_far=f['shadow_far'],
                   shadow_foreign=f['shadow_foreign'], shadow_write=f['shadow_write'])
    return out


def arm_metrics(path, arm, want_hash):
    entries = json.loads((path/'results.json').read_text())
    if len(entries) != 1:
        raise RuntimeError('expected one policy entry')
    c, r = entries[0]['config'], entries[0]['results']
    w = r['resource_window']
    art = glob.glob(str(path/'direct_s3fifo'/'*'/'run.json'))
    if len(art) != 1:
        raise RuntimeError('expected one artifact directory')
    art = Path(art[0]).parent
    if (c['policy_sha256'] != want_hash or c['workers'] != 1 or c['cpus'] != 1 or
            c['perf_mode'] != 'none' or c['replay_dispatch'] != 'async-single' or
            r['max_outstanding_requests'] != 64 or w['errors'] or
            any(w['memory_events']['delta'].get(k, 0) for k in ['oom', 'oom_kill']) or
            w['cache_ext_reclaim_stat']['delta']['node_alloc_fail_folios'] or
            json.loads((art/'run.json').read_text())['status'] != 'success'):
        raise RuntimeError('arm validation failed')
    log = check_log((art/'policy.log').read_text(errors='replace'), arm)
    m, ce, cpu = w['memory_stat_delta'], w['cache_ext_reclaim_stat']['delta'], w['cpu_stat']['delta']
    io = w['io_stat'].get(DEV, {}).get('delta', {})
    req = r['requests']
    return dict(requests=req, cgroup_size=c['cgroup_size'], rate=r['request_rate'],
                elapsed=r['elapsed_seconds'], cpu_us_req=cpu['usage_usec']/req,
                sys_us_req=cpu['system_usec']/req, dev_read_gib=io.get('rbytes', 0)/2**30,
                refault=m['workingset_refault_file'],
                moved_req=(m['pgsteal']+ce['reclaimed_pages'])/req,
                psi_full=w['memory_psi']['full']['stall_fraction'], **log)


def delta(a, b):
    return 100*(b/a-1) if a else float('nan')


def analyse_trace(tdir, hashes):
    arms = sorted(p for p in tdir.iterdir() if p.is_dir() and re.fullmatch(r'\d\d_(fifo|shadow)', p.name))
    rows, errors = [], []
    for p in arms:
        arm = p.name[3:]
        try:
            rows.append(dict(name=p.name, arm=arm, **arm_metrics(p, arm, hashes[arm])))
        except (RuntimeError, OSError, KeyError, ValueError) as e:
            errors.append(dict(name=p.name, error=str(e)))
    if not errors and len({(r['requests'], r['cgroup_size']) for r in rows}) != 1:
        errors.append(dict(name='*', error='request count or cgroup size differs between arms'))
    out = dict(trace=tdir.name, arms=rows, errors=errors)
    by = {a: [r for r in rows if r['arm'] == a] for a in ['fifo', 'shadow']}
    if errors or not by['fifo'] or not by['shadow']:
        return out
    mean = {a: {k: st.mean(r[k] for r in by[a]) for k in
                ['rate', 'cpu_us_req', 'sys_us_req', 'dev_read_gib', 'refault', 'moved_req', 'psi_full']}
            for a in by}
    out['mean'] = mean
    out['delta_pct'] = {k: delta(mean['fifo'][k], mean['shadow'][k]) for k in mean['fifo']}
    out['cv_rate_pct'] = {a: 100*st.pstdev([r['rate'] for r in by[a]])/mean[a]['rate'] for a in by}
    # Per-cycle throughput ratio: consecutive groups of 4 arms (ABBA, BAAB).
    cyc = []
    for i in range(0, len(rows), 4):
        g = rows[i:i+4]
        f = [r['rate'] for r in g if r['arm'] == 'fifo']
        s = [r['rate'] for r in g if r['arm'] == 'shadow']
        if f and s:
            cyc.append(delta(st.mean(f), st.mean(s)))
    out['cycle_rate_delta_pct'] = cyc
    sh = by['shadow']
    out['shadow_counters'] = {k: round(st.mean(r[k] for r in sh)) for k in
                              ['shadow_hit', 'shadow_far', 'shadow_foreign', 'shadow_write']}
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('run_dir', help='results/blocks/c1_shadow_ab_<id>')
    ap.add_argument('--output', help='write the full summary as JSON')
    a = ap.parse_args()
    run = Path(a.run_dir)
    hashes = loader_hashes(run)
    traces = [p for p in sorted(run.iterdir()) if p.is_dir()]
    res = [analyse_trace(t, hashes) for t in traces]
    print(f'{"trace":8} {"arms":>5} {"rate d%":>8} {"cycles d%":>17} {"cv f/s %":>10} {"cpu/req d%":>10} '
          f'{"devrd d%":>9} {"refault d%":>10} {"shadow hit/far/foreign":>26}')
    bad = False
    for r in res:
        if r['errors'] or 'delta_pct' not in r:
            bad = True
            print(f'{r["trace"]:8} FAILED {r["errors"] or "missing arm"}')
            continue
        d, c = r['delta_pct'], r['shadow_counters']
        cyc = ','.join(f'{x:+.1f}' for x in r['cycle_rate_delta_pct'])
        cv = r['cv_rate_pct']
        print(f'{r["trace"]:8} {len(r["arms"]):>5} {d["rate"]:>+8.2f} {cyc:>17} '
              f'{cv["fifo"]:>4.1f}/{cv["shadow"]:<4.1f} {d["cpu_us_req"]:>+10.2f} {d["dev_read_gib"]:>+9.2f} '
              f'{d["refault"]:>+10.2f} {c["shadow_hit"]:>9}/{c["shadow_far"]}/{c["shadow_foreign"]}')
    print('d% = shadow vs fifo mean (positive rate = shadow faster); cycles = per ABBA/BAAB group; '
          'cv = run-to-run spread of throughput within each arm.')
    if a.output:
        Path(a.output).write_text(json.dumps(dict(run=str(run), traces=res), indent=2)+'\n')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
