"""L1 A/B (scripts/run_l1_ab.sh, scripts/analyze_l1_ab.py): the runner's arm order, argument checks,
manifest checks and dry run in a throwaway tree with a stub harness; the analyser on synthetic arm
directories. Nothing here touches the real host."""
from collections import Counter
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import analyze_l1_ab as ana  # noqa: E402

RUNNER = SCRIPTS / 'run_l1_ab.sh'
PLANNER = SCRIPTS / 'settle_cgroup_plan.py'
REAL_CONFIG = SCRIPTS.parent / 'eval' / 'blocks' / 'blocks_config.py'
L1_RELEASE = '6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1'
ALL = ['base', 'fifo_node', 'fifo_lruvec', 's3fifo_node', 's3fifo_lruvec', 's3fifo_c1_node']
TEST_WSS = {'web_0': 7_847_000_000, 'prxy_0': 945_000_000, 'hm_0': 2_000_000_000}
WINDOW = 'S3FIFO_GHOST_WINDOW=4000000'


def save_json(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(data))


def fake_uname(tmp, release):
    """Select the runner's kernel branch only in the test subprocess."""
    b = Path(tmp) / 'bin'
    b.mkdir(exist_ok=True)
    u = b / 'uname'
    u.write_text('#!/bin/sh\nif [ "$1" = "-r" ]; then echo %s; else exec /usr/bin/env -u PATH uname "$@"; fi\n'
                 % release)
    u.chmod(u.stat().st_mode | stat.S_IXUSR)
    return dict(os.environ, PATH=f'{b}:{os.environ["PATH"]}')


def runner(*args, cwd=None):
    # Both the arm order and the policy manifest in these tests target plain L1.
    script = RUNNER if cwd is None else Path(cwd) / 'scripts' / RUNNER.name
    with tempfile.TemporaryDirectory() as tmp:
        return subprocess.run(['bash', str(script), *args], cwd=cwd, env=fake_uname(tmp, L1_RELEASE),
                              capture_output=True, text=True, timeout=60)


def fake_build(root, variants=None):
    """A policy build with the three A/B variants; returns {variant: loader sha256}."""
    variants = variants or {'fifo': (False, []),
                            's3fifo_shadow_l1': (True, ['S3FIFO_GHOST_BACKEND=shadow', WINDOW]),
                            's3fifo_shadow_c1': (False, ['S3FIFO_GHOST_BACKEND=shadow', WINDOW])}
    man = {'variants': {}}
    hashes = {}
    for name, (port, args) in variants.items():
        stem = 'cache_ext_fifo' if name == 'fifo' else 'cache_ext_s3fifo'
        pol = root / 'build' / name / 'policies'
        pol.mkdir(parents=True)
        arts = {}
        for f, data in ((stem + '.out', f'loader {name}'.encode()), (stem + '.bpf.o', f'obj {name}'.encode())):
            (pol / f).write_bytes(data)
            arts[f] = hashlib.sha256(data).hexdigest()
        hashes[name] = arts[stem + '.out']
        man['variants'][name] = {'l1_policy_patch': port, 'make_args': args, 'artifacts': arts}
    save_json(root / 'build' / 'manifest.json', man)
    return hashes


def fake_root(tmp, variants=None):
    """The runner and cgroup planner in a throwaway tree with a stub harness (it logs the settle
    delay and its arguments) and a blocks_config.py that runs the real one on a test WSS table."""
    root = Path(tmp)
    (root / 'scripts').mkdir()
    shutil.copy(RUNNER, root / 'scripts' / RUNNER.name)
    shutil.copy(PLANNER, root / 'scripts' / PLANNER.name)
    data = root / 'data' / 'msr'
    data.mkdir(parents=True)
    (data / 'msr_wss.csv').write_text('trace,wss_bytes\n' + ''.join(f'{t},{w}\n' for t, w in TEST_WSS.items()))
    for t in TEST_WSS:
        (data / f'{t}.csv').write_text('')
    blocks = root / 'eval' / 'blocks'
    blocks.mkdir(parents=True)
    (blocks / 'blocks_config.py').write_text(
        'import runpy, sys\n'
        f'DATA = {str(data)!r}\n'
        'args = sys.argv[1:]\n'
        'for flag, value in (("--data-dir", DATA), ("--wss-csv", DATA + "/msr_wss.csv")):\n'
        '    if flag in args:\n'
        '        args[args.index(flag) + 1] = value\n'
        f'sys.argv = [{str(REAL_CONFIG)!r}] + args\n'
        f'runpy.run_path({str(REAL_CONFIG)!r}, run_name="__main__")\n')
    (blocks / 'a_single_policy_compare.sh').write_text(
        'echo "settle=${BLOCKS_SETTLE_SECONDS:-none} $*" >> harness_args.txt\n')
    fake_build(root, variants)
    return root


