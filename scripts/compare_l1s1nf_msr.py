#!/usr/bin/env python3
"""MSR performance of l1s1nf against l1s1 mode 1, across boots (scripts/L1_NODE_FREE_PROPOSAL.en.md
§8 step 4). Read-only.

Inputs: scripts/run_l1_ab.sh run directories (scripts/run_l1s1nf_msr_perf.sh makes them): one or
more from the -l1s1 kernel (--ref, repeatable) and one from the -l1s1nf kernel (--nf). Several
reference runs let an earlier -l1s1 A/B serve for some pairs (l1_ab_l1s1_ab1 has s3fifo_lruvec_cap
and base on all seven MSR traces, 6 runs each) and a newer one for the rest; each pair must come from
exactly one of them, and its CPU correction uses that run's own base arm. Each run is first validated
arm by arm by scripts/analyze_l1_ab.py: loader hashes, replay settings, kernel log, shortfall mode,
forced-walk order, cb_meta_missing, and equal request counts and cgroup sizes within the run. Then
the arms are paired across the boots:

  pair     -l1s1 arm (reference)        -l1s1nf arm                  role
  fifo     fifo_lruvec_cap              fifo_lruvec                  tested
  s3fifo   s3fifo_lruvec_cap            s3fifo_lruvec                tested
  base     base                         base                         boot-drift control
  retry    s3fifo_lruvec_retry          s3fifo_lruvec_retry          reported if both runs have it
  idorder  s3fifo_lruvec_cap_idorder    s3fifo_lruvec_cap_idorder    reported if both runs have it

Every tested arm runs in shortfall mode 1 on both kernels, with the forced-walk order where the
build sets one.

Verdict (pass test): for fifo and s3fifo (or the pairs given with --pairs) on each tested trace
(--test-traces; default the proposal's hm_0, web_0 and src2_1), the l1s1nf means of device reads
(253:1) and refaults are within 1% of the l1s1 means, with at least 4 runs per arm on each boot.
  - 'fail': a measured pair is outside 1%;
  - 'incomplete': a trace or arm is missing, or has fewer runs;
  - 'invalid': an arm failed validation, the runs are on the wrong kernels, or they differ in a
    setting that changes the workload (settle delay, cgroup percent, cgroup cap, ghost window
    where both runs have S3FIFO arms, request count, cgroup size).

Extended (reported, not in the verdict): the same pairs on every other trace both sides have, e.g.
prn_0, proj_3, prxy_0 and src2_0, where the capped forced walk changed refaults most on l1s1
(l1_ab_l1s1_ab1: -36% to -5% against mode 0) and the l1s1nf changes would show. On some of them a
1% bar is below the run-to-run spread (prn_0 S3FIFO refaults: CV 2.6% within one boot), so a trace
counts as 'differs' only when a metric is beyond 1% and its Mann-Whitney test resolves the
difference; beyond 1% but not resolved is 'outside, not resolved'. Each pair also reports both
sides' run-to-run CV of refaults and device reads.

Reported only: CPU per request (raw; against the boot's own base arm as extra CPU; and corrected by
the base arm's own cross-boot change), throughput, forced pages, and exact two-sided Mann-Whitney
tests on per-run values (a direction only when p < 0.05). The base pair shows the boot drift: when
its device reads or refaults moved more than 1%, that is listed as a problem.

Exit status 0 only for 'pass'.
"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_l1_ab as aab  # noqa: E402
import analyze_settle_ab as settle  # noqa: E402

REF_VARIANT = 'L1S1'
NF_VARIANT = aab.NF_VARIANT
# (pair, -l1s1 arm, -l1s1nf arm, tested)
PAIRS = [('fifo', 'fifo_lruvec_cap', 'fifo_lruvec', True),
         ('s3fifo', 's3fifo_lruvec_cap', 's3fifo_lruvec', True),
         ('base', 'base', 'base', False),
         ('retry', 's3fifo_lruvec_retry', 's3fifo_lruvec_retry', False),
         ('idorder', 's3fifo_lruvec_cap_idorder', 's3fifo_lruvec_cap_idorder', False)]
TRACES = aab.EQUIV_TRACES          # the proposal's tested traces (§8 step 4)
# Every MSR trace of the L1 A/Bs, in run_l1_ab.sh's default order.
ALL_TRACES = ('src2_1', 'hm_0', 'prxy_0', 'prn_0', 'proj_3', 'src2_0', 'web_0')
LIMIT_PCT = aab.EQUIV_PCT
MIN_RUNS = 4
# settings.txt keys that must match: they change the workload or the S3FIFO object.
SAME_SETTINGS = ('delay', 'cgroup_pct', 'max_cgroup_mib', 'window')


def load_run(run, variant):
    """One run validated by the L1 analyser: dict(settings, traces={trace: analyse_trace()}), problems."""
    problems = []
    k = json.loads((run / 'kernel.before.json').read_text())
    if k.get('variant') != variant or k.get('debug') is not False:
        problems.append(f"{run.name}: run started on variant {k.get('variant')} (debug {k.get('debug')}), "
                        f"expected the {variant} performance kernel")
    settings = settle.read_settings(run)
    hashes = aab.loader_hashes(run)
    traces = {}
    for t in sorted(p for p in run.iterdir() if p.is_dir()):
        r = aab.analyse_trace(t, hashes, int(settings['delay']))
        seen = {a.get('kernel_variant') for a in r['arms']} - {variant}
        if seen:
            r['errors'].append(dict(name='*', error=f'arms on kernel variant {sorted(map(str, seen))}, '
                                                    f'expected {variant}'))
        traces[t.name] = r
    return dict(run=str(run), kernel=k, settings=settings, traces=traces), problems


def workload(r):
    """(requests, cgroup size) of a trace; one value per run (analyse_trace checks that)."""
    return (r['arms'][0]['requests'], r['arms'][0]['cgroup_size']) if r.get('arms') else None


def corrected_pct(pct, base_pct):
    """A cross-boot change in percent with the base arm's own change in that metric divided out."""
    if pct is None or base_pct is None:
        return None
    return 100 * ((1 + pct / 100) / (1 + base_pct / 100) - 1)


