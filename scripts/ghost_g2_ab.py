#!/usr/bin/env python3
"""Controlled Split-v2 ghost-layout experiment. Commands are inert without --execute."""
import argparse
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from audit_filemap_lock_coverage import note_build_id

ROOT = Path(__file__).resolve().parents[1]
REFERENCE = ROOT / 'results/blocks/all_msr_w1c1_20261115T150514Z'
BASE_RECORD = ROOT / 'backups/source_snapshots/6.6.8-cache-ext-budgetmode1-b1-delsplit2/20261115_before_G2/identity.json'
G2_RECORD = ROOT / 'results/analysis/ghost_g2_splitv2_20261115/validation.json'
RELEASES = {'A': '6.6.8-cache-ext-budgetmode1-b1-delsplit2',
            'B': '6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2'}
CELLS = [('src2_1', 's3fifo'), ('stg_1', 's3fifo'),
         ('usr_0', 's3fifo'), ('src2_1', 'fifo')]


def digest(p):
    h = hashlib.sha256()
    with Path(p).open('rb') as f:
        for b in iter(lambda: f.read(4*1024*1024), b''):
            h.update(b)
    return h.hexdigest()


def read(p):
    return json.loads(Path(p).read_text())


def write(p, data):
    Path(p).write_text(json.dumps(data, indent=2, ensure_ascii=False)+'\n')


def archive(v):
    return ROOT / 'backups' / RELEASES[v]


def sources(v):
    return read(BASE_RECORD if v == 'A' else G2_RECORD)['sources']


def check_sources(v):
    for name, expected in sources(v).items():
        if digest(ROOT/name) != expected:
            raise RuntimeError('Source/config mismatch: '+name)


