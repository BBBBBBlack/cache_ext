#!/usr/bin/env python3
"""Recompute per-device I/O from saved per-arm snapshots; never overwrite results."""
import argparse
import csv
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'blocks'))
import sample_cgroup as sampling


def decode(path):
    raw = json.loads(path.read_text())
    values = raw['values']
    io = values.get('io.stat')
    if io is not None and 'io.stat' not in raw.get('errors', {}):
        io = sampling.parse_io(io)
    else:
        io = None
    result = dict(raw, values={'io.stat': io})
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('roots', nargs='+', type=Path)
    args = p.parse_args()
    for root in args.roots:
        rows = []
        for source in sorted(root.glob('*/*/results.json')):
            entries = json.loads(source.read_text())
            if len(entries) != 1:
                raise ValueError(f'expected a single arm: {source}')
            c, r = entries[0]['config'], entries[0]['results']
            artifacts = Path(r['artifacts'])
            run = json.loads((artifacts / 'run.json').read_text())
            if run['status'] != 'success' or c.get('external_dispatcher', False):
                raise ValueError(f'requires completed owned-cgroup arm: {source}')
            # Legacy snapshots lack identity. Ownership and the completed
            # single-arm lifecycle establish the same newly-created cgroup.
            before, after = decode(artifacts/'before.json'), decode(artifacts/'after.json')
            window = sampling.window_features(before, after)
            for device, stats in (window['io_stat'] or {}).items():
                delta = stats['delta']
                n = r['requests']
                rows.append(dict(trace=source.parent.parent.name, arm=source.parent.name,
                    device=device, requests=n, throughput=r['request_rate'], **delta,
                    read_B_per_request=None if delta['rbytes'] is None else delta['rbytes']/n,
                    read_ios_per_kreq=None if delta['rios'] is None else delta['rios']*1000/n,
                    errors='; '.join(window['errors']), source=str(source),
                    identity_basis='snapshot' if 'cgroup_identity' in before else 'owned per-arm lifecycle'))
        if not rows:
            raise ValueError(f'no completed arm snapshots: {root}')
        output = root/'io_corrected.csv'
        with output.open('x', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        print(output)


if __name__ == '__main__':
    main()
