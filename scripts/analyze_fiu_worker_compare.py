#!/usr/bin/env python3
"""Compare complete FIU worker cohorts; recover fresh-cgroup IO boundaries."""
import argparse
import csv
import json
from pathlib import Path


def read(path):
    return json.loads(path.read_text())


def io_stat(raw):
    return {line.split()[0]: {k: int(v) for k, v in
            (field.split('=') for field in line.split()[1:])} for line in raw.splitlines()}


def load(root, label, device):
    rows = []
    for path in sorted(root.glob('*/*/repeat*/*/results.json')):
        trace = path.relative_to(root).parts[0]
        for entry in read(path):
            c, r = entry['config'], entry['results']
            art = Path(r['artifacts'])
            run = read(art / 'run.json')
            if run['status'] != 'success':
                raise ValueError(f'incomplete arm: {art}')
            before, after = (read(art / name)['values'] for name in ('before.json', 'after.json'))
            old_io, new_io = io_stat(before['io.stat']), io_stat(after['io.stat'])
            # These runs create fresh cgroups, never reuse external ones. Empty
            # io.stat is a valid zero boundary before first device activity.
            fresh = not c['external_dispatcher'] and before['io.stat'] == ''
            if device not in old_io and not fresh:
                raise ValueError(f'cannot infer missing IO boundary: {art}')
            old = old_io.get(device, dict.fromkeys(('rbytes', 'wbytes', 'rios', 'wios'), 0))
            io = {k: new_io[device][k] - old[k] for k in ('rbytes', 'wbytes', 'rios', 'wios')}
            assert all(v >= 0 for v in io.values())
            w = r['resource_window']; cpu = w['cpu_stat']['delta']; n = r['requests']
            rec = w['cache_ext_reclaim_stat']['delta']; feed = r['trace_input']['statistics']
            mem = dict(line.split() for line in after['memory.stat'].splitlines())
            seed = Path(c['backing_seed']).stat()
            row = dict(cohort=label, trace=trace, arm=c['policy_mode'], mode=c['perf_mode'],
                       workers=c['workers'], cpus=c['cpus'], cgroup_MiB=c['cgroup_size']/2**20,
                       requests=n, throughput=r['request_rate'], elapsed=r['elapsed_seconds'],
                       cpu_us=cpu['usage_usec']/n, user_us=cpu['user_usec']/n, sys_us=cpu['system_usec']/n,
                       cores=cpu['usage_usec']/1e6/w['elapsed_s'], receive_s=r['input_receive_seconds'],
                       receive_pct=100*r['input_receive_seconds']/r['elapsed_seconds'],
                       feeder_cores=(feed['user_cpu_seconds']+feed['system_cpu_seconds'])/feed['elapsed_seconds'],
                       write_pct=100*r['write_requests']/n,
                       memory_psi_full_pct=100*w['memory_psi']['full']['stall_fraction'],
                       read_GB=io['rbytes']/1e9, write_GB=io['wbytes']/1e9,
                       read_IOs=io['rios'], write_IOs=io['wios'],
                       read_IOs_kreq=io['rios']/n*1000, write_IOs_kreq=io['wios']/n*1000,
                       final_dirty_MB=int(mem['file_dirty'])/1e6,
                       final_writeback_MB=int(mem['file_writeback'])/1e6,
                       returned_pct=100*rec['returned_pages']/rec['requested_pages'] if rec['requested_pages'] else None,
                       efficiency_pct=100*rec['reclaimed_pages']/rec['submitted_pages'] if rec['submitted_pages'] else None,
                       reclaimed_pages=rec['reclaimed_pages'], keep_dirty=rec['keep_dirty_pages'],
                       fallback_calls=rec['fallback_calls'], fallback_scan=rec['fallback_scan_pages'],
                       alloc_fail=rec['node_alloc_fail_folios'],
                       io_device=device, io_boundary_recovered=fresh,
                       native_sha256=c['native_sha256'], policy_sha256=c.get('policy_sha256'),
                       implementation_sha256=c['implementation_sha256'], binary_trace_key=c['binary_trace_key'],
                       seed_bytes=seed.st_size, seed_allocated_bytes=seed.st_blocks*512,
                       source=str(path), artifacts=str(art))
            rows.append(row)
    return rows