def compare_trace(ref, nf):
    """{pair: comparison} for the pairs both runs have on one trace."""
    gr, gn = ref.get('groups', {}), nf.get('groups', {})
    out = {}
    for pair, a, b, tested in PAIRS:
        if a not in gr or b not in gn:
            continue
        c = aab.compare(gr[a], gn[b])
        ea, eb = gr[a]['extra_cpu_us_req'], gn[b]['extra_cpu_us_req']
        c.update(ref_arm=a, nf_arm=b, tested=tested, runs=dict(ref=len(gr[a]['runs']), nf=len(gn[b]['runs'])),
                 cv_pct={side: dict(refault=cv_pct(g['run_refault']), dev_read=cv_pct(g['run_dev_read_gib']))
                         for side, g in (('ref', gr[a]), ('nf', gn[b]))},
                 cpu_us_req_abs=dict(ref=gr[a]['cpu_us_req'], nf=gn[b]['cpu_us_req']),
                 extra_cpu_diff=None if ea is None or eb is None else eb - ea)
        out[pair] = c
    base = out.get('base')
    for pair, c in out.items():
        c['cpu_pct_corrected'] = None if pair == 'base' or not base else corrected_pct(c['cpu_pct'], base['cpu_pct'])
    return out


def cv_pct(values):
    m = sum(values) / len(values) if values else 0
    if not m:
        return None
    return 100 * (sum((v - m) ** 2 for v in values) / len(values)) ** 0.5 / m


def extended_status(c):
    """An untested trace: 'differs' only when a metric is beyond 1% and its test resolves it."""
    beyond = [k for k in ('dev_read', 'refault')
              if c[k + '_pct'] is None or abs(c[k + '_pct']) > LIMIT_PCT]
    if not beyond:
        return 'within'
    if any(c[k + '_test']['verdict'] != 'not resolved' for k in beyond):
        return 'differs'
    return 'outside, not resolved'


