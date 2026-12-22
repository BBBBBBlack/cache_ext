#!/usr/bin/env python3
"""Resolve BPF callers of sampled locks from JIT bytes archived in perf.data.

Offline only. Supports little-endian perf v2/x86-64 and the Linux 6.6
perf_bpil layout. Refuses unmatched kernel build IDs. Keeps indirect calls,
missing call sites and ambiguous addresses unresolved rather than guessing.
"""
import argparse
import bisect
import collections
import csv
import hashlib
import json
import math
import re
import struct
import subprocess
from pathlib import Path

from analyze_blocks_perf import samples, lock, ghost, registry, node


def run(args):
    p = subprocess.run(args, text=True, capture_output=True, check=True)
    return p.stdout


def extract_jit(data):
    if len(data) < 104 or data[:8] != b"PERFILE2":
        raise ValueError("requires little-endian perf v2")
    h = struct.unpack_from("<13Q", data)
    if h[1] != 104:
        raise ValueError("unexpected perf header size")
    features = [i for i in range(256) if h[9+i//64] >> (i%64) & 1]
    sections = {f: struct.unpack_from("<QQ", data, h[5]+h[6]+j*16)
                for j, f in enumerate(features)}
    start, size = sections[25]  # HEADER_BPF_PROG_INFO in tools/perf/util/header.h
    count, = struct.unpack_from("<I", data, start)
    pos = start+4
    result = []
    for _ in range(count):
        il, dl, arrays = struct.unpack_from("<IIQ", data, pos)
        info = data[pos+16:pos+16+il]
        blob = data[pos+16+il:pos+16+il+dl]
        if il < 128 or len(blob) != dl:
            raise ValueError("truncated/unsupported perf_bpil")
        pid, = struct.unpack_from("<I", info, 4)
        length, = struct.unpack_from("<I", info, 16)
        insn_offset, = struct.unpack_from("<Q", info, 24)
        nsyms, nlens = struct.unpack_from("<II", info, 104)
        koffset, loffset = struct.unpack_from("<QQ", info, 112)
        name = info[64:80].split(b"\0")[0].decode()
        if name.startswith("s3fifo"):
            if arrays & 0x19 != 0x19 or nsyms != nlens:
                raise ValueError("missing JIT instructions/symbols/lengths")
            addresses = struct.unpack_from(f"<{nsyms}Q", blob, koffset)
            lengths = struct.unpack_from(f"<{nlens}I", blob, loffset)
            if sum(lengths) != length:
                raise ValueError("JIT subprogram lengths disagree")
            cursor = insn_offset
            for i, (addr, n) in enumerate(zip(addresses, lengths)):
                code = blob[cursor:cursor+n]
                if len(code) != n:
                    raise ValueError("truncated JIT code")
                result.append(dict(id=pid, subprog=i, name=name, address=addr, code=code))
                cursor += n
        pos += 16+il+dl
    if pos != start+size:
        raise ValueError("BPF feature section length mismatch")
    return result


def instructions(text):
    result = []
    for line in text.splitlines():
        m = re.match(r"\s*([0-9a-f]+):\s+((?:[0-9a-f]{2} )*[0-9a-f]{2})\s+(.+)", line)
        if m:
            result.append((int(m[1], 16), bytes.fromhex(m[2]), m[3]))
    return result


def call_for_pc(insns, pc):
    # perf callchain IP can be the return address or return-address-minus-one.
    matches = [(addr, raw, asm) for addr, raw, asm in insns
               if raw[:1] == b"\xe8" and len(raw) == 5 and pc in (addr+4, addr+5)]
    if len(matches) != 1:
        return None
    addr, raw, asm = matches[0]
    target = (addr+5+struct.unpack("<i", raw[1:])[0]) & ((1 << 64)-1)
    return addr, target


def reclassify_components(components, resolved, total_per_request):
    """Transfer the old unknown bucket; never add samples a second time."""
    moved = collections.defaultdict(float)
    for row in resolved:
        moved[row["group"]] += float(row["cycles_per_request"])
    unknown = next(float(r["s3fifo_cycles_per_req"]) for r in components
                   if r["component"] == "bpf_lock_owner_unresolved")
    if not math.isclose(sum(moved.values()), unknown, rel_tol=1e-10, abs_tol=1e-6):
        raise ValueError("resolved samples do not match original unknown bucket")
    delta = sum(float(r["delta_cycles_per_req"]) for r in components)
    result = []
    mapping = {"ghost_map_identified": "ghost_map",
               "registry_list_identified": "registry_list",
               "node_lifecycle_identified": "node_lifecycle"}
    for original in components:
        r = dict(original)
        c = r["component"]
        p, b = float(r["s3fifo_cycles_per_req"]), float(r["baseline_cycles_per_req"])
        if c in mapping:
            p += moved[mapping[c]]
        elif c == "bpf_lock_owner_unresolved":
            p = moved["unresolved"]
        r.update(s3fifo_cycles_per_req=p, delta_cycles_per_req=p-b,
                 share_of_net_cycles_delta_pct=100*(p-b)/delta if delta else None,
                 policy_self_pct=100*p/total_per_request)
        result.append(r)
    if not math.isclose(sum(r["delta_cycles_per_req"] for r in result), delta,
                        rel_tol=1e-10, abs_tol=1e-6):
        raise ValueError("reclassification changed total cycles")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", type=Path)
    parser.add_argument("--vmlinux", type=Path, default=Path("linux/vmlinux"))
    parser.add_argument("--requests", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--components", type=Path,
                        help="Matching original component_comparison.csv; reclassify without double counting")
    args = parser.parse_args()
    if args.requests <= 0:
        parser.error("requests must be positive")
    ids = run(["perf", "buildid-list", "-i", str(args.data)])
    recorded = next(line.split()[0] for line in ids.splitlines() if line.endswith("/vmlinux"))
    current = re.search(r"Build ID: (\w+)", run(["readelf", "-n", str(args.vmlinux)])).group(1)
    if recorded != current:
        raise ValueError("kernel build ID mismatch")
    nm = run(["nm", "-n", "--defined-only", str(args.vmlinux)])
    symbols = []
    by_name = collections.defaultdict(set)
    for line in nm.splitlines():
        m = re.match(r"([0-9a-f]+) [tTwW] (\S+)$", line)
        if m:
            addr, name = int(m[1], 16), m[2]
            symbols.append((addr, name))
            by_name[name].add(addr)
    symbols.sort()
    addrs = [a for a,n in symbols]
    raw = run(["perf", "script", "-i", str(args.data), "-F",
               "comm,pid,tid,time,event,period,ip,sym,symoff,dso"])
    events = list(samples(raw))
    slides = collections.Counter()
    for pid, tid, t, period, fs in events:
        for ip, name, dso in fs:
            m = re.fullmatch(r"(.+)\+0x([0-9a-f]+)", name)
            if m and "vmlinux" in dso and len(by_name[m[1]]) == 1:
                slides[int(ip,16)-int(m[2],16)-next(iter(by_name[m[1]]))] += 1
    slide, evidence = slides.most_common(1)[0]
    if evidence < 100 or evidence/sum(slides.values()) < .99:
        raise ValueError(f"ambiguous kernel relocation: {slides.most_common(5)}")

    def symbol_at(addr):
        addr -= slide
        i = bisect.bisect_right(addrs, addr)-1
        if i < 0:
            return "unresolved", -1
        return symbols[i][1], addr-symbols[i][0]

    args.output.mkdir(parents=True, exist_ok=False)
    progs = extract_jit(args.data.read_bytes())
    for p in progs:
        base = args.output/f"prog_{p['id']}_{p['subprog']}_{p['name']}"
        binary = base.with_suffix(".bin")
        binary.write_bytes(p["code"])
        dis = run(["objdump", "-D", "-b", "binary", "-m", "i386:x86-64",
                   "--insn-width=16", f"--adjust-vma={p['address']}", str(binary)])
        p["insns"] = instructions(dis)
        base.with_suffix(".asm").write_text(dis)
    total = sum(e[3] for e in events)
    counts, periods = collections.Counter(), collections.Counter()
    details = []
    for pid, tid, t, period, fs in events:
        leaf = fs[0][1].split("+0x")[0]
        if not lock(leaf):
            continue
        # Only direct BPF callers after skipping lock wrappers: already-visible
        # helper/registry callers are not part of the missing-frame bucket.
        caller = None
        for frame in fs[1:]:
            name = frame[1].split("+0x")[0]
            if lock(name):
                continue
            if name.startswith("bpf_prog_"):
                caller = frame
            break
        if not caller:
            continue
        pc = int(caller[0],16)
        candidates = [p for p in progs if p["address"] <= pc < p["address"]+len(p["code"])]
        targets = set()
        for p in candidates:
            call = call_for_pc(p["insns"], pc)
            if call:
                name, off = symbol_at(call[1])
                if off == 0:
                    targets.add((call[0], call[1], name))
        if len(targets) == 1:
            calladdr, target, callee = next(iter(targets))
        else:
            calladdr, target, callee = 0, 0, "unresolved"
        group = ("ghost_map" if ghost(callee) else "registry_list" if registry(callee)
                 else "node_lifecycle" if node(callee) else "unresolved")
        key = leaf, caller[1], hex(pc), hex(calladdr), hex(target), callee, group
        counts[key] += 1
        periods[key] += period
        details.append(dict(time=t, leaf_ip=fs[0][0], leaf=fs[0][1], bpf_pc=hex(pc),
                            bpf_frame=caller[1], callee=callee, group=group, period=period))
    rows = []
    for k, period in periods.most_common():
        leaf, caller, pc, calladdr, target, callee, group = k
        rows.append(dict(leaf=leaf, bpf_frame=caller, bpf_pc=pc, call_address=calladdr,
                         call_target=target, callee=callee, group=group, samples=counts[k],
                         cycles=period, cycles_per_request=period/args.requests,
                         policy_self_pct=100*period/total))
    outputs = [("resolved_calls.csv", rows), ("sample_evidence.csv", details)]
    if args.components:
        with args.components.open() as f:
            components = list(csv.DictReader(f))
        outputs.append(("reclassified_components.csv",
                        reclassify_components(components, rows, total/args.requests)))
    for name, data in outputs:
        if data:
            with (args.output/name).open("x", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(data[0]))
                w.writeheader(); w.writerows(data)
    manifest = dict(input=str(args.data), sha256=hashlib.sha256(args.data.read_bytes()).hexdigest(),
                    kernel_build_id=recorded, relocation=hex(slide), relocation_frames=evidence,
                    total_cycles=total, samples=len(events), requests=args.requests,
                    unresolved_bucket_samples=sum(counts.values()),
                    resolved_samples=sum(r["samples"] for r in rows if r["group"] != "unresolved"))
    (args.output/"manifest.json").write_text(json.dumps(manifest, indent=2))
    print(json.dumps(manifest, indent=2))
    for r in rows:
        print(r["leaf"], r["bpf_frame"], "=>", r["callee"], r["group"],
              r["samples"], round(r["cycles_per_request"], 2))


if __name__ == "__main__":
    main()
