#!/usr/bin/env python3
"""Resolve block-trace inputs and memory limits from dataset WSS tables."""

import argparse
import csv
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import json
from pathlib import Path
import re
import sys

MIB = 1024**2


def read_rows(path, trace_column="trace", bytes_column="wss_bytes"):
    with path.open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        if not {trace_column, bytes_column}.issubset(reader.fieldnames or []):
            raise ValueError(f"{path}: requires columns {trace_column},{bytes_column}")
        rows = {}
        for line, row in enumerate(reader, 2):
            name = (row.get(trace_column) or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ValueError(f"{path}:{line}: invalid trace name {name!r}")
            if name in rows:
                raise ValueError(f"{path}:{line}: duplicate trace {name}")
            size = int(row[bytes_column])
            if size <= 0:
                raise ValueError(f"{path}:{line}: wss_bytes must be positive")
            rows[name] = size
    if not rows:
        raise ValueError(f"empty WSS table: {path}")
    return rows


def resolve(args, trace, wss):
    pct = Decimal(args.pct)
    if not pct.is_finite() or not 0 < pct <= 100:
        raise ValueError("cgroup_pct must be finite and in (0, 100]")
    if args.max_bytes < 0:
        raise ValueError("max_cgroup_bytes must be nonnegative (0 means unlimited)")
    limit_mib = int((Decimal(wss) * pct / 100 / MIB).to_integral_value(rounding=ROUND_CEILING))
    directory = Path(args.trace_dir).resolve() if args.trace_dir else (
        args.data_dir if args.dataset == "msr" else args.data_dir / trace)
    pattern = args.trace_glob or {"msr": f"{trace}.csv", "fiu": "*.blkparse", "baleen": "full.trace*"}[args.dataset]
    if "/" in pattern or "**" in pattern:
        raise ValueError("trace_glob must be a nonrecursive filename pattern")
    files = sorted(p for p in directory.glob(pattern) if p.is_file())
    if args.dataset == "msr" and (len(files) > 1 or any(p.suffix != ".csv" for p in files)):
        raise ValueError("MSR requires one unpacked .csv logical volume")
    if args.dataset == "fiu" and any(p.suffix != ".blkparse" for p in files):
        raise ValueError("FIU requires .blkparse files")
    status = "RUN"
    if args.max_bytes and limit_mib * MIB > args.max_bytes:
        status = "SKIP_CAP"
    elif not files:
        status = "SKIP_MISSING"
    return dict(dataset=args.dataset, trace=trace, wss_csv=str(args.wss_csv),
                wss_trace_column=args.trace_column, wss_bytes_column=args.bytes_column,
                wss_bytes=wss, cgroup_pct=str(pct), cgroup_size=f"{limit_mib}M",
                cgroup_bytes=limit_mib * MIB, max_cgroup_bytes=args.max_bytes,
                trace_dir=str(directory), trace_glob=pattern, files=[str(p) for p in files], status=status)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("resolve", "list"))
    parser.add_argument("dataset", choices=("msr", "fiu", "baleen"))
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--wss-csv", type=Path)
    parser.add_argument("--trace")
    parser.add_argument("--traces", default="all")
    parser.add_argument("--trace-dir")
    parser.add_argument("--trace-glob")
    parser.add_argument("--trace-column", default="trace")
    parser.add_argument("--bytes-column", default="wss_bytes")
    parser.add_argument("--pct", default="70")
    parser.add_argument("--max-bytes", type=int, default=0)
    args = parser.parse_args()
    args.data_dir = (args.data_dir or Path("/root/data") / args.dataset).resolve()
    args.wss_csv = (args.wss_csv or args.data_dir / f"{args.dataset}_wss.csv").resolve()
    rows = read_rows(args.wss_csv, args.trace_column, args.bytes_column)
    if args.mode == "resolve":
        if args.trace not in rows:
            raise ValueError(f"trace {args.trace!r} missing from {args.wss_csv}")
        print(json.dumps(resolve(args, args.trace, rows[args.trace]), indent=2))
    else:
        names = list(rows) if args.traces == "all" else args.traces.split(",")
        if len(names) != len(set(names)) or any(name not in rows for name in names):
            raise ValueError("traces must be unique names present in the WSS table")
        selected = []
        for name in names:
            result = resolve(args, name, rows[name])
            if result["status"] != "RUN":
                print(f"[{result['status']}] {name}: {result['trace_dir']}/{result['trace_glob']} "
                      f"cgroup={result['cgroup_size']}", file=sys.stderr)
                continue
            selected.append(name)
        if not selected:
            raise ValueError("no uploaded traces within the configured memory cap")
        print("\n".join(selected))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, InvalidOperation) as error:
        print(f"[Error] {error}", file=sys.stderr)
        sys.exit(2)
