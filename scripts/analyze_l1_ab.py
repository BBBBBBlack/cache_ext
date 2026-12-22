#!/usr/bin/env python3
"""Analyse an L1 A/B run (scripts/run_l1_ab.sh): plan OPTION_A_L1_STRUCTURE_FIRST.en.md §7.5, §7.6.
Read-only.

Arms: base (native reclaim), fifo_node / fifo_lruvec (one FIFO object, cache_ext.backend 0 / 1),
s3fifo_node / s3fifo_lruvec (one S3FIFO object with the L1 accessor port, backend 0 / 1) and
s3fifo_c1_node (the same build without the port, backend 0: the accessor control). On the -l1s1
kernel (scripts/L1_SHORTFALL_PROPOSAL.en.md) also s3fifo_lruvec_cap / s3fifo_lruvec_retry (the
same S3FIFO object, backend 1, vmscan.cache_ext_shortfall_mode 1 / 2) and s3fifo_lruvec_cap_idorder
(the build without the list-order call, mode 1) and fifo_lruvec_cap (FIFO, backend 1, mode 1); every
other arm runs in mode 0. On the -l1s1nf kernel (scripts/L1_NODE_FREE_PROPOSAL.en.md: no node
backend, no mode 0; the verify record has variant L1S1NF and no backend field) the arms are base,
fifo_lruvec, s3fifo_lruvec and s3fifo_lruvec_cap_idorder in mode 1 and s3fifo_lruvec_retry in mode 2;
s3fifo_lruvec there sets the list order, as s3fifo_lruvec_cap does on -l1s1.

Every arm is validated first:
  - loader hash matches inputs.sha256 for its build variant; one success result with the replay
    settings expected, no errors or OOMs, no node-allocation failure; settle.json complete for the
    run's delay;
  - policy log: FIFO's final [FIFO stats] line; S3FIFO's native-shadow ghost line, final accounting
    with zero failure counters and the final [S3FIFO shadow] line (analyze_c1_shadow_ab.check_log);
    with an l1s1nf build also cb_meta_missing 0 on every accounting line;
  - kernel: the arm's verify record shows the backend wanted; its kernel log lines show exactly one
    attach with that backend ('Calling init (backend N)'), one register and one unregister (policy
    arms) or none (base), a drain line on the lruvec backend only, and no warning, BUG, lockdep,
    list-corruption or OOM line; on the lruvec backend node_api_calls stays 0. An attach logged
    more than 1 s after the worker release (printk time vs settle.json) is reported as a problem;
  - shortfall mode: the verify record shows the arm's mode (0 when the kernel has none); no
    retry_calls outside mode 2; forced_first_scanned only with a list order (mode 1 or 2 and the
    order build), and when such an arm forced folios, some came from the first list;
  - request count and cgroup size are equal across all arms of a trace.

Per arm: throughput, CPU per request (cgroup cpu.stat), extra CPU over the base mean, device reads
(253:1, the miss proxy), refaults, evictions = pgsteal + reclaimed_pages + forced_pages (pgsteal is
native reclaim; reclaimed_pages the policy's; forced_pages the L1 fallback's, plan §3.8.1, counted
in neither) with the native and forced shares, and for S3FIFO the shadow_hit share
shadow_hit / (shadow_hit + shadow_far) (plan §12.3).
Comparisons (b against a; means of runs; exact two-sided Mann-Whitney on per-run values, a verdict
only when p < 0.05): fifo_lruvec vs fifo_node, s3fifo_lruvec vs s3fifo_node, s3fifo_node vs
s3fifo_c1_node (control), the shortfall arms vs s3fifo_lruvec and vs s3fifo_node,
s3fifo_lruvec_cap vs s3fifo_lruvec_cap_idorder, every policy arm vs base. Refaults and device reads
are tested the same way as rate and CPU.
Verdicts:
  - §7.6 structure (pass test): FIFO's lruvec arm has lower extra CPU than its node arm on every
    trace (same base, so the CPU-per-request means decide); traces where the CPU test is not
    resolved are listed;
  - §7.6 prxy_0 (pass test): neither lruvec arm is behind its node arm in throughput;
  - §7.5 equivalence: FIFO node vs lruvec device reads and refaults within 1% on hm_0, web_0, src2_1;
  - reported only: S3FIFO's extra-CPU cut from node to lruvec (the 44-58% bar on the target traces
    prn_0, proj_3, src2_0, web_0), with the shadow_hit share, device reads and refaults; the accessor
    control; forced_pages shares;
  - reported only: the shortfall modes against mode 0 (L1_SHORTFALL_PROPOSAL §7): mode 2 is
    'adopt' when it has resolved fewer refaults and device reads than s3fifo_lruvec on src2_0 and
    prxy_0 and resolved higher CPU per request on no trace; mode 1 likewise on refaults and CPU;
  - reported only: FIFO in mode 1 against mode 0 (fifo_lruvec_cap vs fifo_lruvec,
    L1_NODE_FREE_PROPOSAL §8): device reads and refaults within 1% on hm_0, web_0, src2_1, with the
    forced pages;
  - on -l1s1nf the §7.5/§7.6 tests and the mode-0 verdict don't apply (overall 'not applicable');
    reported instead: mode 2 vs mode 1 (s3fifo_lruvec_retry vs s3fifo_lruvec) and the policy
    order vs the id order (s3fifo_lruvec vs s3fifo_lruvec_cap_idorder).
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
import analyze_settle_ab as settle  # noqa: E402
import l1_checks as lc  # noqa: E402

DEV = sab.DEV
# arm: (harness policy name, build variant, cache_ext.backend)
ARMS = {'base': ('fifo', 'fifo', 0),
        'fifo_node': ('fifo', 'fifo', 0), 'fifo_lruvec': ('fifo', 'fifo', 1),
        's3fifo_node': ('s3fifo', 's3fifo_shadow_l1', 0), 's3fifo_lruvec': ('s3fifo', 's3fifo_shadow_l1', 1),
        's3fifo_c1_node': ('s3fifo', 's3fifo_shadow_c1', 0),
        's3fifo_lruvec_cap': ('s3fifo', 's3fifo_shadow_l1', 1),
        's3fifo_lruvec_retry': ('s3fifo', 's3fifo_shadow_l1', 1),
        's3fifo_lruvec_cap_idorder': ('s3fifo', 's3fifo_shadow_l1_idorder', 1),
        'fifo_lruvec_cap': ('fifo', 'fifo', 1)}
# vmscan.cache_ext_shortfall_mode per arm (-l1s1 kernel; the -l1 verify record has none: 0).
ARM_MODE = {a: 0 for a in ARMS}
ARM_MODE.update(s3fifo_lruvec_cap=1, s3fifo_lruvec_retry=2, s3fifo_lruvec_cap_idorder=1,
                fifo_lruvec_cap=1)
# Arms whose S3FIFO build sets the forced-walk list order (first list: small).
ORDER_ARMS = ('s3fifo_lruvec_cap', 's3fifo_lruvec_retry')
# -l1s1nf (verify variant L1S1NF): the arms that exist there, their modes, and the order arms.
NF_VARIANT = 'L1S1NF'
ARM_MODE_NF = dict(base=1, fifo_lruvec=1, s3fifo_lruvec=1, s3fifo_lruvec_retry=2,
                   s3fifo_lruvec_cap_idorder=1)
ORDER_ARMS_NF = ('s3fifo_lruvec', 's3fifo_lruvec_retry')
ARM_RE = re.compile(r'^\d\d_(%s)$' % '|'.join(ARMS))
LOADER_RE = re.compile(r'/(fifo|s3fifo_shadow_l1_idorder|s3fifo_shadow_l1|s3fifo_shadow_c1)'
                       r'/policies/cache_ext_(?:fifo|s3fifo)\.out$')
INIT_LINE = re.compile(r'cache_ext: Calling init \(backend (\d+)\)')
REGISTER = 'cache_ext: Registering struct ops'
STAMP = re.compile(r'^\[\s*(\d+\.\d+)\]')
# printk time and CLOCK_MONOTONIC (settle.json) can drift apart slightly over a long uptime.
ATTACH_SLACK_S = 1.0
UNREGISTER = 'cache_ext: Unregistering struct ops'
# (a, b): b is reported against a.
PAIRS = [('fifo_node', 'fifo_lruvec'), ('s3fifo_node', 's3fifo_lruvec'), ('s3fifo_c1_node', 's3fifo_node'),
         ('s3fifo_lruvec', 's3fifo_lruvec_cap'), ('s3fifo_lruvec', 's3fifo_lruvec_retry'),
         ('s3fifo_node', 's3fifo_lruvec_cap'), ('s3fifo_node', 's3fifo_lruvec_retry'),
         ('s3fifo_lruvec_cap', 's3fifo_lruvec_retry'), ('s3fifo_lruvec_cap_idorder', 's3fifo_lruvec_cap'),
         ('fifo_lruvec', 'fifo_lruvec_cap')]
# On -l1s1nf, where s3fifo_lruvec is mode 1 with the order: mode 2 vs 1, order vs id order.
PAIRS_NF = [('s3fifo_lruvec', 's3fifo_lruvec_retry'), ('s3fifo_lruvec_cap_idorder', 's3fifo_lruvec')]
# Shortfall adoption (L1_SHORTFALL_PROPOSAL §7): traces with the S3FIFO lruvec refault penalty.
SHORTFALL_TRACES = ('src2_0', 'prxy_0')
EQUIV_TRACES = ('hm_0', 'web_0', 'src2_1')
EQUIV_PCT = 1.0
NO_REGRESSION_TRACE = 'prxy_0'
TARGET_TRACES = ('prn_0', 'proj_3', 'src2_0', 'web_0')
BAR_PCT = (44.0, 58.0)
GLOBAL_RECLAIM_SHARE = settle.GLOBAL_RECLAIM_SHARE


def kv_fields(line):
    """key=integer pairs separated by whitespace; 'returned/requested=100.00%' is not one."""
    return {k: int(v) for k, v in re.findall(r'(?:^|\s)(\w+)=(-?\d+)(?=\s|$)', line)}


def loader_hashes(run):
    """{build variant: loader sha256} from the run's inputs.sha256."""
    out = {}
    for line in (run / 'inputs.sha256').read_text().splitlines():
        h, path = line.split(None, 1)
        m = LOADER_RE.search(path)
        if m:
            out[m[1]] = h
    if 'fifo' not in out:
        raise RuntimeError('inputs.sha256 lacks the FIFO loader hash')
    return out


