#!/usr/bin/env python3
"""G3 same-kernel scalar/folio validation and ABBA runner. Explicit execution."""
import argparse
import csv
from decimal import Decimal
import os
from pathlib import Path
import re
import subprocess
import sys

import ghost_g2_ab as common
from audit_filemap_lock_coverage import note_build_id

ROOT = common.ROOT
RELEASE = '6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3'
ARCHIVE = ROOT/'backups'/RELEASE
RECORD = ROOT/'results/analysis/ghost_g3_splitv2_g2/validation.json'
POLICIES = ROOT/'results/analysis/ghost_g3_splitv2_g2/policies'
read, write, digest = common.read, common.write, common.digest


def sources():
    expected = read(ROOT/'results/analysis/ghost_g2_splitv2_20261115/validation.json')['sources']
    expected.update({f: h for f, h in read(RECORD)['sources'].items() if f.startswith('linux/')})
    return expected


def check_sources():
    for f, h in {**sources(), **read(RECORD)['sources']}.items():
        if digest(ROOT/f) != h:
            raise RuntimeError('Source/config changed: '+f)


def verify(configure=False):
    identity = read(ARCHIVE/'identity.json')
    build = note_build_id(Path('/sys/kernel/notes').read_bytes())
    if (identity['kernel_release'] != RELEASE or identity['sources'] != sources() or
            os.uname().release != RELEASE or build != identity['build_id']):
        raise RuntimeError('G3 running kernel/archive mismatch')
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes', str(ARCHIVE/'vmlinux')], text=True)
    if re.search(r'Build ID: ([0-9a-f]+)', notes)[1] != build:
        raise RuntimeError('G3 symbols mismatch')
    mglru = Path('/sys/kernel/mm/lru_gen/enabled')
    budget = Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        mglru.write_text('0\n')
        budget.write_text('1\n')
    if int(mglru.read_text(), 0) != 0 or budget.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU0/budget1; verify --configure')
    return dict(kernel_release=RELEASE, build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0, budget_mode=1, symbols=str(ARCHIVE/'vmlinux'))


def experiment(name):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
        raise ValueError('Invalid experiment/run ID')
    return ROOT/'results/analysis'/('ghost_g3_ab_'+name)


def prepare(name):
    out = experiment(name)
    if out.exists():
        raise RuntimeError('Experiment exists: '+str(out))
    check_sources()
    # Reuse identical seeds and traces from the completed G2 experiment.
    manifest = read(ROOT/'results/analysis/ghost_g2_ab_splitv2_g2_01/experiment.json')
    common.check_inputs(manifest)
    sys.path.insert(0, str(ROOT/'blocks'))
    from native_replay import build
    native = build()
    if native['native_sha256'] != manifest['references']['src2_1/s3fifo']['native_sha256']:
        raise RuntimeError('Native build changed')
    policy_manifest = read(POLICIES/'manifest.json')
    for mode in ['scalar', 'folio']:
        for f, h in policy_manifest['variants'][mode].items():
            path = POLICIES/mode/f
            if digest(path) != h:
                raise RuntimeError('Policy artifact changed: '+str(path))
            manifest['inputs'][str(path)] = h
    for p in [Path(__file__).resolve(), RECORD, ARCHIVE/'identity.json', POLICIES/'manifest.json',
              Path('/root/data/msr/msr_wss.csv')]:
        manifest['inputs'][str(p)] = digest(p)
    out.mkdir()
    write(out/'experiment.json', manifest)
    return {'experiment': str(out), 'inputs_frozen': len(manifest['inputs'])}


def command(path, trace, mode, manifest, smoke):
    cmd = common.command(path, trace, 's3fifo', manifest)
    cmd.append('policy_loader='+str(POLICIES/mode/'cache_ext_s3fifo.out'))
    if smoke:
        # max_cgroup_bytes is a SKIP threshold, not a clamp. Choose a WSS
        # percentage which the resolver rounds UP to exactly 64 MiB.
        with Path('/root/data/msr/msr_wss.csv').open() as f:
            wss = int(next(row['wss_bytes'] for row in csv.DictReader(f) if row['trace'] == trace))
        pct = Decimal('63.5')*1024*1024*100/Decimal(wss)
        cmd = [arg for arg in cmd if not arg.startswith(('cgroup_pct=', 'max_cgroup_bytes='))]
        cmd += ['cgroup_pct='+str(pct), 'max_cgroup_bytes=0', 'max_events=32768']
    return cmd


def require_result(path, log):
    if not (path/'results.json').is_file():
        tail = '\n'.join(log.read_text().splitlines()[-12:])
        raise RuntimeError('Runner returned without results.json; arm was skipped or incomplete. '
                           'See '+str(log)+'\n'+tail)


