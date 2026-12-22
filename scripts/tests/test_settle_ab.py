"""Settle-delay run: monitor lifecycle against a fake /proc and hwmon, the analysis helpers on
synthetic host snapshots, and the per-trace grouping with stubbed arm validation. Nothing here
touches the real host."""
from contextlib import redirect_stdout
import hashlib
import io
from decimal import Decimal, ROUND_CEILING
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import settle_monitor as mon  # noqa: E402
import analyze_settle_ab as ana  # noqa: E402
import settle_cgroup_plan as plan  # noqa: E402


def save_json(path, data):
    Path(path).write_text(json.dumps(data))


def diskstats_text(nvme_reads, nvme_ms, nvme_writes=0, in_flight=0):
    # major minor name reads merged sectors ms_read writes merged sectors ms_write in_flight io_ms wio_ms
    return (f' 259 0 nvme0c0n1 {nvme_reads} 0 {nvme_reads * 8} {nvme_ms} {nvme_writes} 0 0 0 {in_flight} 0 0\n'
            f' 253 1 dm-1 {nvme_reads} 0 0 {nvme_ms} {nvme_writes} 0 0 0 0 0 0\n'
            f'   8 0 sda 5 0 0 1 0 0 0 0 0 0 0\n')


class Fake:
    def __init__(self, root):
        self.root = root
        (root / 'proc').mkdir()
        self.set_disk(1000, 70)
        nvme = root / 'hwmon/hwmon1'
        nvme.mkdir(parents=True)
        (nvme / 'name').write_text('nvme\n')
        (nvme / 'temp1_input').write_text('41850\n')
        (nvme / 'temp1_label').write_text('Composite\n')
        cpu = root / 'hwmon/hwmon0'
        cpu.mkdir()
        (cpu / 'name').write_text('coretemp\n')
        (cpu / 'temp1_input').write_text('55000\n')
        self.env = {'BLOCKS_SETTLE_PROC': str(root / 'proc'), 'BLOCKS_SETTLE_HWMON': str(root / 'hwmon')}

    def set_disk(self, reads, ms, writes=0):
        (self.root / 'proc/diskstats').write_text(diskstats_text(reads, ms, writes))


class Recording(mon.SettleMonitor):
    """Records the requested pause instead of sleeping; simulates I/O during it."""
    fake = None

    def pause(self, seconds):
        self.paused = seconds
        if self.fake:
            self.fake.set_disk(1003, 71, writes=2)


def make_output(root, host_snapshots=True, cleanup_age_s=2.0, with_cleanup=True):
    out = root / 'out'
    out.mkdir()
    (out / 'run.json').write_text(json.dumps({'config': {'host_snapshots': host_snapshots}}))
    lines = [{'kind': 'before_backing_prepare', 'monotonic_ns': time.monotonic_ns() - 30 * 10**9}]
    if with_cleanup:
        lines.append({'kind': 'after_backing_cleanup',
                      'monotonic_ns': time.monotonic_ns() - int(cleanup_age_s * 1e9)})
    (out / 'host_snapshots.jsonl').write_text(''.join(json.dumps(x) + '\n' for x in lines))
    return out