def fifo_log(text):
    stats = [kv_fields(l) for l in text.splitlines() if l.startswith('[FIFO stats]')]
    if not stats or 'evict_calls' not in stats[-1]:
        raise RuntimeError('missing final [FIFO stats] line')
    f = stats[-1]
    return dict(fifo_evict_calls=f['evict_calls'], fifo_requested=f['requested'], fifo_returned=f['returned'])


def meta_missing(text):
    """l1s1nf S3FIFO builds: list callbacks whose metadata kfunc failed (0 expected, proposal §6).
    None for older builds, whose accounting lines lack the field."""
    vals = [kv_fields(l).get('cb_meta_missing') for l in text.splitlines()
            if l.startswith('[S3FIFO accounting]')]
    vals = [v for v in vals if v is not None]
    if any(vals):
        raise RuntimeError(f'accounting failure: cb_meta_missing {max(vals)}')
    return 0 if vals else None


def check_kernel_log(lines, arm):
    """Raise unless the arm's kernel log lines show the attach expected and nothing bad."""
    bad = lc.bad_lines(lines)
    if bad:
        raise RuntimeError('kernel log: ' + bad[0].strip())
    inits = [int(m[1]) for m in map(INIT_LINE.search, lines) if m]
    reg = sum(REGISTER in l for l in lines)
    unreg = sum(UNREGISTER in l for l in lines)
    drains = lc.drain_lines(lines)
    backend = ARMS[arm][2]
    if arm == 'base':
        if inits or reg:
            raise RuntimeError('kernel log: a policy attached during the base arm')
        return dict(drain_moved=None, register_s=None)
    if inits != [backend] or reg != 1 or unreg != 1:
        raise RuntimeError(f'kernel log: expected one attach with backend {backend}, found inits {inits}, '
                           f'{reg} register and {unreg} unregister lines')
    if backend == 1 and not drains:
        raise RuntimeError('kernel log: no drain line after a lruvec-backend detach')
    if backend == 0 and drains:
        raise RuntimeError('kernel log: drain line after a node-backend detach')
    if any(d['tagged_left'] for d in drains):
        raise RuntimeError('kernel log: drain left tagged words on the native lists')
    stamp = next((STAMP.match(l) for l in lines if REGISTER in l), None)
    return dict(drain_moved=sum(d['moved'] for d in drains) if drains else None,
                register_s=float(stamp[1]) if stamp else None)


