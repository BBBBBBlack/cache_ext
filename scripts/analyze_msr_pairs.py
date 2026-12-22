#!/usr/bin/env python3
"""Export completed MSR comparison arms; never sum stacked device counters."""

import argparse
import csv
import json
from pathlib import Path


def rows(path, device):
    entries = json.loads(path.read_text())
    baseline = next((e["results"] for e in entries
                     if e["config"].get("policy_mode") == "baseline"), None)
    for entry in entries:
        c, r = entry["config"], entry["results"]
        artifact = Path(r["artifacts"])
        run = json.loads((artifact / "run.json").read_text())
        if run["status"] != "success":
            raise ValueError(f"incomplete run: {artifact}")
        n = r["requests"]
        w = r["resource_window"]
        cpu = w["cpu_stat"]["delta"]
        io = w.get("io_stat", {}).get(device, {}).get("delta", {})
        reclaim = w.get("cache_ext_reclaim_stat", {}).get("delta", {})
        out = dict(source=str(path), mode=c["policy_mode"],
                   perf_mode=c["perf_mode"], cgroup_bytes=c["cgroup_size"],
                   requests=n, req_s=r["request_rate"], elapsed_s=r["elapsed_seconds"],
                   cpu_us_per_req=cpu["usage_usec"] / n,
                   user_us_per_req=cpu["user_usec"] / n,
                   sys_us_per_req=cpu["system_usec"] / n,
                   psi_full_pct=100 * w["memory_psi"]["full"]["stall_fraction"],
                   io_device=device)
        for key in ("rbytes", "wbytes", "rios", "wios"):
            val = io.get(key)
            out[key] = val
            out[key + "_per_req"] = val / n if val is not None else None
        for key in ("requested_pages", "returned_pages", "submitted_pages", "reclaimed_pages",
                    "keep_dirty_pages", "keep_writeback_pages", "fallback_calls", "fallback_scan_pages"):
            out[key] = reclaim.get(key)
        if baseline:
            out["throughput_vs_baseline_pct"] = 100 * (r["request_rate"] / baseline["request_rate"] - 1)
            base_cpu = baseline["resource_window"]["cpu_stat"]["delta"]["usage_usec"] / baseline["requests"]
            out["cpu_per_req_vs_baseline_pct"] = 100 * (out["cpu_us_per_req"] / base_cpu - 1)
        yield out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, nargs="+")
    parser.add_argument("--device", required=True, help="one io.stat major:minor layer")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = [row for path in args.inputs for row in rows(path, args.device)]
    if not data:
        parser.error("no completed results")
    with args.output.open("x", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for row in data for k in row)))
        writer.writeheader()
        writer.writerows(data)
    for row in data:
        print(f"{row['source']} {row['mode']}: {row['req_s']:.1f} req/s, "
              f"CPU {row['cpu_us_per_req']:.3f} us/req, "
              f"read {row['rbytes']} B, delta {row.get('throughput_vs_baseline_pct', 0):+.2f}%")
