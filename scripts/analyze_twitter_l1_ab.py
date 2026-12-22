#!/usr/bin/env python3
"""Compare a Twitter L1s1 or L1s1nf batch using one observation per complete Trace stage."""
import argparse
import csv
from itertools import combinations
import json
from math import comb, isfinite
from pathlib import Path
from statistics import mean, pstdev

from analyze_c1_baseline_ab import mann_whitney_p
from leveldb_io_windows import load_events, windows, pairs, delta, ratio

ORDER = ('base', 'fifo_node', 'fifo_lruvec', 'fifo_lruvec_cap', 'fifo_lruvec_retry',
         's3fifo_c1_node', 's3fifo_node', 's3fifo_lruvec', 's3fifo_lruvec_cap_idorder',
         's3fifo_lruvec_cap', 's3fifo_lruvec_retry')
METRICS = ('throughput_ops_s', 'cpu_us_op', 'sys_us_op', 'user_us_op',
           'read_B_op', 'write_B_op', 'read_ios_kop', 'write_ios_kop',
           'refault_kop', 'forced_pages_kop', 'forced_scanned_kop', 'reclaimed_pages_kop',
           'fallback_calls_kop', 'retry_calls_kop', 'retry_pages_kop', 'psi_full_pct',
           'avg_latency_us', 'read_avg_us', 'read_p99_us', 'update_avg_us', 'update_p99_us',
           'insert_avg_us', 'insert_p99_us', 'scan_avg_us', 'scan_p99_us',
           'read_modify_write_avg_us', 'read_modify_write_p99_us',
           'device_read_us', 'device_write_us', 'host_busy_us_op', 'outside_cpu_us_op',
           'kswapd_cpu_us_op', 'host_pgsteal_kswapd_s', 'host_pgscan_kswapd_s',
           'host_pgsteal_direct_s', 'host_pgscan_direct_s')


def read(p):
    return json.loads(p.read_text())


def check(ok, msg):
    if not ok:
        raise ValueError(msg)


def host_metrics(path, start, end, device, ops, target_cpu, disk):
    # Keep just the endpoints of a potentially long 1 Hz recording.
    snap, markers, times = {}, {}, []
    item = {}
    with path.open() as stream:
        for line in stream:
            item = json.loads(line)
            k = item['kind']
            if k in ('trace_begin', 'periodic', 'trace_end'):
                times.append(item['monotonic_ns'])
                if k != 'periodic':
                    check(k not in snap, f'Duplicate {k} in {path}')
                    snap[k] = item
            elif k == 'trace_marker':
                markers[item['boundary']] = item
    check(item.get('kind') == 'collector_end' and list(snap) == ['trace_begin', 'trace_end']
          and list(markers) == ['begin', 'end'] and item['snapshots'] == len(times)
          and times[0] == snap['trace_begin']['monotonic_ns']
          and times[-1] == snap['trace_end']['monotonic_ns'],
          f'Incomplete host snapshots in {path}')
    first, last = markers['begin'], markers['end']
    check((first['monotonic_ns'], last['monotonic_ns']) == (start, end),
          f'Host/Trace mismatch in {path}')
    hz = first['clock_ticks']
    secs = (times[-1]-times[0])/1e9
    check(secs > 0 and hz == last['clock_ticks'], f'Invalid host clock in {path}')
    gap = max(y-x for x, y in zip(times, times[1:]))/1e9
    m = dict(host_begin_lag_ms=(times[0]-start)/1e6, host_end_lag_ms=(times[-1]-end)/1e6,
             host_samples=len(times), host_max_gap_s=gap)
    check(0 <= m['host_begin_lag_ms'] < min(1000, (end-start)/1e6) and
          0 <= m['host_end_lag_ms'] < 1000, f'Host samples missed Trace boundaries in {path}')
    a, b = snap['trace_begin']['files'], snap['trace_end']['files']
    vm0, vm1 = pairs(a['vmstat']), pairs(b['vmstat'])
    for key in ('pgsteal_kswapd', 'pgscan_kswapd', 'pgsteal_direct', 'pgscan_direct'):
        n = delta(vm0, vm1, key)
        m['host_'+key] = n
        m['host_'+key+'_s'] = ratio(n, secs)
    def busy(files):
        # user, nice, system, irq, softirq. Guest is already charged in user/nice.
        cpu = files['stat'].splitlines()[0].split()
        return sum(int(cpu[i]) for i in (1, 2, 3, 6, 7))
    host_us = (busy(b)-busy(a))*1e6/hz
    m.update(host_busy_us_op=host_us/ops,
             outside_cpu_us_op=(host_us-target_cpu)/ops if target_cpu is not None else None)
    k0, k1 = first['kswapd_ticks'], last['kswapd_ticks']
    if k0 and k0.keys() == k1.keys() and all(k1[k] >= v for k, v in k0.items()):
        m['kswapd_cpu_us_op'] = (sum(k1.values())-sum(k0.values()))*1e6/hz/ops

    def disks(files):
        return {f'{p[0]}:{p[1]}': p for p in map(str.split, files['diskstats'].splitlines()) if len(p) >= 14}
    d0, d1 = disks(a), disks(b)
    records = []
    for dev in sorted(d0.keys() & d1.keys()):
        x, y = d0[dev], d1[dev]
        if x[2] != y[2]:
            continue
        rec = dict(device=dev, name=x[2])
        for prefix, idx in [('read', 3), ('write', 7)]:
            n, sectors, ms = [int(y[i])-int(x[i]) for i in (idx, idx+2, idx+3)]
            if min(n, sectors, ms) >= 0:
                rec[prefix+'_ios'] = n
                rec[prefix+'_bytes'] = sectors*512
                rec[prefix+'_us'] = ratio(ms, n, 1000)
        if (x[2] == disk if disk else dev == device):
            m.update(device_name=x[2], device_read_us=rec.get('read_us'),
                     device_write_us=rec.get('write_us'))
        if dev == device or x[2] == disk or rec.get('read_ios') or rec.get('write_ios'):
            records.append(rec)
    check(not disk or 'device_name' in m, f'No host disk {disk} in {path}')
    return m, records