def share(part, whole):
    return part / whole if whole else None


def arm_metrics(arm_dir, arm, hashes, delay):
    policy, variant, backend = ARMS[arm]
    entries = json.loads((arm_dir / 'results.json').read_text())
    if len(entries) != 1:
        raise RuntimeError('expected one result entry')
    c, r = entries[0]['config'], entries[0]['results']
    w = r['resource_window']
    runs = list((arm_dir / ('baseline' if arm == 'base' else f'direct_{policy}')).glob('*/run.json'))
    if len(runs) != 1:
        raise RuntimeError('expected one artifact directory')
    art = runs[0].parent
    if arm == 'base':
        if c.get('policy_mode') != 'baseline':
            raise RuntimeError('base arm is not a baseline run')
    elif variant not in hashes or c.get('policy_sha256') != hashes[variant]:
        raise RuntimeError(f'loader hash differs from inputs.sha256 ({variant})')
    ce = w['cache_ext_reclaim_stat']['delta']
    if (c['workers'] != 1 or c['cpus'] != 1 or c['perf_mode'] != 'none' or
            c['replay_dispatch'] != 'async-single' or r['max_outstanding_requests'] != 64 or w['errors'] or
            any(w['memory_events']['delta'].get(k, 0) for k in ('oom', 'oom_kill')) or
            ce.get('node_alloc_fail_folios', 0) or
            json.loads(runs[0].read_text())['status'] != 'success'):
        raise RuntimeError('arm validation failed')
    if backend == 1 and ce.get('node_api_calls', 0):
        raise RuntimeError(f"node API called {ce['node_api_calls']} times on the lruvec backend")
    s = json.loads((art / 'settle.json').read_text())
    if s.get('status') != 'complete' or s.get('errors') or s.get('target_s') != delay:
        raise RuntimeError(f"settle record not complete for a {delay} s target: status {s.get('status')}, "
                           f"target {s.get('target_s')}, errors {s.get('errors')}")
    tdir = arm_dir.parent
    k = json.loads((tdir / f'{arm_dir.name}.kernel.before.json').read_text())
    nf = k.get('variant') == NF_VARIANT
    if nf:
        # No backend switch: every policy arm is on the lruvec lists (backend 1 implied).
        if arm not in ARM_MODE_NF:
            raise RuntimeError(f'arm {arm} does not exist on the -l1s1nf kernel')
        if 'backend' in k:
            raise RuntimeError('the -l1s1nf verify record has a backend field')
        mode, order_arms = ARM_MODE_NF[arm], ORDER_ARMS_NF
    else:
        if k.get('backend') != backend:
            raise RuntimeError(f"cache_ext.backend was {k.get('backend')} before the arm, not {backend}")
        mode, order_arms = ARM_MODE[arm], ORDER_ARMS
    if k.get('shortfall_mode', 0) != mode:
        raise RuntimeError(f"cache_ext_shortfall_mode was {k.get('shortfall_mode', 0)} before the arm, not {mode}")
    if mode != 2 and ce.get('retry_calls', 0):
        raise RuntimeError(f"{ce['retry_calls']} second policy calls outside shortfall mode 2")
    first = ce.get('forced_first_scanned', 0)
    if arm not in order_arms and first:
        raise RuntimeError(f'forced_first_scanned {first} without a list order (mode {mode})')
    if arm in order_arms and ce.get('forced_scanned', 0) and not first:
        raise RuntimeError('the capped forced walk ran but took nothing from the first list: '
                           'no list order set at init')
    row = check_kernel_log((tdir / f'{arm_dir.name}.kmsg.txt').read_text(errors='replace').splitlines(), arm)
    if arm != 'base':
        text = (art / 'policy.log').read_text(errors='replace')
        row.update(fifo_log(text) if policy == 'fifo' else sab.check_log(text, 'shadow'))
        if policy != 'fifo':
            row['cb_meta_missing'] = meta_missing(text)
    m, cpu = w['memory_stat_delta'], w['cpu_stat']['delta']
    io = w['io_stat'].get(DEV, {}).get('delta', {})
    req = r['requests']
    pgsteal, policy_pages, forced = m['pgsteal'], ce.get('reclaimed_pages', 0), ce.get('forced_pages', 0)
    evictions = pgsteal + policy_pages + forced
    row.update(name=arm_dir.name, arm=arm, backend=backend, requests=req, cgroup_size=c['cgroup_size'],
               rate=r['request_rate'], elapsed=r['elapsed_seconds'], cpu_us_req=cpu['usage_usec'] / req,
               sys_us_req=cpu['system_usec'] / req, dev_read_gib=io.get('rbytes', 0) / 2**30,
               refault=m['workingset_refault_file'], pgsteal=pgsteal, reclaimed_pages=policy_pages,
               forced_scanned=ce.get('forced_scanned', 0), forced_pages=forced, evictions=evictions,
               native_share=share(pgsteal, evictions), forced_share=share(forced, evictions),
               forced_first_scanned=ce.get('forced_first_scanned', 0), retry_calls=ce.get('retry_calls', 0),
               retry_requested=ce.get('retry_requested', 0), retry_pages=ce.get('retry_pages', 0),
               shortfall_mode=mode, kernel_variant=k.get('variant'),
               policy_calls=ce.get('calls', 0), short_return_calls=ce.get('short_return_calls', 0),
               zero_return_calls=ce.get('zero_return_calls', 0), fallback_calls=ce.get('fallback_calls', 0),
               node_api_calls=ce.get('node_api_calls', 0),
               psi_full=w['memory_psi']['full']['stall_fraction'], achieved_delay_s=s.get('achieved_s'),
               steal=settle.reclaim_steal(art))
    if 'shadow_hit' in row:
        row['shadow_hit_share'] = share(row['shadow_hit'], row['shadow_hit'] + row['shadow_far'])
    # Seconds from the kernel's attach line to the worker release (negative: attached too late).
    released = s.get('released_monotonic_ns')
    row['attach_lead_s'] = (None if row['register_s'] is None or released is None
                            else released / 1e9 - row['register_s'])
    return row


