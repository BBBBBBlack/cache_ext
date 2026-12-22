#!/usr/bin/env python3
"""Compare complete FIFO Trace windows against their own paired baseline.

Old/new runs differ in capacity/duration: this is descriptive, not a causal A/B.
Device layers are never added together; policy counters include warmup and are
kept separate from Trace kernel/window counters.
"""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import subprocess


def only(paths):
    paths = list(paths)
    if len(paths) != 1:
        raise ValueError(f'Expected exactly one source, got {paths}')
    return paths[0]


def ratio(a, b, scale=1):
    return a / b * scale if a is not None and b else None


def aggregate(rows):
    out = {'duration_s': sum(float(r['interval_seconds']) for r in rows),
           'ops': sum(int(r['completed_ops']) for r in rows),
           'end_elapsed_s': float(rows[-1]['elapsed_seconds'])}
    keys = ['cpu_usage_usec', 'cpu_system_usec', 'cpu_user_usec',
            'rbytes', 'wbytes', 'rios', 'wios', 'pgscan', 'pgsteal',
            'workingset_refault_file']
    keys += [k for k in rows[0] if k.startswith('reclaim_')]
    for k in keys:
        out[k] = sum(int(r[k]) for r in rows) if all(r[k] != '' for r in rows) else None
    out['throughput'] = out['ops'] / out['duration_s']
    for key, label, scale in [('cpu_usage_usec','cpu_us_op',1),
                              ('cpu_user_usec','user_us_op',1),
                              ('cpu_system_usec','sys_us_op',1),
                              ('rbytes','read_B_op',1), ('wbytes','write_B_op',1),
                              ('rios','read_ios_kop',1000), ('wios','write_ios_kop',1000),
                              ('pgscan','pgscan_kop',1000),
                              ('workingset_refault_file','refault_kop',1000)]:
        out[label] = ratio(out[key], out['ops'], scale)
    for key in ['some', 'full']:
        out[f'psi_{key}_pct'] = sum(float(r[f'psi_{key}_percent']) *
                                   float(r['interval_seconds']) for r in rows) / out['duration_s']
    for label, n, d in [('returned_requested_pct','returned_pages','requested_pages'),
                         ('reclaimed_submitted_pct','reclaimed_pages','submitted_pages')]:
        out[label] = ratio(out['reclaim_'+n], out['reclaim_'+d], 100)
    return out


def save(path, rows):
    columns = list(dict.fromkeys(k for row in rows for k in row))
    with path.open('x', newline='') as f:
        writer = csv.DictWriter(f, columns)
        writer.writeheader()
        writer.writerows(rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--results', type=Path, default=Path('results'))
    p.add_argument('--device', default='253:1')
    p.add_argument('--output', type=Path, required=True)
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    totals, windows, pairs, policy_rows, identities = [], [], [], [], []
    for cluster in (17,18,20,24):
        for version, rel in [('before','v3'), ('after','')]:
            folder = args.results/f'cluster{cluster}'/rel/'fifo/repeat1/perf'
            jp = only(folder.glob('*_record.json'))
            data = json.loads(jp.read_text())
            assert len(data) == 2
            arms = {}
            for role in ('baseline','direct_fifo'):
                entry = next(x for x in data if
                             bool(x['config'].get('policy_loader')) == (role != 'baseline'))
                cp = only(folder.glob(f'*_io_windows_record_{role}.csv'))
                allrows = list(csv.DictReader(cp.open()))
                rows = [r for r in allrows if r['stage']=='Trace' and r['io_device']==args.device]
                assert rows and rows[-1]['boundary']=='end'
                assert rows[-1]['stage_complete'].lower()=='true'
                assert len({r['end_mono_ns'] for r in rows}) == len(rows)
                assert all(float(r['interval_seconds']) > 0 for r in rows)
                base = {'cluster':cluster, 'version':version, 'role':role,
                        'cgroup_MiB':entry['config']['cgroup_size']/2**20,
                        'runtime_s':entry['config']['runtime_seconds'],
                        'json':str(jp), 'windows_csv':str(cp)}
                total = {**base, **aggregate(rows),
                         'json_throughput':entry['results']['throughput_avg']}
                assert abs(total['duration_s']-base['runtime_s']) < 1
                assert abs(total['throughput']/total['json_throughput']-1) < .001
                totals.append(total); arms[role]=total
                groups = {}
                for r in rows:
                    midpoint=float(r['elapsed_seconds'])-float(r['interval_seconds'])/2
                    bucket=min(int(midpoint//300), (base['runtime_s']-1)//300)
                    groups.setdefault(bucket, []).append(r)
                for bucket, rr in groups.items():
                    windows.append({**base, 'begin_s':bucket*300, **aggregate(rr)})
                perf = only(folder.glob(f'*_perf_record_{role}.data'))
                header = subprocess.run(['perf','report','--stdio','--header-only','-i',str(perf)],
                                        text=True,capture_output=True,timeout=30,check=True).stdout
                ids = subprocess.run(['perf','buildid-list','-i',str(perf)],
                                     text=True,capture_output=True,timeout=30,check=True).stdout
                identities.append({**base, 'json_sha256':hashlib.sha256(jp.read_bytes()).hexdigest(),
                    'csv_sha256':hashlib.sha256(cp.read_bytes()).hexdigest(),
                    'first_window_utc':rows[0]['timestamp'], 'last_window_utc':rows[-1]['timestamp'],
                    'kernel_and_benchmark_ids':[s for s in ids.splitlines() if 'vmlinux' in s or 'run_leveldb' in s],
                    'perf_header':header,
                    'migration_counter_columns':[k for k in rows[0] if 'migration' in k]})
            pair = {'cluster':cluster, 'version':version,
                    'cgroup_MiB':arms['baseline']['cgroup_MiB'],
                    'runtime_s':arms['baseline']['runtime_s']}
            for k in ('json_throughput','cpu_us_op','user_us_op','sys_us_op',
                      'read_B_op','write_B_op','read_ios_kop','write_ios_kop',
                      'pgscan_kop','refault_kop','psi_full_pct'):
                b,d=arms['baseline'][k],arms['direct_fifo'][k]
                pair[k+'_baseline']=b; pair[k+'_fifo']=d
                pair[k+'_delta_pct']=100*(d/b-1) if b else None
            pairs.append(pair)
            console = (folder/'console.log').read_text(errors='replace')
            assert f'[Info] perf mode: record\n' in console
            assert f'[Info] runtime_seconds: {pair["runtime_s"]}\n' in console
            lines = [line for line in console.splitlines() if '[FIFO stats]' in line]
            stats = {k:int(v) for k,v in re.findall(r'(\w+)=(\d+)(?=\s|$)',lines[-1])}
            policy_rows.append({'cluster':cluster,'version':version,
                                'scope':'lifetime_including_warmup_nonatomic',
                                **stats, 'callbacks_per_returned':ratio(
                                    stats['cb_evict']+stats['cb_continue'],stats['returned'])})
    save(args.output/'totals.csv',totals)
    save(args.output/'paired.csv',pairs)
    save(args.output/'windows_300s.csv',windows)
    save(args.output/'policy_stats.csv',policy_rows)
    (args.output/'identity.json').write_text(json.dumps(identities,indent=2)+'\n')
    print(args.output)
    for p in pairs:
        if p['version']=='after':
            print(p['cluster'],{k:round(p[k],3) for k in p if k.endswith('_delta_pct')})


if __name__=='__main__':
    main()
