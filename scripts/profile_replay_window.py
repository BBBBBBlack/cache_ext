#!/usr/bin/env python3
"""Short CPU attribution of baseline inline/async replay, not a throughput trial.

Reuse a completed baseline's trace/options/seed. No replay-loop changes, BPF,
policy, new input conversion scheme or kernel changes. Full replays finish;
perf sampling is limited to a progress-triggered window. Preparation is excluded.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'bench'), str(ROOT / 'blocks')]
from perf_monitor import PerfMonitor

PROGRESS = re.compile(r'\[progress\] requests=(\d+)')


def replace_option(command, option, value):
    if option in command:
        index = command.index(option)
        command[index+1] = str(value)
    else:
        command.extend([option, str(value)])


def thread_snapshot(pid):
    rows = {}
    for task in sorted((Path('/proc') / str(pid) / 'task').glob('*')):
        try:
            rows[task.name] = {name: (task / name).read_text() for name in ('stat', 'status', 'comm')}
        except OSError:
            # A disappearing thread is explicit, not a fabricated zero delta.
            rows[task.name] = {'unavailable': True}
    return dict(monotonic_ns=time.monotonic_ns(), clock_ticks=os.sysconf('SC_CLK_TCK'), threads=rows)


def thread_deltas(before, after):
    result = {}
    for tid in sorted(before['threads'].keys() | after['threads'].keys()):
        a, b = before['threads'].get(tid), after['threads'].get(tid)
        if not a or not b or a.get('unavailable') or b.get('unavailable'):
            result[tid] = {'unavailable': True}
            continue
        # Strip pid/comm first: comm may contain whitespace or parentheses.
        aa, bb = (row['stat'].rsplit(')', 1)[1].split() for row in (a, b))
        if aa[19] != bb[19]:  # starttime (field 22); detect reused TIDs.
            result[tid] = {'unavailable': True, 'reason': 'tid_reused'}
            continue
        row = dict(comm=b['comm'].strip(),
                   user_cpu_s=(int(bb[11])-int(aa[11]))/before['clock_ticks'],
                   system_cpu_s=(int(bb[12])-int(aa[12]))/before['clock_ticks'])
        for key in ('voluntary_ctxt_switches', 'nonvoluntary_ctxt_switches'):
            values = []
            for snap in (a, b):
                match = re.search(rf'^{key}:\s*(\d+)$', snap['status'], re.M)
                values.append(int(match[1]) if match else None)
            row[key] = values[1]-values[0] if None not in values else None
        result[tid] = row
    return result


class WindowMonitor(PerfMonitor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.start_ops = int(os.environ['REPLAY_PROFILE_START_OPS'])
        self.end_ops = int(os.environ['REPLAY_PROFILE_END_OPS'])
        self.duration = float(os.environ['REPLAY_PROFILE_SECONDS'])
        self.call_graph = os.environ['REPLAY_PROFILE_CALL_GRAPH']
        self.reader = None
        self.partial = ''
        self.ops = 0
        self.window_started = None
        self.window_finished = False
        self.metadata.update(diagnostic=True, note='CPU window only; rates are instrumented, not no_perf results',
                             window=dict(start_ops_threshold=self.start_ops,
                                         end_ops_threshold=self.end_ops or None,
                                         seconds_limit=self.duration, call_graph=self.call_graph,
                                         progress_granularity='FIU 1M / MSR 100k completed operations',
                                         state='waiting'))

    def command(self, kind, pid, control, ack):
        if kind != 'record':
            raise RuntimeError('this diagnostic only supports perf record')
        return [self.binary, 'record', '--call-graph', self.call_graph,
                '-e', self.event, '-F', str(self.frequency), '-o', str(self.output / 'perf.data'),
                '-p', str(pid), '--delay=-1', f'--control=fd:{control},{ack}']

    def enable(self):
        # Perf events are opened while the child is gated. Inheritance records
        # workers created after exec; do not enable at the normal start boundary.
        self.metadata['status'] = 'waiting_for_progress'
        self.save()

    def read_progress(self):
        if self.reader is None:
            self.reader = (self.output / 'replay.log').open()
        text = self.partial + self.reader.read()
        lines = text.split('\n')
        self.partial = lines.pop()
        for line in lines:
            match = PROGRESS.search(line)
            if match:
                self.ops = max(self.ops, int(match.group(1)))

    def check(self, target):
        if self.closed:
            return
        super().check(target)
        self.read_progress()
        if self.window_started is None and self.ops >= self.start_ops:
            self.metadata['window']['threads_before'] = thread_snapshot(target.pid)
            super().enable()
            self.window_started = time.monotonic()
            self.metadata['window'].update(state='sampling', start_ops_observed=self.ops,
                                           started_monotonic_ns=time.monotonic_ns())
            self.save()
        if self.window_started is not None:
            expired = time.monotonic() - self.window_started >= self.duration
            reached = self.end_ops > 0 and self.ops >= self.end_ops
            if expired or reached:
                for monitor in self.monitors:
                    self.control(monitor, 'disable')
                self.metadata['window'].update(
                    state='complete', stop_reason='end_ops' if reached else 'seconds_limit',
                    end_ops_observed=self.ops, stopped_monotonic_ns=time.monotonic_ns(),
                    observed_duration_s=time.monotonic()-self.window_started,
                    threads_after=thread_snapshot(target.pid))
                window = self.metadata['window']
                window['thread_deltas'] = thread_deltas(window['threads_before'], window['threads_after'])
                self.window_finished = True
                self.close(strict=True)

    def close(self, strict=False):
        if self.closed:
            return
        try:
            if not self.window_finished:
                self.metadata['window']['state'] = 'not_reached' if self.window_started is None else 'truncated'
            super().close(strict=strict)
        finally:
            if self.reader is not None:
                self.reader.close()
                self.reader = None
        if strict and not self.window_finished:
            raise RuntimeError('replay ended before the requested CPU window completed; lower start-ops/seconds')


def run_arm():
    import a_bench_blocks
    a_bench_blocks.PerfMonitor = WindowMonitor
    # Verify the generated native binary before touching a cgroup or backing.
    original = a_bench_blocks.BlocksBenchmark.generate_configs

    def checked(self, configs):
        generated = original(self, configs)
        for config in generated:
            if config['native_sha256'] != os.environ['REPLAY_PROFILE_NATIVE_SHA']:
                raise RuntimeError('generated native binary differs from the pinned diagnostic SHA; '
                                   'refusing a mixed-version sequence')
        return generated

    a_bench_blocks.BlocksBenchmark.generate_configs = checked
    sys.argv = [str(ROOT / 'bench/a_bench_blocks.py'), *sys.argv[2:]]
    a_bench_blocks.main()


def load_source(source):
    entries = json.loads((source / 'results.json').read_text())
    baselines = [entry for entry in entries if entry['config']['policy_mode'] == 'baseline']
    if len(baselines) != 1:
        raise ValueError('source must contain exactly one completed baseline')
    entry = baselines[0]
    config = entry['config']
    run = json.loads((Path(entry['results']['artifacts']) / 'run.json').read_text())
    if run['status'] != 'success' or config['dataset'] not in ('msr', 'fiu'):
        raise ValueError('requires a successful MSR/FIU baseline')
    if config.get('replay_backend') != 'native' or config.get('feeder_source') != 'binary':
        raise ValueError('requires native replay and binary feeder')
    if config.get('cache_hygiene') != 'managed-files-before-after-v1' or config.get('input_residency') == 'locked':
        raise ValueError('requires current managed-file cleanup and prewarm-only input')
    commands = [shlex.split(line) for line in (source / 'commands.sh').read_text().splitlines() if line.strip()]
    baseline_commands = [command for command in commands if '--default-only' in command]
    if len(baseline_commands) != 1:
        raise ValueError('commands.sh must contain exactly one baseline command')
    command = baseline_commands[0]
    if Path(command[1]).resolve() != ROOT / 'bench/a_bench_blocks.py' or '--policy-loader' in command:
        raise ValueError('unexpected baseline command')
    if not Path(config['backing_seed']).is_file():
        raise ValueError('original seed missing; do not substitute another seed')
    return entry, command


def file_identity(path):
    st = Path(path).stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def native_source_hashes():
    return {str(ROOT / 'blocks' / name): hashlib.sha256(
        (ROOT / 'blocks' / name).read_bytes()).hexdigest()
        for name in ('native_replay.cpp', 'native_replay.py')}


def verify_native(selection):
    if native_source_hashes() != selection['source_hashes']:
        raise RuntimeError('native replay source changed during the diagnostic sequence')
    if hashlib.sha256(Path(selection['native_library']).read_bytes()).hexdigest() != selection['native_sha256']:
        raise RuntimeError('selected native binary changed during the diagnostic sequence')


def select_native(config, version):
    # Resolve once outside measurement, then pin the same build across all arms.
    # Each child independently regenerates its config and must match this SHA.
    from native_replay import build
    sources = native_source_hashes()
    selected = dict(build(), version=version, source_hashes=sources,
                    source_native_sha256=config['native_sha256'])
    verify_native(selected)
    if version == 'source' and selected['native_sha256'] != config['native_sha256']:
        raise RuntimeError('current native binary differs from source run; '
                           'use --native-version current explicitly to profile the modified replay, '
                           'or restore the source version for a historical reproduction')
    return selected


def main():
    if len(sys.argv) > 1 and sys.argv[1] == '--arm':
        run_arm()
        return
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--source', type=Path, required=True, help='completed baseline/S3FIFO pair directory')
    p.add_argument('--output', type=Path, required=True, help='new independent result directory')
    p.add_argument('--configs', default='w1c1,w2c2', help='ordered list; repetitions allowed; w1c1,w1c2,w2c2,w2c3')
    p.add_argument('--start-ops', type=int, default=10_000_000)
    p.add_argument('--end-ops', type=int, default=0, help='optional additional stop threshold; 0=time only')
    p.add_argument('--seconds', type=float, default=20)
    p.add_argument('--frequency', type=int, default=49)
    p.add_argument('--call-graph', choices=('dwarf,8192', 'fp'), default='dwarf,8192')
    p.add_argument('--native-version', choices=('source', 'current'), default='source',
                   help='source: require historical SHA; current: pin current build while reusing workload/seed')
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args()
    if a.start_ops < 0 or a.end_ops and a.end_ops <= a.start_ops or not 0 < a.seconds <= 60 or a.frequency <= 0:
        p.error('invalid window/frequency; require start>=0, end>start or 0, 0<seconds<=60')
    source, output = a.source.resolve(), a.output.resolve()
    if output.exists():
        p.error('output exists; choose a new directory')
    entry, original = load_source(source)
    config = entry['config']
    if a.start_ops >= entry['results']['operations']:
        p.error('start-ops is beyond the source run')
    modes = a.configs.split(',')
    if any(mode not in ('w1c1', 'w1c2', 'w2c2', 'w2c3') for mode in modes):
        p.error('unsupported --configs')
    plan = []
    for index, mode in enumerate(modes, 1):
        workers, cpus = map(int, re.fullmatch(r'w(\d+)c(\d+)', mode).groups())
        directory = output / f'{index}_{mode}'
        command = original.copy()
        for option, value in {'--cpu': cpus, '--workers': workers, '--replay-dispatch': 'async',
                              '--replay-batch-size': 32, '--perf-mode': 'record', '--perf-frequency': a.frequency,
                              '--backing-seed-mode': 'restore', '--results-file': directory/'results.json',
                              '--output-dir': directory, '--baseline-cgroup': f'blocks_profile_{os.getpid()}_{index}',
                              '--cache-ext-cgroup': f'cache_ext_profile_{os.getpid()}_{index}'}.items():
            replace_option(command, option, value)
        command[:2] = [sys.executable, str(Path(__file__).resolve()), '--arm']
        plan.append(dict(label=f'{index}_{mode}', command=command, output=str(directory)))
    if a.dry_run:
        print(f'Native version policy: {a.native_version}; source SHA256: {config["native_sha256"]}. '
              'Build resolution and identity checks occur on execution, not in dry-run.')
        for row in plan:
            print(shlex.join(row['command']))
        print(f'CPU sampling starts at observed ops >= {a.start_ops}, lasts at most {a.seconds}s; full replay finishes.')
        return
    if os.geteuid() != 0:
        p.error('run as root')
    seed = Path(config['backing_seed'])
    seed_id = file_identity(seed)
    selected_native = select_native(config, a.native_version)
    print(f'[Native] mode={a.native_version} source={config["native_sha256"]} '
          f'selected={selected_native["native_sha256"]}', flush=True)

    def verify():
        if file_identity(seed) != seed_id:
            raise RuntimeError('seed identity changed')
        verify_native(selected_native)
        for trace in config['traces']:
            st = Path(trace['path']).stat()
            if st.st_size != trace['size'] or st.st_mtime_ns != trace['mtime_ns']:
                raise RuntimeError('source trace changed')

    verify()
    env = {**os.environ, 'REPLAY_PROFILE_START_OPS': str(a.start_ops), 'REPLAY_PROFILE_END_OPS': str(a.end_ops),
           'REPLAY_PROFILE_SECONDS': str(a.seconds), 'REPLAY_PROFILE_CALL_GRAPH': a.call_graph,
           'REPLAY_PROFILE_NATIVE_SHA': selected_native['native_sha256']}
    # Same ordering lock as the normal comparison runner, and a per-backing
    # lock. Each child separately owns the standard cache-cleanup lock.
    with Path('/run/cache_ext_blocks_mglru.lock').open('a') as lock, \
         Path(str(config['backing']) + '.compare.lock').open('a') as backing_lock:
        for stream in (lock, backing_lock):
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        mglru = Path('/sys/kernel/mm/lru_gen/enabled')
        old_mglru = mglru.read_text()
        output.mkdir(parents=True)
        metadata = dict(source=str(source), source_kernel=json.loads(
            (Path(entry['results']['artifacts'])/'run.json').read_text())['configuration']['kernel'],
            running_kernel=os.uname().release, original_mglru=old_mglru, seed_identity=seed_id,
            boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            source_native_sha256=config['native_sha256'], selected_native=selected_native,
            plan=plan, status='running',
            window=dict(start_ops=a.start_ops, end_ops=a.end_ops, seconds=a.seconds,
                        frequency=a.frequency, call_graph=a.call_graph),
            note='Diagnostic rates only. Same progress start; time-limited windows may end at different progress.')

        def save():
            (output/'diagnostic.json').write_text(json.dumps(metadata, indent=2)+'\n')

        def interrupted(signum, frame):
            raise KeyboardInterrupt(signal.Signals(signum).name)

        previous = signal.signal(signal.SIGTERM, interrupted)
        save()
        try:
            mglru.write_text('0x0000\n')
            for row in plan:
                verify()
                directory = Path(row['output']);directory.mkdir()
                print('[Run]', row['label'], flush=True)
                with (directory/'console.log').open('x') as log:
                    process = subprocess.Popen(row['command'], env=env, stdout=log, stderr=subprocess.STDOUT)
                    try:
                        status = process.wait()
                    except BaseException:
                        if process.poll() is None:
                            process.terminate()
                            try: process.wait(timeout=45)
                            except subprocess.TimeoutExpired:
                                process.kill();process.wait()
                        raise
                row['exit_code'] = status
                save()
                if status:
                    raise RuntimeError(f'{row["label"]} failed; see {directory}/console.log')
                verify()
                artifact, = directory.glob(f'{config["dataset"]}-*')
                perf = json.loads((artifact/'perf.json').read_text())
                if perf['window']['state'] != 'complete':
                    raise RuntimeError('incomplete CPU window')
                row['artifact'] = str(artifact)
                save()
            # Decode only after all timed replays; never compete with later arms.
            binary = config.get('perf_binary', 'perf')
            for row in plan:
                artifact = Path(row['artifact'])
                # Keep raw stacks and reject header-only/empty captures rather
                # than reporting a successful attribution with zero samples.
                with (artifact/'perf-script.txt').open('x') as raw, \
                     (artifact/'perf-script.stderr').open('x') as err:
                    subprocess.run([binary, 'script', '-i', str(artifact/'perf.data'),
                                    '-F', 'comm,pid,tid,time,event,period,ip,sym,dso'],
                                   stdout=raw, stderr=err, check=True)
                marker = re.compile(r'\s' + re.escape(config.get('perf_event','cycles')) + r':')
                with (artifact/'perf-script.txt').open() as raw:
                    row['samples'] = sum(bool(marker.search(line)) for line in raw if not line.lstrip().startswith('#'))
                if not row['samples']:
                    raise RuntimeError(f'no recorded CPU samples in {artifact}')
                for name, options in [('perf-self.txt', ['--no-children']),
                                      ('perf-callgraph.txt', ['--children', '--call-graph', 'graph,0.5,caller'])]:
                    with (artifact/name).open('x') as report, (artifact/(name+'.stderr')).open('x') as err:
                        subprocess.run([binary, 'report', '--stdio', '--percent-limit', '0.2',
                                        '-i', str(artifact/'perf.data'), *options],
                                       stdout=report, stderr=err, check=True)
            metadata['status'] = 'complete'
        except BaseException as exc:
            metadata.update(status='failed', error=str(exc))
            raise
        finally:
            try: mglru.write_text(old_mglru)
            finally:
                signal.signal(signal.SIGTERM, previous)
                save()
    print('[Done]', output)


if __name__ == '__main__':
    main()