def mean_of(rows, key):
    vals = [r.get(key) for r in rows]
    vals = [v for v in vals if v is not None]
    return st.mean(vals) if vals else None


def group_summary(rows, base_cpu):
    g = dict(runs=[r['name'] for r in rows], run_rates=[r['rate'] for r in rows],
             run_cpu_us_req=[r['cpu_us_req'] for r in rows], run_refault=[r['refault'] for r in rows],
             run_dev_read_gib=[r['dev_read_gib'] for r in rows])
    for key in ('rate', 'cpu_us_req', 'sys_us_req', 'dev_read_gib', 'refault', 'evictions', 'pgsteal',
                'reclaimed_pages', 'forced_scanned', 'forced_pages', 'native_share', 'forced_share',
                'forced_first_scanned', 'retry_calls', 'retry_requested', 'retry_pages',
                'policy_calls', 'short_return_calls', 'fallback_calls', 'psi_full', 'shadow_hit', 'shadow_far',
                'shadow_foreign', 'shadow_hit_share', 'drain_moved', 'achieved_delay_s'):
        g[key] = mean_of(rows, key)
    g['extra_cpu_us_req'] = None if base_cpu is None else g['cpu_us_req'] - base_cpu
    g['cv_rate_pct'] = 100 * st.pstdev(g['run_rates']) / g['rate'] if g['rate'] else None
    return g


def rel_pct(a, b):
    """b against a in percent; 0 when both are 0, None when only a is."""
    if a is None or b is None:
        return None
    if a == 0:
        return 0.0 if b == 0 else None
    return 100 * (b / a - 1)


def test(b_values, a_values, higher, lower):
    u, p = bab.mann_whitney_p(b_values, a_values)
    n = len(b_values) * len(a_values)
    return dict(u=u, pairs=n, p=p, verdict='not resolved' if p >= 0.05 else (higher if u > n / 2 else lower))