def pair_status(c):
    within = all(v is not None and abs(v) <= LIMIT_PCT for v in (c['dev_read_pct'], c['refault_pct']))
    if not within:
        return 'outside'
    return 'within' if min(c['runs'].values()) >= MIN_RUNS else 'too few runs'


def ref_name(ref):
    return Path(ref['run']).name


def evaluate(refs, nf, ref_problems, nf_problems, tested=('fifo', 's3fifo'), test_traces=TRACES):
    """@refs: one or more loaded -l1s1 runs (a single one is accepted too). Each pair is taken from
    the one reference run that has its arm on the trace; base rows are kept per reference run."""
    refs = [refs] if isinstance(refs, dict) else list(refs)
    errors = list(ref_problems) + list(nf_problems)
    for ref in refs:
        for key in SAME_SETTINGS:
            a, b = ref['settings'].get(key), nf['settings'].get(key)
            # run_l1_ab.sh writes window=- for a run without S3FIFO arms (a FIFO-only reference):
            # it has no ghost window to differ in, and no S3FIFO pair to take from it.
            if key == 'window' and '-' in (a, b):
                continue
            if a != b:
                errors.append(f'setting {key} differs: l1s1 {a} ({ref_name(ref)}), l1s1nf {b}')
    traces, problems = {}, []
    ref_traces = set().union(*(r['traces'] for r in refs))
    for t in sorted(ref_traces | set(nf['traces'])):
        n = nf['traces'].get(t)
        rs = [(ref, ref['traces'][t]) for ref in refs if t in ref['traces']]
        if n is None or not rs:
            problems.append(f"{t}: only in the {'l1s1' if n is None else 'l1s1nf'} run")
            continue
        bad = bool(n['errors'])
        errors += [f"{t} l1s1nf {e['name']}: {e['error']}" for e in n['errors']]
        problems += [f'{t} l1s1nf: {p}' for p in n.get('problems', [])]
        for ref, r in rs:
            errors += [f"{t} l1s1 {ref_name(ref)} {e['name']}: {e['error']}" for e in r['errors']]
            problems += [f'{t} l1s1 {ref_name(ref)}: {p}' for p in r.get('problems', [])]
            bad = bad or bool(r['errors'])
            if not r['errors'] and not n['errors'] and workload(r) != workload(n):
                errors.append(f'{t}: requests/cgroup size differ across the runs: l1s1 {workload(r)} '
                              f'({ref_name(ref)}), l1s1nf {workload(n)}')
                bad = True
        if bad:
            continue
        pairs, owner = {}, {}
        for ref, r in rs:
            for pair, c in compare_trace(r, n).items():
                if pair == 'base':
                    key = 'base' if len(rs) == 1 else f'base ({ref_name(ref)})'
                    pairs[key] = c
                    if any(v is None or abs(v) > LIMIT_PCT for v in (c['dev_read_pct'], c['refault_pct'])):
                        problems.append(f"{t}: base moved across the boots ({ref_name(ref)}: device reads "
                                        f"{aab.fmt(c['dev_read_pct'], '+.2f')}%, refaults "
                                        f"{aab.fmt(c['refault_pct'], '+.2f')}%): policy differences of that "
                                        f"size are not attributable to l1s1nf")
                    continue
                if pair in owner:
                    errors.append(f'{t}: pair {pair} in two reference runs ({owner[pair]}, {ref_name(ref)}); '
                                  f'give only one of them for it')
                    continue
                owner[pair] = ref_name(ref)
                c['ref_run'] = ref_name(ref)
                pairs[pair] = c
            if 'base' not in r.get('groups', {}):
                problems.append(f'{t}: no base arm in {ref_name(ref)}: no boot-drift control or CPU correction '
                                f'for its pairs')
        if 'base' not in n.get('groups', {}):
            problems.append(f'{t}: no base arm in the l1s1nf run: no boot-drift control or CPU correction')
        traces[t] = dict(requests=workload(n)[0], cgroup_size=workload(n)[1], pairs=pairs)
    if test_traces == 'all':
        test_traces = tuple(traces) or TRACES
    checks, extended = {}, {}
    for pair, _, _, is_tested in PAIRS:
        if not is_tested or pair not in tested:
            continue
        for t in test_traces:
            c = traces.get(t, {}).get('pairs', {}).get(pair)
            checks[f'{pair}/{t}'] = (dict(status='missing') if c is None else
                                     dict(status=pair_status(c), dev_read_pct=c['dev_read_pct'],
                                          refault_pct=c['refault_pct'], runs=c['runs']))
        for t, x in traces.items():
            c = x['pairs'].get(pair)
            if t in test_traces or c is None:
                continue
            extended[f'{pair}/{t}'] = dict(status=extended_status(c), dev_read_pct=c['dev_read_pct'],
                                           refault_pct=c['refault_pct'], runs=c['runs'],
                                           dev_read_test=c['dev_read_test']['verdict'],
                                           refault_test=c['refault_test']['verdict'], cv_pct=c['cv_pct'])
    ext_states = {x['status'] for x in extended.values()}
    extended_verdict = ('not run' if not extended else 'differs' if 'differs' in ext_states else
                        'no resolved difference beyond 1%')
    states = {x['status'] for x in checks.values()}
    verdict = ('invalid' if errors else 'fail' if 'outside' in states else
               'pass' if states == {'within'} else 'incomplete')
    names = ' and '.join(dict(fifo='FIFO', s3fifo='S3FIFO')[x] for x in tested)
    return dict(verdict=verdict, rule=f'device reads and refaults within {LIMIT_PCT:g}% of l1s1 mode 1 for '
                                      f'{names} on {", ".join(test_traces)}, at least {MIN_RUNS} runs per '
                                      f'arm per boot', tested=list(tested), test_traces=list(test_traces),
                checks=checks, extended=extended, extended_verdict=extended_verdict, errors=errors,
                problems=problems, traces=traces)