class Monitor(unittest.TestCase):
    def run_env(self, fake, target):
        return patch.dict(os.environ, {**fake.env, 'BLOCKS_SETTLE_SECONDS': target})

    def test_lifecycle_sleeps_to_target_and_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Fake(Path(tmp))
            out = make_output(Path(tmp), cleanup_age_s=2.0)
            with self.run_env(fake, '5'):
                m = Recording(out, 'none', save_json)
                m.fake = fake
                m.check_available()
                m.start(4242)
                s = json.loads((out / 'settle.json').read_text())
                self.assertEqual(s['status'], 'settled')
                self.assertAlmostEqual(m.paused, 3.0, delta=0.2)
                self.assertAlmostEqual(s['sleep_s'] + s['elapsed_at_start_s'], 5.0, places=6)
                self.assertEqual(s['io_during_sleep']['nvme0c0n1'], {'reads': 3, 'writes': 2, 'in_flight_at_end': 0})
                self.assertNotIn('sda', s['io_during_sleep'])
                self.assertEqual(s['temperature_c']['sleep_start'], {'hwmon1/Composite': 41.85})
                m.enable()
                m.released()
                m.replay_exited()
                m.close(strict=True)
            s = json.loads((out / 'settle.json').read_text())
            self.assertEqual(s['status'], 'complete')
            self.assertEqual(s['errors'], [])
            self.assertGreater(s['achieved_s'], s['elapsed_at_start_s'])
            self.assertIn('replay_exit', s['temperature_c'])
            self.assertEqual(json.loads((out / 'perf.json').read_text())['settle_status'], 'complete')

    def test_target_already_passed_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Fake(Path(tmp))
            out = make_output(Path(tmp), cleanup_age_s=20.0)
            with self.run_env(fake, '12'):
                m = Recording(out, 'none', save_json)
                m.check_available()
                with self.assertRaisesRegex(RuntimeError, 'already passed'):
                    m.start(1)
                self.assertFalse(hasattr(m, 'paused'))
                s = json.loads((out / 'settle.json').read_text())
                self.assertEqual(s['status'], 'failed')
                with self.assertRaises(RuntimeError):
                    m.close(strict=True)

    def test_requires_none_mode_and_host_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Fake(Path(tmp))
            out = make_output(Path(tmp), host_snapshots=False)
            with self.run_env(fake, '12'):
                with self.assertRaisesRegex(RuntimeError, 'host_snapshots'):
                    Recording(out, 'none', save_json).check_available()
                with self.assertRaises(RuntimeError):
                    Recording(out, 'record', save_json).check_available()

    def test_missing_cleanup_snapshot_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Fake(Path(tmp))
            out = make_output(Path(tmp), with_cleanup=False)
            with self.run_env(fake, '12'):
                m = Recording(out, 'none', save_json)
                m.check_available()
                with self.assertRaisesRegex(RuntimeError, 'after_backing_cleanup'):
                    m.start(1)

    def test_strict_close_without_release_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Fake(Path(tmp))
            out = make_output(Path(tmp))
            with self.run_env(fake, '5'):
                m = Recording(out, 'none', save_json)
                m.check_available()
                m.start(1)
                with self.assertRaisesRegex(RuntimeError, 'release'):
                    m.close(strict=True)

    def test_bad_target_rejected(self):
        for value in ('', 'abc', '0.1', '601', '-5', '1e3'):
            with patch.dict(os.environ, {'BLOCKS_SETTLE_SECONDS': value}):
                with self.assertRaises(ValueError, msg=value):
                    mon.target_seconds()
        with patch.dict(os.environ, {'BLOCKS_SETTLE_SECONDS': '12.5'}):
            self.assertEqual(mon.target_seconds(), 12.5)

    def test_no_nvme_hwmon_is_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(mon.nvme_temperatures(Path(tmp) / 'missing'), {})


def snapshot(kind, reads, ms, second=None):
    return {'kind': kind, 'scheduled_second': second, 'files': {'diskstats': diskstats_text(reads, ms)}}


class Helpers(unittest.TestCase):
    def test_per_second_reads_and_windows(self):
        snaps = [snapshot('after_backing_cleanup', 0, 0), snapshot('before_worker_release', 100, 5),
                 snapshot('periodic', 200, 13, 1), snapshot('periodic', 300, 20, 2),
                 snapshot('periodic', 300, 20, 3)]
        rows = ana.per_second_reads(snaps, 'nvme0c0n1')
        self.assertEqual(rows, [(1, 100, 8), (2, 100, 7), (3, 0, 0)])
        self.assertEqual(ana.window_latency(rows, 1, 1), 80.0)
        self.assertEqual(ana.window_latency(rows, 1, 2), 75.0)
        self.assertIsNone(ana.window_latency(rows, 3, 3))
        self.assertEqual(ana.io_between(snaps, 'nvme0c0n1', 'after_backing_cleanup', 'before_worker_release'),
                         {'reads': 100, 'writes': 0})

    def test_progress(self):
        text = '[progress] requests=100000, elapsed=0.8s\nnoise\n[progress] requests=200000, elapsed=1.5s\n'
        self.assertEqual(ana.progress(text), {100000: 0.8, 200000: 1.5})


