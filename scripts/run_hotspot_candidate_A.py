#!/usr/bin/env python3
"""Collect the unchanged budget kernel reference: six cells, three rounds."""
import argparse
import csv
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess

from audit_filemap_lock_coverage import note_build_id

ROOT = Path(__file__).resolve().parents[1]
EXP = ROOT / 'results/analysis/budget_mode_20261107T112718Z'
BUILD = 'bae547f2cda226ae8ce677e552ed91478c3f57e0'
CELLS = [('stg_1', 's3fifo', 2), ('stg_1', 'fifo', 2),
         ('stg_1', 's3fifo', 1), ('stg_1', 'fifo', 1),
         ('prxy_0', 's3fifo', 2), ('mds_1', 's3fifo', 2)]


def plan():
    orders = [CELLS, CELLS[::-1], CELLS[4:] + CELLS[:4]]
    return [dict(name=f'r{r}_{trace}_{policy}_w{width}c{width}', round=r,
                 trace=trace, policy=policy, width=width)
            for r, cells in enumerate(orders, 1) for trace, policy, width in cells]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preflight(expected_release='6.6.8-cache-ext-budgetmode1', expected_build=BUILD):
    if os.geteuid() != 0:
        raise RuntimeError('execute requires root')
    release = subprocess.check_output(['uname', '-r'], text=True).strip()
    if release != expected_release:
        raise RuntimeError('unexpected kernel release: ' + release)
    if note_build_id(Path('/sys/kernel/notes').read_bytes()) != expected_build:
        raise RuntimeError('running build ID differs from selected kernel')
    if Path('/sys/kernel/mm/lru_gen/enabled').read_text().strip() != '0x0000':
        raise RuntimeError('disable MGLRU before executing')
    if not Path('/sys/module/vmscan/parameters/cache_ext_budget_mode').exists():
        raise RuntimeError('budget mode interface absent')
    frozen = {}
    skipped = {}
    for line in (EXP/'meta/runner_async_single_frozen.sha256').read_text().splitlines():
        expected, name = line.split(maxsplit=1)
        path = Path(name) if name.startswith('/') else ROOT/name
        actual = digest(path)
        if name == 'scripts/run_replay_io_diag.sh':
            skipped[name] = dict(expected=expected, actual=actual,
                                 reason='not invoked with perf=none and no monitor wrapper')
        else:
            if actual != expected:
                raise RuntimeError('frozen runner changed: ' + name)
            frozen[str(path)] = actual
    for trace in ('stg_1', 'prxy_0', 'mds_1'):
        for suffix in ('.img', '.img.sha256'):
            path = EXP/'seeds'/('msr_' + trace + suffix)
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError('missing existing seed/creation record: ' + str(path))
    extra = ['scripts/run_hotspot_candidate_A.py', 'scripts/audit_filemap_lock_coverage.py',
             'policies/cache_ext_s3fifo.out', 'policies/cache_ext_fifo.out',
             'linux/mm/cache_ext_ds.c', 'linux/mm/memcontrol.c',
             'linux/include/linux/cache_ext.h', 'linux/mm/vmscan.c']
    for name in extra:
        frozen[str(ROOT/name)] = digest(ROOT/name)
    return frozen, skipped


def commands(label, arms, expected_release=None):
    q = shlex.quote
    lines = ['set -Eeuo pipefail', 'cd ' + q(str(ROOT)),
             'EXP=' + q(str(EXP)), 'source "$EXP/meta/environment.sh"',
             'source "$EXP/run_lib_seed_create_only.sh"',
             'previous_mode=$(cat "$MODE_PARAM")',
             'trap \'printf "%s\\n" "$previous_mode" > "$MODE_PARAM"\' EXIT',
             'unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE',
             'export BLOCKS_REPLAY_PERF_MODE=none BLOCKS_SKIP_POLICY=false']
    if expected_release is not None:
        lines.append('EXPECTED_KERNEL=' + q(expected_release))
    for arm in arms:
        width = arm['width']
        batch, dispatch = (64, 'async-single') if width == 1 else (32, 'async')
        arm_label = q(label + '/' + arm['name'])
        lines += [f'printf "\\nStarting {arm["name"]}\\n"',
                  f'export BLOCKS_CPU={width} BLOCKS_WORKERS={width}',
                  f'export BLOCKS_REPLAY_BATCH_SIZE={batch} BLOCKS_REPLAY_DISPATCH={dispatch}',
                  f'begin_blocks_seed_block {arm_label} msr {arm["trace"]} restore false',
                  f'run_blocks_arm {arm_label} msr {arm["trace"]} {arm["policy"]} 1 restore false false',
                  'end_blocks_seed_block']
    return '\n'.join(lines) + '\n'