def compare(ga, gb):
    """b against a."""
    out = dict(rate_pct=rel_pct(ga['rate'], gb['rate']),
               rate_test=test(gb['run_rates'], ga['run_rates'], 'ahead', 'behind'),
               cpu_us_req=gb['cpu_us_req'] - ga['cpu_us_req'],
               cpu_pct=rel_pct(ga['cpu_us_req'], gb['cpu_us_req']),
               cpu_test=test(gb['run_cpu_us_req'], ga['run_cpu_us_req'], 'higher', 'lower'),
               dev_read_pct=rel_pct(ga['dev_read_gib'], gb['dev_read_gib']),
               refault_pct=rel_pct(ga['refault'], gb['refault']),
               refault_test=test(gb['run_refault'], ga['run_refault'], 'higher', 'lower'),
               dev_read_test=test(gb['run_dev_read_gib'], ga['run_dev_read_gib'], 'higher', 'lower'),
               forced_pages=dict(a=ga['forced_pages'], b=gb['forced_pages']),
               extra_cpu_us_req=dict(a=ga['extra_cpu_us_req'], b=gb['extra_cpu_us_req']),
               extra_cpu_cut_pct=None)
    ea, eb = ga['extra_cpu_us_req'], gb['extra_cpu_us_req']
    if ea is not None and eb is not None and ea > 0:
        out['extra_cpu_cut_pct'] = 100 * (1 - eb / ea)
    if ga.get('shadow_hit_share') is not None and gb.get('shadow_hit_share') is not None:
        out['shadow_hit_share'] = dict(a=ga['shadow_hit_share'], b=gb['shadow_hit_share'],
                                       diff=gb['shadow_hit_share'] - ga['shadow_hit_share'])
    return out


def global_reclaim(rows):
    """Notes showing the cgroup limit did not bind (see analyze_settle_ab.py)."""
    notes = []
    for r in rows:
        steal = r.get('steal')
        total = steal['kswapd'] + steal['direct'] if steal else 0
        if r['arm'] == 'base' and total and steal['kswapd'] > GLOBAL_RECLAIM_SHARE * total:
            notes.append(f"{r['name']} kswapd did {steal['kswapd'] / total:.0%} of reclaim")
        lookups = sum(r.get(k) or 0 for k in ('shadow_hit', 'shadow_far', 'shadow_foreign'))
        foreign = r.get('shadow_foreign') or 0
        if lookups and foreign > GLOBAL_RECLAIM_SHARE * lookups:
            notes.append(f"{r['name']} {foreign / lookups:.0%} of shadow entries foreign")
    return notes


def analyse_trace(tdir, hashes, delay):
    rows, errors = [], []
    for p in sorted(x for x in tdir.iterdir() if x.is_dir()):
        m = ARM_RE.fullmatch(p.name)
        if not m:
            continue
        try:
            rows.append(arm_metrics(p, m[1], hashes, delay))
        except (RuntimeError, OSError, KeyError, ValueError, TypeError, ZeroDivisionError) as e:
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
    late = [f"{r['name']} ({r['attach_lead_s']:+.2f} s)" for r in rows
            if r.get('attach_lead_s') is not None and r['attach_lead_s'] < -ATTACH_SLACK_S]
    if late:
        out['problems'].append('policy attach logged after the replay was released: ' + ', '.join(late))
    by = {a: [r for r in rows if r['arm'] == a] for a in ARMS}
    by = {a: rs for a, rs in by.items() if rs}
    base_cpu = mean_of(by['base'], 'cpu_us_req') if 'base' in by else None
    groups = {a: group_summary(rs, base_cpu) for a, rs in by.items()}
    comps = {}
    nf = any(r.get('kernel_variant') == NF_VARIANT for r in rows)
    for a, b in (PAIRS_NF if nf else PAIRS):
        if a in groups and b in groups:
            comps[f'{b}_vs_{a}'] = compare(groups[a], groups[b])
    if 'base' in groups:
        for a in groups:
            if a != 'base':
                comps[f'{a}_vs_base'] = compare(groups['base'], groups[a])
    out.update(groups=groups, comparisons=comps)
    return out


