#!/usr/bin/env python3
"""Offline, period-weighted Self attribution. Does not run/modify benchmarks.

Every cycles sample enters exactly one group. Stack-derived attribution of a
leaf lock/map helper is separate from Children accounting; never add inclusive
callgraphs to these totals. Unresolved BPF callers remain unresolved.
"""
import argparse
import collections
import csv
import hashlib
import json
import re
import subprocess
from pathlib import Path

HEADER = re.compile(r"^.*?\s+(\d+)/(\d+)\s+([\d.]+):\s+(\d+)\s+(\S+):\s*$")
FRAME = re.compile(r"\s*([0-9a-f]+) (.+) \((.*)\)$")


def normalize(sym):
    return re.sub(r"bpf_prog_[0-9a-f]+_", "bpf:", sym)


def samples(text):
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = block.splitlines()
        if not lines or lines[0].startswith("#"):
            continue
        m = HEADER.match(lines[0])
        if not m:
            raise ValueError(f"unparsed sample header: {lines[0]}")
        pid, tid, time, period, event = m.groups()
        if event != "cycles":
            raise ValueError(f"unexpected event {event}")
        frames = [f.groups() for line in lines[1:] if (f := FRAME.fullmatch(line))]
        if not frames:
            raise ValueError("cycles sample has no leaf frame")
        yield int(pid), int(tid), float(time), int(period), frames


def ghost(sym):
    return sym.startswith(("htab_lru_", "bpf_lru_", "__bpf_lru_"))


def node(sym):
    return sym.startswith(("valid_folios_", "cache_ext_list_node_"))


def registry(sym):
    return sym.startswith(("cache_ext_list_", "__cache_ext_list_", "cache_ext_ds_registry_",
                           "__bpf_cache_ext_list_", "bpf_cache_ext_list_")) and not node(sym)


def lock(sym):
    return sym.startswith(("_raw_spin_", "_raw_read_", "_raw_write_", "native_queued_spin_",
                           "queued_spin_"))


def owner(stack):
    # Nearest visible owner, not the outermost BPF program. A shortened stack
    # such as spin_lock -> added is deliberately not declared a ghost lock.
    for s in stack:
        if lock(s):
            continue
        if ghost(s):
            return "ghost_map"
        if node(s):
            return "node_lifecycle"
        if registry(s):
            return "registry_list"
        if s.startswith("bpf:"):
            return "bpf_caller_unresolved"
        if s in ("get_cache_ext_ops", "cache_ext_cgroup_enabled"):
            return "ops_dispatch"
    return "other"


def classify(frames):
    stack = [normalize(f[1]) for f in frames]
    leaf, dso = stack[0], frames[0][2]
    if lock(leaf):
        return "lock/" + owner(stack[1:])
    if ghost(leaf):
        return "ghost_map/self"
    if "htab_" in leaf or leaf.startswith("bpf_map_"):
        o = owner(stack[1:])
        if o == "ghost_map":
            return "ghost_map/shared_helper"
        if any("s3fifo_folio_accessed" in s or "vfs_open_exit" in s for s in stack):
            return "hash/watchlist_context_inferred"
        return "hash/unresolved"
    if leaf in ("down_read", "up_read") or "rwsem" in leaf:
        return "rwsem/" + ("ops_dispatch" if owner(stack[1:]) == "ops_dispatch" else "other")
    if node(leaf):
        return "node_lifecycle/self"
    if registry(leaf):
        return "registry_list/self"
    if leaf in ("kvfree_call_rcu", "kfree_call_rcu", "__kmalloc", "kmem_cache_alloc",
                "__kmem_cache_alloc_node", "kfree", "kmem_cache_free") and owner(stack[1:]) == "node_lifecycle":
        return "node_lifecycle/allocator_rcu"
    if leaf.startswith("bpf:"):
        return "bpf_jit/self"
    if "cache_ext" in leaf:
        return "framework/other_self"
    if leaf.startswith(("__bpf_prog_enter", "__bpf_prog_exit")):
        return "bpf_dispatch/self"
    if leaf == "[unknown]":
        return "unknown/" + ("kernel" if int(frames[0][0], 16) >> 63 else "user")
    if "vmlinux" in dso or "[kernel" in dso or ".ko" in dso:
        return "kernel/other_self"
    return "user/other_self"


def command(args):
    p = subprocess.run(args, text=True, capture_output=True, check=True)
    return p.stdout, p.stderr


