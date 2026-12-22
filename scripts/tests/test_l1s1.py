"""Reclaim-shortfall increment (l1s1, scripts/L1_SHORTFALL_PROPOSAL.en.md) in the scripts: the
helper's build variants, the A/B runner's l1s1 arms (with a stub `uname`), the analyser's mode and
order checks and shortfall verdict, and the smoke/torture checks. No host access."""
import json
import os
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
import l1_checks as lc  # noqa: E402
import lruvec_l1s1 as s1  # noqa: E402
import test_l1_ab as tab  # noqa: E402
from test_l1_ab import fake_uname  # noqa: E402

L1S1_RELEASE = '6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1'
SHADOW = 'S3FIFO_GHOST_BACKEND=shadow'


class Helper(unittest.TestCase):
    def test_release_names(self):
        self.assertEqual(s1.RELEASE, L1S1_RELEASE)
        self.assertEqual(lc.RELEASE_L1S1, L1S1_RELEASE)
        self.assertEqual(lc.RELEASE_L1S1_DEBUG, L1S1_RELEASE + 'dbg')

    def test_variants_match_runner_and_checks(self):
        v = s1.POLICY_VARIANTS
        # The A/B object keeps its name and make arguments; only the l1s1 patch marks it.
        self.assertEqual(v['s3fifo_shadow_l1'][:3], (True, True, [SHADOW]))
        self.assertEqual(v['s3fifo_shadow_l1_idorder'][:3], (True, True, [SHADOW, 'S3FIFO_FORCED_ORDER=0']))
        self.assertEqual(v['s3fifo_shadow_c1'][:2], (False, False))
        self.assertEqual(v['fifo'][:2], (False, False))
        self.assertEqual(v['torture'][:2], (True, True))
        for name in lc.ORDER_VARIANTS:
            self.assertTrue(v[name][1], name)
        self.assertEqual(set(s1.TORTURE_WRAPPERS), {'torture_never', 'torture_partial8'})


def l1s1_build(root, l1s1=True):
    """Rewrite the fake build as an l1s1 (or plain L1) build with the idorder variant."""
    tab.shutil.rmtree(root / 'build')
    tab.fake_build(root, {'fifo': (False, []),
                          's3fifo_shadow_l1': (True, [SHADOW, tab.WINDOW]),
                          's3fifo_shadow_l1_idorder': (True, [SHADOW, 'S3FIFO_FORCED_ORDER=0', tab.WINDOW]),
                          's3fifo_shadow_c1': (False, [SHADOW, tab.WINDOW])})
    man = json.loads((root / 'build/manifest.json').read_text())
    for name, v in man['variants'].items():
        v['l1s1_policy_patch'] = l1s1 and v['l1_policy_patch']
    (root / 'build/manifest.json').write_text(json.dumps(man))