def arg(line, key):
    return next(x.split('=', 1)[1] for x in line.split() if x.startswith(key + '='))


class Order(unittest.TestCase):
    def order(self, *args):
        p = runner('--print-order', *args)
        self.assertEqual(p.returncode, 0, p.stderr)
        return p.stdout.split()

    def test_default_order_is_mirrored_and_balanced(self):
        o = self.order()
        self.assertEqual(o[0], 'warmup')
        timed = o[1:]
        self.assertEqual(len(timed), 2 * 2 * len(ALL))
        self.assertEqual(Counter(timed), {a: 4 for a in ALL})
        for c in range(2):
            cycle = timed[c * 12:(c + 1) * 12]
            self.assertEqual(cycle[:6], cycle[6:][::-1])
            pos = {a: sum(i for i, x in enumerate(cycle) if x == a) / 2 for a in ALL}
            self.assertEqual(set(pos.values()), {5.5})
        self.assertEqual(timed[:6], ALL)
        self.assertEqual(timed[12:18], ALL[3:] + ALL[:3])

    def test_compared_arms_stay_adjacent(self):
        timed = self.order()[1:]
        for c in range(2):
            first = timed[c * 12:c * 12 + 6]
            for a, b in (('fifo_node', 'fifo_lruvec'), ('s3fifo_node', 's3fifo_lruvec')):
                self.assertEqual(abs(first.index(a) - first.index(b)), 1)

    def test_two_arms_give_abba_then_baab(self):
        self.assertEqual(self.order('--arms', 'fifo_node,fifo_lruvec', '--no-warmup'),
                         'fifo_node fifo_lruvec fifo_lruvec fifo_node fifo_lruvec fifo_node fifo_node fifo_lruvec'.split())

    def test_bad_arguments_rejected(self):
        for args, msg in ((['--arms', 'fifo_node,nope'], "Unknown arm 'nope'"),
                          (['--arms', 'fifo_node,fifo_node'], 'Arms must be distinct'),
                          (['--arms', 'fifo_node'], 'at least two arms'),
                          (['--delay', '11'], 'Invalid --delay'), (['--delay', '601'], 'Invalid --delay'),
                          (['--delay', '1.5'], 'Invalid --delay'), (['--pct', '0'], 'Invalid --pct'),
                          (['--max-cgroup-mib', '32'], 'Invalid --max-cgroup-mib'),
                          (['--cycles', '0'], 'Invalid cycles'), (['--cycles', '9'], 'Too many arms'),
                          (['--run-id', '../x'], 'Invalid run id'), (['--bogus'], 'Unknown argument')):
            with self.subTest(args=args):
                p = runner('--print-order', *args)
                self.assertEqual(p.returncode, 2, p.stdout)
                self.assertIn(msg, p.stderr)

    def test_help(self):
        p = runner('--help')
        self.assertEqual(p.returncode, 0)
        for word in ('--arms', '--delay', 's3fifo_c1_node', 'default 15', 'Plan §7.5 alone'):
            self.assertIn(word, p.stdout)


