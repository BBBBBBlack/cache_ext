#!/usr/bin/env python3
"""Read-only source/ELF coverage inventory; does not attach holder probes."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import struct
import subprocess

VARIANTS = {
    "irq": ["_raw_spin_lock_irq", "_raw_spin_unlock_irq"],
    "irqsave": ["_raw_spin_lock_irqsave", "_raw_spin_unlock_irqrestore"],
    "plain": ["_raw_spin_lock", "_raw_spin_unlock"],
    "trylock": ["_raw_spin_trylock"],
}
CALLERS = ["__filemap_add_folio", "__folio_mark_dirty", "__folio_start_writeback",
           "__folio_end_writeback", "shadow_lru_isolate"]
FILES = ["mm/filemap.c", "mm/page-writeback.c", "mm/workingset.c", "mm/vmscan.c",
         "include/linux/spinlock_api_smp.h", "kernel/locking/spinlock.c"]


def note_build_id(data):
    offset = 0
    while offset + 12 <= len(data):
        n, d, kind = struct.unpack_from("<III", data, offset)
        offset += 12
        if offset + ((n+3) & ~3) + ((d+3) & ~3) > len(data):
            raise ValueError("truncated ELF note")
        name = data[offset:offset+n].rstrip(b"\0")
        offset += (n+3) & ~3
        value = data[offset:offset+d]
        offset += (d+3) & ~3
        if name == b"GNU" and kind == 3:
            return value.hex()
    raise ValueError("GNU build ID missing")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source", type=Path, default=Path("linux"))
    ap.add_argument("--vmlinux", type=Path, required=True)
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--live", action="store_true", help="require running and ELF build IDs to match")
    args = ap.parse_args()
    notes = subprocess.run(["readelf", "-n", str(args.vmlinux)], check=True,
                           capture_output=True, text=True).stdout
    found = re.search(r"Build ID: ([0-9a-f]+)", notes)
    if not found:
        raise SystemExit("ELF build ID missing")
    build_id = found[1]
    running_id = note_build_id(Path("/sys/kernel/notes").read_bytes()) if args.live else None
    if args.live and running_id != build_id:
        raise SystemExit(f"kernel identity mismatch: running={running_id} ELF={build_id}")
    inventory, hashes = [], {}
    for relative in FILES:
        path = args.source / relative
        data = path.read_bytes()
        hashes[relative] = hashlib.sha256(data).hexdigest()
        lines = data.decode().splitlines()
        for i, line in enumerate(lines):
            if re.search(r"\b(?:xa|xas)_(?:lock|unlock|trylock)\w*\s*\(", line):
                inventory.append({"file": relative, "line": i+1, "text": line.strip(),
                                  "context": lines[max(0, i-3):i+4]})
    nm = subprocess.run(["nm", "--defined-only", str(args.vmlinux)], check=True,
                        capture_output=True, text=True).stdout
    symbols = {line.split()[-1] for line in nm.splitlines() if line.split()}
    filters = set()
    filter_status = "not_requested"
    if args.live:
        for path in (Path("/sys/kernel/tracing/available_filter_functions"),
                     Path("/sys/kernel/debug/tracing/available_filter_functions")):
            if path.is_file():
                filters = {line.split()[0] for line in path.read_text().splitlines() if line.split()}
                filter_status = str(path)
                break
        else:
            filter_status = "unavailable"
    args.output.mkdir(parents=True, exist_ok=False)
    disassembly = {}
    for name in CALLERS + [v for group in VARIANTS.values() for v in group]:
        if name not in symbols:
            continue
        result = subprocess.run(["objdump", "-d", "--disassemble="+name, str(args.vmlinux)],
                                check=True, capture_output=True, text=True)
        (args.output / (name+".disassembly.txt")).write_text(result.stdout)
        disassembly[name] = sorted(set(re.findall(r"<(_raw_spin_[^+>]+)", result.stdout)))
    report = {"schema": "filemap-lock-coverage-inventory-v1", "elf_build_id": build_id,
              "running_build_id": running_id, "live_identity_verified": args.live,
              "source_hashes": hashes, "source_build_correspondence": "not_proven_by_source_hashes",
              "source_calls": inventory, "caller_disassembly_lock_references": disassembly,
              "filter_functions_status": filter_status,
              "variants": {k: [{"symbol": s, "elf_present": s in symbols,
                                  "filter_function_present": s in filters if args.live else None}
                                 for s in group] for k, group in VARIANTS.items()},
              "proposed_irq_only_holder_coverage_complete": False,
              "missing_families_in_irq_only_plan": ["irqsave", "plain", "trylock"],
              "limitations": ["Source inventory is a review aid, not exhaustive dynamic coverage.",
                              "Inlining and alternate call sites require disassembly review.",
                              "Symbol/filter presence does not prove BTF compatibility or attach success.",
                              "No holder collector is implemented or validated by this audit."]}
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2)+"\n")
    print(json.dumps({"output": str(args.output), "build_id": build_id,
                      "irq_only_coverage_complete": False}))


if __name__ == "__main__":
    main()