def measurement(path, cfg, result, device, disk):
    """Use the actual Trace boundaries once, independently of the number of block layers."""
    records = load_events(path)
    trace = [r for r in records if r.get('event') == 'snapshot' and r.get('stage') == 'Trace']
    check([r['boundary'] for r in trace if r['boundary'] != 'periodic'] == ['begin','end']
          and trace[0]['boundary'] == 'begin' and trace[-1]['boundary'] == 'end',
          f'Expected one complete Trace in {path}')
    check(records[0].get('cgroup', '').split('/')[-1] == cfg['cgroup_name'],
          f'Wrong cgroup in {path}')
    start, end = trace[0], trace[-1]
    endpoints = list(windows([records[0], start, end]))
    # Older batches lack db_device. Never add or silently substitute other block layers.
    w = next((r for r in endpoints if r['io_device'] == device), None)
    if w is None:
        # A cached workload may have no io.stat row. Keep the device-independent counters.
        w = dict(endpoints[0], io_status='missing_device', rbytes=None, wbytes=None, rios=None, wios=None)
    ops = w['completed_ops']
    check(ops > 0, f'No completed Trace operations in {path}')
    check(abs(w['throughput_ops_s']/result['throughput_avg']-1) < 0.01,
          f'Trace throughput mismatch in {path}')
    m = dict(completed_ops=ops, duration_s=w['interval_seconds'], throughput_ops_s=w['throughput_ops_s'],
             io_status=w['io_status'], psi_full_pct=w['psi_full_percent'])
    for label, key in [('cpu','usage'), ('sys','system'), ('user','user')]:
        m[label+'_us_op'] = w['cpu_'+key+'_usec_per_op']
    for key, label in [('rbytes','read_B'), ('wbytes','write_B'), ('rios','read_ios'), ('wios','write_ios')]:
        m[key] = w[key]
        if key.endswith('bytes'):
            m[label+'_op'] = ratio(w[key], ops)
        else:
            m[label+'_kop'] = ratio(w[key], ops, 1000)
    for key in ('refault','pgscan','pgsteal','forced_pages','forced_scanned','reclaimed_pages',
                'forced_first_scanned','fallback_calls','retry_calls','retry_pages'):
        source = {'refault':'workingset_refault_file','pgscan':'pgscan','pgsteal':'pgsteal'}.get(key,'reclaim_'+key)
        m[key] = w.get(source)
        m[key+'_kop'] = ratio(m[key], ops, 1000)
    weighted = 0
    for name in end['ops']:
        count = w['ops_'+name.lower()]
        m['ops_'+name.lower()] = count
        if count:
            weighted += count*result[name.lower()+'_latency_avg']
    m['avg_latency_us'] = weighted/ops/1000
    disks = []
    if cfg.get('host_snapshots'):
        host, disks = host_metrics(Path(str(path)+'.host.jsonl'), start['mono_ns'], end['mono_ns'],
                                   device, ops, w['cpu_usage_usec'], disk)
        m.update(host)
    return m, disks


