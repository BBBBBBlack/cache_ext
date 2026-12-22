"""Cross-boot MSR check of l1s1nf against l1s1 mode 1 (scripts/compare_l1s1nf_msr.py,
scripts/run_l1s1nf_msr_perf.sh): the comparison on synthetic run directories of both kernels, and the
wrapper's arm and build choice per kernel with a stub `uname` (--print-order only). No host access."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))
import analyze_l1_ab as ana  # noqa: E402
import compare_l1s1nf_msr as cmp  # noqa: E402
import test_l1_ab as tab  # noqa: E402

L1S1_RELEASE = tab.L1_RELEASE + 's1'
NF_RELEASE = L1S1_RELEASE + 'nf'
HASHES = dict(tab.HASHES, s3fifo_shadow_l1_idorder='d' * 64)
REF_ARMS = ['base', 'fifo_lruvec_cap', 's3fifo_lruvec_cap']
NF_ARMS = ['base', 'fifo_lruvec', 's3fifo_lruvec']
TRACES = ('hm_0', 'web_0', 'src2_1')
CPU = {'base': 3000, 'fifo_lruvec_cap': 3500, 'fifo_lruvec': 3500, 's3fifo_lruvec_cap': 5000,
       's3fifo_lruvec': 5000, 's3fifo_lruvec_retry': 5100, 's3fifo_lruvec_cap_idorder': 5000}


def make_run(root, name, variant, arms, traces=TRACES, runs=4, settings=None, scale=None):
    """A run_l1_ab.sh run directory on @variant ('L1S1' or 'L1S1NF'). @scale: {(trace or '*', arm):
    dict(cpu=, refault=, rbytes=)} multipliers for that arm's per-run values."""
    run = Path(root) / name
    run.mkdir()
    release = NF_RELEASE if variant == 'L1S1NF' else L1S1_RELEASE
    (run / 'kernel.before.json').write_text(json.dumps(dict(variant=variant, debug=False,
                                                            kernel_release=release)))
    s = dict(cgroup_pct='50', max_cgroup_mib='12288', delay='15', cycles=str(runs // 2),
             arms=','.join(arms), window='4000000')
    s.update(settings or {})
    (run / 'settings.txt').write_text(''.join(f'{k}={v}\n' for k, v in s.items()))
    (run / 'inputs.sha256').write_text(''.join(
        f"{h}  /root/cache_ext/b/{v}/policies/cache_ext_{'fifo' if v == 'fifo' else 's3fifo'}.out\n"
        for v, h in HASHES.items()))
    scale = scale or {}
    for t in traces:
        tdir = run / t
        tdir.mkdir()
        i = 0
        for _ in range(runs):
            for arm in arms:
                i += 1
                f = dict(cpu=1.0, refault=1.0, rbytes=1.0)
                f.update(scale.get(('*', arm), {}))
                f.update(scale.get((t, arm), {}))
                n = f'{i:02d}_{arm}'
                # Small per-run spread, the same on both boots.
                tab.make_arm(tdir, n, arm, HASHES, cpu_usec=round(CPU[arm] * f['cpu']) + i % 3,
                             rate=1000.0 + i % 2, rbytes=round(2**30 * f['rbytes']) + i % 3,
                             refault=round(10000 * f['refault']) + i % 3)
                k = dict(variant=variant, shortfall_mode=(ana.ARM_MODE_NF if variant == 'L1S1NF'
                                                          else ana.ARM_MODE)[arm])
                if variant != 'L1S1NF':
                    k['backend'] = ana.ARMS[arm][2]
                (tdir / f'{n}.kernel.before.json').write_text(json.dumps(k))
    return run


class Compare(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def evaluate(self, ref=None, nf=None, **nf_kw):
        ref = ref or make_run(self.root, 'ref', 'L1S1', REF_ARMS)
        nf = nf or make_run(self.root, 'nf', 'L1S1NF', NF_ARMS, **nf_kw)
        r, rp = cmp.load_run(ref, cmp.REF_VARIANT)
        n, np_ = cmp.load_run(nf, cmp.NF_VARIANT)
        return cmp.evaluate(r, n, rp, np_)

    def test_equal_runs_pass(self):
        v = self.evaluate()
        self.assertEqual(v['errors'], [])
        self.assertEqual(v['verdict'], 'pass')
        self.assertEqual(sorted(v['checks']), sorted(f'{p}/{t}' for p in ('fifo', 's3fifo') for t in TRACES))
        self.assertTrue(all(c['status'] == 'within' and c['runs'] == dict(ref=4, nf=4)
                            for c in v['checks'].values()))
        pairs = v['traces']['web_0']['pairs']
        self.assertEqual(sorted(pairs), ['base', 'fifo', 's3fifo'])
        self.assertEqual((pairs['s3fifo']['ref_arm'], pairs['s3fifo']['nf_arm']), ('s3fifo_lruvec_cap', 's3fifo_lruvec'))
        self.assertAlmostEqual(pairs['fifo']['refault_pct'], 0.0, places=3)

    def test_outside_one_percent_fails(self):
        v = self.evaluate(scale={('web_0', 's3fifo_lruvec'): dict(refault=1.02)})
        self.assertEqual(v['verdict'], 'fail')
        self.assertEqual(v['checks']['s3fifo/web_0']['status'], 'outside')
        self.assertAlmostEqual(v['checks']['s3fifo/web_0']['refault_pct'], 2.0, delta=0.01)
        self.assertEqual(v['checks']['fifo/web_0']['status'], 'within')
        self.assertEqual(v['traces']['web_0']['pairs']['s3fifo']['refault_test']['verdict'], 'higher')

    def test_device_reads_count_too(self):
        v = self.evaluate(scale={('*', 'fifo_lruvec'): dict(rbytes=0.985)})
        self.assertEqual(v['verdict'], 'fail')
        self.assertTrue(all(v['checks'][f'fifo/{t}']['status'] == 'outside' for t in TRACES))

    def test_too_few_runs_is_incomplete(self):
        ref = make_run(self.root, 'ref', 'L1S1', REF_ARMS, runs=2)
        v = self.evaluate(ref=ref, runs=2)
        self.assertEqual(v['verdict'], 'incomplete')
        self.assertEqual({c['status'] for c in v['checks'].values()}, {'too few runs'})

    def test_missing_trace_and_arm(self):
        v = self.evaluate(traces=('hm_0', 'web_0'))
        self.assertEqual(v['verdict'], 'incomplete')
        self.assertEqual(v['checks']['fifo/src2_1']['status'], 'missing')
        self.assertIn('src2_1: only in the l1s1 run', v['problems'])
        v = self.evaluate(ref=make_run(self.root, 'ref2', 'L1S1', ['base', 's3fifo_lruvec_cap']),
                          nf=make_run(self.root, 'nf2', 'L1S1NF', NF_ARMS))
        self.assertEqual(v['verdict'], 'incomplete')
        self.assertEqual(v['checks']['fifo/hm_0']['status'], 'missing')
        self.assertEqual(v['checks']['s3fifo/hm_0']['status'], 'within')

    def test_settings_must_match(self):
        v = self.evaluate(settings=dict(cgroup_pct='25'))
        self.assertEqual(v['verdict'], 'invalid')
        self.assertIn('setting cgroup_pct differs: l1s1 50 (ref), l1s1nf 25', v['errors'])

    def test_ghost_windows_must_match(self):
        # Only a run without S3FIFO arms (window=-) is exempt; see test_pairs_from_two_reference_runs.
        v = self.evaluate(settings=dict(window='2000000'))
        self.assertEqual(v['verdict'], 'invalid')
        self.assertIn('setting window differs: l1s1 4000000 (ref), l1s1nf 2000000', v['errors'])

    def test_wrong_kernels_are_invalid(self):
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS)
        r, rp = cmp.load_run(nf, cmp.REF_VARIANT)
        n, np_ = cmp.load_run(nf, cmp.NF_VARIANT)
        v = cmp.evaluate(r, n, rp, np_)
        self.assertEqual(v['verdict'], 'invalid')
        self.assertTrue(any('expected the L1S1 performance kernel' in e for e in v['errors']))
        self.assertTrue(any("arms on kernel variant ['L1S1NF'], expected L1S1" in e for e in v['errors']))

    def test_arm_validation_error_is_invalid(self):
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS)
        tdir = nf / 'hm_0'
        res = tdir / '02_fifo_lruvec' / 'results.json'
        data = json.loads(res.read_text())
        data[0]['config']['policy_sha256'] = '0' * 64
        res.write_text(json.dumps(data))
        v = self.evaluate(nf=nf)
        self.assertEqual(v['verdict'], 'invalid')
        self.assertTrue(any(e.startswith('hm_0 l1s1nf 02_fifo_lruvec: loader hash differs') for e in v['errors']))
        self.assertNotIn('hm_0', v['traces'])

    def test_unequal_workload_is_invalid(self):
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS)
        for res in (nf / 'web_0').glob('*/results.json'):
            data = json.loads(res.read_text())
            data[0]['config']['cgroup_size'] = 2**29
            res.write_text(json.dumps(data))
        v = self.evaluate(nf=nf)
        self.assertEqual(v['verdict'], 'invalid')
        self.assertTrue(any(e.startswith('web_0: requests/cgroup size differ') for e in v['errors']))

    def test_cpu_corrected_by_base_drift(self):
        v = self.evaluate(scale={('*', 'base'): dict(cpu=1.10), ('*', 'fifo_lruvec'): dict(cpu=1.10),
                                 ('*', 's3fifo_lruvec'): dict(cpu=1.05)})
        self.assertEqual(v['verdict'], 'pass')      # CPU is reported, not tested
        p = v['traces']['hm_0']['pairs']
        self.assertAlmostEqual(p['fifo']['cpu_pct'], 10.0, delta=0.2)
        self.assertAlmostEqual(p['fifo']['cpu_pct_corrected'], 0.0, delta=0.2)
        self.assertAlmostEqual(p['s3fifo']['cpu_pct_corrected'], 100 * (1.05 / 1.10 - 1), delta=0.2)
        self.assertIsNone(p['base']['cpu_pct_corrected'])
        # Extra CPU over each boot's own base: FIFO 0.5 -> 0.55 us, S3FIFO 2.0 -> 1.95 us.
        self.assertAlmostEqual(p['fifo']['extra_cpu_diff'], 0.05, delta=0.01)
        self.assertAlmostEqual(p['s3fifo']['extra_cpu_diff'], -0.05, delta=0.01)

    def test_base_drift_is_a_problem_not_a_verdict(self):
        v = self.evaluate(scale={('hm_0', 'base'): dict(refault=1.03)})
        self.assertEqual(v['verdict'], 'pass')
        self.assertTrue(any(p.startswith('hm_0: base moved across the boots') for p in v['problems']))

    def test_reported_pairs_when_both_runs_have_them(self):
        extra = ['s3fifo_lruvec_retry', 's3fifo_lruvec_cap_idorder']
        v = self.evaluate(ref=make_run(self.root, 'ref', 'L1S1', REF_ARMS + extra),
                          nf=make_run(self.root, 'nf', 'L1S1NF', NF_ARMS + extra))
        self.assertEqual(v['verdict'], 'pass')
        pairs = v['traces']['src2_1']['pairs']
        self.assertEqual(sorted(pairs), ['base', 'fifo', 'idorder', 'retry', 's3fifo'])
        self.assertFalse(pairs['retry']['tested'])
        self.assertEqual(len(v['checks']), 6)

    def load(self, *runs, variant='L1S1'):
        out, problems = [], []
        for r in runs:
            x, p = cmp.load_run(r, variant)
            out.append(x)
            problems += p
        return out, problems

    def test_pairs_from_two_reference_runs(self):
        # An l1s1_ab1-like run (S3FIFO mode 1 and FIFO only in mode 0, 6 runs) plus a FIFO-only run.
        old = make_run(self.root, 'l1_ab_old', 'L1S1', ['base', 'fifo_lruvec', 's3fifo_lruvec_cap'], runs=6,
                       scale={('*', 'fifo_lruvec'): dict(refault=1.05)})
        # run_l1_ab.sh writes window=- for a run without S3FIFO arms.
        new = make_run(self.root, 'l1_ab_fifo', 'L1S1', ['base', 'fifo_lruvec_cap'], settings=dict(window='-'),
                       scale={('*', 'base'): dict(cpu=1.10), ('*', 'fifo_lruvec_cap'): dict(cpu=1.10)})
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS)
        refs, rp = self.load(old, new)
        n, np_ = cmp.load_run(nf, cmp.NF_VARIANT)
        v = cmp.evaluate(refs, n, rp, np_)
        self.assertEqual(v['errors'], [])
        self.assertEqual(v['verdict'], 'pass')
        pairs = v['traces']['hm_0']['pairs']
        self.assertEqual(sorted(pairs), ['base (l1_ab_fifo)', 'base (l1_ab_old)', 'fifo', 's3fifo'])
        self.assertEqual((pairs['fifo']['ref_run'], pairs['s3fifo']['ref_run']), ('l1_ab_fifo', 'l1_ab_old'))
        self.assertEqual(pairs['s3fifo']['runs'], dict(ref=6, nf=4))
        # FIFO's CPU is corrected by its own run's base (+10% there), S3FIFO's by l1_ab_old's.
        self.assertAlmostEqual(pairs['fifo']['cpu_pct'], 100 * (1 / 1.10 - 1), delta=0.2)
        self.assertAlmostEqual(pairs['fifo']['cpu_pct_corrected'], 0.0, delta=0.2)
        self.assertAlmostEqual(pairs['s3fifo']['cpu_pct_corrected'], 0.0, delta=0.2)
        self.assertFalse([p for p in v['problems'] if 'base moved' in p])     # CPU drift only

    def test_one_pair_in_two_reference_runs_is_invalid(self):
        a = make_run(self.root, 'a', 'L1S1', REF_ARMS)
        b = make_run(self.root, 'b', 'L1S1', ['base', 's3fifo_lruvec_cap'])
        refs, rp = self.load(a, b)
        n, np_ = cmp.load_run(make_run(self.root, 'nf', 'L1S1NF', NF_ARMS), cmp.NF_VARIANT)
        v = cmp.evaluate(refs, n, rp, np_)
        self.assertEqual(v['verdict'], 'invalid')
        self.assertIn('hm_0: pair s3fifo in two reference runs (a, b); give only one of them for it', v['errors'])

    def test_s3fifo_only(self):
        old = make_run(self.root, 'l1_ab_old', 'L1S1', ['base', 'fifo_lruvec', 's3fifo_lruvec_cap'], runs=6)
        refs, rp = self.load(old)
        n, np_ = cmp.load_run(make_run(self.root, 'nf', 'L1S1NF', ['base', 's3fifo_lruvec']), cmp.NF_VARIANT)
        v = cmp.evaluate(refs, n, rp, np_, tested=('s3fifo',))
        self.assertEqual(v['verdict'], 'pass')
        self.assertEqual(sorted(v['checks']), sorted(f's3fifo/{t}' for t in TRACES))
        self.assertIn('for S3FIFO on hm_0', v['rule'])
        self.assertEqual(cmp.evaluate(refs, n, rp, np_)['verdict'], 'incomplete')   # FIFO missing

    def test_extended_traces(self):
        traces = TRACES + ('prn_0', 'proj_3', 'prxy_0')
        ref = make_run(self.root, 'ref', 'L1S1', REF_ARMS, traces=traces, runs=6)
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS, traces=traces,
                      scale={('proj_3', 's3fifo_lruvec'): dict(refault=1.03)})
        # prn_0: S3FIFO refaults 2.5% higher on average, but the runs straddle the reference.
        for i, res in enumerate(sorted((nf / 'prn_0').glob('*_s3fifo_lruvec/results.json'))):
            data = json.loads(res.read_text())
            data[0]['results']['resource_window']['memory_stat_delta']['workingset_refault_file'] = \
                (9000, 9500, 11500, 11000)[i]
            res.write_text(json.dumps(data))
        refs, rp = self.load(ref)
        n, np_ = cmp.load_run(nf, cmp.NF_VARIANT)
        v = cmp.evaluate(refs, n, rp, np_)
        self.assertEqual(v['verdict'], 'pass')                          # the proposal's three traces
        self.assertEqual(sorted(v['checks']), sorted(f'{p}/{t}' for p in ('fifo', 's3fifo') for t in TRACES))
        e = v['extended']
        self.assertEqual(sorted(e), sorted(f'{p}/{t}' for p in ('fifo', 's3fifo') for t in ('prn_0', 'proj_3', 'prxy_0')))
        self.assertEqual(e['s3fifo/proj_3']['status'], 'differs')
        self.assertEqual(e['s3fifo/proj_3']['refault_test'], 'higher')
        self.assertEqual(e['s3fifo/prn_0']['status'], 'outside, not resolved')
        self.assertGreater(e['s3fifo/prn_0']['cv_pct']['nf']['refault'], 5)
        self.assertEqual(e['fifo/prxy_0']['status'], 'within')
        self.assertEqual(v['extended_verdict'], 'differs')
        # Every trace in the pass test: proj_3 fails it, and prn_0's noise too.
        v = cmp.evaluate(refs, n, rp, np_, test_traces='all')
        self.assertEqual(v['verdict'], 'fail')
        self.assertEqual(len(v['checks']), 12)
        self.assertEqual((v['checks']['s3fifo/proj_3']['status'], v['checks']['s3fifo/prn_0']['status']),
                         ('outside', 'outside'))
        self.assertEqual((v['extended'], v['extended_verdict']), ({}, 'not run'))
        # Extended traces without a difference.
        n2, np2 = cmp.load_run(make_run(self.root, 'nf2', 'L1S1NF', NF_ARMS, traces=traces), cmp.NF_VARIANT)
        self.assertEqual(cmp.evaluate(refs, n2, rp, np2)['extended_verdict'], 'no resolved difference beyond 1%')

    def test_cli_exit_status_and_report(self):
        ref = make_run(self.root, 'ref', 'L1S1', REF_ARMS)
        nf = make_run(self.root, 'nf', 'L1S1NF', NF_ARMS, scale={('web_0', 'fifo_lruvec'): dict(refault=1.02)})
        out = self.root / 'cmp.json'
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(ref),
                            '--nf', str(nf), '--output', str(out)], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn('fifo/web_0: outside', p.stdout)
        self.assertIn('overall: fail', p.stdout)
        self.assertEqual(json.loads(out.read_text())['comparison']['verdict'], 'fail')
        nf2 = make_run(self.root, 'nf2', 'L1S1NF', NF_ARMS)
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(ref),
                            '--nf', str(nf2)], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('overall: pass', p.stdout)
        # Two references and one tested pair.
        old = make_run(self.root, 'old', 'L1S1', ['base', 's3fifo_lruvec_cap'], runs=6)
        nf3 = make_run(self.root, 'nf3', 'L1S1NF', ['base', 's3fifo_lruvec'])
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(old),
                            '--nf', str(nf3), '--pairs', 's3fifo'], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn('s3fifo/web_0: within (device reads +0.00%, refaults +0.00%, runs 6/4)', p.stdout)
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(old),
                            '--ref', str(ref), '--nf', str(nf2)], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 1)
        self.assertIn('pair s3fifo in two reference runs (old, ref)', p.stdout)
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(old),
                            '--nf', str(nf3), '--pairs', 'lru'], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn('--pairs: a comma-separated list from fifo, s3fifo', p.stderr)
        p = subprocess.run([sys.executable, '-B', str(SCRIPTS / 'compare_l1s1nf_msr.py'), '--ref', str(old),
                            '--nf', str(nf3), '--test-traces', 'hm_0,usr_1'], capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.returncode, 2)
        self.assertIn('--test-traces: a comma-separated list from', p.stderr)


