#!/usr/bin/env python3
"""Validate sampled intervals; join same-lock holders with replay slowpath waits."""
import argparse
import bisect
from collections import Counter, defaultdict
import json
from pathlib import Path
import struct

EVENT = struct.Struct('<QQQQQIIIi16s')
PHASES = {1: 'remove_inclusive', 2: 'valid_del_inclusive', 3: 'registry_acquire_helper',
          4: 'registry_body', 5: 'ghost_record_inclusive',
          6: 'valid_del_irqsave_acquire', 7: 'ghost_irqsave_acquire'}
PRIORITY = [3, 4, 5, 2, 1]


def read_events(path):
    data = path.read_bytes()
    if len(data) % EVENT.size:
        raise ValueError('partial event record')
    return [dict(zip(('start', 'end', 'parent', 'pid', 'lock', 'type', 'phase',
                     'cpu', 'stack', 'comm'), EVENT.unpack_from(data, pos)))
            for pos in range(0, len(data), EVENT.size)]


def analyze(events, counts, stacks, kallsyms):
    for name in ('event_drops', 'stack_errors', 'collisions', 'phase_errors', 'pending_holds', 'pending_waits'):
        if counts[name]:
            raise ValueError(f'{name}={counts[name]}')
    if not counts['target_lock'] or counts['event_size'] != EVENT.size:
        raise ValueError('target lock missing or event layout mismatch')
    typed = Counter(e['type'] for e in events)
    if counts['acquired'] != counts['released'] or counts['waits'] != counts['wait_ends']:
        raise ValueError('start/end counters do not balance')
    if typed != Counter({1: counts['released'], 2: counts['wait_ends'], 3: counts['phases']}):
        raise ValueError('event counts differ from BPF counters')
    if counts.get('schema') == 'holder-counts-v2' and counts['slots_requested'] != len(events):
        raise ValueError('array slot count differs from exported events')
    if any(e['end'] <= e['start'] or e['lock'] != counts['target_lock'] for e in events):
        raise ValueError('invalid timestamp or lock')
    holds = sorted((e for e in events if e['type'] == 1), key=lambda e: e['start'])
    waits = sorted((e for e in events if e['type'] == 2), key=lambda e: e['start'])
    if any(a['end'] > b['start'] for a, b in zip(holds, holds[1:])):
        raise ValueError('same-lock hold intervals overlap')
    by_id = {h['start']: h for h in holds}
    phases = defaultdict(list)
    for e in events:
        if e['type'] != 3:
            continue
        h = by_id.get(e['parent'])
        if not h or e['pid'] != h['pid'] or not h['start'] <= e['start'] < e['end'] <= h['end']:
            raise ValueError('phase has no enclosing holder')
        phases[e['parent']].append(e)
    symbols = []
    for line in kallsyms.splitlines():
        parts = line.split()
        if len(parts) >= 3 and int(parts[0], 16):
            symbols.append((int(parts[0], 16), parts[2]))
    symbols.sort(); addresses = [a for a, _ in symbols]
    def decode(stack):
        result = []
        for ip in stacks[str(stack)]:
            n = int(ip, 16); idx = bisect.bisect_right(addresses, n)-1
            result.append(f'{symbols[idx][1]}+0x{n-symbols[idx][0]:x}' if idx >= 0 else '0x'+ip)
        return result
    decoded = {str(h['stack']): decode(h['stack']) for h in holds}
    def classify(h):
        names = [x.split('+')[0] for x in decoded[str(h['stack'])]]
        for name in ('__remove_mapping', 'remove_mapping', 'shrink_folio_list', 'filemap_remove_folio', 'delete_from_page_cache_batch',
                     '__filemap_add_folio', 'filemap_add_folio', '__folio_mark_dirty', '__folio_start_writeback',
                     '__folio_end_writeback', 'shadow_lru_isolate', 'invalidate_complete_folio2'):
            if name in names:
                return name
        return 'other_stack_' + str(h['stack'])
    totals, overlap, exclusive, phase_total, task = Counter(), Counter(), Counter(), Counter(), Counter()
    hold_count = Counter()
    for h in holds:
        name = classify(h); totals[name] += h['end']-h['start']; hold_count[name] += 1
    for es in phases.values():
        for e in es:
            phase_total[PHASES[e['phase']]] += e['end']-e['start']
    ends = [h['end'] for h in holds]
    covered = 0
    for w in waits:
        for i in range(bisect.bisect_right(ends, w['start']), len(holds)):
            h = holds[i]
            if h['start'] >= w['end']:
                break
            lo, hi = max(w['start'], h['start']), min(w['end'], h['end'])
            if hi <= lo:
                continue
            if h['pid'] == w['pid']:
                raise ValueError('waiter overlaps its own lock ownership')
            delta = hi-lo; covered += delta; overlap[classify(h)] += delta
            comm = h['comm'].split(b'\0')[0].decode(errors='replace')
            task[f'{h["pid"] >> 32}:{h["pid"] & 0xffffffff}:{comm}'] += delta
            ps = [e for e in phases[h['start']] if e['start'] < hi and e['end'] > lo]
            bounds = sorted({lo, hi, *(max(lo, e['start']) for e in ps), *(min(hi, e['end']) for e in ps)})
            for a, b in zip(bounds, bounds[1:]):
                active = {e['phase'] for e in ps if e['start'] <= a and e['end'] >= b}
                chosen = next((p for p in PRIORITY if p in active), 0)
                name = PHASES[chosen].replace('_inclusive', '_other') if chosen else 'outside_measured_phases'
                exclusive[name] += b-a
    total_wait = sum(w['end']-w['start'] for w in waits)
    return dict(schema='filemap-holder-minimal-v2', counts=counts, validation='passed',
                sampled_wait_ns=total_wait, matched_overlap_ns=covered,
                matched_wait_pct=100*covered/total_wait if total_wait else None,
                unmatched_wait_ns=total_wait-covered,
                holder_count_by_path=hold_count, hold_ns_by_path=totals,
                overlap_ns_by_path=overlap, overlap_ns_by_phase_exclusive=exclusive,
                phase_ns_inclusive=phase_total, overlap_ns_by_holder_task=task,
                stacks=decoded,
                limitations=['Sampled instrumented wall-clock intervals, not pure spin/CPU time.',
                             'Unmatched wait includes window boundaries, acquisition/unlock probe gaps and missing paths.',
                             'Inclusive phase totals overlap; only exclusive overlap categories may be summed.',
                             'No separate all_nodes or ghost lock-wait measurement in v2.',
                             'Acquisition stacks identify the outer xa_lock holder, not the holder of a nested registry lock.'])


def main():
    ap = argparse.ArgumentParser(description=__doc__); ap.add_argument('directory', type=Path)
    args = ap.parse_args(); d = args.directory
    report = analyze(read_events(d/'holder.events'), json.loads((d/'holder.counts.json').read_text()),
                     json.loads((d/'holder.stacks.json').read_text()), (d/'holder.kallsyms').read_text())
    (d/'holder.summary.json').write_text(json.dumps(report, indent=2)+'\n')
    print(json.dumps({k: report[k] for k in ('validation', 'matched_wait_pct', 'overlap_ns_by_path',
                                           'overlap_ns_by_phase_exclusive')}))


if __name__ == '__main__':
    main()