def write_csv(path, rows):
    with path.open("x", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def component_rows(rows):
    components = {
        "ghost_map_identified": ["ghost_map/self", "ghost_map/shared_helper", "lock/ghost_map"],
        "bpf_lock_owner_unresolved": ["lock/bpf_caller_unresolved"],
        "node_lifecycle_identified": ["node_lifecycle/self", "node_lifecycle/allocator_rcu", "lock/node_lifecycle"],
        "registry_list_identified": ["registry_list/self", "lock/registry_list"],
        "bpf_jit_self_identified": ["bpf_jit/self"],
        "ops_rwsem_identified": ["rwsem/ops_dispatch"],
        "hash_owner_unresolved": ["hash/unresolved"],
        "watchlist_context_inferred": ["hash/watchlist_context_inferred"],
    }
    for size in dict.fromkeys(int(r["cgroup_bytes"]) for r in rows):
        part = {r["item"]: r for r in rows if int(r["cgroup_bytes"]) == size}
        total_delta = sum(float(r["delta_cycles_per_req"]) for r in part.values())
        assigned = {k for ks in components.values() for k in ks}
        for name, keys in list(components.items()) + [("other_net_delta", part.keys() - assigned)]:
            a = sum(float(part[k]["baseline_cycles_per_req"]) for k in keys if k in part)
            b = sum(float(part[k]["s3fifo_cycles_per_req"]) for k in keys if k in part)
            yield dict(cgroup_bytes=size, component=name, baseline_cycles_per_req=a,
                       s3fifo_cycles_per_req=b, delta_cycles_per_req=b-a,
                       share_of_net_cycles_delta_pct=100*(b-a)/total_delta if total_delta else None)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", nargs="+", type=Path)
    p.add_argument("--output", required=True, type=Path, help="new directory, refuses overwrite")
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=False)
    summaries, provenance, comparisons, stacks_out = [], [], [], []
    group_comparisons = []
    for inp in args.inputs:
        entries = json.loads(inp.read_text())
        pair = str(entries[0]["config"]["cgroup_size"])
        arms = {}
        for e in entries:
            c, r = e["config"], e["results"]
            mode = "baseline" if c["policy_mode"] == "baseline" else "s3fifo"
            if mode in arms:
                raise ValueError("duplicate arm")
            artifact = Path(r["artifacts"])
            run = json.loads((artifact / "run.json").read_text())
            pm = json.loads((artifact / "perf.json").read_text())
            if run["status"] != "success" or pm["status"] != "complete":
                raise ValueError("incomplete run")
            data = artifact / "perf.data"
            hdr, hdr_err = command(["perf", "report", "--header-only", "-i", str(data)])
            ids, ids_err = command(["perf", "buildid-list", "-i", str(data)])
            raw, err = command(["perf", "script", "-i", str(data), "-F",
                                "comm,pid,tid,time,event,period,ip,sym,dso"])
            prefix = args.output / f"{pair}_{mode}"
            prefix.with_suffix(".header.txt").write_text(hdr)
            prefix.with_suffix(".buildids.txt").write_text(ids)
            prefix.with_suffix(".stderr.txt").write_text(hdr_err + ids_err + err)
            symbols, groups, stack_counts = (collections.Counter() for _ in range(3))
            sn, gn = collections.Counter(), collections.Counter()
            total = count = 0
            times = []
            for pid, tid, t, period, frames in samples(raw):
                if pid != pm["target_pid"]:
                    raise ValueError(f"unexpected PID {pid}")
                sym = normalize(frames[0][1])
                # Do not split stable symbol identities by changing JIT hash DSOs.
                key = sym + " | " + ("BPF" if sym.startswith("bpf:") else frames[0][2])
                group = classify(frames)
                symbols[key] += period
                groups[group] += period
                sn[key] += 1
                gn[group] += 1
                if lock(sym) or "htab_" in sym or sym in ("down_read", "up_read", "kvfree_call_rcu"):
                    chain = " <- ".join(normalize(f[1]) for f in frames)
                    stack_counts[(group, chain)] += period
                total += period
                count += 1
                times.append(t)
            assert total == sum(symbols.values()) == sum(groups.values())
            cpu = r["resource_window"]["cpu_stat"]["delta"]
            summaries.append(dict(cgroup_bytes=int(pair), mode=mode, source=str(inp),
                                  requests=r["requests"], req_s=r["request_rate"],
                                  cpu_us_per_req=cpu["usage_usec"]/r["requests"],
                                  sys_us_per_req=cpu["system_usec"]/r["requests"],
                                  sampled_cycles=total, cycles_per_req=total/r["requests"],
                                  samples=count, first_sample=min(times), last_sample=max(times),
                                  unknown_leaf_cycles=sum(v for k,v in groups.items() if k.startswith("unknown/"))))
            provenance.append(dict(cgroup_bytes=int(pair), mode=mode, data=str(data),
                                   sha256=digest(data), config=c, perf=pm,
                                   record_log=(artifact/"perf-record.log").read_text()))
            arms[mode] = dict(symbols=symbols, groups=groups, sn=sn, gn=gn,
                              total=total, n=r["requests"])
            for (group, chain), period in stack_counts.most_common():
                stacks_out.append(dict(cgroup_bytes=int(pair), mode=mode, group=group,
                                       sampled_cycles=period, self_pct=100*period/total,
                                       cycles_per_req=period/r["requests"], stack=chain))
        if arms.keys() != {"baseline", "s3fifo"}:
            raise ValueError("requires complete baseline/policy pair")
        a, b = arms["baseline"], arms["s3fifo"]
        for field, counts, dest in (("symbols", "sn", comparisons), ("groups", "gn", group_comparisons)):
            for key in sorted(a[field].keys() | b[field].keys(),
                              key=lambda k: b[field][k]/b["n"]-a[field][k]/a["n"], reverse=True):
                x, y = a[field][key]/a["n"], b[field][key]/b["n"]
                dest.append(dict(cgroup_bytes=int(pair), item=key,
                                 baseline_samples=a[counts][key], s3fifo_samples=b[counts][key],
                                 baseline_self_pct=100*a[field][key]/a["total"],
                                 s3fifo_self_pct=100*b[field][key]/b["total"],
                                 baseline_cycles_per_req=x, s3fifo_cycles_per_req=y,
                                 delta_cycles_per_req=y-x,
                                 delta_pct_baseline_total=100*(y-x)/(a["total"]/a["n"])))
    write_csv(args.output/"summary.csv", summaries)
    write_csv(args.output/"symbols.csv", comparisons)
    write_csv(args.output/"groups.csv", group_comparisons)
    write_csv(args.output/"component_comparison.csv", list(component_rows(group_comparisons)))
    write_csv(args.output/"lock_and_helper_stacks.csv", stacks_out)
    (args.output/"provenance.json").write_text(json.dumps(provenance, indent=2))
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()
