#!/usr/bin/env python3
"""Analyse the C1 decode-cost experiment (scripts/run_c1_decode_cost.sh). Read-only.

Sessions s<N>_<f1|c1> under results/blocks/c1_decode_<id>/, one per boot, all running the same
S3FIFO loader (kernel FIFO ghost). Every timed arm is validated with the fifo-arm rules of
analyze_c1_shadow_ab.py; sessions must have distinct boots and identical inputs.sha256.

Per trace it reports:
  - per session: mean CPU and system CPU per request, throughput, refaults per request;
  - c1 minus f1 (means of the session means), whether the two kernels' session means overlap,
    and the difference per refault in ns (refaults are the adds that pay the full decode);
  - with a c1 profile: the share of the replay process's cycles in workingset_shadow_info and its
    callees (perf "Children"), as us per request (times the session's timed CPU per request) and
    ns per refault. This needs no cross-boot comparison;
  - with --ab: C1 vs F1 overall = the same-boot A/B (shadow minus fifo, on -c1) plus the decode
    cost (c1 minus f1 here, and from the profile).
With sessions from one kernel only, it prints the per-session table and the profile.
"""
import argparse
import json
from pathlib import Path
import re
import statistics as st
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_c1_shadow_ab as ab  # noqa: E402

SESSION = re.compile(r's([1-9])_(f1|c1)')
KEYS = ['cpu_us_req', 'sys_us_req', 'rate', 'refault_req', 'dev_read_gib']


def read_json(path):
    return json.loads(Path(path).read_text())


def loader_hash(sdir):
    for line in (sdir/'inputs.sha256').read_text().splitlines():
        h, path = line.split(None, 1)
        if re.search(r'/fifo/policies/cache_ext_s3fifo\.out$', path):
            return h
    raise RuntimeError('inputs.sha256 lacks the fifo loader hash')


def parse_report(path):
    """perf report --children --sort symbol: Children and Self % of workingset_shadow_info."""
    text = Path(path).read_text(errors='replace')
    s = re.search(r'^# Samples: (\S+)', text, re.M)
    if not s:
        raise RuntimeError('not a perf report: '+str(path))
    m = re.search(r'^\s*([\d.]+)%\s+([\d.]+)%\s+\[k\]\s+workingset_shadow_info\s*$', text, re.M)
    if not m:   # no sample landed in it: report zero, flagged
        return dict(children_pct=0.0, self_pct=0.0, samples=s[1], symbol_found=False)
    return dict(children_pct=float(m[1]), self_pct=float(m[2]), samples=s[1], symbol_found=True)


def profile_arm(pdir):
    """The profiled arm: run succeeded under perf record; its own rates are not used."""
    entries = read_json(pdir/'results.json')
    if len(entries) != 1:
        raise RuntimeError('expected one policy entry')
    c, r = entries[0]['config'], entries[0]['results']
    w = r['resource_window']
    arts = list((pdir/'direct_s3fifo').glob('*/run.json'))
    if (len(arts) != 1 or read_json(arts[0])['status'] != 'success' or c['perf_mode'] != 'record' or
            w['errors']):
        raise RuntimeError('profile arm validation failed')
    return dict(requests=r['requests'], refault_req=w['memory_stat_delta']['workingset_refault_file']/r['requests'],
                cpu_us_req=w['cpu_stat']['delta']['usage_usec']/r['requests'])


