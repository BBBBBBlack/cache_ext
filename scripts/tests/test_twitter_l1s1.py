"""Exercise both Twitter shell entry points using a temporary DB marker and stubbed host tools."""
import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT/'bench'), str(ROOT/'scripts')]
from twitter_host import TwitterHost, HostSnapshots
from analyze_twitter_l1_ab import host_metrics, load_batch, sign_p


class TwitterWorkload(unittest.TestCase):
    def test_effective_yaml(self):
        from a_bench_twitter_trace import TwitterTraceBenchmark
        from ruamel.yaml import YAML
        with tempfile.TemporaryDirectory() as tmp:
            top = Path(tmp)
            (top/'build').mkdir()
            template = top/'leveldb/config/twitter_cluster25_bench.yaml'
            template.parent.mkdir(parents=True)
            original = 'workload:\n  nr_thread: 1\n  runtime_seconds: 900\nleveldb: {}\n'
            template.write_text(original)
            for extra, workers, runtime in [([], 2, 1800), (['--workers','3','--runtime-seconds','60'],3,60)]:
                args = ['bench','--default-only','--benchmark','twitter_cluster25_bench',
                        '--leveldb-db',str(top/'db'),'--twitter-traces-dir',tmp,
                        '--results-file',str(top/'results.json'),'--bench-binary-dir',str(top/'build')]
                with patch.object(sys, 'argv', args+extra):
                    bench = TwitterTraceBenchmark()
                cfg, = bench.generate_configs([{}])
                cmd = bench.benchmark_cmd(cfg)
                effective = Path(cmd[-1])
                self.assertEqual(effective, top/cfg['workload_yaml'])
                w = YAML().load(effective)['workload']
                self.assertEqual((w['nr_thread'],w['runtime_seconds'],w['warmup_runtime_seconds']),
                                 (workers,runtime,45))
                self.assertEqual(template.read_text(),original)