def make_arm(trace_dir, name, delay, achieved, early_t, last_t, read_ms_early):
    """Arm directory with the files arm_row reads besides results.json (stubbed below)."""
    art = trace_dir / name / 'x' / 'msr-1'
    art.mkdir(parents=True)
    save_json(art / 'settle.json', {'status': 'complete', 'errors': [], 'target_s': delay, 'achieved_s': achieved,
                                    'sleep_s': 1.0, 'elapsed_at_start_s': achieved - 1.0,
                                    'io_during_sleep': {'nvme0c0n1': {'reads': 0, 'writes': 0}},
                                    'temperature_c': {}})
    snaps = [snapshot('after_backing_cleanup', 0, 0), snapshot('before_worker_release', 0, 0)]
    reads, ms = 0, 0
    for sec in range(1, 31):
        reads += 1000
        ms += read_ms_early if sec <= 10 else 70
        snaps.append(snapshot('periodic', reads, ms, sec))
    (art / 'host_snapshots.jsonl').write_text(''.join(json.dumps(s) + '\n' for s in snaps))
    (art / 'replay.log').write_text(f'[progress] requests=100, elapsed=1.0s\n'
                                    f'[progress] requests=200, elapsed={early_t}s\n'
                                    f'[progress] requests=300, elapsed=2.5s\n'
                                    f'[progress] requests=400, elapsed={last_t}s\n')


class Grouping(unittest.TestCase):
    def test_groups_and_comparisons(self):
        rates = {}

        def metrics(path, *args):
            return dict(requests=400, cgroup_size=1, rate=rates[path.name], elapsed=1.0, cpu_us_req=3.0,
                        sys_us_req=1.0, dev_read_gib=1.0, refault=0, moved_req=0, psi_full=0)
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp) / 'hm_0'
            # base faster than shadow at d12; the early phase is where shadow loses
            for name, rate, early, ms in [('01_base_d12', 100.0, 2.0, 70), ('02_shadow_d12', 96.0, 2.2, 90),
                                          ('03_shadow_d12', 96.0, 2.2, 90), ('04_base_d12', 100.0, 2.0, 70)]:
                rates[name] = rate
                make_arm(t, name, 12, 12.2, early, 4.0, ms)
            with patch.object(ana.bab, 'base_metrics', metrics), patch.object(ana.sab, 'arm_metrics', metrics):
                r = ana.analyse_trace(t, 'hash')
        self.assertEqual(r['errors'], [])
        self.assertEqual(r['early_mark_requests'], 200)
        c = r['comparisons']['shadow_vs_base_d12']
        self.assertAlmostEqual(c['rate_pct'], -4.0)
        self.assertAlmostEqual(c['early_s'], 0.2)
        self.assertAlmostEqual(c['late_s'], -0.2)
        self.assertAlmostEqual(c['nvme_read_us']['early'], 20.0)
        self.assertAlmostEqual(c['nvme_read_us']['late'], 0.0)
        self.assertEqual(c['rate_test']['pairs'], 4)
        self.assertEqual(r['problems'], [])

    def test_unequal_delays_are_flagged(self):
        def metrics(path, *args):
            return dict(requests=400, cgroup_size=1, rate=100.0, elapsed=1.0, cpu_us_req=3.0, sys_us_req=1.0,
                        dev_read_gib=1.0, refault=0, moved_req=0, psi_full=0)
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp) / 'hm_0'
            make_arm(t, '01_base_d12', 12, 12.1, 2.0, 4.0, 70)
            make_arm(t, '02_shadow_d12', 12, 13.0, 2.0, 4.0, 70)
            with patch.object(ana.bab, 'base_metrics', metrics), patch.object(ana.sab, 'arm_metrics', metrics):
                r = ana.analyse_trace(t, 'hash')
        self.assertEqual(len(r['problems']), 1)
        self.assertIn('d12', r['problems'][0])

    def test_incomplete_settle_record_is_an_error(self):
        def metrics(path, *args):
            return dict(requests=400, cgroup_size=1, rate=100.0, elapsed=1.0, cpu_us_req=3.0, sys_us_req=1.0,
                        dev_read_gib=1.0, refault=0, moved_req=0, psi_full=0)
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp) / 'hm_0'
            make_arm(t, '01_base_d60', 12, 12.1, 2.0, 4.0, 70)   # target 12 recorded in a d60 arm
            with patch.object(ana.bab, 'base_metrics', metrics):
                r = ana.analyse_trace(t, 'hash')
        self.assertEqual(len(r['errors']), 1)
        self.assertIn('60 s target', r['errors'][0]['error'])


