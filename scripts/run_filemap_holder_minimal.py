#!/usr/bin/env python3
"""One bounded stg_1/S3FIFO/w2 holder audit: perf, holder, holder, perf."""
import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import statistics
import subprocess

from run_hotspot_candidate_A import ROOT, EXP, preflight, digest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--run-id', default=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'))
    ap.add_argument('--execute', action='store_true')
    ap.add_argument('--configure', action='store_true', help='set MGLRU=0 and budget=1 after verifying B1 build ID')
    ap.add_argument('--integration-only', action='store_true', help='500000 requests with real policy; require deletion/registry/ghost samples')
    args = ap.parse_args()
    if not args.run_id or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in args.run_id):
        ap.error('invalid run ID')
    label = 'holder_minimal_' + args.run_id
    profiles = ['holder'] if args.integration_only else ['reference', 'holder', 'holder', 'reference']
    identity = json.loads((ROOT/'backups/6.6.8-cache-ext-budgetmode1-b1/identity.json').read_text())
    print(json.dumps(dict(label=label, profiles=profiles, kernel=identity['kernel_release'],
                          trace='stg_1', policy='s3fifo', workers=2, perf_frequency=49,
                          active_us=1000, period_us=100000, execute=args.execute)), flush=True)
    if not args.execute:
        return
    from audit_filemap_lock_coverage import note_build_id
    if note_build_id(Path('/sys/kernel/notes').read_bytes()) != identity['build_id']:
        raise RuntimeError('B1 build ID required before any configuration/attach')
    original_config = {p: Path(p).read_text().strip() for p in
                       ('/sys/kernel/mm/lru_gen/enabled', '/sys/module/vmscan/parameters/cache_ext_budget_mode')}
    if args.configure:
        Path('/sys/kernel/mm/lru_gen/enabled').write_text('0\n')
        Path('/sys/module/vmscan/parameters/cache_ext_budget_mode').write_text('1\n')
    hashes, skipped = preflight(identity['kernel_release'], identity['build_id'])
    for name, sha in identity['sources'].items():
        if digest(ROOT/name) != sha:
            raise RuntimeError('B1 source mismatch: '+name)
    # The frozen library records old diagnostic files whenever any wrapper is
    # present. These extra hashes record the actual new helper/wrapper as well.
    for path in [*ROOT.glob('scripts/filemap_holder*'), ROOT/'scripts/build_filemap_holder.sh',
                 ROOT/'scripts/analyze_filemap_holder.py', Path(__file__),
                 EXP/'run_lib_seed_create_only.sh', EXP/'meta/environment.sh']:
        if path.is_file(): hashes[str(path)] = digest(path)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    q = shlex.quote
    with (EXP/'meta/replay_io_diag.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with Path('/run/cache_ext_blocks_cache.lock').open('a') as cache_lock:
            fcntl.flock(cache_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for part in ('analysis', 'arms/blocks', 'meta/blocks', 'meta/seed_blocks'):
            if (EXP/part/label).exists(): raise RuntimeError('run ID exists')
        out = EXP/'analysis'/label; out.mkdir()
        (out/'plan.json').write_text(json.dumps(dict(profiles=profiles, inputs=hashes,
            skipped=skipped, boot=boot, kernel=identity, original_config=original_config,
            note='Both profiles use identical perf record. reference is perf-only, not uninstrumented.',
            acceptance='Zero loss/count/interval errors; assess matched coverage and paired perturbation.'), indent=2)+'\n')
        from filemap_holder_integration import run as integration
        integration(out/'integration')
        print('Short integration passed; starting real-policy replay arms.', flush=True)
        lines = ['set -Eeuo pipefail', 'cd '+q(str(ROOT)), 'EXP='+q(str(EXP)),
                 'source "$EXP/meta/environment.sh"', 'source "$EXP/run_lib_seed_create_only.sh"',
                 'EXPECTED_KERNEL='+q(identity['kernel_release']), 'previous_mode=$(cat "$MODE_PARAM")',
                 'trap \'printf "%s\\n" "$previous_mode" > "$MODE_PARAM"\' EXIT',
                 'export BLOCKS_CPU=2 BLOCKS_WORKERS=2 BLOCKS_REPLAY_DISPATCH=async BLOCKS_REPLAY_BATCH_SIZE=32',
                 'export BLOCKS_REPLAY_PERF_MODE=record BLOCKS_REPLAY_PERF_FREQUENCY=49 BLOCKS_SKIP_POLICY=false',
                 'export BLOCKS_REPLAY_MONITOR_WRAPPER='+q(str(ROOT/'scripts/filemap_holder_monitor.py'))]
        if args.integration_only:
            lines.append('export BLOCKS_HOLDER_MAX_EVENTS=500000')
        else:
            lines.append('unset BLOCKS_HOLDER_MAX_EVENTS')
        for i, profile in enumerate(profiles):
            arm = f'{label}/{i:02d}_{profile}'
            lines += ['export BLOCKS_HOLDER_PROFILE='+profile,
                      f'begin_blocks_seed_block {q(arm)} msr stg_1 restore false',
                      f'run_blocks_arm {q(arm)} msr stg_1 s3fifo 1 restore false false', 'end_blocks_seed_block']
        cmd = out/'commands.sh'; cmd.write_text('\n'.join(lines)+'\n')
        with (out/'console.log').open('x') as log:
            subprocess.run(['bash', str(cmd)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
        for path, sha in hashes.items():
            if digest(Path(path)) != sha: raise RuntimeError('input changed during audit: '+path)
        rows = []; stable = None
        for i, profile in enumerate(profiles):
            d = EXP/'arms/blocks'/label/f'{i:02d}_{profile}'
            entries = json.loads((d/'results.json').read_text()); assert len(entries) == 1
            c, r = entries[0]['config'], entries[0]['results']; rw = r['resource_window']
            current = [c.get(k) for k in ('native_sha256', 'implementation_sha256', 'policy_sha256',
                        'binary_trace_key', 'cgroup_size', 'workers', 'cpus', 'cpu_ids', 'input_cpu_ids',
                        'replay_dispatch', 'replay_batch_size', 'cache_hygiene', 'backing_seed', 'fill_backing')]
            if stable is None: stable = current
            assert current == stable and c['perf_mode'] == 'record' and not rw['errors']
            meta = EXP/'meta/blocks'/label/f'{i:02d}_{profile}'
            assert (meta/'exit_status.txt').read_text().strip() == '0'
            for when in ('before', 'after'):
                for name, expected in [('kernel_build_id.txt', identity['build_id']), ('boot_id.txt', boot),
                                       ('mode.txt', '1'), ('mglru.txt', '0x0000')]:
                    assert (meta/when/name).read_text().strip() == expected
            perf_files = list(d.rglob('perf.json')); assert len(perf_files) == 1
            perf = json.loads(perf_files[0].read_text())
            assert perf['status'] == 'complete' and not perf['errors'] and perf['holder_diagnostic'] == profile
            row = dict(profile=profile, operations=r['operations'], throughput=r['operations']/r['elapsed_seconds'],
                       cpu_us_op=rw['cpu_stat']['delta']['usage_usec']/r['operations'],
                       psi_full_us=rw['memory_psi']['full']['delta_total_us'], result=str(d/'results.json'))
            if profile == 'holder':
                p = next(d.rglob('holder.summary.json')); summary = json.loads(p.read_text())
                assert summary['validation'] == 'passed'
                row['holder_summary'] = str(p); row['matched_wait_pct'] = summary['matched_wait_pct']
                if args.integration_only:
                    assert r['operations'] == 500000
                    for phase in ('valid_del_inclusive', 'registry_acquire_helper', 'ghost_record_inclusive'):
                        assert summary['phase_ns_inclusive'].get(phase, 0) > 0, phase
            rows.append(row)
        assert len({r['operations'] for r in rows}) == 1
        means = {p: {k: statistics.mean(r[k] for r in rows if r['profile'] == p)
                     for k in ('throughput', 'cpu_us_op')} for p in set(profiles)}
        change = {k: 100*(means['holder'][k]/means['reference'][k]-1) for k in means['holder']} if 'reference' in means else {}
        report = dict(rows=rows, means=means, holder_vs_perf_reference_pct=change,
                      warning='Descriptive 4-arm perturbation audit on B1. No extrapolation to uninstrumented cost shares.')
        (out/'summary.json').write_text(json.dumps(report, indent=2)+'\n')
        print(json.dumps(dict(output=str(out), change_pct=change)), flush=True)


if __name__ == '__main__': main()