def load_batch(root, device, disk):
    init = read(root/'kernel.initial.json')
    nf = init['variant'] == 'L1S1NF'
    check(init['variant'] in ('L1S1', 'L1S1NF') and ('backend' in init) != nf,
          'Unexpected kernel variant or backend field')
    plan = {}
    if (root/'plan.tsv').exists():
        with (root/'plan.tsv').open() as f:
            for row in csv.DictReader(f, delimiter='\t'):
                key = (row['cluster'], row['arm'], int(row['repeat']))
                check(key not in plan, f'Duplicate plan entry {key}')
                plan[key] = row
    runs, disks, seen, settings, hashes = [], [], set(), {}, {}
    for folder in sorted(root.glob('cluster*/*/repeat*/*')):
        if not folder.is_dir() or folder.name not in ('no_perf','perf'):
            continue
        cluster, arm, rep, label = folder.relative_to(root).parts
        cluster, rep = cluster.removeprefix('cluster'), int(rep.removeprefix('repeat'))
        key = (cluster, arm, rep)
        check(arm in ORDER and key not in seen, f'Invalid or duplicate arm {folder}')
        seen.add(key)
        check(not (nf and arm.endswith('_node')), f'Node arm on L1s1nf in {folder}')
        # Older L1s1 batches ran the unattached baseline in backend 0 / mode 0.
        legacy_base = arm == 'base' and not nf and plan.get(key, {}).get('shortfall_mode', '0') == '0'
        backend = int(nf or '_lruvec' in arm or (arm == 'base' and not legacy_base))
        mode = 2 if arm.endswith('_retry') else int(nf or '_cap' in arm or (arm == 'base' and not legacy_base))
        kernel = dict(init, shortfall_mode=mode)
        if not nf:
            kernel['backend'] = backend
        check(read(folder/'kernel.before.json') == read(folder/'kernel.after.json') == kernel,
              f'Kernel identity or mode mismatch in {folder}')
        paths = [p for p in folder.glob('twitter_spc_*.json')
                 if p.stem.rsplit('_',1)[-1] in ('none','record','tracepoint','both')]
        check(len(paths) == 1, f'Expected one result in {folder}')
        data = read(paths[0])
        check(len(data) == 1, f'Expected one stage in {folder}')
        cfg, result = data[0]['config'], data[0]['results']
        perf = cfg['perf_mode']
        check((cfg['arm'],cfg['repetition'],cfg['benchmark']) == (arm,rep,f'twitter_cluster{cluster}_bench')
              and (perf == 'none') == (label == 'no_perf')
              and cfg['backend'] == backend
              and all(kernel[k] == cfg[k] for k in ('kernel_release','boot_id','build_id',
                                                      'shortfall_mode','mglru','budget_mode')),
              f'Result metadata mismatch in {folder}')
        sha = cfg['loader_sha256']
        if arm != 'base':
            check(sha == (folder/'loader.sha256').read_text().split()[0], f'Loader mismatch in {folder}')
            family = arm if arm in ('s3fifo_c1_node','s3fifo_lruvec_cap_idorder') else arm.split('_')[0]
            check(hashes.setdefault(family, sha) == sha, f'Changed loader for {arm}')
        if plan:
            p = plan[key]
            check(all(str(cfg[k]) == p[k] for k in ('direction','position','cycle','backend','shortfall_mode','perf_mode'))
                  and all(k not in p or str(cfg.get(k)) == p[k] for k in ('workers','runtime_seconds'))
                  and p['loader_sha256'] == (sha or '-') and cfg['cgroup_size'] == int(p['size'][:-1])*2**20,
                  f'Unexpected plan metadata for {folder}')
        dev = device or cfg.get('db_device') or '253:1'
        fixed = (dev, cfg['cgroup_size'], cfg['runtime_seconds'], cfg['warmup_runtime_seconds'],
                 cfg['cpus'], cfg.get('workers'), cfg['trace_limit_nr_op'], perf, cfg['test_memory_snapshots'],
                 cfg.get('host_snapshots',False), cfg['memory_poll'])
        check(settings.setdefault(cluster,fixed) == fixed, f'Mixed configurations within cluster {cluster}')
        ident = dict(cluster=cluster,arm=arm,repeat=rep,cycle=cfg.get('cycle'),
                     direction=cfg.get('direction'),position=cfg.get('position'))
        m = dict(ident, workers=cfg.get('workers'), runtime_seconds=cfg['runtime_seconds'],
                 perf_mode=perf,backend=backend,shortfall_mode=mode,cgroup_bytes=cfg['cgroup_size'],
                 io_device=dev,loader_sha256=sha,throughput_ops_s=result['throughput_avg'])
        if cfg['test_memory_snapshots']:
            io_path = folder/Path(cfg['leveldb_io_log']).name
            metrics, devices = measurement(io_path, cfg, result, dev, disk)
            m.update(metrics)
            disks.extend(dict(ident, **d) for d in devices)
        for op in ('read','update','insert','scan','read_modify_write'):
            for stat in ('avg','p99'):
                value = result.get(f'{op}_latency_{stat}')
                if value is not None and m.get('ops_'+op, result.get(op+'_throughput_avg',0)) > 0:
                    m[f'{op}_{stat}_us'] = value/1000
        runs.append(m)
    check(runs and (not plan or seen == set(plan)), 'Empty or incomplete batch, check plan.tsv')
    return runs, disks