def verdicts(res):
    done = {r['trace']: r['comparisons'] for r in res if r.get('comparisons')}

    def pick(name):
        return {t: c[name] for t, c in done.items() if name in c}
    if any(a.get('kernel_variant') == NF_VARIANT for r in res for a in r.get('arms', [])):
        return dict(overall='not applicable', l1s1nf=l1s1nf_verdict(pick))
    fifo = pick('fifo_lruvec_vs_fifo_node')
    structure = dict(
        rule='FIFO lruvec extra CPU below FIFO node extra CPU on every trace',
        traces={t: dict(cpu_us_req=c['cpu_us_req'], cpu_pct=c['cpu_pct'], extra_cpu_us_req=c['extra_cpu_us_req'],
                        cpu_test=c['cpu_test']['verdict'], p=c['cpu_test']['p']) for t, c in fifo.items()},
        failed=[t for t, c in fifo.items() if c['cpu_us_req'] >= 0],
        unresolved=[t for t, c in fifo.items() if c['cpu_test']['verdict'] == 'not resolved'])
    structure['verdict'] = 'not run' if not fifo else 'fail' if structure['failed'] else 'pass'
    prxy = dict(rule=f'on {NO_REGRESSION_TRACE}, no lruvec arm behind its node arm in throughput', checks={})
    for name in ('fifo_lruvec_vs_fifo_node', 's3fifo_lruvec_vs_s3fifo_node'):
        c = done.get(NO_REGRESSION_TRACE, {}).get(name)
        if c:
            prxy['checks'][name] = dict(rate_pct=c['rate_pct'], test=c['rate_test']['verdict'], p=c['rate_test']['p'])
    prxy['verdict'] = ('not run' if not prxy['checks'] else
                       'fail' if any(x['test'] == 'behind' for x in prxy['checks'].values()) else 'pass')
    eq = dict(rule=f'FIFO node vs lruvec device reads and refaults within {EQUIV_PCT:g}% on '
                   + ', '.join(EQUIV_TRACES), traces={})
    for t in EQUIV_TRACES:
        c = fifo.get(t)
        if c:
            ok = all(v is not None and abs(v) <= EQUIV_PCT for v in (c['dev_read_pct'], c['refault_pct']))
            eq['traces'][t] = dict(dev_read_pct=c['dev_read_pct'], refault_pct=c['refault_pct'], within=ok)
    eq['missing'] = [t for t in EQUIV_TRACES if t not in eq['traces']]
    eq['verdict'] = ('not run' if not eq['traces'] else
                     'fail' if not all(x['within'] for x in eq['traces'].values()) else
                     'pass' if not eq['missing'] else 'incomplete')
    s3 = {}
    for t, c in pick('s3fifo_lruvec_vs_s3fifo_node').items():
        cut = c['extra_cpu_cut_pct']
        s3[t] = dict(target=t in TARGET_TRACES, extra_cpu_us_req=c['extra_cpu_us_req'], cut_pct=cut,
                     meets=None if cut is None else [cut >= b for b in BAR_PCT], cpu_test=c['cpu_test']['verdict'],
                     rate_pct=c['rate_pct'], rate_test=c['rate_test']['verdict'], dev_read_pct=c['dev_read_pct'],
                     refault_pct=c['refault_pct'], shadow_hit_share=c.get('shadow_hit_share'))
    control = {t: dict(cpu_us_req=c['cpu_us_req'], cpu_pct=c['cpu_pct'], cpu_test=c['cpu_test']['verdict'],
                       p=c['cpu_test']['p'], rate_pct=c['rate_pct'], rate_test=c['rate_test']['verdict'])
               for t, c in pick('s3fifo_node_vs_s3fifo_c1_node').items()}
    tests = (structure['verdict'], prxy['verdict'])
    overall = 'pass' if tests == ('pass', 'pass') else 'fail' if 'fail' in tests else 'incomplete'
    return dict(overall=overall, structure=structure, prxy_0=prxy, equivalence=eq,
                s3fifo_reported=dict(bar_pct=list(BAR_PCT), target_traces=list(TARGET_TRACES), traces=s3),
                accessor_control=control, shortfall=shortfall_verdict(pick), fifo_cap=fifo_cap_verdict(pick))


def fifo_cap_verdict(pick):
    """Reported only: FIFO in mode 1 against mode 0 (scripts/L1_NODE_FREE_PROPOSAL.en.md §8)."""
    out = dict(rule=f'fifo_lruvec_cap vs fifo_lruvec: device reads and refaults within {EQUIV_PCT:g}% on '
                    + ', '.join(EQUIV_TRACES) + ', forced pages reported', traces={})
    for t, c in pick('fifo_lruvec_cap_vs_fifo_lruvec').items():
        ok = all(v is not None and abs(v) <= EQUIV_PCT for v in (c['dev_read_pct'], c['refault_pct']))
        out['traces'][t] = dict(dev_read_pct=c['dev_read_pct'], refault_pct=c['refault_pct'],
                                refault_test=c['refault_test']['verdict'],
                                dev_read_test=c['dev_read_test']['verdict'], cpu_pct=c['cpu_pct'],
                                cpu_test=c['cpu_test']['verdict'], forced_pages=c['forced_pages'], within=ok)
    missing = [t for t in EQUIV_TRACES if t not in out['traces']]
    out['verdict'] = ('not run' if not out['traces'] else
                      'differs' if not all(x['within'] for x in out['traces'].values()) else
                      'equal' if not missing else 'incomplete')
    return out


def l1s1nf_verdict(pick):
    """Reported only, on -l1s1nf: mode 2 vs mode 1 and the policy order vs the id order (both mode 1)."""
    def rows(name):
        return {t: dict(refault_pct=c['refault_pct'], refault_test=c['refault_test']['verdict'],
                        dev_read_pct=c['dev_read_pct'], dev_read_test=c['dev_read_test']['verdict'],
                        cpu_pct=c['cpu_pct'], cpu_test=c['cpu_test']['verdict'], rate_pct=c['rate_pct'],
                        rate_test=c['rate_test']['verdict'], forced_pages=c['forced_pages'])
                for t, c in pick(name).items()}
    return dict(mode2_vs_mode1=rows('s3fifo_lruvec_retry_vs_s3fifo_lruvec'),
                order_vs_idorder=rows('s3fifo_lruvec_vs_s3fifo_lruvec_cap_idorder'))