def summarize(label, arms, boot, expected_build=BUILD):
    rows, references = [], {}
    for arm in arms:
        result = EXP/'arms/blocks'/label/arm['name']/'results.json'
        entries = json.loads(result.read_text())
        if len(entries) != 1:
            raise RuntimeError('expected exactly one policy stage: ' + str(result))
        c, r = entries[0]['config'], entries[0]['results']
        rw, ops = r['resource_window'], r['operations']
        assert c['policy_mode'] == 'loader' and c['perf_mode'] == 'none'
        assert not rw['errors'] and ops > 0
        assert r['max_outstanding_requests'] == 64
        assert c['workers'] == c['cpus'] == arm['width']
        meta = EXP/'meta/blocks'/label/arm['name']
        assert (meta/'exit_status.txt').read_text().strip() == '0'
        for stage in ('before', 'after'):
            for name, expected in [('kernel_build_id.txt', expected_build), ('boot_id.txt', boot),
                                   ('mode.txt', '1'), ('mglru.txt', '0x0000')]:
                assert (meta/stage/name).read_text().strip() == expected, str(meta/stage/name)
        for stage in ('before', 'after'):
            assert (meta/f'seed_identity.{stage}.check.log').is_file()
        identity = [c.get(k) for k in ('native_sha256', 'implementation_sha256',
                    'policy_sha256', 'binary_trace_key', 'cgroup_size', 'cpu_ids',
                    'input_cpu_ids', 'replay_dispatch', 'replay_batch_size',
                    'cache_hygiene', 'backing_seed', 'fill_backing')]
        key = (arm['trace'], arm['policy'], arm['width'])
        repeat_identity = [ops, identity]
        assert references.setdefault(key, repeat_identity) == repeat_identity, key
        ce = rw['cache_ext_reclaim_stat']['delta']
        row = {**arm, 'operations': ops, 'throughput_op_s': ops/r['elapsed_seconds'],
               'cpu_us_op': rw['cpu_stat']['delta']['usage_usec']/ops,
               'refault_op': rw['memory_stat_delta']['workingset_refault_file']/ops,
               'psi_full_us_op': rw['memory_psi']['full']['delta_total_us']/ops,
               'cache_ext_reclaimed_pages_op': ce['reclaimed_pages']/ops,
               'native_sha256': c['native_sha256'], 'policy_sha256': c['policy_sha256'],
               'result_path': str(result)}
        # Keep devices separate: summing stacked block devices can double-count IO.
        row['io_by_device'] = {device: {k: v/ops for k, v in stat['delta'].items()}
                               for device, stat in rw['io_stat'].items()}
        rows.append(row)
    return rows


def main(variant='A', kernel_release='6.6.8-cache-ext-budgetmode1', build_id=BUILD,
         expected_sources=None, extra_inputs=()):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', default=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    ap.add_argument('--execute', action='store_true', help='default only prints the plan')
    args = ap.parse_args()
    if not args.run_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in args.run_id):
        ap.error('invalid run ID')
    label = 'hotspot_' + variant + '_' + args.run_id
    arms = plan()
    print(json.dumps(dict(label=label, arms=arms, mode=1, perf='none',
                          total_outstanding=64, execute=args.execute), indent=2), flush=True)
    if not args.execute:
        return
    hashes, skipped = preflight(kernel_release, build_id)
    for name, expected in (expected_sources or {}).items():
        if digest(ROOT/name) != expected:
            raise RuntimeError('source differs from selected build: ' + name)
    for name in extra_inputs:
        hashes[str(ROOT/name)] = digest(ROOT/name)
    with (EXP/'meta/replay_io_diag.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The manager takes this lock itself; check availability without retaining it.
        with Path('/run/cache_ext_blocks_cache.lock').open('a') as cache_lock:
            fcntl.flock(cache_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for part in ('analysis', 'arms/blocks', 'meta/blocks', 'meta/seed_blocks'):
            if (EXP/part/label).exists():
                raise RuntimeError('run ID already exists: ' + label)
        out = EXP/'analysis'/label
        out.mkdir()
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        (out/'plan.json').write_text(json.dumps(dict(version=variant, build_id=build_id,
            boot_id=boot, arms=arms, inputs=hashes, excluded_frozen_inputs=skipped), indent=2)+'\n')
        script = out/'commands.sh'
        script.write_text(commands(label, arms, kernel_release))
        subprocess.run(['bash', '-n', str(script)], check=True)
        print('Results: ' + str(out), flush=True)
        subprocess.run(['bash', str(script)], cwd=ROOT, check=True)
        for name, expected in hashes.items():
            if digest(Path(name)) != expected:
                raise RuntimeError('input changed during measurement: ' + name)
        rows = summarize(label, arms, boot, build_id)
        (out/'metrics.json').write_text(json.dumps(rows, indent=2)+'\n')
        with (out/'metrics.csv').open('w') as f:
            fields = [k for k in rows[0] if k != 'io_by_device']
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        (out/'completed.txt').write_text(datetime.now(timezone.utc).isoformat()+'\n')
        print('Completed 18 policy arms: ' + str(out/'metrics.csv'), flush=True)


if __name__ == '__main__':
    main()
