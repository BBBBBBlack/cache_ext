"""l1s1 without the node backend (l1s1nf, scripts/L1_NODE_FREE_PROPOSAL.en.md) in the scripts and
patches: the helper's build variants, the patched trees free of node symbols, the A/B runner's
l1s1nf arms (with a stub `uname`) and the fifo_lruvec_cap arm on -l1s1, the analyser's l1s1nf
checks and reports, and the smoke/torture checks. No host access, no compiler."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))
import analyze_l1_ab as ana  # noqa: E402
import l1_checks as lc  # noqa: E402
import lruvec_l1 as l1  # noqa: E402
import lruvec_l1s1 as s1  # noqa: E402
import lruvec_l1s1nf as nf  # noqa: E402
import test_l1_ab as tab  # noqa: E402
from test_l1s1 import L1S1_RELEASE, SHADOW, fake_uname, result  # noqa: E402

NF_RELEASE = L1S1_RELEASE + 'nf'
NF_ARMS = ['base', 'fifo_lruvec', 's3fifo_lruvec', 's3fifo_lruvec_retry', 's3fifo_lruvec_cap_idorder']
HASHES = dict(tab.HASHES, s3fifo_shadow_l1_idorder='d' * 64)
# Kernel symbols that only the node backend had; none may be left in the patched sources.
NODE_SYMBOLS = re.compile(r'struct cache_ext_list_node\b|valid_folios|CACHE_EXT_BACKEND_|'
                          r'cache_ext_memcg_backend|cache_ext_folio_on_lruvec_backend|'
                          r'cache_ext_delete_ctx|__filemap_remove_folio_begin|nodes_to_evict|'
                          r'cache_ext_migration_|ce_call_with_view|cache_ext_l1_view|'
                          r'BTF_TRACING_TYPE_CACHE_EXT_LIST_NODE|list_sample|sampling_options|'
                          r'cache_ext_node_api_calls|cache_ext_node_alloc_fail_folios')


class Helper(unittest.TestCase):
    def test_release_names_and_stack(self):
        self.assertEqual(nf.RELEASE, NF_RELEASE)
        self.assertEqual(nf.RELEASE_DEBUG, NF_RELEASE + 'dbg')
        self.assertEqual(lc.RELEASE_L1S1NF, NF_RELEASE)
        self.assertEqual(lc.RELEASE_L1S1NF_DEBUG, NF_RELEASE + 'dbg')
        self.assertEqual(nf.STACK, s1.STACK + [nf.KERNEL_PATCH])
        for f in ('linux/kernel/bpf/verifier.c', 'linux/include/linux/btf_ids.h',
                  'linux/include/linux/pagemap.h', 'linux/mm/vmscan.c', 'linux/mm/cache_ext_ds.c'):
            self.assertIn(f, nf.KERNEL_FILES)

    def test_variants(self):
        v = nf.POLICY_VARIANTS
        self.assertEqual(set(v), {'s3fifo_shadow_l1', 's3fifo_shadow_l1_idorder', 's3fifo_audit_l1',
                                  'fifo', 'torture', 'reject'})
        self.assertEqual(v['s3fifo_shadow_l1'][0], [SHADOW])
        self.assertEqual(v['s3fifo_shadow_l1_idorder'][0], [SHADOW, 'S3FIFO_FORCED_ORDER=0'])
        self.assertEqual(v['reject'][1], 'cache_ext_l1s1nf_reject.out')
        self.assertNotIn('s3fifo_shadow_c1', v)
        for name in lc.ORDER_VARIANTS:
            self.assertIn(name, v)
        self.assertEqual(set(nf.TORTURE_WRAPPERS), {'torture_never', 'torture_partial8'})
        # Every build copies the files each policy patch of the stack touches.
        for f in nf.POLICY_FILES + nf.FIFO_FILES + list(s1.POLICY_FILES):
            self.assertIn(f, nf.BUILD_POLICY_FILES)

    def test_shortfall_refuses_mode_0(self):
        with self.assertRaisesRegex(ValueError, 'mode 0 is gone'):
            nf.shortfall('0')


class Patches(unittest.TestCase):
    """The patched trees, on copies: no node symbols left, the policies ported."""

    def test_kernel_tree_is_node_free(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            l1._copy(sorted(set(l1.STACK_KERNEL_FILES) | set(nf.KERNEL_EXTRA_FILES)), base)
            for patch in nf.STACK:
                l1.apply(base / 'linux', patch)
            # Code only: an F1 TODO in __remove_mapping() still names valid_folios_set.
            left = {f: hits for f in nf.KERNEL_FILES + l1.KERNEL_NEW_FILES
                    for hits in [[l for l in (base / f).read_text().splitlines()
                                  if NODE_SYMBOLS.search(l) and not re.match(r'\s*(//|/?\*)', l)]] if hits}
            self.assertEqual(left, {})
            vm = (base / 'linux/mm/vmscan.c').read_text()
            self.assertIn('static int cache_ext_shortfall_mode __read_mostly = 1;', vm)
            self.assertIn('if (v != 1 && v != 2)', vm)
            ce = (base / 'linux/mm/cache_ext.c').read_text()
            self.assertNotIn('module_param_named(backend', ce)
            self.assertIn('pr_info("cache_ext: Calling init (backend 1)\\n");', ce)
            verifier = (base / 'linux/kernel/bpf/verifier.c').read_text()
            self.assertIn('callee->regs[BPF_REG_2].type = PTR_TO_BTF_ID | PTR_TRUSTED;', verifier)
            self.assertIn('btf_tracing_ids[BTF_TRACING_TYPE_FOLIO]', verifier)

    def test_policy_tree_is_ported(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            l1._copy(nf.BUILD_POLICY_FILES, base)
            for patch in (nf.c1.POLICY_PATCH, l1.POLICY_PATCH, s1.POLICY_PATCH, nf.POLICY_PATCH):
                l1.apply(base, patch)
            for f in nf.POLICY_FILES + nf.POLICY_NEW_FILES:
                text = (base / f).read_text()
                self.assertNotIn('cache_ext_list_node', text, f)
                self.assertNotIn('list_sample', text, f)
            s3 = (base / 'policies/cache_ext_s3fifo.bpf.c').read_text()
            self.assertNotIn('evict_main(', s3)
            self.assertIn('bpf_cache_ext_folio_meta_add_return(folio, 0, -1, S3FIFO_META_MAX', s3)
            self.assertIn('static int bpf_s3fifo_score_small_fn(int idx, struct folio* folio)', s3)
            lib = (base / 'policies/cache_ext_lib.bpf.h').read_text()
            self.assertIn('int(iter_fn)(int idx, struct folio* folio)', lib)
            self.assertIn('#define CACHE_EXT_META_ERR (-9223372036854775807LL - 1)', lib)
            self.assertIn('folio->flags = 0;', (base / 'policies/cache_ext_l1s1nf_reject.bpf.c').read_text())
            self.assertIn('cb_meta_missing=%llu', (base / 'policies/cache_ext_s3fifo.c').read_text())


def nf_build(root, applied=True):
    """Rewrite the fake build as an l1s1nf build: every variant with the whole policy stack."""
    tab.shutil.rmtree(root / 'build')
    tab.fake_build(root, {'fifo': (True, []),
                          's3fifo_shadow_l1': (True, [SHADOW, tab.WINDOW]),
                          's3fifo_shadow_l1_idorder': (True, [SHADOW, 'S3FIFO_FORCED_ORDER=0', tab.WINDOW])})
    man = json.loads((root / 'build/manifest.json').read_text())
    for v in man['variants'].values():
        v['l1s1_policy_patch'] = True
        v['l1s1nf_policy_patch'] = applied
    (root / 'build/manifest.json').write_text(json.dumps(man))


class Runner(unittest.TestCase):
    def run_in(self, root, env, *args):
        return subprocess.run(['bash', str(root / 'scripts' / 'run_l1_ab.sh'), '--policy-build', 'build',
                               '--traces', 'web_0', '--cycles', '1', '--no-warmup', '--run-id',
                               f'unittest_l1s1nf_{os.getpid()}', *args],
                              cwd=root, env=env, capture_output=True, text=True, timeout=60)

    def arm_lines(self, p):
        return [l for l in p.stdout.splitlines() if l.startswith('[Arm] web_0/')]

    def test_default_arms_and_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            nf_build(root)
            p = self.run_in(root, fake_uname(tmp, NF_RELEASE))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            lines = self.arm_lines(p)
            self.assertEqual(len(lines), 2 * len(NF_ARMS))
            want = {'base': ('1', 'fifo'), 'fifo_lruvec': ('1', 'fifo'), 's3fifo_lruvec': ('1', 's3fifo_shadow_l1'),
                    's3fifo_lruvec_retry': ('2', 's3fifo_shadow_l1'),
                    's3fifo_lruvec_cap_idorder': ('1', 's3fifo_shadow_l1_idorder')}
            seen = set()
            for line in lines:
                arm = line.split()[1].split('/')[1].split('_', 1)[1]
                mode, variant = want[arm]
                seen.add(arm)
                self.assertEqual(tab.arg(line, 'shortfall_mode'), mode, line)
                self.assertIn(f'build/{variant}/policies/', line)
            self.assertEqual(seen, set(NF_ARMS))

    def test_node_and_mode0_arms_are_refused(self):
        for arm in ('s3fifo_node', 'fifo_node', 's3fifo_c1_node', 's3fifo_lruvec_cap', 'fifo_lruvec_cap'):
            with self.subTest(arm=arm), tempfile.TemporaryDirectory() as tmp:
                root = tab.fake_root(tmp)
                nf_build(root)
                p = self.run_in(root, fake_uname(tmp, NF_RELEASE), '--arms', f'{arm},s3fifo_lruvec')
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(f"Arm '{arm}' does not exist on the -l1s1nf kernel", p.stderr)

    def test_build_must_match_the_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            nf_build(root, applied=False)
            p = self.run_in(root, fake_uname(tmp, NF_RELEASE), '--arms', 'fifo_lruvec,s3fifo_lruvec')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('l1s1nf policy patch missing', p.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            nf_build(root)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE), '--arms', 'fifo_lruvec,s3fifo_lruvec')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('l1s1nf policy patch applied', p.stderr)

    def test_fifo_cap_arm_on_l1s1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE), '--arms', 'fifo_lruvec,fifo_lruvec_cap')
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            for line in self.arm_lines(p):
                cap = line.split()[1].endswith('fifo_lruvec_cap')
                self.assertEqual(tab.arg(line, 'backend'), '1', line)
                self.assertEqual(tab.arg(line, 'shortfall_mode'), '1' if cap else '0', line)
                self.assertIn('build/fifo/policies/cache_ext_fifo.out', line)
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE[:-2]), '--arms', 'fifo_lruvec,fifo_lruvec_cap')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("Arm 'fifo_lruvec_cap' needs the -l1s1 kernel", p.stderr)


def comp(refault='lower', reads='lower', cpu='not resolved', dev=-0.5, ref=-0.5):
    t = lambda v: dict(verdict=v, p=0.002)  # noqa: E731
    return dict(refault_pct=ref, refault_test=t(refault), dev_read_pct=dev, dev_read_test=t(reads),
                cpu_pct=0.1, cpu_test=t(cpu), rate_pct=0.2, rate_test=t('not resolved'),
                forced_pages=dict(a=6325, b=40))


class Analyser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.n = 0

    def tearDown(self):
        self.tmp.cleanup()

    def metrics(self, arm, kernel=None, forced=0, meta_missing=None, **ce):
        self.n += 1
        t = Path(self.tmp.name) / f't{self.n}'
        t.mkdir()
        name = f'01_{arm}'
        d = tab.make_arm(t, name, arm, HASHES, forced=forced)
        k = kernel if kernel is not None else {'variant': 'L1S1NF',
                                                'shortfall_mode': ana.ARM_MODE_NF.get(arm, 1)}
        (t / f'{name}.kernel.before.json').write_text(json.dumps(k))
        res = json.loads((d / 'results.json').read_text())
        delta = res[0]['results']['resource_window']['cache_ext_reclaim_stat']['delta']
        if k.get('variant') == 'L1S1NF':
            # The -l1s1nf stat file has no node counters.
            del delta['node_api_calls'], delta['node_alloc_fail_folios']
        delta.update(ce)
        (d / 'results.json').write_text(json.dumps(res))
        if meta_missing is not None:
            log = next(d.glob('direct_s3fifo/*/policy.log'))
            log.write_text(log.read_text().replace('main_negative_updates=0',
                                                   f'main_negative_updates=0 cb_meta_missing={meta_missing}'))
        return ana.arm_metrics(d, arm, HASHES, 15)

    def test_nf_arms(self):
        r = self.metrics('s3fifo_lruvec', forced=10, forced_first_scanned=4, meta_missing=0)
        self.assertEqual((r['shortfall_mode'], r['kernel_variant'], r['backend'], r['cb_meta_missing']),
                         (1, 'L1S1NF', 1, 0))
        r = self.metrics('s3fifo_lruvec_retry', forced=10, forced_first_scanned=4, retry_calls=2)
        self.assertEqual((r['shortfall_mode'], r['retry_calls'], r['cb_meta_missing']), (2, 2, None))
        self.assertEqual(self.metrics('fifo_lruvec', forced=10)['shortfall_mode'], 1)
        self.assertEqual(self.metrics('base')['shortfall_mode'], 1)

    def test_nf_validation(self):
        cases = [(dict(arm='s3fifo_lruvec', forced=10), 'no list order set at init'),
                 (dict(arm='s3fifo_lruvec_cap_idorder', forced=10, forced_first_scanned=5), 'without a list order'),
                 (dict(arm='s3fifo_node'), 'does not exist on the -l1s1nf kernel'),
                 (dict(arm='s3fifo_lruvec_cap'), 'does not exist on the -l1s1nf kernel'),
                 (dict(arm='fifo_lruvec', kernel={'variant': 'L1S1NF', 'backend': 1, 'shortfall_mode': 1}),
                  'has a backend field'),
                 (dict(arm='fifo_lruvec', kernel={'variant': 'L1S1NF', 'shortfall_mode': 0}),
                  'was 0 before the arm, not 1'),
                 (dict(arm='s3fifo_lruvec', meta_missing=3), 'cb_meta_missing 3')]
        for kw, msg in cases:
            with self.subTest(msg=msg), self.assertRaisesRegex(RuntimeError, msg):
                self.metrics(**kw)

    def test_fifo_cap_arm_on_l1s1(self):
        r = self.metrics('fifo_lruvec_cap', kernel={'variant': 'L1S1', 'backend': 1, 'shortfall_mode': 1},
                         forced=10)
        self.assertEqual((r['shortfall_mode'], r['backend']), (1, 1))
        with self.assertRaisesRegex(RuntimeError, 'without a list order'):
            self.metrics('fifo_lruvec_cap', kernel={'variant': 'L1S1', 'backend': 1, 'shortfall_mode': 1},
                         forced=10, forced_first_scanned=3)

    def test_nf_trace_pairs(self):
        tdir = Path(self.tmp.name) / 'src2_0'
        tdir.mkdir()
        i = 0
        for _ in range(2):
            for arm in NF_ARMS:
                i += 1
                name = f'{i:02d}_{arm}'
                tab.make_arm(tdir, name, arm, HASHES, cpu_usec=4000 + i)
                (tdir / f'{name}.kernel.before.json').write_text(
                    json.dumps({'variant': 'L1S1NF', 'shortfall_mode': ana.ARM_MODE_NF[arm]}))
        r = ana.analyse_trace(tdir, HASHES, 15)
        self.assertEqual(r['errors'], [])
        self.assertIn('s3fifo_lruvec_retry_vs_s3fifo_lruvec', r['comparisons'])
        self.assertIn('s3fifo_lruvec_vs_s3fifo_lruvec_cap_idorder', r['comparisons'])
        self.assertNotIn('s3fifo_lruvec_cap_vs_s3fifo_lruvec', r['comparisons'])
        v = ana.verdicts([r])
        self.assertEqual(v['overall'], 'not applicable')
        self.assertEqual(set(v['l1s1nf']['mode2_vs_mode1']), {'src2_0'})

    def test_nf_verdicts(self):
        res = [dict(trace='src2_0', arms=[dict(kernel_variant='L1S1NF')],
                    comparisons={'s3fifo_lruvec_retry_vs_s3fifo_lruvec': comp(refault='not resolved'),
                                 's3fifo_lruvec_vs_s3fifo_lruvec_cap_idorder': comp()})]
        v = ana.verdicts(res)
        self.assertEqual(v['overall'], 'not applicable')
        self.assertEqual(v['l1s1nf']['mode2_vs_mode1']['src2_0']['refault_test'], 'not resolved')
        self.assertEqual(v['l1s1nf']['order_vs_idorder']['src2_0']['refault_test'], 'lower')
        self.assertNotIn('structure', v)

    def test_fifo_cap_verdict(self):
        def verdict(table):
            return ana.fifo_cap_verdict(lambda name: table.get(name, {}))['verdict']
        name = 'fifo_lruvec_cap_vs_fifo_lruvec'
        self.assertEqual(verdict({name: {t: comp('not resolved', 'not resolved') for t in ana.EQUIV_TRACES}}),
                         'equal')
        self.assertEqual(verdict({name: {'hm_0': comp(ref=-2.0), 'web_0': comp(), 'src2_1': comp()}}), 'differs')
        self.assertEqual(verdict({name: {'hm_0': comp()}}), 'incomplete')
        self.assertEqual(verdict({}), 'not run')


class Checks(unittest.TestCase):
    BUILD = {'kernel_increment': 'l1s1nf',
             'variants': {n: {'l1s1_policy_patch': True, 'l1s1nf_policy_patch': True}
                          for n in ('fifo', 's3fifo_shadow_l1', 's3fifo_audit_l1', 'torture', 'torture_never',
                                    'torture_partial8', 'reject')}}

    def test_smoke_cases_without_node_backend(self):
        names = {c['name'] for c in lc.smoke_cases(node=False)}
        self.assertEqual(names, {'fifo_b1', 's3fifo_shadow_l1_b1', 's3fifo_audit_l1_b1'})
        self.assertIn('fifo_b0', {c['name'] for c in lc.smoke_cases()})

    def test_annotate(self):
        smoke = {c['name']: c for c in lc.annotate_l1s1(lc.smoke_cases(node=False), self.BUILD, 1)}
        self.assertTrue(smoke['s3fifo_shadow_l1_b1'].get('expect_forced_order'))
        self.assertFalse(smoke['fifo_b1'].get('expect_forced_order'))
        torture = {c['name']: c for c in lc.annotate_l1s1(lc.torture_cases(), self.BUILD, 2)}
        self.assertTrue(torture['never_evict'].get('expect_order_probes'))
        self.assertEqual({c['shortfall_mode'] for c in torture.values()}, {2})

    def test_meta_missing_and_reject(self):
        log = ('[S3FIFO accounting] revision=12 mode=B phase=periodic small=1 main=2 cb_meta_missing=0\n'
               '[S3FIFO accounting] revision=12 mode=B phase=final small=1 main=2 cb_meta_missing=4\n')
        self.assertEqual(lc.meta_missing(log), 4)
        self.assertIsNone(lc.meta_missing('[S3FIFO accounting] revision=12 phase=final small=1\n'))
        case = dict(name='s3fifo_shadow_l1_b1', backend=1, workload='read2', shortfall_mode=1)
        self.assertTrue(lc.evaluate(case, result(cb_meta_missing=0))['no_cb_meta_missing'])
        self.assertFalse(lc.evaluate(case, result(cb_meta_missing=4))['no_cb_meta_missing'])
        self.assertNotIn('no_cb_meta_missing', lc.evaluate(case, result(cb_meta_missing=None)))
        ok = lc.reject_result(0, '[l1s1nf reject] load=-13 verdict=rejected\n')
        self.assertTrue(all(ok.values()))
        self.assertFalse(lc.reject_result(1, '[l1s1nf reject] load=0 verdict=loaded\n')['verifier_rejected'])
        self.assertFalse(any(lc.reject_result(2, '').values()))

    def run_checks(self, *args):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'manifest.json').write_text(json.dumps(self.BUILD))
            return subprocess.run([sys.executable, '-B', str(SCRIPTS / 'l1_checks.py'), 'smoke',
                                   '--policy-build', tmp, '--run-id', 'unittest', *args],
                                  capture_output=True, text=True, timeout=60)

    def test_cli_modes(self):
        p = self.run_checks()
        self.assertEqual(p.returncode, 0, p.stderr)
        cases = json.loads(p.stdout)['cases']
        self.assertEqual({c['shortfall_mode'] for c in cases}, {1})
        self.assertFalse([c for c in cases if c['backend'] == 0])
        p = self.run_checks('--shortfall-mode', '0')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('does not exist on -l1s1nf', p.stderr)
        p = self.run_checks('--shortfall-mode', '2')
        self.assertEqual({c['shortfall_mode'] for c in json.loads(p.stdout)['cases']}, {2})


if __name__ == '__main__':
    unittest.main()
