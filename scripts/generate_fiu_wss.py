#!/usr/bin/env python3
"""Build an MSR-compatible FIU WSS table from complete offline manifests.

The footprint is the number of distinct (device, 4-KiB page) identities
observed across the whole selected trace, not the maximum block offset.
"""

import argparse
import csv
import json
import sys
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace-root", type=Path, required=True)
    parser.add_argument("--statistics-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    traces = sorted(
        path for path in args.trace_root.iterdir()
        if path.is_dir() and list(path.glob("*.blkparse"))
    )
    if not traces:
        parser.error("no FIU trace directories found")

    rows = []
    for trace in traces:
        manifests = sorted((args.statistics_root / trace.name).glob("full_*/manifest.json"))
        if len(manifests) != 1:
            parser.error(f"{trace.name}: expected exactly one full-trace manifest, found {len(manifests)}")
        manifest = json.loads(manifests[0].read_text())
        if (manifest.get("status"), manifest.get("dataset"), manifest.get("scope")) != (
            "complete", "fiu", "whole selected trace"
        ):
            parser.error(f"{trace.name}: incomplete or wrong-scope manifest: {manifests[0]}")
        if manifest.get("name") != trace.name or manifest.get("page_size_bytes") != 4096:
            parser.error(f"{trace.name}: unexpected name or page size in {manifests[0]}")

        for record in manifest["traces"]:
            path = Path(record["path"])
            stat = path.stat()
            if path.parent != trace or stat.st_size != record["size"] or stat.st_mtime_ns != record["mtime_ns"]:
                parser.error(f"{trace.name}: stale or unrelated input {path}")

        pages = manifest["unique_pages"]
        wss = manifest["analyzed_footprint_bytes"]
        requests = manifest["counters"]["accepted_requests"]
        if not all(isinstance(v, int) and v > 0 for v in (pages, wss, requests)) or wss != pages * 4096:
            parser.error(f"{trace.name}: inconsistent WSS or request count")
        devices = manifest["counters"].get("fiu_devices", [])
        if len(devices) > 1:
            print(
                f"[warning] {trace.name}: {len(devices)} devices; WSS distinguishes devices, "
                "but the current single-backing replay aliases them",
                file=sys.stderr,
            )
        rows.append((trace.name, wss, pages, requests))

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("trace", "wss_bytes", "unique_pages", "requests"))
        writer.writerows(rows)
    print(f"[done] {args.output}: {len(rows)} traces")


if __name__ == "__main__":
    main()