def load_session(sdir):
    kernel = SESSION.fullmatch(sdir.name)[2]
    out = dict(name=sdir.name, kernel=kernel, errors=[], arms={}, profile={})
    try:
        before = read_json(sdir/'kernel.before.json')
        out.update(release=before['kernel_release'], boot_id=before['boot_id'])
        if before['kernel_release'].endswith('-c1') != (kernel == 'c1'):
            raise RuntimeError('session label does not match the kernel in kernel.before.json')
        if not (sdir/'kernel.after.json').is_file():
            raise RuntimeError('session incomplete (no kernel.after.json)')
        if read_json(sdir/'kernel.after.json') != before:
            raise RuntimeError('kernel or boot changed during the session')
        meta = read_json(sdir/'session.json')
        out.update(uptime_s=meta['uptime_s'], started_utc=meta['started_utc'])
        out['inputs'] = (sdir/'inputs.sha256').read_text()
        want = loader_hash(sdir)
        status = [line.split('\t') for line in (sdir/'status.tsv').read_text().splitlines()[1:]]
        bad = [s for s in status if s[-1] != '0']
        if bad:
            raise RuntimeError(f'non-zero exit status: {bad}')
        traces = (sdir/'traces.txt').read_text().split()
    except (RuntimeError, OSError, KeyError, ValueError, TypeError) as e:
        out['errors'].append(str(e))
        return out
    out['traces'] = traces
    for t in traces:
        try:
            if read_json(sdir/t/'kernel.after.json') != before:
                raise RuntimeError('kernel or boot changed during trace '+t)
        except (RuntimeError, OSError, ValueError) as e:
            out['errors'].append(str(e))
        arms = sorted(p for p in (sdir/t).glob('[0-9][0-9]_fifo') if p.is_dir())
        if not arms:
            out['errors'].append('no arms for '+t)
        rows = []
        for p in arms:
            try:
                m = ab.arm_metrics(p, 'fifo', want)
                m['refault_req'] = m['refault']/m['requests']
                rows.append(dict(name=p.name, **m))
            except (RuntimeError, OSError, KeyError, ValueError) as e:
                out['errors'].append(f'{t}/{p.name}: {e}')
        out['arms'][t] = rows
    for rep in sorted((sdir/'profile').glob('*.perf_report.txt')):
        t = rep.name.split('.')[0]
        try:
            out['profile'][t] = dict(**parse_report(rep), arm=profile_arm(sdir/'profile'/t))
        except (RuntimeError, OSError, KeyError, ValueError) as e:
            out['errors'].append(f'profile {t}: {e}')
    return out


def session_means(s, t):
    rows = s['arms'].get(t) or []
    return {k: st.mean(r[k] for r in rows) for k in KEYS} if rows else None