class TwitterSnapshots(unittest.TestCase):
    def test_long_trace_and_host_deltas(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            io = proc/'io'
            (proc/'123').mkdir()
            now = [10**9]
            def boundary(name, i):
                (proc/'vmstat').write_text(f'pgscan_kswapd {60*i}\npgsteal_direct {12*i}\n')
                (proc/'stat').write_text(f'cpu  0 0 {300*i} 0 0 0 0 0\n')
                (proc/'diskstats').write_text(f'253 1 dm-1 {10*i} 0 30 {2*i} {5*i} 0 30 {3*i} 0 0 0\n')
                (proc/'123/stat').write_text('123 (kswapd0) S '+'0 '*11+str(2*i)+' '+'0 '*6+'5')
                io.write_text(json.dumps(dict(event='snapshot', stage='Trace', boundary='begin',
                                             mono_ns=10**9))+'\n')
                if name == 'end':
                    with io.open('a') as f:
                        print(json.dumps(dict(event='snapshot', stage='Trace', boundary=name,
                                              mono_ns=now[0])),file=f)
            boundary('begin',0)
            out = proc/'snapshots'
            host = HostSnapshots(out, proc_root=proc, clock=lambda:now[0])
            self.addCleanup(host.close)
            original = host.capture
            def capture(kind, scheduled_second=None):
                original(kind,scheduled_second)
                if kind == 'trace_begin':
                    now[0] += 59 * 10**9
                elif kind == 'periodic':
                    now[0] += 10**9
                    boundary('end',1)
            host.capture = capture
            follow = TwitterHost(io,out)
            # Bound the test even if a short collection limit is reintroduced.
            follow.stop.wait = lambda _: follow.stop.set()
            follow._follow(host)
            host.close()
            metrics, devices = host_metrics(out,10**9,61*10**9,'253:1',100,1000,None)
            self.assertEqual(metrics['host_samples'],3)
            self.assertEqual(metrics['host_max_gap_s'],59)
            self.assertEqual(metrics['host_pgscan_kswapd_s'],1)
            self.assertEqual(metrics['device_read_us'],200)
            self.assertEqual(metrics['device_write_us'],600)
            self.assertEqual(metrics['kswapd_cpu_us_op'],2e4/os.sysconf('SC_CLK_TCK'))
            self.assertEqual(devices[0]['name'],'dm-1')
            self.assertIsNone(sign_p([1]))
            self.assertEqual(sign_p([1]*6),.03125)


class TwitterModes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = Path(tmp.name)
        self.root = top / 'repo'
        self.traces = top / 'data/twitter/traces'
        self.out = top / 'output'
        self.build = top / 'build'
        self.state = top / 'state'
        self.state.write_text(json.dumps(dict(backend=1, shortfall_mode=2, variant='L1S1',
                                             debug=False, build_id='abc', boot_id='def',
                                             kernel_release='test-l1s1', mglru=0, budget_mode=1)))
        for folder in ('eval/twitter', 'scripts', 'utils', 'bench', 'blocks', 'My-YCSB/build',
                       'My-YCSB/leveldb/config', 'bin'):
            (self.root / folder).mkdir(parents=True)
        self.traces.mkdir(parents=True)
        self.traces.joinpath('twitter_wss.csv').write_text('cluster,leveldb_kv_bytes\n17,2097152\n18,4194304\n')
        for cluster in (17, 18):
            db = top / f'data/leveldb_twitter_cluster{cluster}_db'
            db.mkdir()
            (db / 'CURRENT').touch()
            (db / '.twitter_init_complete_with_bench_keys').touch()
            (self.root / f'My-YCSB/leveldb/config/twitter_cluster{cluster}_bench.yaml').write_text('test')
        (self.traces / 'cluster17_bench.txt').write_text('local')
        (self.traces / '.cluster17_bench.rsync_complete').touch()
        self.runner = self.root / 'eval/twitter/a_total_single_policy_compare.sh'
        for f in ('eval/twitter/a_single_policy_compare.sh', 'eval/twitter/a_total_single_policy_compare.sh',
                  'eval/leveldb_io_monitor.sh', 'scripts/leveldb_io_windows.py',
                  'scripts/analyze_twitter_l1_ab.py', 'scripts/analyze_c1_baseline_ab.py',
                  'scripts/analyze_c1_shadow_ab.py', 'bench/twitter_host.py', 'blocks/host_snapshots.py'):
            shutil.copy(ROOT / f, self.root / f)
        self.env = dict(os.environ, PATH=str(self.root / 'bin') + ':' + os.environ['PATH'],
                        BLOCKS_MGLRU_LOCK=str(top / 'lock'), STATE=str(self.state),
                        LOCAL_TRACES_DIR=str(self.traces), WSS_CSV=str(self.traces / 'twitter_wss.csv'),
                        RESULTS_DIR=str(self.out), POLICY_BUILD=str(self.build), REPETITIONS='1',
                        TEST_MEMORY='false', CLUSTERS='17', FETCH='auto', PERF_MODE='none')
        for key in ('CYCLES','HOST_SNAPSHOTS','DRIFT','FAIL_ARM','ARMS','WORKERS','RUNTIME'):
            self.env.pop(key, None)
        for name, body in [('utils/disable-mglru.sh', 'exit 0'), ('bin/uname', 'echo test-cache-ext-l1s1'),
                           ('bin/sudo', 'exit 91'), ('bin/rsync', 'echo remote > "${!#}"'),
                           ('My-YCSB/build/run_leveldb', '[[ $1 == --diagnostics-version ]] || exit 92\necho benchmark-snapshots-v1')]:
            p = self.root / name
            p.write_text('#!/bin/bash\n' + body + '\n')
            p.chmod(0o755)
        (self.root / 'bench/a_bench_twitter_trace.py').write_text("""
import os, sys, json
from pathlib import Path
args = sys.argv
arg = lambda opt: args[args.index(opt)+1]
loader = arg('--policy-loader')
assert ('--default-only' in args) == (not loader)
assert arg('--twitter-traces-dir') == os.environ['LOCAL_TRACES_DIR']
if os.getenv('FAIL_ARM'): sys.exit(47)
if os.getenv('DRIFT'):
    state = Path(os.environ['STATE'])
    d = json.loads(state.read_text())
    d['shortfall_mode'] = 0
    state.write_text(json.dumps(d))
import time
cfg = dict(cpus=int(arg('--cpu')), workers=int(arg('--workers')), benchmark=arg('--benchmark'),
           cgroup_name=arg('--cache-ext-cgroup' if loader else '--baseline-cgroup'),
           cgroup_size=int(arg('--cgroup-size').rstrip('M')) * 2**20,
           host_snapshots='--host-snapshots' in args, db_device='253:1',
           runtime_seconds=int(arg('--runtime-seconds')), warmup_runtime_seconds=int(arg('--warmup-runtime-seconds')),
           trace_limit_nr_op='--limit-trace-nr-op' in args, test_memory_snapshots='--leveldb-io-log' in args)
if loader: cfg['policy_loader'] = Path(loader).name
result = dict(throughput_avg=100, read_latency_avg=3000, read_latency_p99=7000, read_throughput_avg=100)
if cfg['test_memory_snapshots']:
    log = cfg['leveldb_io_log'] = arg('--leveldb-io-log')
    if cfg['host_snapshots']:
        from twitter_host import TwitterHost
        host = TwitterHost(log, log+'.host.jsonl')
        host.start()
    with Path(log).open('w') as f:
        print(json.dumps(dict(event='schema', version=2, cgroup='/sys/fs/cgroup/'+cfg['cgroup_name'])), file=f)
        for stage, n in [('Trace (Warm-Up)', 999), ('Trace', 15)]:
            for i, boundary in enumerate(['begin','end']):
                if i and n == 15: time.sleep(.2)
                t = time.monotonic_ns()
                if not i: start = t
                cg = {'cpu.stat': f'usage_usec {i*30}', 'memory.stat':f'workingset_refault_file {i*3}',
                      'cache_ext_reclaim.stat':f'forced_pages {i*2}',
                      'io.stat':chr(10).join(f'{dev} rbytes={i*size} wbytes=0 rios={i} wios=0'
                                             for dev,size in [('253:1',120), ('259:1',240)])}
                print(json.dumps(dict(event='snapshot', boundary=boundary, stage=stage,
                                      mono_ns=t, snapshot_end_mono_ns=t, wall_ns=t,
                                      ops={'READ': n*i}, cgroup=cg)), file=f, flush=True)
        result['throughput_avg']=15e9/(t-start)
    if cfg['host_snapshots']: host.close()
Path(arg('--results-file')).write_text(json.dumps([{'config': cfg,'results':result}]))
""")
        (self.root / 'scripts/lruvec_l1s1.py').write_text("""
import os, sys, json, hashlib
from pathlib import Path
def digest(p): return hashlib.sha256(p.read_bytes()).hexdigest()
class c1: POLICY_PATCH = 'c1'
class l1: POLICY_PATCH = 'l1'
POLICY_PATCH = 'l1s1'
POLICY_VARIANTS = {
    'fifo': (False, False, [], 'cache_ext_fifo.out', []),
    's3fifo_shadow_l1': (True, True, ['S3FIFO_GHOST_BACKEND=shadow'], 'cache_ext_s3fifo.out', [])}
if __name__ == '__main__':
    p = Path(os.environ['STATE'])
    d = json.loads(p.read_text())
    if sys.argv[1] != 'verify':
        key = {'shortfall':'shortfall_mode','backend':'backend'}[sys.argv[1]]
        d[key] = int(sys.argv[3])
        p.write_text(json.dumps(d))
    print(json.dumps(d))
""")
        patches = {}
        for key in ['c1', 'l1', 'l1s1']:
            (self.root / key).write_text(key)
            patches[key] = hashlib.sha256(key.encode()).hexdigest()
        variants = {}
        for name, policy in [('fifo','fifo'), ('s3fifo_shadow_l1','s3fifo')]:
            folder = self.build/name/'policies'
            folder.mkdir(parents=True)
            artifacts = {}
            for suffix in ('.out','.bpf.o'):
                p = folder / ('cache_ext_' + policy + suffix)
                p.write_text(name)
                p.chmod(0o755)
                artifacts[p.name] = hashlib.sha256(p.read_bytes()).hexdigest()
            s3 = policy == 's3fifo'
            variants[name] = dict(l1_policy_patch=s3, l1s1_policy_patch=s3, artifacts=artifacts,
                                  make_args=['S3FIFO_GHOST_BACKEND=shadow','S3FIFO_GHOST_WINDOW=4000000'] if s3 else [])
        (self.build/'manifest.json').write_text(json.dumps(dict(kernel_increment='l1s1', window_pages=4000000,
                                                               policy_patches=patches, variants=variants)))

    def use_nf(self):
        self.env.pop('REPETITIONS')
        (self.root/'bin/uname').write_text('#!/bin/bash\necho test-cache-ext-l1s1nf\n')
        d = json.loads(self.state.read_text())
        del d['backend']
        d.update(variant='L1S1NF', kernel_release='test-l1s1nf')
        self.state.write_text(json.dumps(d))
        helper = (self.root/'scripts/lruvec_l1s1.py').read_text()
        head, main = helper.split("if __name__ == '__main__':")
        (self.root/'scripts/lruvec_l1s1nf.py').write_text(head + """
class s1: POLICY_PATCH = 'l1s1'
POLICY_PATCH = 'l1s1nf'
POLICY_VARIANTS = {k: (v[2],v[3]) for k,v in POLICY_VARIANTS.items()}
if __name__ == '__main__':
    assert sys.argv[1] != 'backend'
    if sys.argv[1] == 'shortfall': assert sys.argv[3] in ('1','2')
""" + main)
        (self.root/'l1s1nf').write_text('nf')
        path = self.build/'manifest.json'
        m = json.loads(path.read_text())
        m['kernel_increment'] = 'l1s1nf'
        m['policy_patches']['l1s1nf'] = hashlib.sha256(b'nf').hexdigest()
        for entry in m['variants'].values():
            entry.update(l1_policy_patch=True, l1s1_policy_patch=True, l1s1nf_policy_patch=True)
        path.write_text(json.dumps(m))

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_nf_default_abba(self):
        self.use_nf()
        start = self.state.read_bytes()
        p = self.invoke('--execute')
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout[-700:])
        with (self.out/'plan.tsv').open() as f:
            rows = list(csv.DictReader(f, delimiter=chr(9)))
        self.assertEqual([r['arm'] for r in rows], ['base','s3fifo_lruvec_cap','s3fifo_lruvec_cap','base'])
        self.assertTrue(all((r['workers'], r['runtime_seconds']) == ('2', '1800') for r in rows))
        self.assertTrue(all(r['shortfall_mode'] == r['backend'] == '1' for r in rows))
        self.assertEqual(start, self.state.read_bytes())
        for cmd in self.out.glob('cluster*/*/repeat*/no_perf/command.sh'):
            self.assertNotIn('backend --set', cmd.read_text())
        self.assertIn('L1S1NF', (self.out/'analysis/README.md').read_text())

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_legacy_l1s1_base(self):
        p = self.invoke('arms=base', '--execute')
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout[-700:])
        plan = self.out/'plan.tsv'
        plan.write_text(plan.read_text().replace('base\t1\t1\t', 'base\t0\t0\t'))
        run = self.out/'cluster17/base/repeat1/no_perf'
        for f in ('kernel.before.json', 'kernel.after.json'):
            path = run/f
            path.write_text(json.dumps(dict(json.loads(path.read_text()), backend=0, shortfall_mode=0)))
        path, = run.glob('*_none.json')
        data = json.loads(path.read_text())
        data[0]['config'].update(backend=0, shortfall_mode=0)
        path.write_text(json.dumps(data))
        rows, _ = load_batch(self.out, None, None)
        self.assertEqual((rows[0]['backend'], rows[0]['shortfall_mode']), (0, 0))

    def test_nf_rejects_wrong_build_and_node(self):
        self.use_nf()
        self.assertIn('Node arm unavailable', self.invoke('arms=fifo_node').stderr)
        p = self.invoke('arms=fifo_lruvec,s3fifo_lruvec_retry')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('arm=fifo_lruvec backend=1 shortfall_mode=1', p.stdout)
        self.assertIn('arm=s3fifo_lruvec_retry backend=1 shortfall_mode=2', p.stdout)
        path = self.build/'manifest.json'
        m = json.loads(path.read_text())
        m['kernel_increment'] = 'l1s1'
        path.write_text(json.dumps(m))
        self.assertIn('Expected l1s1nf', self.invoke().stderr)

    def invoke(self, *args):
        return subprocess.run(['bash', str(self.runner), *args], cwd=self.root, env=self.env,
                              capture_output=True, text=True, timeout=45)

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_host_matrix(self):
        self.env.pop('REPETITIONS')
        p = self.invoke('arms=base,s3fifo_lruvec_cap','cycles=2','test_memory=true','--execute')
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout[-900:])
        with (self.out/'plan.tsv').open() as f:
            self.assertEqual([row['arm'] for row in csv.DictReader(f, delimiter=chr(9))],
                             ['base','s3fifo_lruvec_cap','s3fifo_lruvec_cap','base',
                              's3fifo_lruvec_cap','base','base','s3fifo_lruvec_cap'])
        def rows(name):
            with (self.out/'analysis'/(name+'.csv')).open() as f:
                return list(csv.DictReader(f))
        runs = rows('per_run')
        self.assertEqual(len(runs),8)
        for r in runs:
            self.assertEqual(int(r['completed_ops']),15)
            self.assertEqual(float(r['cpu_us_op']),2)
            self.assertEqual(float(r['read_B_op']),8)
            self.assertEqual(float(r['refault_kop']),200)
            self.assertEqual(float(r['forced_pages']),2)
            self.assertEqual(float(r['avg_latency_us']),3)
            self.assertEqual(float(r['read_p99_us']),7)
            self.assertEqual(int(r['host_samples']),2)
            self.assertNotIn('sys_us_op', {k for k,v in r.items() if v})
        self.assertEqual(len(rows('cycles')),2)
        c, = rows('contrasts')
        self.assertEqual(float(c['read_B_op_mw_p']),1)
        self.assertEqual(float(c['cpu_us_op_cycle_sign_p']),1)
        next(self.out.glob('cluster*/*/repeat*/no_perf/kernel.after.json')).unlink()
        bad = subprocess.run(['python3','-B',str(self.root/'scripts/analyze_twitter_l1_ab.py'),str(self.out)],
                             capture_output=True,text=True)
        self.assertNotEqual(bad.returncode,0)
        self.assertIn('kernel.after.json',bad.stderr)

    def test_preview_and_rejections(self):
        start = self.state.read_bytes()
        p = self.invoke('clusters=17,18', 'repetitions=2')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count('[Arm]'), 8)
        self.assertEqual(p.stdout.count('shortfall_mode=1'), 8)
        self.assertIn('workers=3 runtime=90', self.invoke('workers=3','runtime=90').stdout)
        for arg in ['workers=0', 'workers=bad', 'arms=base,base', 'arms=unknown', 'clusters=17,34', 'cycles=2', 'host_snapshots=true']:
            self.assertNotEqual(self.invoke(arg).returncode, 0)
        (self.build/'fifo/policies/cache_ext_fifo.out').write_text('changed')
        self.assertIn('differs from manifest', self.invoke('arms=fifo_lruvec_cap').stderr)
        self.assertFalse(self.out.exists())
        self.assertFalse((self.traces/'cluster18_bench.txt').exists())
        self.assertEqual(start, self.state.read_bytes())

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_modes_and_cleanup(self):
        expected = {'base':(1,1), 'fifo_node':(0,0), 'fifo_lruvec':(1,0), 's3fifo_node':(0,0),
                    's3fifo_lruvec':(1,0), 's3fifo_lruvec_cap':(1,1), 's3fifo_lruvec_retry':(1,2)}
        p = self.invoke('clusters=18,17', 'arms='+','.join(expected), '--execute')
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout[-700:])
        paths = list(self.out.glob('cluster*/*/repeat1/no_perf/*_none.json'))
        self.assertEqual(len(paths), 14)
        for p in paths:
            cfg = json.loads(p.read_text())[0]['config']
            self.assertEqual((cfg['backend'],cfg['shortfall_mode']), expected[cfg['arm']])
            self.assertEqual(cfg['arm'], p.parents[2].name)
            self.assertEqual(bool(cfg['loader_sha256']), cfg['arm']!='base')
        self.assertEqual((self.traces/'cluster17_bench.txt').read_text(), 'local')
        self.assertFalse((self.traces/'cluster18_bench.txt').exists())
        self.assertIn('Choose a new', self.invoke('--execute').stderr)
        self.assertEqual(json.loads(self.state.read_text())['shortfall_mode'], 2)

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_snapshots_and_mode_drift(self):
        start = self.state.read_bytes()
        self.env['DRIFT'] = '1'
        p = self.invoke('arms=s3fifo_lruvec_cap,fifo_node', 'test_memory=true', '--execute')
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('Kernel identity or mode changed', p.stderr)
        self.assertFalse((self.out/'cluster17/fifo_node').exists())
        log, = self.out.glob('cluster17/*/repeat1/no_perf/*_throughput_none_direct_s3fifo.log')
        self.assertIn('completed_ops=15', log.read_text())
        self.assertEqual(self.state.read_bytes(), start)

    @unittest.skipUnless(os.geteuid() == 0, 'batch runner checks uid')
    def test_failure_restores_both_parameters(self):
        start = self.state.read_bytes()
        self.env['FAIL_ARM'] = '1'
        p = self.invoke('arms=fifo_node', '--execute')
        self.assertEqual(p.returncode, 47, p.stderr + p.stdout)
        self.assertEqual(self.state.read_bytes(), start)


if __name__ == '__main__':
    unittest.main()
