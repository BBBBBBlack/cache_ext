#!/usr/bin/env python3
"""Run a bounded, symmetric probe-perturbation audit using the existing seed runner."""
import argparse
from collections import defaultdict
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import statistics
import subprocess

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ('none', 'perf', 'filemap', 'contention', 'full')
EXPECTED_BUILD = 'bae547f2cda226ae8ce677e552ed91478c3f57e0'


def summarize(exp, label, plan):
    groups = defaultdict(list)
    reference = None
    boot_reference = None
    for arm in plan:
        path = exp / 'arms/blocks' / label / arm['name']
        entries = json.loads((path / 'results.json').read_text())
        if len(entries) != 1:
            raise ValueError(f'{path}: expected one result')
        e = entries[0]
        c, r = e['config'], e['results']
        rw, ops = r['resource_window'], r['operations']
        identity = [c.get(k) for k in ('native_sha256', 'implementation_sha256',
                    'policy_sha256', 'binary_trace_key', 'cgroup_size', 'workers', 'cpus',
                    'cpu_ids', 'input_cpu_ids', 'replay_dispatch', 'replay_batch_size',
                    'cache_hygiene', 'backing_seed', 'fill_backing', 'policy_mode')]
        if reference is None:
            reference = identity
        if identity != reference:
            raise ValueError(f'{path}: replay/input/policy configuration changed')
        expected_perf = 'none' if arm['profile'] == 'none' else 'record'
        if c['perf_mode'] != expected_perf or rw['errors']:
            raise ValueError(f'{path}: invalid perf mode or resource errors')
        run_paths = list(path.rglob('run.json'))
        if len(run_paths) != 1 or json.loads(run_paths[0].read_text())['status'] != 'success':
            raise ValueError(f'{path}: missing successful run record')
        meta = exp / 'meta/blocks' / label / arm['name']
        if (meta / 'exit_status.txt').read_text().strip() != '0':
            raise ValueError(f'{path}: arm failed')
        for stage in ('before', 'after'):
            for name, expected in [('mode.txt', '1'), ('mglru.txt', '0x0000'),
                                   ('kernel_build_id.txt', EXPECTED_BUILD)]:
                if (meta / stage / name).read_text().strip() != expected:
                    raise ValueError(f'{path}: {stage}/{name} identity mismatch')
        if (meta/'before/boot_id.txt').read_bytes() != (meta/'after/boot_id.txt').read_bytes():
            raise ValueError(f'{path}: boot changed')
        boot = (meta/'before/boot_id.txt').read_bytes()
        if boot_reference is None:
            boot_reference = boot
        if boot != boot_reference:
            raise ValueError(f'{path}: different boot across arms')
        counters = [json.loads(p.read_text()) for p in path.rglob('filemap_spin_diag.json')]
        if arm['profile'] in ('none', 'perf') and counters:
            raise ValueError(f'{path}: unexpected BPF helper output')
        if arm['profile'] in ('filemap', 'contention', 'full'):
            if len(counters) != 1:
                raise ValueError(f'{path}: expected filemap output')
            monitors = [json.loads(p.read_text()) for p in path.rglob('perf.json')]
            if len(monitors) != 1 or monitors[0].get('diagnostic_profile') != arm['profile']:
                raise ValueError(f'{path}: diagnostic profile mismatch')
        io = rw['io_stat']['253:1']['delta']
        groups[arm['profile']].append({
            'operations': ops, 'throughput_op_s': ops/r['elapsed_seconds'],
            'cpu_us_op': rw['cpu_stat']['delta']['usage_usec']/ops,
            'read_bytes_op': io['rbytes']/ops, 'write_bytes_op': io['wbytes']/ops,
            'refault_op': rw['memory_stat_delta']['workingset_refault_file']/ops,
            'psi_full_us_op': rw['memory_psi']['full']['delta_total_us']/ops,
            'pgsteal_op': rw['memory_stat_delta']['pgsteal']/ops,
            'cache_ext_reclaimed_op': rw['cache_ext_reclaim_stat']['delta']['reclaimed_pages']/ops,
            'filemap_entries_op': counters[0]['entries']/ops if counters else None,
            'filemap_completed_op': counters[0]['completed']/ops if counters else None,
        })
    if len({v['operations'] for rows in groups.values() for v in rows}) != 1:
        raise ValueError('operation counts differ')
    summary = {}
    for profile, rows in groups.items():
        summary[profile] = {'n': len(rows), 'metrics': {}}
        for key in rows[0]:
            values = [r[key] for r in rows if r[key] is not None]
            if values:
                summary[profile]['metrics'][key] = {
                    'mean': statistics.mean(values), 'min': min(values), 'max': max(values)}
    effects = {}
    for profile in groups:
        if profile == 'none' or 'none' not in groups:
            continue
        effects[profile+'_vs_none_pct'] = {}
        for metric in ('throughput_op_s', 'cpu_us_op'):
            base = summary['none']['metrics'][metric]['mean']
            effects[profile+'_vs_none_pct'][metric] = 100*(summary[profile]['metrics'][metric]['mean']/base-1)
    return {'schema': 'filemap-probe-perturbation-v1', 'groups': summary, 'raw': groups,
            'effects': effects, 'note': 'Descriptive symmetric audit, not a speedup claim. '
            'One pair does not establish variance; no fixed probe cost is subtracted. '
            'filemap vs contention changes waiter aggregation; perf vs filemap changes all filemap probes. '
            'This does not measure a new holder collector.'}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--exp', type=Path, default=ROOT/'results/analysis/budget_mode_20261107T112718Z')
    ap.add_argument('--trace', default='stg_1', choices=['stg_1', 'prxy_0'])
    ap.add_argument('--policy', choices=['s3fifo', 'fifo', 'baseline'], default='s3fifo')
    ap.add_argument('--width', choices=['w1', 'w2'], default='w2')
    ap.add_argument('--profiles', default=','.join(PROFILES))
    ap.add_argument('--repeats', type=int, default=1)
    ap.add_argument('--integration', action='store_true', help='one profile, one arm only')
    ap.add_argument('--run-id', default=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    action = ap.add_mutually_exclusive_group()
    action.add_argument('--execute', action='store_true')
    action.add_argument('--dry-run', action='store_true')
    args = ap.parse_args()
    if not args.run_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in args.run_id):
        ap.error('invalid run ID')
    profiles = args.profiles.split(',')
    if len(set(profiles)) != len(profiles) or not set(profiles) <= set(PROFILES) or not 1 <= args.repeats <= 3:
        ap.error('invalid profiles/repeats')
    if args.integration and (len(profiles) != 1 or args.repeats != 1):
        ap.error('integration requires one profile and repeats=1')
    sequence = profiles if args.integration else (profiles + profiles[::-1])*args.repeats
    plan = [{'name': f'{i:02d}_{profile}', 'profile': profile} for i, profile in enumerate(sequence)]
    label = f'probe_audit_{args.run_id}'
    workers, batch, dispatch = (1, 64, 'async-single') if args.width == 'w1' else (2, 32, 'async')
    print(json.dumps({'label': label, 'plan': plan, 'mode': 1, 'workers': workers,
                      'cpus': workers, 'dispatch': dispatch, 'batch': batch,
                      'total_outstanding': 64, 'policy': args.policy, 'execute': args.execute}, indent=2), flush=True)
    if not args.execute:
        return
    if Path('/sys/module/vmscan/parameters/cache_ext_budget_mode').exists() is False:
        raise SystemExit('budget interface absent; boot the installed budget kernel first')
    if Path('/sys/kernel/mm/lru_gen/enabled').read_text().strip() != '0x0000':
        raise SystemExit('MGLRU must match prior experiments (0x0000); not changed automatically')
    from audit_filemap_lock_coverage import note_build_id
    if note_build_id(Path('/sys/kernel/notes').read_bytes()) != EXPECTED_BUILD:
        raise SystemExit('running kernel build ID does not match 6.6.8-cache-ext-budgetmode1')
    for part in ('arms/blocks', 'meta/blocks', 'meta/seed_blocks', 'analysis'):
        if (args.exp/part/label).exists():
            raise SystemExit('run ID already exists: '+label)
    # Same lock as previous diagnostic runners. Existing benchmark managers also
    # hold the managed-file lock; refuse rather than disturb an active benchmark.
    import fcntl
    with (args.exp/'meta/replay_io_diag.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with Path('/run/cache_ext_blocks_cache.lock').open('a') as cache_lock:
            fcntl.flock(cache_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if any(p['profile'] in ('filemap', 'contention', 'full') for p in plan):
            subprocess.run(['bash', 'scripts/build_replay_io_diag.sh'], cwd=ROOT, check=True)
        out = args.exp/'analysis'/label
        out.mkdir(parents=True, exist_ok=False)
        inputs = ['scripts/replay_io_diag.bpf.c', 'scripts/replay_io_diag.c',
                  'scripts/replay_io_monitor.py', 'scripts/filemap_spin_output.c',
                  'scripts/filemap_spin_validate.py', 'scripts/build_replay_io_diag.sh',
                  'scripts/run_filemap_probe_audit.py', 'blocks/native_replay.cpp',
                  'blocks/native_replay.py', 'bench/a_bench_blocks.py',
                  'scripts/replay_io_diag', 'scripts/replay_io_diag.bpf.o',
                  'scripts/replay_io_diag.skel.h']
        if not any(p['profile'] in ('filemap', 'contention', 'full') for p in plan):
            inputs = [p for p in inputs if p not in ('scripts/replay_io_diag',
                      'scripts/replay_io_diag.bpf.o', 'scripts/replay_io_diag.skel.h')]
        hashes = {p: hashlib.sha256((ROOT/p).read_bytes()).hexdigest() for p in inputs}
        (out/'plan.json').write_text(json.dumps({'plan': plan, 'inputs': hashes}, indent=2)+'\n')
        q = shlex.quote
        policy = 's3fifo' if args.policy == 'baseline' else args.policy
        baseline = 'true' if args.policy == 'baseline' else 'false'
        script = ['set -Eeuo pipefail', 'cd '+q(str(ROOT)), 'EXP='+q(str(args.exp.resolve())),
                  'source "$EXP/meta/environment.sh"', 'source "$EXP/run_lib_seed_create_only.sh"',
                  'previous_mode=$(cat "$MODE_PARAM")',
                  'trap \'printf "%s\\n" "$previous_mode" > "$MODE_PARAM"\' EXIT',
                  f'export BLOCKS_CPU={workers} BLOCKS_WORKERS={workers} BLOCKS_REPLAY_DISPATCH={dispatch}',
                  f'export BLOCKS_REPLAY_BATCH_SIZE={batch} BLOCKS_MAX_OUTSTANDING=64 BLOCKS_REPLAY_PERF_FREQUENCY=49',
                  f'begin_blocks_seed_block {q(label)} msr {q(args.trace)} restore false']
        for arm in plan:
            profile = arm['profile']
            script.extend(['unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE',
                           'export BLOCKS_REPLAY_PERF_MODE='+('none' if profile == 'none' else 'record')])
            if profile not in ('none', 'perf'):
                script.append('export BLOCKS_REPLAY_MONITOR_WRAPPER='+q(str(ROOT/'scripts/replay_io_monitor.py')))
                script.append('export BLOCKS_DIAG_PROFILE='+profile)
            script.append(f'BLOCKS_SKIP_POLICY={baseline} run_blocks_arm {q(label+"/"+arm["name"])} msr {q(args.trace)} {policy} 1 restore {baseline} false')
        script.append('end_blocks_seed_block')
        commands = out/'commands.sh'
        commands.write_text('\n'.join(script)+'\n')
        with (out/'console.log').open('x') as log:
            subprocess.run(['bash', str(commands)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
        for p, digest in hashes.items():
            if hashlib.sha256((ROOT/p).read_bytes()).hexdigest() != digest:
                raise RuntimeError('source changed during audit: '+p)
        report = summarize(args.exp, label, plan)
        (out/'summary.json').write_text(json.dumps(report, indent=2)+'\n')
        print('Summary: '+str(out/'summary.json'))


if __name__ == '__main__':
    main()