def report(v, refs, nf):
    refs = [refs] if isinstance(refs, dict) else list(refs)
    for ref in refs:
        print(f"l1s1   {ref['run']}  ({ref['kernel'].get('kernel_release')})")
    print(f"l1s1nf {nf['run']}  ({nf['kernel'].get('kernel_release')})")
    print('settings: ' + ' '.join(f"{k}={nf['settings'].get(k)}" for k in SAME_SETTINGS))
    fmt = aab.fmt

    def pct(x, width):
        return f"{'n/a':>{width}}" if x is None else f'{x:+{width - 1}.2f}%'
    for t, x in v['traces'].items():
        print(f"== {t}  {x['requests']} requests, cgroup {x['cgroup_size'] / 2**20:.0f} MiB")
        if len(refs) > 1:
            print('  from: ' + ', '.join(f"{pair} <- {c['ref_run']}" for pair, c in x['pairs'].items()
                                         if 'ref_run' in c))
        w = max(8, *(len(pair) for pair in x['pairs']))
        print(f"  {'pair':{w}} {'runs':>5} {'dev reads':>9} {'refaults':>9} {'CPU/req':>8} {'corr.':>7} {'CPU p':>6} "
              f"{'extra CPU us':>15} {'rate':>7} {'forced pages':>17}")
        for pair, c in x['pairs'].items():
            ex, fp = c['extra_cpu_us_req'], c['forced_pages']
            print(f"  {pair:{w}} {c['runs']['ref']:>2}/{c['runs']['nf']:<2} {pct(c['dev_read_pct'], 9)} "
                  f"{pct(c['refault_pct'], 9)} {pct(c['cpu_pct'], 8)} {pct(c['cpu_pct_corrected'], 7)} "
                  f"{c['cpu_test']['p']:6.3f} {fmt(ex['a'], '6.3f')} -> {fmt(ex['b'], '6.3f')} "
                  f"{pct(c['rate_pct'], 7)} {fmt(fp['a'], '7.0f')} -> {fmt(fp['b'], '7.0f')}")
            tests = [f"{k} {c[k + '_test']['verdict']}" for k in ('dev_read', 'refault', 'cpu', 'rate')
                     if c[k + '_test']['verdict'] != 'not resolved']
            if tests:
                print(f"  {'':{w}} resolved (l1s1nf vs l1s1): {', '.join(tests)}")
    for e in v['errors']:
        print(f'! {e}')
    for p in v['problems']:
        print(f'! {p}')
    print('== verdict')
    for name, c in v['checks'].items():
        extra = ('' if c['status'] == 'missing' else
                 f" (device reads {fmt(c['dev_read_pct'], '+.2f')}%, refaults {fmt(c['refault_pct'], '+.2f')}%, "
                 f"runs {c['runs']['ref']}/{c['runs']['nf']})")
        print(f"  {name}: {c['status']}{extra}")
    print(f"  overall: {v['verdict']}; {v['rule']}")
    if v['extended']:
        print('== extended traces (reported, not in the verdict)')
        for name, c in v['extended'].items():
            cv = c['cv_pct']
            print(f"  {name}: {c['status']} (device reads {fmt(c['dev_read_pct'], '+.2f')}% {c['dev_read_test']}, "
                  f"refaults {fmt(c['refault_pct'], '+.2f')}% {c['refault_test']}; refault CV "
                  f"{fmt(cv['ref']['refault'], '.2f')}%/{fmt(cv['nf']['refault'], '.2f')}%, "
                  f"runs {c['runs']['ref']}/{c['runs']['nf']})")
        print(f"  extended: {v['extended_verdict']}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--ref', type=Path, required=True, action='append',
                    help='results/blocks/l1_ab_<id> from the -l1s1 kernel; repeat to take pairs from several '
                         'runs (e.g. S3FIFO from l1_ab_l1s1_ab1, FIFO from a newer run)')
    ap.add_argument('--nf', type=Path, required=True, help='results/blocks/l1_ab_<id> from the -l1s1nf kernel')
    ap.add_argument('--pairs', default='fifo,s3fifo',
                    help='tested pairs, from fifo and s3fifo (default both); the others are still reported')
    ap.add_argument('--test-traces', default=','.join(TRACES),
                    help="traces in the pass test, or 'all' (every trace both sides have); default "
                         "%(default)s; the other traces are reported as extended")
    ap.add_argument('--output', type=Path, help='write the full comparison as JSON')
    a = ap.parse_args()
    test_traces = 'all' if a.test_traces == 'all' else tuple(dict.fromkeys(a.test_traces.split(',')))
    if test_traces != 'all' and not set(test_traces) <= set(ALL_TRACES):
        ap.error('--test-traces: a comma-separated list from ' + ', '.join(ALL_TRACES) + ", or 'all'")
    tested = tuple(dict.fromkeys(a.pairs.split(',')))
    if not tested or not set(tested) <= {'fifo', 's3fifo'}:
        ap.error('--pairs: a comma-separated list from fifo, s3fifo')
    if len({r.resolve() for r in a.ref}) != len(a.ref):
        ap.error('--ref: the same run given twice')
    refs, ref_problems = [], []
    for r in a.ref:
        ref, problems = load_run(r.resolve(), REF_VARIANT)
        refs.append(ref)
        ref_problems += problems
    nf, nf_problems = load_run(a.nf.resolve(), NF_VARIANT)
    v = evaluate(refs, nf, ref_problems, nf_problems, tested, test_traces)
    report(v, refs, nf)
    if a.output:
        a.output.write_text(json.dumps(dict(refs=refs, nf=nf, comparison=v), indent=1, default=str) + '\n')
    return 0 if v['verdict'] == 'pass' else 1


if __name__ == '__main__':
    sys.exit(main())