class Runner(unittest.TestCase):
    ARMS = 's3fifo_lruvec,s3fifo_lruvec_cap,s3fifo_lruvec_retry,s3fifo_lruvec_cap_idorder'

    def run_in(self, root, env, *args):
        return subprocess.run(['bash', str(root / 'scripts' / 'run_l1_ab.sh'), '--policy-build', 'build',
                               '--traces', 'web_0', '--cycles', '1', '--no-warmup', '--run-id',
                               f'unittest_l1s1_{os.getpid()}', *args],
                              cwd=root, env=env, capture_output=True, text=True, timeout=60)

    def test_l1s1_arms_set_their_mode_and_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            l1s1_build(root)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE), '--arms', self.ARMS)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            arms = [l for l in p.stdout.splitlines() if l.startswith('[Arm] web_0/')]
            self.assertEqual(len(arms), 8)
            want = {'s3fifo_lruvec': ('1', '0', 's3fifo_shadow_l1'),
                    's3fifo_lruvec_cap': ('1', '1', 's3fifo_shadow_l1'),
                    's3fifo_lruvec_retry': ('1', '2', 's3fifo_shadow_l1'),
                    's3fifo_lruvec_cap_idorder': ('1', '1', 's3fifo_shadow_l1_idorder')}
            for line in arms:
                arm = line.split()[1].split('/')[1].split('_', 1)[1]
                backend, mode, variant = want[arm]
                self.assertEqual(tab.arg(line, 'backend'), backend, line)
                self.assertEqual(tab.arg(line, 'shortfall_mode'), mode, line)
                self.assertIn(f'build/{variant}/policies/cache_ext_s3fifo.out', line)

    def test_l1s1_arms_need_the_l1s1_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            l1s1_build(root)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE[:-2]), '--arms', 's3fifo_lruvec,s3fifo_lruvec_cap')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("Arm 's3fifo_lruvec_cap' needs the -l1s1 kernel", p.stderr)

    def test_build_must_match_the_kernel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            l1s1_build(root, l1s1=False)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE), '--arms', 's3fifo_node,s3fifo_lruvec')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('s3fifo_shadow_l1: l1s1 policy patch missing', p.stderr)
        with tempfile.TemporaryDirectory() as tmp:
            root = tab.fake_root(tmp)
            l1s1_build(root)
            p = self.run_in(root, fake_uname(tmp, L1S1_RELEASE[:-2]), '--arms', 's3fifo_node,s3fifo_lruvec')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('s3fifo_shadow_l1: l1s1 policy patch applied', p.stderr)


HASHES = dict(tab.HASHES, s3fifo_shadow_l1_idorder='d' * 64)


