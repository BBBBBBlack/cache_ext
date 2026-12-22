#!/usr/bin/env python3
"""Per-trace cgroup sizes for scripts/run_settle_ab.sh, with an optional upper cap. Read-only.

The harness (eval/blocks/a_single_policy_compare.sh) sizes the test cgroup through
eval/blocks/blocks_config.py as ceil(WSS * cgroup_pct / 100) MiB; its max_cgroup_bytes skips a trace
whose size is over the limit instead of capping it. To cap without changing either file, a trace whose
P% of WSS is above the cap gets the fractional cgroup_pct whose ceiling is exactly the cap, and that
size is confirmed by running blocks_config.py resolve on it, the same call the harness makes.

Why a cap: a cgroup limit above what the host can give the cgroup never binds. Reclaim is then global
(kswapd), the evicted pages' shadow entries carry the root memcg, and the C1 shadow ghost sees every
refault as foreign. See run_settle_ab.sh for the measurements behind its default.

Prints a TSV on stdout: trace, wss_bytes, pct, cgroup_pct, uncapped_mib, cgroup_mib, capped.
"""
import argparse
from decimal import Decimal, ROUND_FLOOR
import json
from pathlib import Path
import subprocess
import sys

MIB = 1024**2
PLACES = Decimal('1e-10')
COLUMNS = ('trace', 'wss_bytes', 'pct', 'cgroup_pct', 'uncapped_mib', 'cgroup_mib', 'capped')


def capped_pct(wss_bytes, cap_mib):
    """cap_mib MiB as a percent of wss_bytes, rounded down to 10 decimal places.

    Rounding down keeps wss * pct / 100 at most cap_mib MiB and short of it by far less than one MiB
    (wss_bytes * 1e-12 bytes), so blocks_config's ceiling to whole MiB gives exactly cap_mib.
    """
    if wss_bytes <= 0 or cap_mib <= 0:
        raise ValueError('wss_bytes and cap_mib must be positive')
    return (Decimal(cap_mib * MIB) * 100 / Decimal(wss_bytes)).quantize(PLACES, rounding=ROUND_FLOOR)


def resolve(config, data_dir, wss_csv, trace, pct):
    cmd = [sys.executable, '-B', str(config), 'resolve', 'msr', '--trace', trace, '--data-dir', str(data_dir),
           '--wss-csv', str(wss_csv), '--pct', str(pct), '--max-bytes', '0']
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise ValueError(f'{trace}: blocks_config resolve failed: {p.stderr.strip()}')
    r = json.loads(p.stdout)
    if r['status'] != 'RUN':
        raise ValueError(f"{trace}: blocks_config status {r['status']}")
    return r


def plan(config, data_dir, wss_csv, traces, pct, cap_mib):
    rows = []
    for trace in traces:
        r = resolve(config, data_dir, wss_csv, trace, pct)
        uncapped = r['cgroup_bytes'] // MIB
        row = dict(trace=trace, wss_bytes=r['wss_bytes'], pct=pct, cgroup_pct=pct,
                   uncapped_mib=uncapped, cgroup_mib=uncapped, capped='no')
        if cap_mib and uncapped > cap_mib:
            eff = format(capped_pct(r['wss_bytes'], cap_mib), 'f')
            check = resolve(config, data_dir, wss_csv, trace, eff)
            if check['cgroup_bytes'] != cap_mib * MIB:
                raise ValueError(f"{trace}: cgroup_pct {eff} gives {check['cgroup_size']}, not {cap_mib}M")
            row.update(cgroup_pct=eff, cgroup_mib=cap_mib, capped='yes')
        rows.append(row)
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--traces', required=True, help='comma-separated trace names')
    ap.add_argument('--pct', required=True, help='whole percent of WSS, 1-100')
    ap.add_argument('--max-mib', type=int, required=True, help='cap in MiB; 0 = no cap')
    ap.add_argument('--data-dir', type=Path, default=Path('/root/data/msr'))
    ap.add_argument('--wss-csv', type=Path)
    ap.add_argument('--config', type=Path,
                    default=Path(__file__).resolve().parents[1] / 'eval' / 'blocks' / 'blocks_config.py')
    a = ap.parse_args()
    if not (a.pct.isdigit() and not a.pct.startswith('0') and 1 <= int(a.pct) <= 100):
        ap.error('--pct must be a whole percent in [1, 100]')
    if a.max_mib < 0:
        ap.error('--max-mib must be 0 (no cap) or positive')
    traces = [t for t in a.traces.split(',') if t]
    try:
        rows = plan(a.config, a.data_dir, a.wss_csv or a.data_dir / 'msr_wss.csv', traces, a.pct, a.max_mib)
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        print(f'[Error] {e}', file=sys.stderr)
        return 2
    print('\t'.join(COLUMNS))
    for r in rows:
        print('\t'.join(str(r[c]) for c in COLUMNS))
    return 0


if __name__ == '__main__':
    sys.exit(main())