class DryRun(unittest.TestCase):
    def dry_run(self, *extra, variants=None, traces='web_0,prxy_0'):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_root(tmp, variants)
            p = runner('--policy-build', 'build', '--traces', traces, '--cycles', '1',
                       '--run-id', f'unittest_dry_{os.getpid()}', *extra, cwd=root)
            made_results = (root / 'results').exists()
            log = root / 'harness_args.txt'
            return p, made_results, log.read_text().splitlines() if log.exists() else []

    def test_every_arm_gets_its_loader_stage_and_delay(self):
        p, made, lines = self.dry_run()
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(made, 'a dry run must not create the run directory')
        self.assertEqual(len(lines), 2 * (1 + 12))
        web = [l for l in lines if ' msr web_0 ' in l]
        order = runner('--print-order', '--cycles', '1').stdout.split()
        want = {'base': ('fifo', 'build/fifo/policies/cache_ext_fifo.out'),
                'fifo_node': ('fifo', 'build/fifo/policies/cache_ext_fifo.out'),
                'fifo_lruvec': ('fifo', 'build/fifo/policies/cache_ext_fifo.out'),
                's3fifo_node': ('s3fifo', 'build/s3fifo_shadow_l1/policies/cache_ext_s3fifo.out'),
                's3fifo_lruvec': ('s3fifo', 'build/s3fifo_shadow_l1/policies/cache_ext_s3fifo.out'),
                's3fifo_c1_node': ('s3fifo', 'build/s3fifo_shadow_c1/policies/cache_ext_s3fifo.out')}
        for i, (arm, line) in enumerate(zip(order, web)):
            kind = 'base' if arm == 'warmup' else arm
            policy, loader = want[kind]
            self.assertIn(f' msr web_0 {policy} ', line)
            self.assertTrue(arg(line, 'policy_loader').endswith(loader), line)
            self.assertEqual(arg(line, 'skip_policy'), 'true' if kind == 'base' else 'false')
            self.assertEqual(arg(line, 'skip_baseline'), 'false' if kind == 'base' else 'true')
            self.assertEqual(arg(line, 'settle'), 'none' if arm == 'warmup' else '15')
            self.assertEqual(arg(line, 'dry_run'), 'true')
            self.assertTrue(arg(line, 'results_dir').endswith(f'/web_0/{i:02d}_{arm}'))
            for k, v in (('perf_mode', 'none'), ('mglru', 'off'), ('cpu', '1'), ('workers', '1'),
                         ('replay_dispatch', 'async-single'), ('host_snapshots', 'true'), ('cgroup_pct', '50')):
                self.assertEqual(arg(line, k), v, k)
        backends = [l.split('backend=')[1].split()[0] for l in p.stdout.splitlines()
                    if l.startswith('[Arm] web_0/')]
        self.assertEqual(backends, ['1' if a in ('fifo_lruvec', 's3fifo_lruvec') else '0' for a in order])

    def test_delay_pct_and_arm_subset(self):
        p, _, lines = self.dry_run('--delay', '30', '--pct', '25', '--arms', 'fifo_node,fifo_lruvec',
                                   '--no-warmup', traces='hm_0',
                                   variants={'fifo': (False, [])})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(len(lines), 4)
        self.assertEqual({arg(l, 'settle') for l in lines}, {'30'})
        self.assertEqual({arg(l, 'cgroup_pct') for l in lines}, {'25'})

    def test_manifest_problems_stop_the_run(self):
        good_l1 = (True, ['S3FIFO_GHOST_BACKEND=shadow', WINDOW])
        cases = {
            'L1 policy patch applied': {'fifo': (False, []), 's3fifo_shadow_l1': good_l1,
                                        's3fifo_shadow_c1': (True, ['S3FIFO_GHOST_BACKEND=shadow', WINDOW])},
            'differ in ghost window': {'fifo': (False, []), 's3fifo_shadow_l1': good_l1,
                                       's3fifo_shadow_c1': (False, ['S3FIFO_GHOST_BACKEND=shadow',
                                                                    'S3FIFO_GHOST_WINDOW=8000000'])},
            'unexpected make args for fifo': {'fifo': (False, ['X=1']), 's3fifo_shadow_l1': good_l1,
                                              's3fifo_shadow_c1': (False, ['S3FIFO_GHOST_BACKEND=shadow', WINDOW])},
            'manifest has no variant: s3fifo_shadow_c1': {'fifo': (False, []), 's3fifo_shadow_l1': good_l1}}
        for msg, variants in cases.items():
            with self.subTest(msg=msg):
                p, made, lines = self.dry_run(variants=variants)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn(msg, p.stderr)
                self.assertEqual(lines, [])
                self.assertFalse(made)

    def test_changed_artifact_stops_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_root(tmp)
            (root / 'build/s3fifo_shadow_c1/policies/cache_ext_s3fifo.bpf.o').write_bytes(b'changed')
            p = runner('--policy-build', 'build', '--traces', 'web_0', '--run-id', 'x', cwd=root)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn('artifact differs from manifest', p.stderr)

    def test_real_policy_build_passes_the_manifest_check(self):
        build = SCRIPTS.parent / 'results/analysis/lruvec_l1/policies_r2_w4000000'
        if not (build / 'fifo/policies/cache_ext_fifo.out').exists():
            self.skipTest('policy build not present')
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_root(tmp)
            shutil.rmtree(root / 'build')
            (root / 'build').symlink_to(build)
            p = runner('--policy-build', 'build', '--traces', 'web_0', '--cycles', '1', '--run-id', 'x', cwd=root)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


