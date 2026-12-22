#!/usr/bin/env python3
"""Controlled F1 kernel A/B. No workload without --execute."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import ghost_g2_ab as common
import ghost_g3_ab as g3
from audit_filemap_lock_coverage import note_build_id

ROOT = common.ROOT
RELEASES = {'A': g3.RELEASE, 'B': g3.RELEASE+'-f1'}
RECORD = ROOT/'results/analysis/reclaim_ref_transfer_f1/validation.json'
CELLS = [('src2_1','fifo'),('stg_1','fifo'),('src2_1','s3fifo'),('src2_1','lfu')]
read,write,digest = common.read,common.write,common.digest

def sources():
    return {f:h for f,h in read(RECORD)['sources'].items() if f.startswith('linux/')}

def check_sources():
    record = read(RECORD)
    for f,h in {**record['sources'],record['patch']:record['patch_sha256']}.items():
        if digest(ROOT/f) != h:
            raise RuntimeError('F1 source/config/patch changed: '+f)

def verify(v, configure=False):
    if v == 'A':
        return dict(variant=v, **g3.verify(configure))
    archive = ROOT/'backups'/RELEASES[v]
    ident = read(archive/'identity.json')
    build = note_build_id(Path('/sys/kernel/notes').read_bytes())
    if (os.uname().release != RELEASES[v] or ident['kernel_release'] != RELEASES[v] or
        ident['build_id'] != build or ident['sources'] != sources()):
        raise RuntimeError('F1 runtime/archive identity mismatch')
    notes = subprocess.check_output(['readelf','--debug-dump=no-follow-links','--notes',str(archive/'vmlinux')],text=True)
    if re.search(r'Build ID: ([0-9a-f]+)',notes)[1] != build:
        raise RuntimeError('F1 symbol mismatch')
    m,b=Path('/sys/kernel/mm/lru_gen/enabled'),Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        m.write_text('0\n');b.write_text('1\n')
    if int(m.read_text(),0) != 0 or b.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU0/budget1; verify --configure')
    return dict(variant=v,kernel_release=RELEASES[v],build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0,budget_mode=1,symbols=str(archive/'vmlinux'))

def experiment(name):
    if not re.fullmatch(r'[A-Za-z0-9_-]+',name):
        raise ValueError('Invalid experiment/run ID')
    return ROOT/'results/analysis'/('reclaim_f1_ab_'+name)

def prepare(name):
    out=experiment(name)
    if out.exists(): raise RuntimeError('Experiment already exists: '+str(out))
    check_sources()
    manifest=read(ROOT/'results/analysis/ghost_g3_ab_splitv2_g2_g3_02/experiment.json')
    common.check_inputs(manifest)
    sys.path.insert(0,str(ROOT/'blocks'))
    from native_replay import build
    if build()['native_sha256'] != manifest['references']['src2_1/s3fifo']['native_sha256']:
        raise RuntimeError('Native build changed')
    manifest['cells']=[list(c) for c in CELLS]
    manifest['baseline']='A=Split v2+G2+G3; B=A+F1; unchanged loaders'
    for trace,policy in CELLS:
        entries=read(common.REFERENCE/trace/policy/'repeat1/no_perf/results.json')
        c,r=next((e['config'],e['results']) for e in entries if e['config']['policy_mode']=='loader')
        loader=(g3.POLICIES/'folio/cache_ext_s3fifo.out') if policy=='s3fifo' else Path(c['policy_loader'])
        sha=digest(loader)
        if policy!='s3fifo' and sha!=c['policy_sha256']:
            raise RuntimeError('Reference loader changed')
        manifest['inputs'][str(loader)]=sha
        manifest['references'][trace+'/'+policy]=dict(requests=r['requests'],native_sha256=c['native_sha256'],
            policy_sha256=sha,policy_loader=str(loader),binary_trace_key=c['binary_trace_key'],
            cgroup_size=c['cgroup_size'],backing_seed=c['backing_seed'])
    for p in [Path(__file__).resolve(),RECORD,ROOT/'backups'/RELEASES['A']/'identity.json']:
        manifest['inputs'][str(p)]=digest(p)
    out.mkdir();write(out/'experiment.json',manifest)
    return {'experiment':str(out),'inputs_frozen':len(manifest['inputs'])}

def command(path,trace,policy,manifest,smoke):
    if smoke:
        cmd=g3.command(path,trace,'folio',manifest,True)
        cmd[4]=policy
        cmd=[x for x in cmd if not x.startswith('policy_loader=')]
    else:
        cmd=common.command(path,trace,policy,manifest)
    return cmd+['policy_loader='+manifest['references'][trace+'/'+policy]['policy_loader']]

def validate(path,trace,policy,manifest,smoke):
    entries=read(path/'results.json')
    if len(entries)!=1:raise RuntimeError('Expected one policy arm')
    c,r=entries[0]['config'],entries[0]['results'];w=r['resource_window']
    ref=manifest['references'][trace+'/'+policy];ce=w['cache_ext_reclaim_stat']['delta']
    artifact=Path(r['artifacts'])
    expected=dict(policy_sha256=ref['policy_sha256'],native_sha256=ref['native_sha256'],
        backing_seed=ref['backing_seed'],backing_seed_mode='restore',cache_hygiene='managed-files-before-after-v1',
        cpus=1,workers=1,perf_mode='none',replay_dispatch='async-single',policy_mode='loader',swap_max=0,
        cgroup_size=64*1024*1024 if smoke else ref['cgroup_size'])
    if any(c[k]!=v for k,v in expected.items()):raise RuntimeError('Configuration changed: '+str(path))
    if (r['requests']!=(32768 if smoke else ref['requests']) or r['max_outstanding_requests']!=64 or
        (not smoke and c['binary_trace_key']!=ref['binary_trace_key']) or w['errors'] or
        any(w['memory_events']['delta'].get(k,0) for k in ['oom','oom_kill']) or
        ce['node_alloc_fail_folios'] or read(artifact/'run.json')['status']!='success' or
        (smoke and ce['reclaimed_pages']==0)):
        raise RuntimeError('Run/reclaim validation failed: '+str(path))
    if policy=='s3fifo':
        log=(artifact/'policy.log').read_text()
        if 'ghost_key=folio_g3' not in log or 'ghost_backend=kernel_fifo capacity=4000000' not in log:
            raise RuntimeError('Wrong S3FIFO implementation')
        if 'phase=final' not in log:raise RuntimeError('Missing final accounting')
        for line in log.splitlines():
            if '[S3FIFO accounting]' not in line:continue
            counts=dict(re.findall(r'(\w+)=(-?\d+)',line))
            if any(int(counts.get(k,-1)) for k in ['add_fail_total','pre_add_node_missing','accessed_node_missing',
                       'small_negative_updates','main_negative_updates']):raise RuntimeError('S3FIFO accounting failure')
    return dict(trace=trace,policy=policy,requests=r['requests'],throughput=r['request_rate'],
        cpu_us_op=w['cpu_stat']['delta']['usage_usec']/r['requests'],
        reclaimed_op=(ce['reclaimed_pages']+w['memory_stat_delta']['pgsteal'])/r['requests'],
        refault_op=w['memory_stat_delta']['workingset_refault_file']/r['requests'],
        reclaim_stat=ce,io_by_device={d:x['delta'] for d,x in w['io_stat'].items()},result=str(path/'results.json'))

def run(v,name,run_id,smoke,execute):
    root=experiment(name);experiment(run_id);out=root/(v+'_'+run_id)
    manifest=read(root/'experiment.json')
    arms=([(f'smoke_{p}','src2_1',p) for p in ['fifo','s3fifo','lfu']] if smoke else
        [(f'r{i}_{t}_{p}',t,p) for i,cells in enumerate([CELLS,CELLS[::-1],CELLS[2:]+CELLS[:2]],1) for t,p in cells])
    if not execute:return {'output':str(out),'execute':False,'commands':[command(out/n,t,p,manifest,smoke) for n,t,p in arms]}
    common.check_inputs(manifest);identity=verify(v)
    if not smoke and read(root/(v+'_smoke')/'completed.json')['identity']!=identity:
        raise RuntimeError('Complete smoke on this boot first; use a new experiment after another boot')
    out.mkdir();write(out/'identity.before.json',identity)
    env={k:x for k,x in os.environ.items() if k not in ['BLOCKS_REPLAY_MONITOR_WRAPPER','BLOCKS_DIAG_PROFILE']}
    rows=[]
    for n,t,p in arms:
        common.check_inputs(manifest)
        if verify(v)!=identity:raise RuntimeError('Kernel/boot/mode changed')
        write(out/(n+'.before.json'),identity);cmd=command(out/n,t,p,manifest,smoke)
        write(out/(n+'.command.json'),cmd);print('Starting '+n,flush=True)
        with (out/(n+'.console.log')).open('w') as f:
            subprocess.run(cmd,cwd=ROOT,env=env,stdout=f,stderr=subprocess.STDOUT,check=True)
        g3.require_result(out/n,out/(n+'.console.log'))
        common.check_inputs(manifest);after=verify(v);write(out/(n+'.after.json'),after)
        if after!=identity:raise RuntimeError('Kernel/boot/mode changed')
        rows.append(dict(arm=n,**validate(out/n,t,p,manifest,smoke)));write(out/'metrics.json',rows)
    write(out/'completed.json',dict(identity=identity,arms=len(rows),smoke=smoke))
    return {'completed':str(out),'arms':len(rows)}

def main():
    ap=argparse.ArgumentParser(description=__doc__);sub=ap.add_subparsers(dest='action',required=True)
    sub.add_parser('check-source')
    for action in ['verify','prepare','smoke','run']:
        p=sub.add_parser(action)
        if action!='prepare':p.add_argument('--variant',choices=['A','B'],required=True)
        if action=='verify':p.add_argument('--configure',action='store_true')
        else:
            p.add_argument('--experiment-id',required=True);p.add_argument('--execute',action='store_true')
        if action=='run':p.add_argument('--run-id',required=True)
    a=ap.parse_args()
    if a.action=='check-source':check_sources();result={'source':'G3 + F1','status':'matched'}
    elif a.action=='verify':result=verify(a.variant,a.configure)
    elif a.action=='prepare':result=prepare(a.experiment_id) if a.execute else {'output':str(experiment(a.experiment_id)),'execute':False}
    else:result=run(a.variant,a.experiment_id,'smoke' if a.action=='smoke' else a.run_id,a.action=='smoke',a.execute)
    import json
    print(json.dumps(result,indent=2))

if __name__=='__main__':main()