def pct(a, b):
    return 100*(a/b-1)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--w1', type=Path, required=True)
    p.add_argument('--w2', type=Path, required=True)
    p.add_argument('--device', default='253:1')
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    rows = load(a.w1, 'w1c1', a.device) + load(a.w2, 'w2c4', a.device)
    indexed = {(r['cohort'], r['trace'], r['arm']): r for r in rows}
    assert len(indexed) == len(rows), 'multiple results per arm: select one repetition/mode'
    traces = sorted({r['trace'] for r in rows})
    for trace in traces:
        pair = [indexed[g, trace, arm] for g in ('w1c1', 'w2c4') for arm in ('baseline', 'loader')]
        for key in ('requests', 'native_sha256', 'implementation_sha256', 'binary_trace_key', 'cgroup_MiB'):
            assert len({r[key] for r in pair}) == 1, (trace, key)
        assert pair[1]['policy_sha256'] == pair[3]['policy_sha256']
    a.output.mkdir(parents=True, exist_ok=True)
    with (a.output/'arms.csv').open('w', newline='') as out:
        writer = csv.DictWriter(out, fieldnames=list(rows[0])); writer.writeheader(); writer.writerows(rows)
    lines = ['# FIU w1c1 / w2c4（2026-10-29）', '',
             f'- w1c1: `{a.w1}`', f'- w2c4: `{a.w2}`',
             '- 11 traces × baseline/S3FIFO × 两种配置；均 success、native、binary feeder、no_perf。',
             '- 每 trace 的请求数、容量、native/实现/策略 SHA、二进制 trace key 已核对。',
             '- 单次、固定 baseline→S3FIFO 顺序；w2c4 全部先跑，w1c1 随后跑，不能排除顺序效应。',
             '- FIU request 单位为展开后的 4 KiB 页事件。表中 k/s 为千页事件/秒。',
             '- IO 从 before/after 原始快照恢复：新建 cgroup 的 before io.stat 为空，按首个设备活动前零值处理。仅用 dm-1（253:1），不累加底层设备。',
             '- 初始 seed 均零已分配块，是稀疏文件。fsync_at_end=false，写量是测量窗口内累计，不是落盘完成测试。', '',
             '## 吞吐', '', '|Trace|w1 baseline k/s|w1 S3FIFO k/s|相对 baseline|w2 baseline k/s|w2 S3FIFO k/s|相对 baseline|',
             '|---|---:|---:|---:|---:|---:|---:|']
    for t in traces:
        b,s,B,S = [indexed[g,t,arm] for g in ('w1c1','w2c4') for arm in ('baseline','loader')]
        lines.append(f"|{t}|{b['throughput']/1000:.1f}|{s['throughput']/1000:.1f}|{pct(s['throughput'],b['throughput']):+.2f}%|{B['throughput']/1000:.1f}|{S['throughput']/1000:.1f}|{pct(S['throughput'],B['throughput']):+.2f}%|")
    lines += ['', '## CPU 与输入接收', '', '|Trace|配置|CPU µs/页 baseline→S3|sys µs/页|平均核数|输入接收秒|Memory PSI full %|', '|---|---|---:|---:|---:|---:|---:|']
    for t in traces:
        for g in ('w1c1','w2c4'):
            b,s=[indexed[g,t,arm] for arm in ('baseline','loader')]
            vals=['cpu_us','sys_us','cores','receive_s','memory_psi_full_pct']
            lines.append('|'+ '|'.join([t,g]+[f'{b[k]:.3f} → {s[k]:.3f}' for k in vals])+'|')
    lines += ['', '输入接收耗时包含 read/copy/调度等待，不能当作纯 feeder 缺货或直接从吞吐中扣掉。', '',
              '## 实际设备层 IO', '', '|Trace|配置|读 GB baseline→S3|读 IOs/k页|写 GB|写 IOs/k页|', '|---|---|---:|---:|---:|---:|']
    for t in traces:
        for g in ('w1c1','w2c4'):
            b,s=[indexed[g,t,arm] for arm in ('baseline','loader')]
            lines.append('|'+ '|'.join([t,g]+[f'{b[k]:.3f} → {s[k]:.3f}' for k in ('read_GB','read_IOs_kreq','write_GB','write_IOs_kreq')])+'|')
    lines += ['', '## S3FIFO 回收', '', '|Trace|配置|returned/requested %|reclaimed/submitted %|keep_dirty 页|fallback calls|分配失败|', '|---|---|---:|---:|---:|---:|---:|']
    for t in traces:
        for g in ('w1c1','w2c4'):
            s=indexed[g,t,'loader']
            lines.append(f"|{t}|{g}|{s['returned_pct']:.3f}|{s['efficiency_pct']:.3f}|{s['keep_dirty']:,}|{s['fallback_calls']:,}|{s['alloc_fail']}|")
    (a.output/'REPORT.md').write_text('\n'.join(lines)+'\n')
    print(f"Wrote {len(rows)} arms to {a.output}")


if __name__ == '__main__':
    main()