def comparison(rate_pct, p):
    return dict(rate_pct=rate_pct, rate_test=dict(u=1, pairs=16, p=p, verdict='not resolved'),
                early_s=None, late_s=None, nvme_read_us=dict(early=None, late=None), cpu_us_req=0.1,
                dev_read_pct=-2.0)


class Report(unittest.TestCase):
    def test_settings_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(ana.read_settings(Path(tmp)), {})
            (Path(tmp) / 'settings.txt').write_text('cgroup_pct=25\ndelays=15\nnot a pair\n')
            self.assertEqual(ana.read_settings(Path(tmp)), {'cgroup_pct': '25', 'delays': '15'})

    def test_summary_sorted_fastest_first_and_printed(self):
        res = [dict(trace='a', arms=[dict(cgroup_size=2**30)], errors=[], problems=[],
                    comparisons={'shadow_vs_base_d15': comparison(-1.0, 0.5), 'base_d60_vs_d15': comparison(9, 1)}),
               dict(trace='b', arms=[], errors=[], problems=[],
                    comparisons={'shadow_vs_base_d15': comparison(2.5, 0.03)}),
               dict(trace='c', arms=[], errors=[dict(name='01_base_d15', error='boom')], problems=[])]
        self.assertEqual([(t, n) for t, n, _ in ana.summary_rows(res)],
                         [('b', 'shadow_vs_base_d15'), ('a', 'shadow_vs_base_d15')])
        out = io.StringIO()
        with redirect_stdout(out):
            ana.report(res, {'cgroup_pct': '25'})
        text = out.getvalue()
        self.assertIn('settings: cgroup_pct=25', text)
        self.assertIn('== a  cgroup 1024 MiB', text)
        self.assertLess(text.index('  b '), text.index('  a '))
        self.assertIn('+2.50%', text)
        self.assertIn('errors or no comparison: c', text)


def resources_jsonl(path, kswapd, direct):
    """resources.jsonl with an initial and a final memory.stat sample."""
    rows = [{'values': {'memory.current': 1}},
            {'values': {'memory.stat': {'pgsteal_kswapd': 5, 'pgsteal_direct': 7}}},
            {'values': {'memory.stat': {'pgsteal_kswapd': 5 + kswapd, 'pgsteal_direct': 7 + direct}}}]
    path.write_text(''.join(json.dumps(r) + '\n' for r in rows))