class Analyser(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name) / 'src2_0'
        self.t.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def metrics(self, arm, mode=None, forced=0, **ce):
        name = f'01_{arm}'
        d = tab.make_arm(self.t, name, arm, HASHES, forced=forced)
        k = json.loads((self.t / f'{name}.kernel.before.json').read_text())
        k['shortfall_mode'] = ana.ARM_MODE[arm] if mode is None else mode
        (self.t / f'{name}.kernel.before.json').write_text(json.dumps(k))
        res = json.loads((d / 'results.json').read_text())
        res[0]['results']['resource_window']['cache_ext_reclaim_stat']['delta'].update(ce)
        (d / 'results.json').write_text(json.dumps(res))
        return ana.arm_metrics(d, arm, HASHES, 15)

    def test_modes_and_counters(self):
        r = self.metrics('s3fifo_lruvec_retry', forced=10, forced_first_scanned=7, retry_calls=3,
                         retry_requested=5, retry_pages=4)
        self.assertEqual((r['shortfall_mode'], r['forced_first_scanned'], r['retry_calls'],
                          r['retry_requested'], r['retry_pages']), (2, 7, 3, 5, 4))
        r = self.metrics('s3fifo_lruvec_cap_idorder', forced=10)
        self.assertEqual(r['shortfall_mode'], 1)

    def test_validation(self):
        cases = [(dict(arm='s3fifo_lruvec_cap', mode=0, forced=10, forced_first_scanned=5),
                  'cache_ext_shortfall_mode was 0 before the arm, not 1'),
                 (dict(arm='s3fifo_lruvec_cap', forced=10), 'no list order set at init'),
                 (dict(arm='s3fifo_lruvec_cap', forced=10, forced_first_scanned=5, retry_calls=1),
                  'second policy calls outside shortfall mode 2'),
                 (dict(arm='s3fifo_lruvec', forced=10, forced_first_scanned=5), 'without a list order'),
                 (dict(arm='s3fifo_lruvec_cap_idorder', forced=10, forced_first_scanned=5),
                  'without a list order')]
        for i, (kw, msg) in enumerate(cases):
            with self.subTest(msg=msg):
                self.t = Path(self.tmp.name) / f't{i}'
                self.t.mkdir()
                with self.assertRaisesRegex(RuntimeError, msg):
                    self.metrics(**kw)

    def test_old_runs_without_a_mode_still_pass(self):
        d = tab.make_arm(self.t, '01_s3fifo_lruvec', 's3fifo_lruvec', HASHES, forced=10)
        self.assertEqual(ana.arm_metrics(d, 's3fifo_lruvec', HASHES, 15)['shortfall_mode'], 0)

    def test_refault_and_read_tests(self):
        def group(refaults, reads):
            rows = [dict(name=str(i), rate=1000.0, cpu_us_req=4.0, refault=r, dev_read_gib=g)
                    for i, (r, g) in enumerate(zip(refaults, reads))]
            return ana.group_summary(rows, None)
        a = group([28000 + i for i in range(6)], [1.30 + i / 100 for i in range(6)])
        b = group([26000 + i for i in range(6)], [1.20 + i / 100 for i in range(6)])
        c = ana.compare(a, b)
        self.assertEqual((c['refault_test']['verdict'], c['dev_read_test']['verdict']), ('lower', 'lower'))
        self.assertEqual(c['cpu_test']['verdict'], 'not resolved')

    def test_shortfall_verdict(self):
        def comp(refault='lower', reads='lower', cpu='not resolved'):
            t = lambda v: dict(verdict=v, p=0.002)  # noqa: E731
            return dict(refault_pct=-5.0, refault_test=t(refault), dev_read_pct=-1.0, dev_read_test=t(reads),
                        cpu_pct=0.1, cpu_test=t(cpu), rate_pct=0.2, rate_test=t('not resolved'),
                        forced_pages=dict(a=6325, b=40))

        def verdict(table):
            return ana.shortfall_verdict(lambda name: table.get(name, {}))
        good = {'s3fifo_lruvec_retry_vs_s3fifo_lruvec': {'src2_0': comp(), 'prxy_0': comp(), 'proj_3': comp('higher')},
                's3fifo_lruvec_cap_vs_s3fifo_lruvec': {'src2_0': comp(reads='higher'), 'prxy_0': comp()}}
        v = verdict(good)
        self.assertEqual((v['mode2'], v['mode1']), ('adopt', 'adopt'))
        bad_cpu = dict(good, s3fifo_lruvec_retry_vs_s3fifo_lruvec=dict(good['s3fifo_lruvec_retry_vs_s3fifo_lruvec'],
                                                                       proj_3=comp(cpu='higher')))
        self.assertEqual(verdict(bad_cpu)['mode2'], 'not adopted')
        no_reads = {'s3fifo_lruvec_retry_vs_s3fifo_lruvec': {'src2_0': comp(reads='not resolved'), 'prxy_0': comp()}}
        self.assertEqual(verdict(no_reads)['mode2'], 'not adopted')
        self.assertEqual(verdict({'s3fifo_lruvec_retry_vs_s3fifo_lruvec': {'src2_0': comp()}})['mode2'], 'incomplete')
        self.assertEqual(verdict({})['mode2'], 'not run')


def result(**kw):
    r = {'stat_before': {}, 'stat_mid': {}, 'stat_after': {}, 'events_before': {},
         'events_after': {}, 'bad_dmesg': [], 'dmesg': [], 'attached': True,
         'loader_exits': [0], 'loader_exit': 0}
    r.update(kw)
    return r


