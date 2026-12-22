#!/usr/bin/env python3
"""Validate and decode completed replay-io diagnostic ABBA blocks after execution."""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import re
import subprocess

from filemap_spin_validate import (filemap_contention_metrics, filemap_metrics,
                                   validate_filemap_contention, validate_filemap_spin)

ARMS = ("ba", "pa", "pb", "bb")
SCHEDULER_PREFIXES = (
    "__traceiter_sched_switch", "__schedule", "schedule", "schedule_tail",
)


def write_csv(path, rows, fields):
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def meaningful_frame(stack):
    for frame in stack:
        symbol = frame.split("+", 1)[0]
        if not any(symbol.startswith(prefix) for prefix in SCHEDULER_PREFIXES):
            return frame
    return stack[-1] if stack else "unknown"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--blocks-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--arms", default=",".join(ARMS),
                        help="comma-separated arm labels, for one integration arm or a full ABBA set")
    parser.add_argument("--require-thread-coverage", action="store_true",
                        help="require /proc-observed replay TIDs and perf sample TIDs to match exactly")
    args = parser.parse_args()
    arms = tuple(args.arms.split(","))
    if (not arms or len(set(arms)) != len(arms)
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", arm) for arm in arms)):
        parser.error("--arms must contain unique labels matching [A-Za-z0-9][A-Za-z0-9_-]*")
    root, output = args.blocks_root.resolve(), args.output.resolve()
    if output.exists():
        parser.error("output exists; choose a new analysis directory")
    blocks = sorted(path for path in root.iterdir() if path.is_dir())
    if not blocks:
        parser.error(f"no blocks under {root}")
    output.mkdir(parents=True)
    arm_rows, thread_rows, offcpu_rows, block_rows = [], [], [], []
    filemap_rows, contention_rows = [], []
    manifest = {"schema": "replay-io-analysis-v3", "source": str(root), "blocks": {}, "errors": []}

    for block in blocks:
        block_manifest = {}
        manifest["blocks"][block.name] = block_manifest
        for arm in arms:
            result_path = block / arm / "results.json"
            entries = json.loads(result_path.read_text())
            if len(entries) != 1:
                raise ValueError(f"{block.name}/{arm}: expected exactly one baseline or policy stage")
            entry = entries[0]
            config, result = entry["config"], entry["results"]
            policy_mode = config.get("policy_mode")
            if policy_mode not in ("baseline", "loader"):
                raise ValueError(f"{block.name}/{arm}: unsupported policy mode {policy_mode}")
            stage = ("baseline" if policy_mode == "baseline" else
                     Path(config.get("policy_loader", "policy")).name.removeprefix("cache_ext_").removesuffix(".out"))
            artifact = Path(result["artifacts"])
            perf = json.loads((artifact / "perf.json").read_text())
            diag = json.loads((artifact / "io_diag.json").read_text())
            filemap = json.loads((artifact / "filemap_spin_diag.json").read_text())
            if (config.get("perf_mode") != "record"
                    or perf.get("diagnostic") != "oncpu-offcpu-block-filemap-v2"
                    or diag.get("schema") != "replay-io-diag-v2"
                    or diag.get("filemap_spin_schema") != "filemap-spin-diag-v1"):
                raise ValueError(f"{block.name}/{arm}: wrong diagnostic identity")
            if perf.get("status") != "complete" or perf.get("errors"):
                raise ValueError(f"{block.name}/{arm}: incomplete monitor: {perf.get('errors')}")
            if diag["target_tgid"] != perf["target_pid"] or filemap.get("target_tgid") != perf["target_pid"]:
                raise ValueError(f"{block.name}/{arm}: target PID mismatch")
            filemap_errors = [*validate_filemap_spin(filemap),
                              *validate_filemap_contention(filemap)]
            if filemap_errors:
                raise ValueError(f"{block.name}/{arm}: invalid filemap spin/contention capture: {filemap_errors}")
            if any(diag["drops"].values()):
                raise ValueError(f"{block.name}/{arm}: incomplete stack/map capture: {diag['drops']}")
            if diag.get("latency_definition") != "submit_bio to bio_endio at selected logical block device":
                raise ValueError(f"{block.name}/{arm}: missing or changed block-latency definition")
            helpers = [item for item in perf.get("monitors", []) if item.get("kind") == "replay_io_diag"]
            perf_monitors = [item for item in perf.get("monitors", []) if item.get("kind") == "record"]
            if len(helpers) != 1 or len(perf_monitors) != 1:
                raise ValueError(f"{block.name}/{arm}: expected one helper and one perf-record monitor")
            helper_command = helpers[0].get("command", [])
            try:
                helper_target = int(helper_command[helper_command.index("--pid") + 1])
                helper_output = Path(helper_command[helper_command.index("--output") + 1]).resolve()
            except (ValueError, IndexError) as error:
                raise ValueError(f"{block.name}/{arm}: malformed helper command") from error
            if helper_target != perf["target_pid"] or helper_output != artifact.resolve():
                raise ValueError(f"{block.name}/{arm}: helper target/output mismatch")
            perf_command = perf_monitors[0].get("command", [])
            if config.get("perf_frequency") != 49 or "dwarf,8192" not in perf_command:
                raise ValueError(f"{block.name}/{arm}: unexpected perf frequency/call-graph configuration")
            enabled = perf.get("diagnostic_window", {}).get("enabled", {})
            window = diag["window"]
            released = perf.get("replay_released_monotonic_ns")
            if enabled.get("monotonic_ns") != window["enabled_monotonic_ns"]:
                raise ValueError(f"{block.name}/{arm}: helper/perf enable timestamps differ")
            if released is None or not window["enabled_monotonic_ns"] <= released <= window["disabled_monotonic_ns"]:
                raise ValueError(f"{block.name}/{arm}: replay release lies outside diagnostic window")
            if window["duration_s"] < result["elapsed_seconds"]:
                raise ValueError(f"{block.name}/{arm}: diagnostic window is shorter than replay")
            binary = config.get("perf_binary", "perf")
            with (artifact / "perf-script.txt").open("x") as raw, \
                 (artifact / "perf-script.stderr").open("x") as error:
                subprocess.run([binary, "script", "-i", str(artifact / "perf.data"),
                                "-F", "comm,pid,tid,time,event,period,ip,sym,dso"],
                               stdout=raw, stderr=error, check=True)
            marker = re.compile(r"\s" + re.escape(config.get("perf_event", "cycles")) + r":")
            # perf script prints PID/TID as "pid/tid" on this host; accept the
            # whitespace-separated form too so synthetic and other perf builds remain readable.
            header = re.compile(r"^\s*(?P<comm>.*?)\s+(?P<pid>\d+)(?:\s+|/)(?P<tid>\d+)\s+"
                                r"(?P<time>\d+\.\d+):\s+")
            sample_tids, sample_pids = Counter(), Counter()
            with (artifact / "perf-script.txt").open() as raw:
                for line in raw:
                    if line.lstrip().startswith("#") or not marker.search(line):
                        continue
                    match = header.match(line)
                    if not match:
                        raise ValueError(f"{block.name}/{arm}: malformed perf sample header: {line.rstrip()}")
                    sample_pids[int(match.group("pid"))] += 1
                    sample_tids[int(match.group("tid"))] += 1
            samples = sum(sample_tids.values())
            if not samples:
                raise ValueError(f"{block.name}/{arm}: no on-CPU samples")
            unexpected_pids = sorted(set(sample_pids) - {perf["target_pid"]})
            if unexpected_pids:
                raise ValueError(f"{block.name}/{arm}: perf samples outside target TGID: {unexpected_pids}")
            observed_threads = perf.get("replay_threads", [])
            observed_tids = {int(item["tid"]) for item in observed_threads}
            sampled_tids = set(sample_tids)
            missing_tids = sorted(observed_tids - sampled_tids)
            unexpected_tids = sorted(sampled_tids - observed_tids) if observed_tids else []
            coverage = bool(observed_tids) and not missing_tids and not unexpected_tids
            if args.require_thread_coverage:
                if not observed_tids:
                    raise ValueError(f"{block.name}/{arm}: no /proc-observed replay thread inventory")
                if missing_tids or unexpected_tids:
                    raise ValueError(f"{block.name}/{arm}: perf/replay TID coverage mismatch; "
                                     f"missing={missing_tids} unexpected={unexpected_tids}")
            for name, options in (("perf-self.txt", ["--no-children"]),
                                  ("perf-callgraph.txt", ["--children", "--call-graph", "graph,0.5,caller"])):
                with (artifact / name).open("x") as report, (artifact / (name + ".stderr")).open("x") as error:
                    subprocess.run([binary, "report", "--stdio", "--percent-limit", "0.2",
                                    "-i", str(artifact / "perf.data"), *options],
                                   stdout=report, stderr=error, check=True)
            offcpu_total = sum(row["total_ns"] for row in diag["offcpu"])
            offcpu_count = sum(row["count"] for row in diag["offcpu"])
            mode = 0 if arm.startswith("m0") else 1 if arm.startswith("m1") else None
            metrics = filemap_metrics(filemap, result["operations"])
            aggregate = next(item for item in metrics if item["readahead"] == "all")
            row = {
                "block": block.name, "arm": arm, "stage": stage, "mode": mode,
                "trace": config.get("traces", [{}])[0].get("name", block.name.split("_s3fifo")[0]),
                "operations": result["operations"], "elapsed_s": result["elapsed_seconds"],
                "throughput": result.get("request_rate", result.get("throughput")),
                "cpu_us_op": result["resource_window"]["cpu_stat"]["delta"]["usage_usec"] / result["operations"],
                "diag_window_s": diag["window"]["duration_s"],
                "enable_to_release_ms": (released - window["enabled_monotonic_ns"]) / 1e6,
                "window_minus_elapsed_ms": (window["duration_s"] - result["elapsed_seconds"]) * 1000,
                "offcpu_intervals": offcpu_count, "offcpu_total_s": offcpu_total / 1e9,
                "offcpu_stack_drops": diag["drops"].get("offcpu_stack", 0),
                "offcpu_pending_starts": diag["offcpu_pending_starts"],
                "io_inflight_at_stop": diag["io_inflight_at_stop"],
                "oncpu_samples": samples,
                "oncpu_samples_per_million_op": samples * 1e6 / result["operations"],
                "observed_replay_tids": ";".join(map(str, sorted(observed_tids))),
                "sampled_replay_tids": ";".join(map(str, sorted(sampled_tids))),
                "missing_perf_tids": ";".join(map(str, missing_tids)),
                "unexpected_perf_tids": ";".join(map(str, unexpected_tids)),
                "thread_coverage_passed": coverage,
                "filemap_entries_per_op": aggregate["entries_per_op"],
                "filemap_completed_per_op": aggregate["completed_per_op"],
                "filemap_total_cycles_per_op": aggregate["total_cycles_per_op"],
                "filemap_cycles_per_valid_entry": aggregate["cycles_per_valid_entry"],
                "filemap_ns_per_completed_entry": aggregate["ns_per_completed_entry"],
                "filemap_valid_cycle_samples": aggregate["valid_cycle_samples"],
                "filemap_excluded_cycle_samples": aggregate["excluded_cycle_samples"],
                "filemap_cycle_sample_coverage": aggregate["cycle_sample_coverage"],
                "filemap_pending_start_records": filemap["pending_start_records"],
                "filemap_add_pending": filemap["add_pending_from_counters"],
                "filemap_ra_pending": filemap["ra_pending_from_counters"],
                "filemap_invariants_passed": True,
                "filemap_contention_groups": len(filemap["contention"]["groups"]),
                "filemap_contention_invariants_passed": True,
                "artifact": str(artifact),
            }
            arm_rows.append(row)
            block_manifest[arm] = row
            for metric in metrics:
                filemap_rows.append({
                    "block": block.name, "arm": arm, "stage": stage, "mode": mode,
                    "operations": result["operations"], **metric,
                })
            for metric in filemap_contention_metrics(filemap, result["operations"]):
                contention_rows.append({
                    "block": block.name, "arm": arm, "stage": stage, "mode": mode,
                    "operations": result["operations"],
                    "lock_address_scope": "within-arm-only",
                    **metric,
                })
            observed_by_tid = {int(item["tid"]): item for item in observed_threads}
            for tid in sorted(observed_tids | sampled_tids):
                observed = observed_by_tid.get(tid, {})
                thread_rows.append({
                    "block": block.name, "arm": arm, "stage": stage, "pid": perf["target_pid"], "tid": tid,
                    "comm": observed.get("comm"), "first_seen_monotonic_ns": observed.get("first_seen_monotonic_ns"),
                    "last_seen_monotonic_ns": observed.get("last_seen_monotonic_ns"),
                    "proc_observations": observed.get("observations", 0),
                    "oncpu_samples": sample_tids.get(tid, 0),
                    "oncpu_samples_per_million_op": sample_tids.get(tid, 0) * 1e6 / result["operations"],
                })
            for item in diag["offcpu"]:
                offcpu_rows.append({
                    "block": block.name, "arm": arm, "stage": stage, "mode": row["mode"],
                    "prev_state": item["prev_state"], "count": item["count"],
                    "total_s": item["total_ns"] / 1e9, "mean_us": item["mean_us"],
                    "p50_us": item["p50_us"], "p95_us": item["p95_us"], "p99_us": item["p99_us"],
                    "max_us": item["max_ns"] / 1000, "frame": meaningful_frame(item["kernel_stack"]),
                    "kernel_stack": ";".join(item["kernel_stack"]),
                })
            for item in diag["block_latency"]:
                block_rows.append({
                    "block": block.name, "arm": arm, "stage": stage, "mode": row["mode"],
                    "operation": item["operation"], "target_issuer": item["target_issuer"],
                    "issuer_comm": item["issuer_comm"], "count": item["count"],
                    "total_s": item["total_ns"] / 1e9, "mean_us": item["mean_us"],
                    "p50_us": item["p50_us"], "p95_us": item["p95_us"], "p99_us": item["p99_us"],
                    "max_us": item["max_ns"] / 1000,
                    "histogram_slots": ";".join(map(str, item["histogram_slots"])),
                })

    write_csv(output / "arms.csv", arm_rows, list(arm_rows[0]))
    write_csv(output / "oncpu_threads.csv", thread_rows, list(thread_rows[0]))
    write_csv(output / "offcpu.csv", offcpu_rows, list(offcpu_rows[0]))
    write_csv(output / "block_latency.csv", block_rows, list(block_rows[0]))
    write_csv(output / "filemap_spin.csv", filemap_rows, list(filemap_rows[0]))
    contention_rows.sort(key=lambda row: (row["block"], row["arm"], -row["total_cycles"],
                                         -row["total_ns"], row["lock_addr"], row["tid"],
                                         row["cpu"], row["readahead_kind"]))
    write_csv(output / "filemap_contention.csv", contention_rows, list(contention_rows[0]))
    offcpu_rows.sort(key=lambda row: (row["block"], row["arm"], -row["total_s"]))
    block_rows.sort(key=lambda row: (row["block"], row["arm"], row["operation"], -row["total_s"]))
    (output / "summary.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    validation = {
        "schema": "replay-io-analysis-validation-v3",
        "validation_passed": all(row["filemap_invariants_passed"]
                                 and row["filemap_contention_invariants_passed"]
                                 and (row["thread_coverage_passed"] if args.require_thread_coverage else True)
                                 for row in arm_rows),
        "thread_coverage_required": args.require_thread_coverage,
        "arms": len(arm_rows),
        "thread_rows": len(thread_rows),
        "contention_rows": len(contention_rows),
        "thread_coverage": {f"{row['block']}/{row['arm']}": row["thread_coverage_passed"] for row in arm_rows},
        "filemap_invariants": {f"{row['block']}/{row['arm']}": row["filemap_invariants_passed"] for row in arm_rows},
        "filemap_contention_invariants": {
            f"{row['block']}/{row['arm']}": row["filemap_contention_invariants_passed"] for row in arm_rows},
        "filemap_scope": filemap["scope"],
        "filemap_cycle_definition": filemap["cycle_definition"],
        "filemap_contention_scope": filemap["contention"]["waiter_definition"],
        "filemap_lock_address_scope": filemap["contention"]["lock_address_scope"],
        "scope": "Real perf/BPF lifecycle and coverage validation; not an uninstrumented performance comparison. "
                 "Contention groups describe waiters, not lock holders.",
    }
    (output / "validation.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2) + "\n")
    for block in blocks:
        print(f"\n## {block.name}")
        for arm in arms:
            row = next(item for item in arm_rows if item["block"] == block.name and item["arm"] == arm)
            print(f"{arm}: stage={row['stage']} elapsed={row['elapsed_s']:.3f}s cpu={row['cpu_us_op']:.3f}us/op "
                  f"offcpu={row['offcpu_total_s']:.3f}s samples={row['oncpu_samples']} "
                  f"tid_coverage={row['thread_coverage_passed']}")
            filemap_items = [item for item in filemap_rows
                             if item["block"] == block.name and item["arm"] == arm
                             and item["readahead"] != "all" and item["entries"]]
            for item in filemap_items:
                cycles = (f"{item['cycles_per_valid_entry']:.1f}"
                          if item["cycles_per_valid_entry"] is not None else "n/a")
                print(f"  filemap {item['readahead']} n={item['entries']} "
                      f"entries/op={item['entries_per_op']:.6f} "
                      f"cycles/op={item['total_cycles_per_op']:.1f} "
                      f"cycles/valid_entry={cycles} excluded={item['excluded_cycle_samples']}")
            contention_items = [item for item in contention_rows
                                if item["block"] == block.name and item["arm"] == arm]
            for item in contention_items[:3]:
                share = item["cycle_share_of_arm"]
                print(f"  contention lock={item['lock_addr']} tid={item['tid']} cpu={item['cpu']} "
                      f"ra={item['readahead']} n={item['completed']} "
                      f"cycles/op={item['total_cycles_per_op']:.1f} "
                      f"ns/op={item['total_ns_per_op']:.1f} "
                      f"cycle_share={share:.1%}" if share is not None else
                      f"  contention lock={item['lock_addr']} tid={item['tid']} cpu={item['cpu']} "
                      f"ra={item['readahead']} n={item['completed']} no-valid-cycles")
            stacks = [item for item in offcpu_rows if item["block"] == block.name and item["arm"] == arm][:5]
            for item in stacks:
                print(f"  offcpu {item['total_s']:.3f}s n={item['count']} state={item['prev_state']} {item['frame']}")
            ios = [item for item in block_rows if item["block"] == block.name and item["arm"] == arm]
            for item in ios[:6]:
                print(f"  {item['operation']} {item['issuer_comm']} target={item['target_issuer']} "
                      f"n={item['count']} mean={item['mean_us']:.1f}us p95={item['p95_us']:.1f}us")
    print(f"\nWrote {output}")


if __name__ == "__main__":
    main()