def switch(v, execute=False):
    record = read(G2_RECORD)
    patch = ROOT/record['patch']
    if digest(patch) != record['patch_sha256']:
        raise RuntimeError('G2 patch changed')
    try:
        check_sources(v)
        return {'source_variant': v, 'changed': False}
    except RuntimeError:
        check_sources('B' if v == 'A' else 'A')
    cmd = ['git', '-C', str(ROOT/'linux'), 'apply']
    if v == 'A':
        cmd.append('--reverse')
    subprocess.run(cmd+['--check', str(patch)], check=True)
    if execute:
        current_release = RELEASES['B' if v == 'A' else 'A']
        backup = (ROOT/'backups/source_snapshots'/current_release /
                  ('before_switch_to_'+v+'_'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')))
        backup.mkdir(parents=True)
        for name in ('cache_ext_ghost.c', 'cache_ext_ghost_fifo_core.h'):
            (backup/name).write_bytes((ROOT/'linux/mm'/name).read_bytes())
        subprocess.run(cmd+[str(patch)], check=True)
        check_sources(v)
    return {'source_variant': v, 'apply_command': cmd+[str(patch)], 'execute': execute}


def verify(v, configure=False):
    ident = read(archive(v)/'identity.json')
    if ident['variant'] != f'Split_v2_ghost_G2_{v}' or ident['sources'] != sources(v):
        raise RuntimeError('Wrong archive provenance')
    build = note_build_id(Path('/sys/kernel/notes').read_bytes())
    if os.uname().release != RELEASES[v] or ident['kernel_release'] != RELEASES[v] or build != ident['build_id']:
        raise RuntimeError('Running kernel differs from selected variant '+v)
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes', str(archive(v)/'vmlinux')], text=True)
    match = re.search(r'Build ID: ([0-9a-f]+)', notes)
    if not match or match[1] != build:
        raise RuntimeError('Symbol archive does not match running kernel')
    mglru = Path('/sys/kernel/mm/lru_gen/enabled')
    budget = Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        mglru.write_text('0\n')
        budget.write_text('1\n')
    if int(mglru.read_text().strip(), 0) != 0 or budget.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU=0, budget_mode=1; use verify --configure')
    return dict(variant=v, kernel_release=RELEASES[v], build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0, budget_mode=1, symbols=str(archive(v)/'vmlinux'),
                source_check='archive provenance checked; working source not required to match running kernel')


def seed_identity(path):
    # These reference seeds are all holes. Do not hash 100+ GiB of synthetic zeros.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        if s.st_size <= 0 or s.st_blocks != 0:
            raise RuntimeError('Expected an all-hole reference seed: '+str(path))
        try:
            os.lseek(fd, 0, os.SEEK_DATA)
        except OSError as exc:
            if exc.errno != errno.ENXIO:
                raise
        else:
            raise RuntimeError('Reference seed has data extents: '+str(path))
        return dict(device=s.st_dev, inode=s.st_ino, size=s.st_size,
                    blocks=s.st_blocks, mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns)
    finally:
        os.close(fd)


def experiment(name):
    if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
        raise ValueError('Invalid experiment/run ID')
    return ROOT/'results/analysis'/('ghost_g2_ab_'+name)


def prepare(name, execute=False):
    out = experiment(name)
    if out.exists():
        raise RuntimeError('Experiment already exists: '+str(out))
    if not execute:
        return {'experiment': str(out), 'cells': CELLS, 'execute': False}
    # Build/load outside the measured cgroup; reject compiler/build drift before
    # starting any arm instead of discovering it only in the final result.
    sys.path.insert(0, str(ROOT/'blocks'))
    try:
        from native_replay import build
        native = build()
    finally:
        sys.path.pop(0)
    inputs = {}
    for p in [*sorted((ROOT/'blocks').glob('*.py')), ROOT/'blocks/native_replay.cpp',
              ROOT/'bench/a_bench_blocks.py', ROOT/'eval/blocks/a_single_policy_compare.sh',
              ROOT/'eval/blocks/blocks_config.py', ROOT/'scripts/ghost_g2_ab.py']:
        inputs[str(p)] = digest(p)
    refs, seeds = {}, {}
    for trace, policy in CELLS:
        entries = read(REFERENCE/trace/policy/'repeat1/no_perf/results.json')
        entry = next(x for x in entries if x['config']['policy_mode'] == 'loader')
        c, r = entry['config'], entry['results']
        if native['native_sha256'] != c['native_sha256']:
            raise RuntimeError('Native build differs from completed reference batch')
        for path, expected in [(c['native_library'], c['native_sha256']),
                               (c['policy_loader'], c['policy_sha256']),
                               (c['binary_trace'], r['trace_input']['binary_cache']['sha256'])]:
            if digest(path) != expected:
                raise RuntimeError('Reference binary changed: '+path)
            inputs[path] = expected
        for item in c['traces']:
            inputs[item['path']] = digest(item['path'])
        seeds[c['backing_seed']] = seed_identity(c['backing_seed'])
        refs[trace+'/'+policy] = dict(requests=r['requests'], native_sha256=c['native_sha256'],
            policy_sha256=c['policy_sha256'], binary_trace_key=c['binary_trace_key'],
            cgroup_size=c['cgroup_size'], backing_seed=c['backing_seed'])
    out.mkdir()
    manifest = dict(cells=CELLS, inputs=inputs, seeds=seeds, references=refs,
                    baseline='Split v2; A=40B exact FIFO, B=32B G2 exact FIFO')
    write(out/'experiment.json', manifest)
    return {'experiment': str(out), 'inputs_frozen': len(inputs), 'seeds': seeds}


def check_inputs(manifest):
    for p, h in manifest['inputs'].items():
        if digest(p) != h:
            raise RuntimeError('Experiment input changed: '+p)
    for p, expected in manifest['seeds'].items():
        if seed_identity(p) != expected:
            raise RuntimeError('Reference seed changed: '+p)


def orders():
    return [CELLS, CELLS[::-1], CELLS[2:]+CELLS[:2]]


def command(out, trace, policy, manifest):
    seed = (manifest['references'][trace+'/'+policy]['backing_seed'] if manifest else
            str(REFERENCE/'.backing_seeds'/(trace+'.img')))
    return ['bash', str(ROOT/'eval/blocks/a_single_policy_compare.sh'), 'msr', trace, policy,
            'cgroup_pct=50', 'max_cgroup_bytes=0', 'cpu=1', 'workers=1',
            'replay_backend=native', 'feeder_source=binary', 'replay_dispatch=async-single',
            'replay_batch_size=64', 'test_perf=false', 'perf_mode=none', 'test_memory=true',
            'host_snapshots=true', 'cache_cleanup=backing', 'mglru=off', 'skip_baseline=true',
            'backing_seed_mode=restore', 'backing_seed='+seed, 'results_dir='+str(out)]


def run(v, name, run_id, execute=False):
    root = experiment(name)
    experiment(run_id)  # Validate filename component.
    out = root/(v+'_'+run_id)
    arms = [(f'r{i}_{trace}_{policy}', trace, policy)
            for i, cells in enumerate(orders(), 1) for trace, policy in cells]
    if not execute:
        return {'output': str(out), 'variant': v, 'execute': False,
                'commands': [command(out/n, t, p, None) for n,t,p in arms]}
    manifest = read(root/'experiment.json')
    if manifest['cells'] != [list(c) for c in CELLS]:
        raise RuntimeError('Experiment matrix changed')
    check_inputs(manifest)
    before = verify(v)
    out.mkdir()  # Never overwrite a partial or completed run.
    write(out/'identity.before.json', before)
    env = os.environ.copy()
    for k in ('BLOCKS_REPLAY_MONITOR_WRAPPER', 'BLOCKS_DIAG_PROFILE'):
        env.pop(k, None)
    rows = []
    for n, trace, policy in arms:
        check_inputs(manifest)
        identity = verify(v)
        if identity != before:
            raise RuntimeError('Kernel/boot changed during run')
        write(out/(n+'.before.json'), identity)
        cmd = command(out/n, trace, policy, manifest)
        write(out/(n+'.command.json'), cmd)
        print('Starting '+n, flush=True)
        with (out/(n+'.console.log')).open('w') as log:
            subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        check_inputs(manifest)
        after = verify(v)
        write(out/(n+'.after.json'), after)
        if after != before:
            raise RuntimeError('Kernel/boot changed during arm')
        entries = read(out/n/'results.json')
        if len(entries) != 1:
            raise RuntimeError('Expected one policy arm')
        c,r = entries[0]['config'],entries[0]['results']
        ref = manifest['references'][trace+'/'+policy]
        for k in ('native_sha256','policy_sha256','binary_trace_key','cgroup_size','backing_seed'):
            if c[k] != ref[k]:
                raise RuntimeError('Arm input changed: '+k)
        w=r['resource_window']
        if (r['requests'] != ref['requests'] or w['errors'] or
            c['cpus'] != 1 or c['workers'] != 1 or c['perf_mode'] != 'none' or
            c['policy_mode'] != 'loader' or r['max_outstanding_requests'] != 64 or
            w['memory_events']['delta'].get('oom_kill',0) or
            w['cache_ext_reclaim_stat']['delta']['node_alloc_fail_folios']):
            raise RuntimeError('Arm validation failed: '+n)
        artifact=Path(r['artifacts'])
        if read(artifact/'run.json')['status'] != 'success':
            raise RuntimeError('Arm did not complete')
        if policy == 's3fifo':
            log=(artifact/'policy.log').read_text()
            final=[l for l in log.splitlines() if 'phase=final' in l]
            if not final or 'ghost_backend=kernel_fifo capacity=4000000' not in log:
                raise RuntimeError('Missing S3FIFO backend/accounting')
            counts=dict(re.findall(r'(\w+)=(-?\d+)',final[-1]))
            if any(int(counts.get(k,-1)) for k in ('add_fail_total','pre_add_node_missing',
                    'accessed_node_missing','small_negative_updates','main_negative_updates')):
                raise RuntimeError('S3FIFO accounting failed')
        ce=w['cache_ext_reclaim_stat']['delta']; mem=w['memory_stat_delta']
        rows.append(dict(arm=n,trace=trace,policy=policy,requests=r['requests'],
            throughput=r['request_rate'],cpu_us_op=w['cpu_stat']['delta']['usage_usec']/r['requests'],
            reclaimed_op=(ce['reclaimed_pages']+mem['pgsteal'])/r['requests'],
            refault_op=mem['workingset_refault_file']/r['requests'],
            io_by_device={d:s['delta'] for d,s in w['io_stat'].items()},result=str(out/n/'results.json')))
        write(out/'metrics.json',rows)
    write(out/'completed.json',dict(identity=before,arms=len(rows)))
    return {'completed': str(out), 'arms': len(rows)}


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    sub=ap.add_subparsers(dest='action',required=True)
    for name in ('source','check-source','verify','prepare','run'):
        p=sub.add_parser(name)
        if name in ('source','check-source','verify','run'):
            p.add_argument('--variant',choices=('A','B'),required=True)
        if name in ('prepare','run'):
            p.add_argument('--experiment-id',required=True)
        if name == 'run':
            p.add_argument('--run-id',required=True)
        if name in ('source','prepare','run'):
            p.add_argument('--execute',action='store_true')
        if name == 'verify':
            p.add_argument('--configure',action='store_true')
    a=ap.parse_args()
    if a.action=='source': result=switch(a.variant,a.execute)
    elif a.action=='check-source': check_sources(a.variant);result={'source_variant':a.variant,'status':'matched'}
    elif a.action=='verify': result=verify(a.variant,a.configure)
    elif a.action=='prepare': result=prepare(a.experiment_id,a.execute)
    else: result=run(a.variant,a.experiment_id,a.run_id,a.execute)
    print(json.dumps(result,indent=2,ensure_ascii=False),flush=True)


if __name__=='__main__':
    main()