class GlobalReclaim(unittest.TestCase):
    def test_reclaim_steal(self):
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp)
            self.assertIsNone(ana.reclaim_steal(art))
            resources_jsonl(art / 'resources.jsonl', 300, 10)
            self.assertEqual(ana.reclaim_steal(art), {'kswapd': 300, 'direct': 10})

    def test_notes(self):
        rows = [dict(name='01_base_d15', arm='base', steal={'kswapd': 99, 'direct': 1}),
                dict(name='04_base_d15', arm='base', steal={'kswapd': 1, 'direct': 999}),     # 0.1%: fine
                dict(name='06_base_d15', arm='base', steal=None),
                dict(name='02_shadow_d15', arm='shadow', steal=None, shadow_hit=0, shadow_far=0, shadow_foreign=50),
                dict(name='03_shadow_d15', arm='shadow', steal=None, shadow_hit=1000, shadow_far=5, shadow_foreign=3)]
        self.assertEqual(ana.global_reclaim(rows), ['01_base_d15 kswapd did 99% of reclaim',
                                                    '02_shadow_d15 100% of shadow entries foreign'])

    def test_flagged_in_trace_and_report(self):
        def metrics(path, *args):
            m = dict(requests=400, cgroup_size=12288 * MIB, rate=100.0, elapsed=1.0, cpu_us_req=3.0,
                     sys_us_req=1.0, dev_read_gib=1.0, refault=0, moved_req=0, psi_full=0)
            if 'shadow' in path.name:
                m.update(shadow_hit=0, shadow_far=0, shadow_foreign=40)
            return m
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp) / 'web_2'
            for name in ('01_base_d15', '02_shadow_d15', '03_shadow_d15', '04_base_d15'):
                make_arm(t, name, 15, 15.05, 2.0, 4.0, 70)
                resources_jsonl(t / name / 'x' / 'msr-1' / 'resources.jsonl', 500 if 'base' in name else 0, 0)
            with patch.object(ana.bab, 'base_metrics', metrics), patch.object(ana.sab, 'arm_metrics', metrics):
                r = ana.analyse_trace(t, 'hash')
        self.assertTrue(r['global_reclaim'])
        self.assertIn('global reclaim, the cgroup limit did not bind', r['problems'][0])
        self.assertIn('02_shadow_d15 100% of shadow entries foreign', r['problems'][0])
        out = io.StringIO()
        with redirect_stdout(out):
            ana.report([r], None, {'web_2': {'trace': 'web_2', 'pct': '50', 'uncapped_mib': '34445',
                                             'cgroup_mib': '12288', 'capped': 'yes'}})
        self.assertIn('== web_2  cgroup 12288 MiB (capped; 50% of WSS = 34445 MiB)', out.getvalue())
        self.assertIn('cgroup limit did not bind (global reclaim; the shadow ghost sees foreign entries): web_2',
                      out.getvalue())

    def test_read_cgroups(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            self.assertEqual(ana.read_cgroups(run), {})
            (run / 'cgroups.tsv').write_text('\t'.join(plan.COLUMNS) + '\nweb_2\t1\t50\t17.8\t34445\t12288\tyes\n')
            self.assertEqual(ana.read_cgroups(run)['web_2']['cgroup_pct'], '17.8')


class CgroupPlan(unittest.TestCase):
    def test_capped_pct_gives_exactly_the_cap(self):
        # Same rounding as blocks_config.resolve: ceil(WSS * pct / 100) in whole MiB.
        rng = random.Random(7)
        cases = [(w, c) for w in TEST_WSS.values() for c in (64, 4096, 12288, 13000)]
        cases += [(rng.randrange(10**9, 10**13), rng.choice((64, 12288, 14000))) for _ in range(2000)]
        for wss, cap in cases:
            if wss <= cap * MIB:
                continue
            pct = plan.capped_pct(wss, cap)
            got = int((Decimal(wss) * pct / 100 / MIB).to_integral_value(rounding=ROUND_CEILING))
            self.assertEqual(got, cap, (wss, cap, pct))

    def test_capped_pct_rejects_nonpositive(self):
        for wss, cap in ((0, 64), (10**9, 0), (-1, 64)):
            with self.assertRaises(ValueError):
                plan.capped_pct(wss, cap)

    def test_cli_against_the_real_blocks_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_root(tmp)
            data = root / 'data' / 'msr'
            p = subprocess.run([sys.executable, '-B', str(PLANNER), '--config', str(REAL_CONFIG),
                                '--data-dir', str(data), '--pct', '50', '--max-mib', '12288',
                                '--traces', 'web_0,web_2,edge_0'], capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 0, p.stderr)
            rows = [dict(zip(plan.COLUMNS, line.split('\t'))) for line in p.stdout.splitlines()[1:]]
            self.assertEqual([(r['trace'], r['capped'], r['cgroup_mib']) for r in rows],
                             [('web_0', 'no', '3742'), ('web_2', 'yes', '12288'), ('edge_0', 'no', '12288')])
            bad = subprocess.run([sys.executable, '-B', str(PLANNER), '--config', str(REAL_CONFIG),
                                  '--data-dir', str(data), '--pct', '50', '--max-mib', '12288',
                                  '--traces', 'nope_0'], capture_output=True, text=True, timeout=30)
            self.assertEqual(bad.returncode, 2)
            self.assertIn('[Error]', bad.stderr)


RUNNER = SCRIPTS / 'run_settle_ab.sh'
PLANNER = SCRIPTS / 'settle_cgroup_plan.py'
REAL_CONFIG = SCRIPTS.parent / 'eval' / 'blocks' / 'blocks_config.py'
MIB = 2**20
# Test WSS table. web_2 and proj_1 are over a 12 GiB cap at 50%; edge_0 is exactly 24 GiB, so 50% is
# exactly the cap and stays uncapped; odd_0 has an awkward size for the rounding.
TEST_WSS = {'web_0': 7_847_000_000, 'prxy_0': 945_000_000, 'web_2': 72_234_567_891,
            'proj_1': 750_012_345_678, 'edge_0': 24 * 2**30, 'odd_0': 1_000_000_000_007}


def fake_root(tmp):
    """A copy of the runner and cgroup planner in a throwaway tree with a stub harness and policy build,
    so a dry run shows exactly what the runner would pass on. eval/blocks/blocks_config.py there logs its
    arguments and runs the real blocks_config.py against a test WSS table instead of /root/data/msr."""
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
        'open("config_args.txt", "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
        'args = sys.argv[1:]\n'
        'for flag, value in (("--data-dir", DATA), ("--wss-csv", DATA + "/msr_wss.csv")):\n'
        '    if flag in args:\n'
        '        args[args.index(flag) + 1] = value\n'
        f'sys.argv = [{str(REAL_CONFIG)!r}] + args\n'
        f'runpy.run_path({str(REAL_CONFIG)!r}, run_name="__main__")\n')
    (blocks / 'a_single_policy_compare.sh').write_text('echo "$*" >> harness_args.txt\n')
    pol = root / 'build' / 'shadow' / 'policies'
    pol.mkdir(parents=True)
    (pol / 'cache_ext_s3fifo.out').write_bytes(b'loader')
    digest = hashlib.sha256(b'loader').hexdigest()
    save_json(root / 'build' / 'manifest.json', {'variants': {'shadow': {
        'make_args': ['S3FIFO_GHOST_BACKEND=shadow'], 'artifacts': {'cache_ext_s3fifo.out': digest}}}})
    return root