class Checks(unittest.TestCase):
    BUILD = {'kernel_increment': 'l1s1',
             'variants': {'fifo': {'l1s1_policy_patch': False}, 's3fifo_shadow_l1': {'l1s1_policy_patch': True},
                          's3fifo_audit_l1': {'l1s1_policy_patch': True}, 'torture': {'l1s1_policy_patch': True},
                          'torture_never': {'l1s1_policy_patch': True},
                          'torture_partial8': {'l1s1_policy_patch': True}}}

    def test_order_line(self):
        log = ('[L1 torture] attach=ok\n'
               '[L1 torture] final mode=0 init_calls=1 lists_created=1 first_failed_list=0 added=5 '
               'add_failed=0 evict_calls=4 requested=128 returned=0 iter_errors=0\n'
               '[L1 torture] final order_init=0 order_again=-114 order_late=-1\n')
        self.assertEqual(lc.order_line(log), {'order_init': 0, 'order_again': -114, 'order_late': -1})
        self.assertEqual(lc.torture_line(log)['evict_calls'], 4)

    def test_annotate(self):
        smoke = {c['name']: c for c in lc.annotate_l1s1(lc.smoke_cases(), self.BUILD, 1)}
        self.assertTrue(smoke['s3fifo_shadow_l1_b1'].get('expect_forced_order'))
        self.assertTrue(smoke['s3fifo_audit_l1_b1'].get('expect_forced_order'))
        self.assertFalse(smoke['s3fifo_shadow_l1_b0'].get('expect_forced_order'))
        self.assertFalse(smoke['fifo_b1'].get('expect_forced_order'))
        self.assertEqual({c['shortfall_mode'] for c in smoke.values()}, {1})
        smoke0 = {c['name']: c for c in lc.annotate_l1s1(lc.smoke_cases(), self.BUILD, 0)}
        self.assertFalse(smoke0['s3fifo_shadow_l1_b1'].get('expect_forced_order'))
        torture = {c['name']: c for c in lc.annotate_l1s1(lc.torture_cases(), self.BUILD, 0)}
        for name in ('never_evict', 'partial_8_of_32', 'lists_8_fails', 'lists_7_cycles'):
            self.assertTrue(torture[name].get('expect_order_probes'), name)
        self.assertFalse(torture['dirty_writeback'].get('expect_order_probes'))

    def test_order_probe_checks(self):
        case = dict(name='never_evict', backend=1, workload='read2', expect_order_probes=True, shortfall_mode=0)
        ok = dict(order={'order_init': 0, 'order_again': -114, 'order_late': -1},
                  torture_stats={'evict_calls': 3})
        c = lc.evaluate(case, result(**ok))
        self.assertTrue(c['order_init_0'] and c['order_again_ealready'] and c['order_late_eperm'])
        self.assertTrue(c['no_retry_calls'] and c['no_forced_first_scanned'])
        c = lc.evaluate(case, result(order={'order_init': 0, 'order_again': 0, 'order_late': 1},
                                     torture_stats={'evict_calls': 3}))
        self.assertFalse(c['order_again_ealready'] or c['order_late_eperm'])
        # No evict_folios call: the late probe never ran.
        c = lc.evaluate(case, result(order={'order_init': 0, 'order_again': -114, 'order_late': 1},
                                     torture_stats={'evict_calls': 0}))
        self.assertTrue(c['order_late_eperm'])

    def test_mode_checks(self):
        case = dict(name='s3fifo_shadow_l1_b1', backend=1, workload='read2+dirty', expect_forced_order=True,
                    shortfall_mode=1)
        r = result(stat_before={'forced_scanned': 0, 'forced_first_scanned': 0, 'retry_calls': 0},
                   stat_after={'forced_scanned': 10, 'forced_first_scanned': 0, 'retry_calls': 2})
        c = lc.evaluate(case, r)
        self.assertFalse(c['forced_from_first_list'])
        self.assertFalse(c['no_retry_calls'])
        r['stat_after'].update(forced_first_scanned=4, retry_calls=0)
        c = lc.evaluate(case, r)
        self.assertTrue(c['forced_from_first_list'] and c['no_retry_calls'])
        c = lc.evaluate(dict(case, shortfall_mode=2), result(stat_after={'retry_calls': 9}))
        self.assertNotIn('no_retry_calls', c)
        # Old (-l1) cases carry no mode: no l1s1 checks.
        c = lc.evaluate(dict(name='fifo_b1', backend=1, workload='read2'), result())
        self.assertFalse({'no_retry_calls', 'forced_from_first_list', 'order_init_0'} & set(c))


if __name__ == '__main__':
    unittest.main()