def analyse(base, ab_summary=None):
    sessions = [load_session(p) for p in sorted(base.iterdir()) if p.is_dir() and SESSION.fullmatch(p.name)]
    if not sessions:
        raise SystemExit('No sessions under '+str(base))
    errors = [f'{s["name"]}: {e}' for s in sessions for e in s['errors']]
    good = [s for s in sessions if not s['errors']]
    boots = [s['boot_id'] for s in good]
    if len(set(boots)) != len(boots):
        errors.append('two sessions share a boot')
    if len({s['inputs'] for s in good}) > 1:
        errors.append('inputs.sha256 differs between sessions (loader or harness changed)')
    if len({tuple(s['traces']) for s in good}) > 1:
        errors.append('sessions ran different traces')
    traces = good[0]['traces'] if good else []
    res = []
    for t in traces:
        arms = [r for s in good for r in s['arms'].get(t, [])]
        if len({(r['requests'], r['cgroup_size']) for r in arms}) > 1:
            errors.append(t+': request count or cgroup size differs between arms')
        per = [dict(session=s['name'], kernel=s['kernel'], arms=len(s['arms'][t]), **session_means(s, t))
               for s in good if session_means(s, t)]
        row = dict(trace=t, sessions=per)
        by = {k: [p for p in per if p['kernel'] == k] for k in ['f1', 'c1']}
        if by['f1'] and by['c1']:
            mean = {k: {m: st.mean(p[m] for p in by[k]) for m in KEYS} for k in by}
            d_us = mean['c1']['cpu_us_req']-mean['f1']['cpu_us_req']
            lo = {k: min(p['cpu_us_req'] for p in by[k]) for k in by}
            hi = {k: max(p['cpu_us_req'] for p in by[k]) for k in by}
            row.update(mean=mean,
                       cpu_delta_us_req=d_us,
                       sys_delta_us_req=mean['c1']['sys_us_req']-mean['f1']['sys_us_req'],
                       delta_pct={m: ab.delta(mean['f1'][m], mean['c1'][m]) for m in KEYS},
                       cpu_delta_ns_per_refault=1000*d_us/st.mean(p['refault_req'] for p in per),
                       cpu_sessions_separated=lo['c1'] > hi['f1'] or hi['c1'] < lo['f1'],
                       cpu_session_spread_pct={k: 100*(hi[k]-lo[k])/mean[k]['cpu_us_req'] for k in by})
        prof = []
        for s in good:
            p = s['profile'].get(t)
            m = session_means(s, t)
            if p and m:
                us = p['children_pct']/100*m['cpu_us_req']
                prof.append(dict(session=s['name'], samples=p['samples'], symbol_found=p['symbol_found'],
                                 children_pct=p['children_pct'], self_pct=p['self_pct'], decode_us_req=us,
                                 decode_ns_per_refault=1000*us/m['refault_req'] if m['refault_req'] else None))
        row['profile'] = prof
        if ab_summary:
            a = next((x for x in ab_summary['traces'] if x['trace'] == t and 'mean' in x), None)
            if a:
                ab_us = a['mean']['shadow']['cpu_us_req']-a['mean']['fifo']['cpu_us_req']
                row['ab_delta_us_req'] = ab_us
                ref = row['mean']['f1']['cpu_us_req'] if 'mean' in row else a['mean']['fifo']['cpu_us_req']
                if 'cpu_delta_us_req' in row:
                    row['net_cross_boot_us_req'] = ab_us+row['cpu_delta_us_req']
                    row['net_cross_boot_pct'] = 100*row['net_cross_boot_us_req']/ref
                if prof:
                    pu = st.mean(p['decode_us_req'] for p in prof)
                    row['net_profile_us_req'] = ab_us+pu
                    row['net_profile_pct'] = 100*(ab_us+pu)/ref
        res.append(row)
    return dict(base=str(base), sessions=[{k: v for k, v in s.items() if k not in ('arms', 'inputs')}
                                          for s in sessions], traces=res, errors=errors)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('experiment_dir', help='results/blocks/c1_decode_<id>')
    ap.add_argument('--ab', help='ab_summary.json of the same-boot A/B, to combine into C1 vs F1')
    ap.add_argument('--output', help='write the full summary as JSON')
    a = ap.parse_args()
    out = analyse(Path(a.experiment_dir), read_json(a.ab) if a.ab else None)
    print(f'{"session":7} {"boot":8} {"uptime":>7}  per trace: CPU us/req, throughput req/s, refaults/req')
    for s in out['sessions']:
        if s['errors']:
            print(f'{s["name"]:7} FAILED {s["errors"]}')
            continue
        cells = []
        for t in out['traces']:
            p = next((p for p in t['sessions'] if p['session'] == s['name']), None)
            if p:
                cells.append(f'{t["trace"]} {p["cpu_us_req"]:.3f} {p["rate"]:.0f} {p["refault_req"]:.3f}')
        print(f'{s["name"]:7} {s["boot_id"][:8]} {s["uptime_s"]:>6.0f}s  '+' | '.join(cells))
    print()
    print(f'{"trace":8} {"refault/req":>11} {"cpu f1":>8} {"cpu c1":>8} {"d us/req":>9} {"d cpu%":>7} '
          f'{"d sys%":>7} {"ns/refault":>10} {"sessions":>10} {"spread f1/c1 %":>14} {"d rate%":>8}')
    for t in out['traces']:
        if 'mean' not in t:
            print(f'{t["trace"]:8} (one kernel only so far)')
            continue
        m, d = t['mean'], t['delta_pct']
        sp = t['cpu_session_spread_pct']
        print(f'{t["trace"]:8} {m["c1"]["refault_req"]:>11.3f} {m["f1"]["cpu_us_req"]:>8.3f} {m["c1"]["cpu_us_req"]:>8.3f} '
              f'{t["cpu_delta_us_req"]:>+9.3f} {d["cpu_us_req"]:>+7.2f} {d["sys_us_req"]:>+7.2f} '
              f'{t["cpu_delta_ns_per_refault"]:>+10.1f} {"separated" if t["cpu_sessions_separated"] else "overlap":>10} '
              f'{sp["f1"]:>6.2f}/{sp["c1"]:<6.2f} {d["rate"]:>+8.2f}')
    print('d = c1 minus f1, means of session means; "overlap" = the two kernels\' session means overlap, '
          'so the difference is within boot-to-boot drift.')
    for t in out['traces']:
        for p in t['profile']:
            print(f'profile {t["trace"]} {p["session"]}: {p["samples"]} samples, workingset_shadow_info '
                  f'children {p["children_pct"]:.3f}% (self {p["self_pct"]:.3f}%) = {p["decode_us_req"]:.3f} us/req'
                  + (f', {p["decode_ns_per_refault"]:.1f} ns/refault' if p['decode_ns_per_refault'] else '')
                  + ('' if p['symbol_found'] else ' [symbol had no samples]'))
    for t in out['traces']:
        if 'ab_delta_us_req' in t:
            parts = [f'A/B {t["ab_delta_us_req"]:+.3f}']
            if 'net_cross_boot_us_req' in t:
                parts.append(f'with cross-boot decode {t["net_cross_boot_us_req"]:+.3f} us/req '
                             f'({t["net_cross_boot_pct"]:+.2f}%)')
            if 'net_profile_us_req' in t:
                parts.append(f'with profiled decode {t["net_profile_us_req"]:+.3f} us/req ({t["net_profile_pct"]:+.2f}%)')
            print(f'C1 vs F1 {t["trace"]}: '+'; '.join(parts))
    for e in out['errors']:
        print('ERROR', e)
    if a.output:
        Path(a.output).write_text(json.dumps(out, indent=2)+'\n')
    sys.exit(1 if out['errors'] else 0)


if __name__ == '__main__':
    main()