def complete_mean(values):
    return mean(values) if values and all(v is not None and isfinite(v) for v in values) else None


def percent(a, b):
    return 100*(b/a-1) if a and b is not None else None


def cycle_means(rows):
    """Average a complete forward/reverse pair. Exclude a final unpaired pass."""
    cycles = {}
    for row in rows:
        if row['cycle'] is not None:
            cycles.setdefault(row['cycle'], []).append(row)
    return {key: {metric:complete_mean([r.get(metric) for r in rr]) for metric in METRICS}
            for key,rr in cycles.items() if len(rr)==2 and {r['direction'] for r in rr}=={'forward','reverse'}}


def sign_p(deltas):
    """Two-sided exact sign test on paired cycle differences, dropping ties."""
    n = sum(d != 0 for d in deltas)
    pos = sum(d > 0 for d in deltas)
    if len(deltas) < 2:
        return None
    return min(1., 2*sum(comb(n,i) for i in range(min(pos,n-pos)+1))/2**n)


def summarize(runs):
    groups, contrasts, cycles = [], [], []
    for cluster in sorted({r['cluster'] for r in runs}, key=int):
        by = {}
        for row in runs:
            if row['cluster']==cluster:
                by.setdefault(row['arm'], []).append(row)
        arms = sorted(by, key=ORDER.index)
        means = {}
        paired = {}
        for arm in arms:
            rr = sorted(by[arm],key=lambda r:r['repeat'])
            check([x['repeat'] for x in rr] == list(range(1,len(by[arms[0]])+1)),
                  f'Missing repeats for {cluster}/{arm}')
            metrics = METRICS + ('completed_ops','duration_s','rbytes','wbytes','rios','wios','refault',
                                 'forced_pages','forced_scanned','retry_calls','reclaimed_pages',
                                 'host_pgsteal_kswapd','host_pgsteal_direct')
            m = {k:complete_mean([x.get(k) for x in rr]) for k in metrics}
            means[arm] = m
            paired[arm] = cycle_means(rr)
            cv = ratio(pstdev(x['throughput_ops_s'] for x in rr), m['throughput_ops_s'],100)
            groups.append(dict(cluster=cluster,arm=arm,n=len(rr),complete_cycles=len(paired[arm]),
                               host_disk=rr[0].get('device_name'),
                               perf_mode=rr[0]['perf_mode'],device=rr[0]['io_device'],cv_pct=cv,**m))
        for a,b in combinations(arms,2):
            ident = dict(cluster=cluster,reference=a,candidate=b)
            common = sorted(paired[a].keys() & paired[b].keys())
            for cycle in common:
                cycles.append(dict(ident,cycle=cycle,**{k+'_pct':percent(paired[a][cycle][k],paired[b][cycle][k])
                                                        for k in METRICS}))
            c = dict(ident,n_per_arm=len(by[a]),complete_cycles=len(common))
            for k in METRICS:
                x,y = means[a][k],means[b][k]
                if x is None or y is None:
                    continue
                c[k+'_pct'] = percent(x,y)
                c[k+'_delta'] = y-x
                if len(by[a]) >= 2:
                    _,p = mann_whitney_p([r[k] for r in by[b]], [r[k] for r in by[a]])
                    c[k+'_mw_p'] = p
                    c[k+'_cycle_sign_p'] = sign_p([paired[b][i][k]-paired[a][i][k] for i in common])
            contrasts.append(c)
    return groups, contrasts, cycles


