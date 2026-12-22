#!/usr/bin/env python3
"""Summarize exact-size, paired Twitter runs without mixing historical files."""
import argparse
import csv
import hashlib
import json
import math
import re
from pathlib import Path

from analyze_fifo_migration_results import aggregate, save


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--results', type=Path, default=Path('results'))
    parser.add_argument('--wss', type=Path, default=Path('/root/data/twitter/traces/twitter_wss.csv'))
    parser.add_argument('--pct', type=int, default=20)
    parser.add_argument('--clusters', type=int, nargs='+', default=[17, 18, 20, 24])
    parser.add_argument('--modes', nargs='+', choices=['perf', 'no_perf'],
                        default=['perf', 'no_perf'])
    parser.add_argument('--device', default='253:1')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    with args.wss.open() as f:
        wss = {int(r['cluster']): int(r['leveldb_kv_bytes']) for r in csv.DictReader(f)}
    totals, pairs, windows, policies, sources = [], [], [], [], []
    metrics = ('throughput', 'cpu_us_op', 'user_us_op', 'sys_us_op',
               'read_B_op', 'read_ios_kop', 'write_B_op', 'write_ios_kop',
               'refault_kop', 'pgscan_kop', 'psi_full_pct')
    for cluster in args.clusters:
        size = math.ceil(wss[cluster] * args.pct / 100 / 2**20)
        for mode in args.modes:
            suffix = {'perf': 'record', 'no_perf': 'none'}[mode]
            folder = args.results / f'cluster{cluster}/s3fifo/repeat1/{mode}'
            prefix = f'twitter_spc_s3fifo_cluster{cluster}_{size}M'
            jp = folder / f'{prefix}_{suffix}.json'
            data = json.loads(jp.read_text())
            assert len(data) == 2, jp
            base = dict(cluster=cluster, mode=mode, cgroup_MiB=size, pct=args.pct)
            arms, configs = {}, []
            for role in ('baseline', 'direct_s3fifo'):
                matches = [e for e in data if bool(e['config'].get('policy_loader'))
                           == (role != 'baseline')]
                assert len(matches) == 1, jp
                entry = matches[0]
                config = entry['config']
                assert config['cgroup_size'] == size * 2**20
                assert config['perf_mode'] == suffix
                configs.append(config)
                cp = folder / f'{prefix}_io_windows_{suffix}_{role}.csv'
                with cp.open() as f:
                    rows = [r for r in csv.DictReader(f)
                            if r['stage'] == 'Trace' and r['io_device'] == args.device]
                assert rows and rows[-1]['boundary'] == 'end', cp
                assert rows[-1]['stage_complete'].lower() == 'true', cp
                assert len({r['end_mono_ns'] for r in rows}) == len(rows), cp
                assert all(float(r['interval_seconds']) > 0 and r['io_status'] == 'ok'
                           for r in rows), cp
                a = aggregate(rows)
                assert abs(a['duration_s'] - config['runtime_seconds']) < 1
                assert abs(a['throughput'] / entry['results']['throughput_avg'] - 1) < .001
                for field in ('anon_end', 'file_end', 'slab_end', 'file_dirty_end'):
                    a[field + '_mean_MiB'] = sum(float(r[field]) * float(r['interval_seconds'])
                                                for r in rows) / a['duration_s'] / 2**20
                totals.append({**base, 'role': role, **a})
                arms[role] = a
                groups = {}
                for r in rows:
                    midpoint = float(r['elapsed_seconds']) - float(r['interval_seconds']) / 2
                    bucket = min(int(midpoint // 300), (config['runtime_seconds'] - 1) // 300)
                    groups.setdefault(bucket, []).append(r)
                for bucket, rr in groups.items():
                    windows.append({**base, 'role': role, 'begin_s': bucket * 300, **aggregate(rr)})
                sources.append({**base, 'role': role, 'config': config,
                                'json': str(jp), 'csv': str(cp),
                                'json_sha256': hashlib.sha256(jp.read_bytes()).hexdigest(),
                                'csv_sha256': hashlib.sha256(cp.read_bytes()).hexdigest(),
                                'first_utc': rows[0]['timestamp'], 'last_utc': rows[-1]['timestamp']})
            for key in ('runtime_seconds', 'warmup_runtime_seconds', 'benchmark', 'cgroup_size'):
                assert configs[0][key] == configs[1][key], (jp, key)
            pair = dict(base)
            for key in metrics:
                b, d = arms['baseline'][key], arms['direct_s3fifo'][key]
                pair[key + '_baseline'], pair[key + '_s3fifo'] = b, d
                pair[key + '_delta_pct'] = (d / b - 1) * 100 if b else None
            pairs.append(pair)
            # console.log is shared across sizes: only use if it names this run.
            console = (folder / 'console.log').read_text(errors='replace')
            if str(jp.name) in console and 'Benchmark completed!' in console:
                lines = [s for s in console.splitlines()
                         if '[S3FIFO accounting]' in s and 'phase=final' in s]
                if lines:
                    stats = dict(re.findall(r'(\w+)=(\S+)', lines[-1]))
                    policies.append({**base, 'scope': 'loader_lifetime_including_warmup', **stats})
            print(cluster, mode, {k: round(v, 2) for k, v in pair.items()
                                  if k.endswith('_delta_pct') and v is not None})
    args.output.mkdir(parents=True, exist_ok=False)
    for name, rows in [('totals', totals), ('paired', pairs), ('windows_300s', windows),
                       ('policy_stats', policies)]:
        save(args.output / f'{name}.csv', rows)
    (args.output / 'sources.json').write_text(json.dumps(sources, indent=2) + '\n')


if __name__ == '__main__':
    main()