class Wrapper(unittest.TestCase):
    """The wrapper with --print-order: the runner validates the arms for the stub kernel and exits
    before any manifest, data or host access."""
    def run_wrapper(self, release, *args):
        with tempfile.TemporaryDirectory() as tmp:
            return subprocess.run(['bash', str(SCRIPTS / 'run_l1s1nf_msr_perf.sh'), *args],
                                  env=tab.fake_uname(tmp, release), capture_output=True, text=True, timeout=60)

    def run_line(self, p):
        return next(l for l in p.stdout.splitlines() if l.startswith('[Run] '))

    def test_reference_on_l1s1(self):
        p = self.run_wrapper(L1S1_RELEASE, '--run-id', 'r', '--print-order')
        self.assertEqual(p.returncode, 0, p.stderr)
        line = self.run_line(p)
        self.assertIn('--policy-build results/analysis/lruvec_l1s1/policies_r2_w4000000', line)
        self.assertIn('--arms base,fifo_lruvec_cap,s3fifo_lruvec_cap', line)
        self.assertIn('--traces src2_1,hm_0,prxy_0,prn_0,proj_3,src2_0,web_0 ', line)
        self.assertIn('--cycles 2', line)
        order = [l for l in p.stdout.splitlines() if not l.startswith('[')]
        self.assertEqual(order[0], 'warmup')
        self.assertEqual(len(order), 1 + 2 * 2 * 3)      # per trace

    def test_candidate_on_l1s1nf(self):
        p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', '--print-order',
                             '--also', 's3fifo_lruvec_retry,s3fifo_lruvec_cap_idorder')
        self.assertEqual(p.returncode, 0, p.stderr)
        line = self.run_line(p)
        self.assertIn('--policy-build results/analysis/lruvec_l1s1nf/policies_w4000000', line)
        self.assertIn('--arms base,fifo_lruvec,s3fifo_lruvec,s3fifo_lruvec_retry,s3fifo_lruvec_cap_idorder', line)

    def test_refusals(self):
        with tempfile.TemporaryDirectory() as tmp:
            nf = make_run(tmp, 'nf', 'L1S1NF', NF_ARMS, traces=('hm_0',), runs=2)
            ref = make_run(tmp, 'ref', 'L1S1', ['base', 's3fifo_lruvec_cap'], traces=('hm_0',), runs=2)
            cases = [(L1S1_RELEASE, ['--run-id', 'r', '--ref', str(nf), '--print-order'], '--ref belongs to'),
                     (NF_RELEASE, ['--run-id', 'n', '--cycles', '1', '--print-order'], 'Invalid --cycles'),
                     (NF_RELEASE, ['--print-order'], 'Give --run-id'),
                     (tab.L1_RELEASE, ['--run-id', 'x', '--print-order'], 'Needs the -l1s1 or -l1s1nf'),
                     (NF_RELEASE, ['--run-id', 'n', '--ref', str(nf), '--print-order'], 'not the -l1s1 performance'),
                     (NF_RELEASE, ['--run-id', 'n', '--pairs', 'fifo', '--ref', str(ref), '--print-order'],
                      'no fifo_lruvec_cap arm'),
                     (NF_RELEASE, ['--run-id', 'n', '--ref', tmp + '/absent', '--print-order'], 'not a run_l1_ab.sh'),
                     (NF_RELEASE, ['--run-id', 'n', '--also', 'fifo_node', '--print-order'], 'does not exist on the -l1s1nf')]
            for release, args, msg in cases:
                with self.subTest(msg=msg):
                    p = self.run_wrapper(release, *args)
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(msg, p.stderr)

    def test_reference_check_passes_and_compare_is_announced(self):
        with tempfile.TemporaryDirectory() as tmp:
            ref = make_run(tmp, 'ref', 'L1S1', REF_ARMS, traces=('hm_0',), runs=2)
            p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', '--ref', str(ref), '--print-order')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(f'[Compare, after --execute] python3 -B scripts/compare_l1s1nf_msr.py --ref {ref} '
                          f'--nf results/blocks/l1_ab_n --pairs fifo,s3fifo --test-traces hm_0,web_0,src2_1', p.stdout)

    def test_pairs_and_several_references(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = make_run(tmp, 'old', 'L1S1', ['base', 'fifo_lruvec', 's3fifo_lruvec_cap'], traces=('hm_0',), runs=2)
            fifo = make_run(tmp, 'fifo', 'L1S1', ['base', 'fifo_lruvec_cap'], traces=('hm_0',), runs=2)
            # S3FIFO only, from the old run alone: no reboot into -l1s1.
            p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', '--pairs', 's3fifo', '--ref', str(old), '--print-order')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn('--arms base,s3fifo_lruvec ', self.run_line(p))
            self.assertIn(f'--ref {old} --nf results/blocks/l1_ab_n --pairs s3fifo', p.stdout)
            # Both pairs' arms with only the old run: FIFO runs too, only S3FIFO is compared.
            p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', '--ref', str(old), '--print-order')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn('--arms base,fifo_lruvec,s3fifo_lruvec ', self.run_line(p))
            self.assertIn(f'--ref {old} --nf results/blocks/l1_ab_n --pairs s3fifo --test-traces', p.stdout)
            self.assertIn('[Note] no fifo_lruvec_cap in the reference runs: the fifo arms run, but only s3fifo',
                          p.stderr)
            self.assertIn(f'[Later] once the other pairs have a -l1s1 run', p.stdout)
            self.assertIn(f'--ref {old} --ref results/blocks/l1_ab_ID --nf results/blocks/l1_ab_n --pairs '
                          f'fifo,s3fifo', p.stdout)
            # Both pairs: S3FIFO from the old run, FIFO from a FIFO-only reference.
            p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', '--ref', str(old), '--ref', str(fifo), '--print-order')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(f'--ref {old} --ref {fifo} --nf results/blocks/l1_ab_n --pairs fifo,s3fifo', p.stdout)
            self.assertNotIn('[Later]', p.stdout)
            # The FIFO-only reference run on -l1s1, with FIFO mode 0 for §8 step 1.
            p = self.run_wrapper(L1S1_RELEASE, '--run-id', 'f', '--pairs', 'fifo', '--also', 'fifo_lruvec',
                                 '--print-order')
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn('--arms base,fifo_lruvec_cap,fifo_lruvec ', self.run_line(p))
            nobase = make_run(tmp, 'nobase', 'L1S1', ['fifo_lruvec_cap', 's3fifo_lruvec_cap'], traces=('hm_0',), runs=2)
            for args, msg in ((['--pairs', 'fifo', '--ref', str(old)], 'no fifo_lruvec_cap arm in the reference runs'),
                              (['--ref', str(nobase)], 'no base arm in the reference runs'),
                              (['--pairs', 'lru'], "Invalid --pairs 'lru'"),
                              (['--pairs', 's3fifo,s3fifo'], 'Invalid --pairs')):
                with self.subTest(msg=msg):
                    p = self.run_wrapper(NF_RELEASE, '--run-id', 'n', *args, '--print-order')
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(msg, p.stderr)


if __name__ == '__main__':
    unittest.main()