# ---------------------------------------------------------------------------------------------
# Analyser
# ---------------------------------------------------------------------------------------------

FIFO_LOG = ('Press Ctrl-C to exit...\n'
            '[FIFO stats] evict_calls=10 requested=160 returned=150 returned/requested=93.75% cb_evict=150\n')
S3_LOG = ('S3FIFO ghost_key=scalar\n'
          'S3FIFO ghost_backend=native_shadow_c1 window=4000000 (pages, native clock)\n'
          '[S3FIFO accounting] revision=12 mode=B phase=final small=10 main=90 add_fail_total=0 '
          'pre_add_node_missing=0 accessed_node_missing=0 small_negative_updates=0 main_negative_updates=0\n'
          '[S3FIFO shadow] phase=final window=4000000 shadow_hit={hit} shadow_far={far} shadow_foreign=0 '
          'shadow_write=0\n')


def kmsg_for(arm, backend=None, drain=True, extra=()):
    backend = ana.ARMS[arm][2] if backend is None else backend
    if arm == 'base':
        return ['[ 1.0] vmscan: cache_ext reclaim OK: scan_budget=31', *extra]
    lines = ['[ 1.0] cache_ext: Cgroup x is a cache_ext cgroup', f'[ 1.1] cache_ext: Calling init (backend {backend})',
             '[ 1.2] cache_ext: Registering struct ops', '[ 9.0] cache_ext: Unregistering struct ops',
             '[ 9.0] cache_ext: unreg: Memcg pointer: 0000']
    if backend == 1 and drain:
        lines.append('[ 9.1] cache_ext L1 drain: memcg=12 nid=0 moved=500')
    return lines + list(extra)