def validate(path, trace, mode, manifest, smoke):
    entries = read(path/'results.json')
    if len(entries) != 1:
        raise RuntimeError('Expected one policy entry')
    c, r = entries[0]['config'], entries[0]['results']
    w = r['resource_window']
    artifact = Path(r['artifacts'])
    ref = manifest['references'][trace+'/s3fifo']
    expected_policy = manifest['inputs'][str(POLICIES/mode/'cache_ext_s3fifo.out')]
    if (c['policy_sha256'] != expected_policy or c['native_sha256'] != ref['native_sha256'] or
        c['backing_seed'] != ref['backing_seed'] or c['backing_seed_mode'] != 'restore' or
        c['cache_hygiene'] != 'managed-files-before-after-v1' or
        c['workers'] != 1 or c['cpus'] != 1 or c['perf_mode'] != 'none' or
        c['replay_dispatch'] != 'async-single' or r['max_outstanding_requests'] != 64 or
        w['errors'] or any(w['memory_events']['delta'].get(k, 0) for k in ['oom', 'oom_kill']) or
        w['cache_ext_reclaim_stat']['delta']['node_alloc_fail_folios'] or
        read(artifact/'run.json')['status'] != 'success'):
        raise RuntimeError('Arm validation failed: '+str(path))
    if r['requests'] != (32768 if smoke else ref['requests']):
        raise RuntimeError('Request count mismatch')
    if not smoke and (c['cgroup_size'] != ref['cgroup_size'] or c['binary_trace_key'] != ref['binary_trace_key']):
        raise RuntimeError('Input configuration changed')
    if smoke and c['cgroup_size'] != 64*1024*1024:
        raise RuntimeError('Smoke must run with exactly 64 MiB')
    log = (artifact/'policy.log').read_text()
    if ('ghost_key='+('folio_g3' if mode == 'folio' else 'scalar') not in log or
            'ghost_backend=kernel_fifo capacity=4000000' not in log):
        raise RuntimeError('Wrong ghost implementation')
    final = [line for line in log.splitlines() if 'phase=final' in line]
    if not final:
        raise RuntimeError('Missing final accounting/detach')
    for line in [line for line in log.splitlines() if '[S3FIFO accounting]' in line]:
        counts = dict(re.findall(r'(\w+)=(-?\d+)', line))
        for k in ['add_fail_total', 'pre_add_node_missing', 'accessed_node_missing',
                  'small_negative_updates', 'main_negative_updates']:
            if int(counts.get(k, -1)):
                raise RuntimeError('Accounting failure: '+k)
    ce, mem = w['cache_ext_reclaim_stat']['delta'], w['memory_stat_delta']
    if smoke and ce['reclaimed_pages'] == 0:
        raise RuntimeError('Smoke did not exercise cache_ext reclaim')
    return dict(trace=trace, mode=mode, requests=r['requests'], throughput=r['request_rate'],
                cpu_us_op=w['cpu_stat']['delta']['usage_usec']/r['requests'],
                reclaimed_op=(ce['reclaimed_pages']+mem['pgsteal'])/r['requests'],
                refault_op=mem['workingset_refault_file']/r['requests'],
                io_by_device={d: x['delta'] for d, x in w['io_stat'].items()}, result=str(path/'results.json'))


def run(name, run_id, smoke, execute):
    root = experiment(name)
    experiment(run_id)
    out = root/run_id
    manifest = read(root/'experiment.json')
    arms = [(f'smoke_{mode}', 'src2_1', mode) for mode in ['scalar', 'folio']] if smoke else [
        (f'{trace}_{i}_{mode}', trace, mode) for trace in ['src2_1', 'stg_1', 'usr_0']
        for i, mode in enumerate(['scalar', 'folio', 'folio', 'scalar'], 1)]
    if not execute:
        return {'output': str(out), 'execute': False,
                'commands': [command(out/n, t, m, manifest, smoke) for n,t,m in arms]}
    common.check_inputs(manifest)
    before = verify()
    if not smoke:
        done = read(root/'smoke'/'completed.json')
        if done['identity'] != before:
            raise RuntimeError('Run smoke on this boot before performance')
    out.mkdir()  # Preserve all completed and partial runs.
    write(out/'identity.before.json', before)
    env = {k: v for k,v in os.environ.items() if k not in ['BLOCKS_REPLAY_MONITOR_WRAPPER', 'BLOCKS_DIAG_PROFILE']}
    rows = []
    for n, trace, mode in arms:
        common.check_inputs(manifest)
        if verify() != before:
            raise RuntimeError('Kernel/boot changed')
        write(out/(n+'.before.json'), before)
        cmd = command(out/n, trace, mode, manifest, smoke)
        write(out/(n+'.command.json'), cmd)
        print('Starting '+n, flush=True)
        with (out/(n+'.console.log')).open('w') as f:
            subprocess.run(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT, check=True)
        require_result(out/n, out/(n+'.console.log'))
        common.check_inputs(manifest)
        after = verify()
        write(out/(n+'.after.json'), after)
        if after != before:
            raise RuntimeError('Kernel/boot changed')
        row = validate(out/n, trace, mode, manifest, smoke)
        rows.append(dict(arm=n, **row))
        write(out/'metrics.json', rows)
    write(out/'completed.json', dict(identity=before, arms=len(rows), smoke=smoke))
    return {'completed': str(out), 'arms': len(rows)}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action', required=True)
    sub.add_parser('check-source')
    p = sub.add_parser('verify'); p.add_argument('--configure', action='store_true')
    for action in ['prepare', 'smoke', 'run']:
        p = sub.add_parser(action)
        p.add_argument('--experiment-id', required=True)
        p.add_argument('--execute', action='store_true')
        if action == 'run':
            p.add_argument('--run-id', required=True)
    a = ap.parse_args()
    if a.action == 'check-source':
        check_sources(); result = {'source': 'Split v2 + G2 + G3', 'status': 'matched'}
    elif a.action == 'verify': result = verify(a.configure)
    elif a.action == 'prepare':
        result = prepare(a.experiment_id) if a.execute else {'output': str(experiment(a.experiment_id)), 'execute': False}
    else: result = run(a.experiment_id, 'smoke' if a.action == 'smoke' else a.run_id, a.action == 'smoke', a.execute)
    import json
    print(json.dumps(result, indent=2))

if __name__ == '__main__':
    main()