def pct_of(harness_lines, trace):
    """The single cgroup_pct the runner passed to the harness for every arm of trace."""
    pcts = {re.search(r' cgroup_pct=(\S+) ', line)[1] for line in harness_lines
            if line.startswith(f'msr {trace} s3fifo ')}
    assert len(pcts) == 1, pcts
    return pcts.pop()


def run_runner(root, *args):
    return subprocess.run(['bash', str(root / 'scripts' / RUNNER.name), *args], cwd=root,
                          capture_output=True, text=True, timeout=60)


class Runner(unittest.TestCase):
    def test_bad_pct_rejected_before_anything_runs(self):
        for bad in ('0', '101', '12.5', '050', 'abc', '-5'):
            with self.subTest(pct=bad):
                p = subprocess.run(['bash', str(RUNNER), '--pct', bad, '--print-order'],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 2)
                self.assertIn('Invalid --pct', p.stderr)

    def test_good_pct_accepted(self):
        for good in ('1', '25', '50', '100'):
            with self.subTest(pct=good):
                p = subprocess.run(['bash', str(RUNNER), '--pct', good, '--print-order', '--delays', '15'],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 0, p.stderr)

    def test_help_mentions_pct(self):
        p = subprocess.run(['bash', str(RUNNER), '--help'], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0)
        self.assertIn('--pct', p.stdout)

    def test_bad_cap_rejected_before_anything_runs(self):
        for bad in ('-1', '12.5', '32', '63', '012', 'abc', '99999999'):
            with self.subTest(cap=bad):
                p = subprocess.run(['bash', str(RUNNER), '--max-cgroup-mib', bad, '--print-order'],
                                   capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 2)
                self.assertIn('Invalid --max-cgroup-mib', p.stderr)

    def test_good_cap_accepted(self):
        for good in ('0', '64', '12288', '9999999'):
            with self.subTest(cap=good):
                p = subprocess.run(['bash', str(RUNNER), '--max-cgroup-mib', good, '--print-order',
                                    '--delays', '15'], capture_output=True, text=True, timeout=30)
                self.assertEqual(p.returncode, 0, p.stderr)

    def test_help_mentions_cap(self):
        p = subprocess.run(['bash', str(RUNNER), '--help'], capture_output=True, text=True, timeout=30)
        self.assertIn('--max-cgroup-mib', p.stdout)
        self.assertIn('default 12288', p.stdout)

    def dry_run(self, *extra, traces='web_0,prxy_0', with_stdout=False):
        with tempfile.TemporaryDirectory() as tmp:
            root = fake_root(tmp)
            p = run_runner(root, '--policy-build', 'build', '--traces', traces, '--delays', '15',
                           '--cycles', '1', '--run-id', f'unittest_dry_{os.getpid()}', *extra)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertFalse((root / 'results').exists(), 'a dry run must not create the run directory')
            out = (root / 'config_args.txt').read_text(), (root / 'harness_args.txt').read_text().splitlines()
            if with_stdout:
                out += (p.stdout, {t: self.resolve(root, t, pct_of(out[1], t)) for t in traces.split(',')})
            return out

    @staticmethod
    def resolve(root, trace, pct):
        """What the harness's own blocks_config call makes of the cgroup_pct the runner passed."""
        p = subprocess.run([sys.executable, '-B', str(root / 'eval' / 'blocks' / 'blocks_config.py'), 'resolve',
                            'msr', '--trace', trace, '--data-dir', 'x', '--pct', pct, '--max-bytes', '0'],
                           cwd=root, capture_output=True, text=True, timeout=30)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    def test_dry_run_caps_only_traces_over_the_cap(self):
        config, harness, stdout, resolved = self.dry_run(
            '--pct', '50', traces='web_0,web_2,proj_1,edge_0,odd_0', with_stdout=True)
        self.assertEqual(len(harness), 5 * 5)
        for t in ('web_0', 'edge_0'):
            self.assertEqual(pct_of(harness, t), '50')
            self.assertNotIn(f'[Cap] {t}:', stdout)
        self.assertEqual(resolved['edge_0']['cgroup_size'], '12288M')     # exactly at the cap: kept
        for t in ('web_2', 'proj_1', 'odd_0'):
            self.assertNotEqual(pct_of(harness, t), '50')
            self.assertEqual(resolved[t]['cgroup_size'], '12288M', t)
            self.assertIn(f'[Cap] {t}: 50% of WSS = ', stdout)
        self.assertIn('[Cap] web_2: 50% of WSS = 34445 MiB > 12288 MiB', stdout)   # ceil(34444.08)

    def test_dry_run_other_cap_and_no_cap(self):
        _, harness, _, resolved = self.dry_run('--pct', '20', '--max-cgroup-mib', '4096',
                                               traces='web_0,web_2', with_stdout=True)
        self.assertEqual(resolved['web_2']['cgroup_size'], '4096M')
        self.assertEqual(pct_of(harness, 'web_0'), '20')                    # 20% = 1497 MiB, under 4096
        _, harness = self.dry_run('--pct', '50', '--max-cgroup-mib', '0', traces='web_0,web_2,proj_1')
        self.assertTrue(all(' cgroup_pct=50 ' in line for line in harness))

    def test_dry_run_passes_pct_to_config_and_every_arm(self):
        config, harness = self.dry_run('--pct', '25')
        self.assertIn('--traces web_0,prxy_0 --pct 25 --max-bytes 0', config)
        self.assertEqual(len(harness), 2 * 5)          # per trace: warm-up + 2 base + 2 shadow
        for line in harness:
            self.assertIn(' cgroup_pct=25 ', line)
            self.assertIn(' dry_run=true ', line)
        self.assertTrue(harness[0].startswith('msr web_0 s3fifo '))
        self.assertTrue(harness[5].startswith('msr prxy_0 s3fifo '))

    def test_dry_run_defaults_to_50(self):
        config, harness = self.dry_run()
        self.assertIn('--pct 50 ', config)
        self.assertTrue(all(' cgroup_pct=50 ' in line for line in harness))


if __name__ == '__main__':
    unittest.main()