def save(path, rows):
    with path.open('w',newline='') as stream:
        writer = csv.DictWriter(stream,fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def fmt(v):
    return '—' if v is None else f'{v:,.3f}'


def report(out, runs, groups, contrasts, variant):
    lines = [f'# Twitter / LevelDB {variant}', '',
             '每组为各次正式 Trace 的算术均值。延迟单位为 µs，P99 为各次 READ P99 的均值。'
             '缺失项显示为 —。CPU 与 IO 均取自目标 cgroup。每千次操作记作 kop。', '',
             '|Cluster|Arm|n|Perf|ops/s|CPU µs/op|读 B/op|写 B/op|Refault/kop|Forced/kop|平均延迟|READ P99|设备读延迟|',
             '|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|']
    for g in groups:
        lines.append(f"|{g['cluster']}|{g['arm']}|{g['n']}|{g['perf_mode']}|"+
                     '|'.join(fmt(g[k]) for k in ('throughput_ops_s','cpu_us_op','read_B_op','write_B_op',
                                                  'refault_kop','forced_pages_kop','avg_latency_us',
                                                  'read_p99_us','device_read_us'))+'|')
    if any('host_samples' in r for r in runs):
        lines += ['', '## 宿主机回收和 CPU', '',
                  '扫描和回收单位为页/秒，CPU 单位为 µs/op。设备延迟为整段读写耗时分别除以完成请求数，单位为 µs。', '',
                  '|Cluster|Arm|设备|读延迟|写延迟|kswapd 扫描|kswapd 回收|直接扫描|直接回收|组外 CPU 估计|kswapd CPU|',
                  '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
        for g in groups:
            lines.append(f"|{g['cluster']}|{g['arm']}|{g['host_disk'] or '—'}|"+
                         '|'.join(fmt(g[k]) for k in ('device_read_us','device_write_us','host_pgscan_kswapd_s',
                                                      'host_pgsteal_kswapd_s','host_pgscan_direct_s','host_pgsteal_direct_s',
                                                      'outside_cpu_us_op','kswapd_cpu_us_op'))+'|')
    lines += ['', '## 各臂相对参照臂的变化', '',
              '百分比按候选均值除以参照均值计算。MW p 为逐次运行的双侧 Mann–Whitney 检验，'
              '未做多重比较校正。配对 p 为每轮正反均值差的双侧符号检验。轮次少时检验能力有限。'
              '完整指标和各自的 p 值见 contrasts.csv。', '',
              '|Cluster|参照|候选|吞吐|MW p|配对 p|CPU/op|读 B/op|Refault/kop|Forced/kop|READ P99|',
              '|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for c in contrasts:
        def pct(key):
            v=c.get(key+'_pct')
            return '—' if v is None else f'{v:+.2f}%'
        lines.append(f"|{c['cluster']}|{c['reference']}|{c['candidate']}|{pct('throughput_ops_s')}|"+
                     fmt(c.get('throughput_ops_s_mw_p'))+'|'+fmt(c.get('throughput_ops_s_cycle_sign_p'))+'|'+
                     '|'.join(pct(k) for k in ('cpu_us_op','read_B_op','refault_kop','forced_pages_kop','read_p99_us'))+'|')
    lines += ['', '宿主机设备延迟来自 diskstats。outside_cpu_us_op 为宿主忙碌 CPU 减目标 cgroup CPU 的估计，'
              '包含其他任务。kswapd_cpu_us_op 单独读取可见 kswapd 线程。原始采样时差见 per_run.csv。']
    for r in runs:
        if r.get('host_max_gap_s',0)>2 or r.get('io_status','ok')!='ok':
            lines.append(f"\n- {r['cluster']}/{r['arm']}/repeat{r['repeat']} 有采样间隔或 IO 端点异常，请核对 per_run.csv。")
    (out/'README.md').write_text('\n'.join(lines)+'\n')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('batch',type=Path)
    p.add_argument('--device',help='cgroup IO major:minor (default DB device, legacy 253:1)')
    p.add_argument('--disk',help='host diskstats name (default same device as cgroup IO)')
    p.add_argument('--output',type=Path)
    a=p.parse_args()
    runs, disks=load_batch(a.batch,a.device,a.disk)
    groups, contrasts, cycles=summarize(runs)
    out=a.output or a.batch/'analysis'
    out.mkdir(parents=True,exist_ok=True)
    for name, rows in [('per_run',runs),('means',groups),('contrasts',contrasts),
                       ('cycles',cycles),('host_disks',disks)]:
        save(out/(name+'.csv'),rows)
    report(out,runs,groups,contrasts,read(a.batch/'kernel.initial.json')['variant'])
    print(f'[Analysis] {len(runs)} runs, {len(groups)} groups, {len(contrasts)} contrasts -> {out}/README.md')


if __name__ == '__main__':
    main()