def shortfall_verdict(pick):
    """Reported only: the shortfall modes against mode 0 (scripts/L1_SHORTFALL_PROPOSAL.en.md §7)."""
    out = dict(rule='against s3fifo_lruvec (mode 0): mode 2 adopt = resolved lower refaults and device '
                    'reads on ' + ', '.join(SHORTFALL_TRACES) + ' and resolved higher CPU/req on no trace; '
                    'mode 1 adopt = the same on refaults and CPU/req', traces={})
    for arm in ('s3fifo_lruvec_cap', 's3fifo_lruvec_retry'):
        for t, c in pick(f'{arm}_vs_s3fifo_lruvec').items():
            out['traces'].setdefault(t, {})[arm] = dict(
                refault_pct=c['refault_pct'], refault_test=c['refault_test']['verdict'],
                dev_read_pct=c['dev_read_pct'], dev_read_test=c['dev_read_test']['verdict'],
                cpu_pct=c['cpu_pct'], cpu_test=c['cpu_test']['verdict'], rate_pct=c['rate_pct'],
                rate_test=c['rate_test']['verdict'], forced_pages=c['forced_pages'])
    order = {t: dict(refault_pct=c['refault_pct'], refault_test=c['refault_test']['verdict'],
                     cpu_test=c['cpu_test']['verdict'], forced_pages=c['forced_pages'])
             for t, c in pick('s3fifo_lruvec_cap_vs_s3fifo_lruvec_cap_idorder').items()}
    if order:
        out['order_vs_idorder'] = order

    def adopt(arm, keys):
        rows = {t: v[arm] for t, v in out['traces'].items() if arm in v}
        if not rows:
            return 'not run'
        if any(t not in rows for t in SHORTFALL_TRACES):
            return 'incomplete'
        if any(x['cpu_test'] == 'higher' for x in rows.values()):
            return 'not adopted'
        lower = all(rows[t][k] == 'lower' for t in SHORTFALL_TRACES for k in keys)
        return 'adopt' if lower else 'not adopted'
    out['mode2'] = adopt('s3fifo_lruvec_retry', ('refault_test', 'dev_read_test'))
    out['mode1'] = adopt('s3fifo_lruvec_cap', ('refault_test',))
    return out


def fmt(x, spec):
    return 'n/a' if x is None else format(x, spec)