def make_arm(tdir, name, arm, hashes, rate=1000.0, cpu_usec=4000, rbytes=2**30, refault=100, pgsteal=10,
             reclaimed=900, forced=0, node_api=0, hit=80, far=20, delay=15, requests=1000, backend=None,
             kmsg=None, policy_sha=None, released_ns=12 * 10**9):
    policy, variant, want = ana.ARMS[arm]
    arm_dir = tdir / name
    stage = 'baseline' if arm == 'base' else f'direct_{policy}'
    art = arm_dir / stage / 'msr-1'
    art.mkdir(parents=True)
    save_json(art / 'run.json', {'status': 'success'})
    save_json(art / 'settle.json', {'status': 'complete', 'errors': [], 'target_s': delay, 'achieved_s': delay + 0.01,
                                    'released_monotonic_ns': released_ns})
    if arm != 'base':
        (art / 'policy.log').write_text(FIFO_LOG if policy == 'fifo' else S3_LOG.format(hit=hit, far=far))
    config = dict(workers=1, cpus=1, perf_mode='none', replay_dispatch='async-single', cgroup_size=2**30)
    if arm == 'base':
        config['policy_mode'] = 'baseline'
    else:
        config['policy_sha256'] = policy_sha or hashes[variant]
    window = dict(errors=[], memory_events={'delta': {'oom': 0, 'oom_kill': 0}},
                  cache_ext_reclaim_stat={'delta': dict(reclaimed_pages=reclaimed, forced_pages=forced,
                                                        forced_scanned=forced, node_api_calls=node_api,
                                                        node_alloc_fail_folios=0, calls=50)},
                  memory_stat_delta=dict(pgsteal=pgsteal, workingset_refault_file=refault),
                  cpu_stat={'delta': dict(usage_usec=cpu_usec, system_usec=cpu_usec // 2)},
                  io_stat={ana.DEV: {'delta': {'rbytes': rbytes}}},
                  memory_psi={'full': {'stall_fraction': 0.01}})
    save_json(arm_dir / 'results.json', [dict(config=config, results=dict(
        requests=requests, request_rate=rate, elapsed_seconds=requests / rate, max_outstanding_requests=64,
        resource_window=window))])
    save_json(tdir / f'{name}.kernel.before.json', {'backend': want if backend is None else backend})
    (tdir / f'{name}.kmsg.txt').write_text('\n'.join(kmsg if kmsg is not None else kmsg_for(arm)) + '\n')
    return arm_dir


HASHES = {'fifo': 'f' * 64, 's3fifo_shadow_l1': 'a' * 64, 's3fifo_shadow_c1': 'c' * 64}


class ArmChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name) / 'hm_0'
        self.t.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def metrics(self, arm, **kw):
        return ana.arm_metrics(make_arm(self.t, f'01_{arm}', arm, HASHES, **kw), arm, HASHES, 15)

    def test_kv_fields_skips_the_ratio(self):
        self.assertEqual(ana.kv_fields('[FIFO stats] evict_calls=3 requested=48 returned=40 '
                                       'returned/requested=83.33% x=-1'),
                         {'evict_calls': 3, 'requested': 48, 'returned': 40, 'x': -1})

    def test_fifo_lruvec_metrics(self):
        r = self.metrics('fifo_lruvec', pgsteal=20, reclaimed=880, forced=100)
        self.assertEqual((r['backend'], r['requests']), (1, 1000))
        self.assertAlmostEqual(r['cpu_us_req'], 4.0)
        self.assertAlmostEqual(r['dev_read_gib'], 1.0)
        self.assertEqual(r['evictions'], 1000)
        self.assertAlmostEqual(r['forced_share'], 0.1)
        self.assertAlmostEqual(r['native_share'], 0.02)
        self.assertEqual((r['fifo_requested'], r['fifo_returned'], r['drain_moved']), (160, 150, 500))

    def test_s3fifo_metrics_and_hit_share(self):
        r = self.metrics('s3fifo_node', hit=75, far=25)
        self.assertAlmostEqual(r['shadow_hit_share'], 0.75)
        self.assertEqual((r['window'], r['drain_moved']), (4000000, None))

    def test_attach_lead(self):
        self.assertAlmostEqual(self.metrics('fifo_node')['attach_lead_s'], 12 - 1.2)
        self.assertIsNone(self.metrics('base')['attach_lead_s'])
        t = make_trace(Path(self.tmp.name), 'web_0', CPU, runs=1)
        make_arm(t, '07_fifo_lruvec', 'fifo_lruvec', HASHES, released_ns=10**8)
        r = ana.analyse_trace(t, HASHES, 15)
        self.assertEqual(r['errors'], [])
        self.assertEqual(r['problems'], ['policy attach logged after the replay was released: 07_fifo_lruvec (-1.10 s)'])

    def test_base_metrics(self):
        r = self.metrics('base')
        self.assertEqual(r['arm'], 'base')
        self.assertNotIn('fifo_requested', r)

    def test_validation_failures(self):
        cases = [('fifo_lruvec', dict(node_api=3), 'node API called 3 times'),
                 ('s3fifo_lruvec', dict(policy_sha='0' * 64), 'loader hash differs'),
                 ('fifo_node', dict(backend=1), 'cache_ext.backend was 1'),
                 ('fifo_node', dict(delay=60), 'settle record not complete'),
                 ('fifo_lruvec', dict(kmsg=kmsg_for('fifo_lruvec', backend=0)), 'expected one attach with backend 1'),
                 ('fifo_lruvec', dict(kmsg=kmsg_for('fifo_lruvec', drain=False)), 'no drain line'),
                 ('fifo_node', dict(kmsg=kmsg_for('fifo_lruvec')), 'expected one attach with backend 0'),
                 ('fifo_node', dict(kmsg=kmsg_for('fifo_node') + ['cache_ext L1 drain: memcg=1 nid=0 moved=0']),
                  'drain line after a node-backend detach'),
                 ('fifo_lruvec', dict(kmsg=kmsg_for('fifo_lruvec') + kmsg_for('fifo_lruvec')), 'found inits [1, 1]'),
                 ('fifo_lruvec', dict(kmsg=kmsg_for('fifo_lruvec', extra=[
                     'cache_ext L1 drain: memcg=1 nid=0 moved=0 tagged_left=2 checked=9'])), 'tagged words'),
                 ('base', dict(kmsg=kmsg_for('fifo_node')), 'a policy attached during the base arm'),
                 ('s3fifo_node', dict(kmsg=kmsg_for('s3fifo_node', extra=['WARNING: CPU: 1 PID: 2 at mm/x.c:1'])),
                  'kernel log: WARNING')]
        for i, (arm, kw, msg) in enumerate(cases):
            with self.subTest(msg=msg):
                d = make_arm(self.t, f'{i:02d}_{arm}', arm, HASHES, **kw)
                with self.assertRaisesRegex(RuntimeError, re.escape(msg)):
                    ana.arm_metrics(d, arm, HASHES, 15)

    def test_loader_hashes(self):
        run = Path(self.tmp.name)
        (run / 'inputs.sha256').write_text(
            f"{'1' * 64}  /root/cache_ext/b/fifo/policies/cache_ext_fifo.out\n"
            f"{'2' * 64}  /root/cache_ext/b/fifo/policies/cache_ext_fifo.bpf.o\n"
            f"{'3' * 64}  /root/cache_ext/b/s3fifo_shadow_l1/policies/cache_ext_s3fifo.out\n"
            f"{'4' * 64}  /root/cache_ext/b/s3fifo_shadow_c1/policies/cache_ext_s3fifo.out\n"
            f"{'5' * 64}  scripts/run_l1_ab.sh\n")
        self.assertEqual(ana.loader_hashes(run), {'fifo': '1' * 64, 's3fifo_shadow_l1': '3' * 64,
                                                  's3fifo_shadow_c1': '4' * 64})


def make_trace(run, trace, cpu, rate=None, rbytes=None, refault=None, runs=2):
    """Arms in the runner's order with per-arm CPU microseconds (for 1000 requests)."""
    tdir = run / trace
    tdir.mkdir(parents=True)
    rate, rbytes, refault = rate or {}, rbytes or {}, refault or {}
    i = 0
    for _ in range(runs):
        for arm in ALL:
            i += 1
            make_arm(tdir, f'{i:02d}_{arm}', arm, HASHES, cpu_usec=cpu[arm] + i, rate=rate.get(arm, 1000.0) + i % 2,
                     rbytes=rbytes.get(arm, 2**30), refault=refault.get(arm, 1000))
    return tdir


CPU = {'base': 3000, 'fifo_node': 4000, 'fifo_lruvec': 3500, 's3fifo_node': 7000, 's3fifo_lruvec': 5000,
       's3fifo_c1_node': 7000}


class TraceAndVerdicts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_groups_comparisons_and_cut(self):
        r = ana.analyse_trace(make_trace(self.run, 'web_0', CPU), HASHES, 15)
        self.assertEqual(r['errors'], [])
        g = r['groups']
        self.assertEqual(len(g['fifo_node']['runs']), 2)
        self.assertAlmostEqual(g['fifo_lruvec']['extra_cpu_us_req'] - g['fifo_node']['extra_cpu_us_req'], -0.5, places=2)
        c = r['comparisons']['s3fifo_lruvec_vs_s3fifo_node']
        self.assertAlmostEqual(c['extra_cpu_cut_pct'], 50.0, delta=0.2)   # arms get +i us offsets
        self.assertEqual(c['cpu_test']['verdict'], 'not resolved')    # 2 runs each: p = 0.33
        self.assertIn('s3fifo_node_vs_s3fifo_c1_node', r['comparisons'])
        self.assertIn('fifo_lruvec_vs_base', r['comparisons'])
        self.assertAlmostEqual(r['comparisons']['fifo_lruvec_vs_fifo_node']['dev_read_pct'], 0.0)

    def test_unequal_requests_is_an_error(self):
        t = make_trace(self.run, 'hm_0', CPU, runs=1)
        make_arm(t, '07_fifo_node', 'fifo_node', HASHES, requests=999)
        r = ana.analyse_trace(t, HASHES, 15)
        self.assertIn('request count or cgroup size differs', r['errors'][-1]['error'])

    def verdicts(self, traces):
        res = [ana.analyse_trace(make_trace(self.run, t, CPU if spec is None else spec.get('cpu', CPU),
                                            **{k: v for k, v in (spec or {}).items() if k != 'cpu'}), HASHES, 15)
               for t, spec in traces.items()]
        return res, ana.verdicts(res)

    def test_all_pass(self):
        _, v = self.verdicts({t: None for t in ('hm_0', 'web_0', 'src2_1', 'prxy_0', 'prn_0')})
        self.assertEqual(v['structure']['verdict'], 'pass')
        self.assertEqual(v['prxy_0']['verdict'], 'pass')
        self.assertEqual(v['equivalence']['verdict'], 'pass')
        self.assertEqual(v['overall'], 'pass')
        s3 = v['s3fifo_reported']['traces']
        self.assertTrue(s3['prn_0']['target'])
        self.assertFalse(s3['hm_0']['target'])
        self.assertEqual(s3['prn_0']['meets'], [True, False])     # 50% cut: >= 44, < 58
        self.assertEqual(set(v['accessor_control']), {'hm_0', 'web_0', 'src2_1', 'prxy_0', 'prn_0'})

    def test_structure_fails_where_lruvec_costs_more(self):
        worse = dict(CPU, fifo_lruvec=4100)
        _, v = self.verdicts({'hm_0': None, 'web_0': {'cpu': worse}})
        self.assertEqual(v['structure']['verdict'], 'fail')
        self.assertEqual(v['structure']['failed'], ['web_0'])
        self.assertEqual(v['overall'], 'fail')

    def test_prxy_regression_needs_a_resolved_loss(self):
        slow = {'fifo_lruvec': 900.0}
        _, v = self.verdicts({'prxy_0': {'rate': slow}})
        self.assertEqual(v['prxy_0']['checks']['fifo_lruvec_vs_fifo_node']['test'], 'not resolved')  # 2 v 2
        self.assertEqual(v['prxy_0']['verdict'], 'pass')
        shutil.rmtree(self.run / 'prxy_0')
        res = [ana.analyse_trace(make_trace(self.run, 'prxy_0', CPU, rate=slow, runs=4), HASHES, 15)]
        v = ana.verdicts(res)
        self.assertEqual(v['prxy_0']['checks']['fifo_lruvec_vs_fifo_node']['test'], 'behind')
        self.assertEqual(v['prxy_0']['verdict'], 'fail')

    def test_equivalence(self):
        _, v = self.verdicts({'hm_0': {'rbytes': {'fifo_lruvec': int(2**30 * 1.02)}},
                              'web_0': {'refault': {'fifo_lruvec': 1005}}})
        e = v['equivalence']
        self.assertFalse(e['traces']['hm_0']['within'])
        self.assertTrue(e['traces']['web_0']['within'])
        self.assertEqual(e['missing'], ['src2_1'])
        self.assertEqual(e['verdict'], 'fail')
        self.assertEqual(ana.rel_pct(0, 0), 0.0)
        self.assertIsNone(ana.rel_pct(0, 5))

    def test_not_run_without_the_arms(self):
        v = ana.verdicts([dict(trace='hm_0', errors=[], arms=[], comparisons={})])
        self.assertEqual((v['structure']['verdict'], v['prxy_0']['verdict'], v['equivalence']['verdict'],
                          v['overall']), ('not run', 'not run', 'not run', 'incomplete'))

    def test_main_end_to_end(self):
        for t in ('hm_0', 'prxy_0'):
            make_trace(self.run, t, CPU)
        lines = [f'{h}  /root/cache_ext/b/{v}/policies/cache_ext_{"fifo" if v == "fifo" else "s3fifo"}.out'
                 for v, h in HASHES.items()]
        (self.run / 'inputs.sha256').write_text('\n'.join(lines) + '\n')
        (self.run / 'settings.txt').write_text('cgroup_pct=50\ndelay=15\n')
        (self.run / 'status.tsv').write_text('trace\n')
        out = self.run / 'summary.json'
        buf = io.StringIO()
        with redirect_stdout(buf):
            sys.argv = ['analyze_l1_ab.py', str(self.run), '--output', str(out)]
            code = ana.main()
        self.assertEqual(code, 0, buf.getvalue())
        text = buf.getvalue()
        for s in ('== hm_0', '== verdicts', 'structure (§7.6 pass test): pass', 'equivalence (§7.5): incomplete',
                  'accessor control hm_0', 'overall (pass tests): pass'):
            self.assertIn(s, text)
        d = json.loads(out.read_text())
        self.assertEqual(d['verdicts']['overall'], 'pass')
        self.assertEqual([t['trace'] for t in d['traces']], ['hm_0', 'prxy_0'])


if __name__ == '__main__':
    unittest.main()