def report(res, v, settings=None, cgroups=None):
    if settings:
        print('settings: ' + ' '.join(f'{k}={x}' for k, x in settings.items()))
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
        w = max(15, *(len(a) for a in r['groups']))
        print(f"  {'arm':{w}} {'runs':>4} {'rate':>9} {'cv%':>5} {'CPU/req':>8} {'extra':>7} {'dev GiB':>8} "
              f"{'refaults':>10} {'forced%':>7} {'native%':>7} {'hit share':>9}")
        for a, g in r['groups'].items():
            pct = (lambda x: fmt(None if x is None else 100 * x, '7.2f'))
            print(f"  {a:{w}} {len(g['runs']):>4} {g['rate']:9.0f} {fmt(g['cv_rate_pct'], '5.1f')} "
                  f"{g['cpu_us_req']:8.3f} {fmt(g['extra_cpu_us_req'], '7.3f')} {g['dev_read_gib']:8.3f} "
                  f"{g['refault']:10.0f} {pct(g['forced_share'])} {pct(g['native_share'])} "
                  f"{fmt(None if g['shadow_hit_share'] is None else 100 * g['shadow_hit_share'], '9.2f')}")
        for name, c in r['comparisons'].items():
            rt, ct = c['rate_test'], c['cpu_test']
            cut = f"; extra-CPU cut {c['extra_cpu_cut_pct']:+.1f}%" if c['extra_cpu_cut_pct'] is not None else ''
            hit = c.get('shadow_hit_share')
            hit = f"; hit share {100 * hit['diff']:+.2f} pt" if hit else ''
            print(f"  -- {name}: rate {fmt(c['rate_pct'], '+.2f')}% ({rt['verdict']}, p {rt['p']:.3f}); "
                  f"CPU/req {c['cpu_us_req']:+.3f} us {fmt(c['cpu_pct'], '+.2f')}% ({ct['verdict']}, p {ct['p']:.3f})"
                  f"{cut}; dev reads {fmt(c['dev_read_pct'], '+.2f')}%; refaults {fmt(c['refault_pct'], '+.2f')}%{hit}")
    print('== verdicts')
    if 'l1s1nf' in v:
        for what, rows in v['l1s1nf'].items():
            for t, x in rows.items():
                fp = x['forced_pages']
                print(f"  l1s1nf {t} {what}: refaults {fmt(x['refault_pct'], '+.2f')}% {x['refault_test']}; "
                      f"dev reads {fmt(x['dev_read_pct'], '+.2f')}% {x['dev_read_test']}; CPU/req "
                      f"{fmt(x['cpu_pct'], '+.2f')}% {x['cpu_test']}; forced {fmt(fp['a'], '.0f')} -> {fmt(fp['b'], '.0f')}")
        print(f"  overall: {v['overall']} (-l1s1nf: no node arms, no mode 0; reported comparisons only)")
        failed = [r['trace'] for r in res if r['errors'] or not r.get('comparisons')]
        if failed:
            print(f"== traces with errors or no comparison: {', '.join(failed)}")
        return
    s = v['structure']
    print(f"  structure (§7.6 pass test): {s['verdict']}; {s['rule']}"
          + (f"; higher on {', '.join(s['failed'])}" if s['failed'] else '')
          + (f"; CPU test not resolved on {', '.join(s['unresolved'])}" if s['unresolved'] else ''))
    p = v['prxy_0']
    print(f"  prxy_0 (§7.6 pass test): {p['verdict']}; "
          + '; '.join(f"{k} rate {fmt(x['rate_pct'], '+.2f')}% {x['test']}" for k, x in p['checks'].items()))
    e = v['equivalence']
    print(f"  equivalence (§7.5): {e['verdict']}; "
          + '; '.join(f"{t} dev reads {fmt(x['dev_read_pct'], '+.2f')}% refaults {fmt(x['refault_pct'], '+.2f')}%"
                      for t, x in e['traces'].items())
          + (f"; not run on {', '.join(e['missing'])}" if e['missing'] else ''))
    for t, x in v['s3fifo_reported']['traces'].items():
        meets = ('' if x['meets'] is None else
                 f" (>= {BAR_PCT[0]:g}%: {'yes' if x['meets'][0] else 'no'}, >= {BAR_PCT[1]:g}%: "
                 f"{'yes' if x['meets'][1] else 'no'})")
        hit = x['shadow_hit_share']
        print(f"  S3FIFO {t}{' [target]' if x['target'] else ''}: extra-CPU cut {fmt(x['cut_pct'], '+.1f')}%{meets}; "
              f"rate {fmt(x['rate_pct'], '+.2f')}% {x['rate_test']}; dev reads {fmt(x['dev_read_pct'], '+.2f')}%; "
              f"refaults {fmt(x['refault_pct'], '+.2f')}%"
              + (f"; hit share {100 * hit['a']:.2f}% -> {100 * hit['b']:.2f}%" if hit else ''))
    for t, x in v['accessor_control'].items():
        print(f"  accessor control {t}: ported vs unported CPU/req {x['cpu_us_req']:+.3f} us "
              f"({fmt(x['cpu_pct'], '+.2f')}%, {x['cpu_test']}, p {x['p']:.3f}); rate {fmt(x['rate_pct'], '+.2f')}%")
    sf = v.get('shortfall', {})
    for t, arms in sf.get('traces', {}).items():
        for arm, x in arms.items():
            fp = x['forced_pages']
            print(f"  shortfall {t} {arm}: refaults {fmt(x['refault_pct'], '+.2f')}% {x['refault_test']}; "
                  f"dev reads {fmt(x['dev_read_pct'], '+.2f')}% {x['dev_read_test']}; CPU/req "
                  f"{fmt(x['cpu_pct'], '+.2f')}% {x['cpu_test']}; forced {fmt(fp['a'], '.0f')} -> {fmt(fp['b'], '.0f')}")
    for t, x in sf.get('order_vs_idorder', {}).items():
        print(f"  shortfall {t} order vs id order (mode 1): refaults {fmt(x['refault_pct'], '+.2f')}% "
              f"{x['refault_test']}; CPU/req {x['cpu_test']}")
    if sf.get('traces'):
        print(f"  shortfall (reported): mode 2 {sf['mode2']}, mode 1 {sf['mode1']}; {sf['rule']}")
    fc = v.get('fifo_cap', {})
    for t, x in fc.get('traces', {}).items():
        fp = x['forced_pages']
        print(f"  FIFO mode 1 vs 0 {t}: dev reads {fmt(x['dev_read_pct'], '+.2f')}% refaults "
              f"{fmt(x['refault_pct'], '+.2f')}% ({x['refault_test']}); CPU/req {x['cpu_test']}; "
              f"forced {fmt(fp['a'], '.0f')} -> {fmt(fp['b'], '.0f')}")
    if fc.get('traces'):
        print(f"  FIFO mode 1 (reported): {fc['verdict']}; {fc['rule']}")
    print(f"  overall (pass tests): {v['overall']}")
    unbound = [r['trace'] for r in res if r.get('global_reclaim')]
    if unbound:
        print(f"== cgroup limit did not bind (global reclaim): {', '.join(unbound)}")
    failed = [r['trace'] for r in res if r['errors'] or not r.get('comparisons')]
    if failed:
        print(f"== traces with errors or no comparison: {', '.join(failed)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('run_dir', type=Path, help='results/blocks/l1_ab_<id>')
    ap.add_argument('--output', type=Path, help='write the full summary as JSON')
    a = ap.parse_args()
    run = a.run_dir.resolve()
    hashes = loader_hashes(run)
    settings = settle.read_settings(run)
    cgroups = settle.read_cgroups(run)
    delay = int(settings['delay'])
    res = [analyse_trace(t, hashes, delay) for t in sorted(p for p in run.iterdir() if p.is_dir())]
    v = verdicts(res)
    report(res, v, settings, cgroups)
    if a.output:
        a.output.write_text(json.dumps(dict(run=str(run), settings=settings, cgroups=cgroups, verdicts=v,
                                            traces=res), indent=1, default=str) + '\n')
    return 1 if any(r['errors'] or not r.get('comparisons') for r in res) else 0


if __name__ == '__main__':
    sys.exit(main())
