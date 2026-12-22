#!/usr/bin/env python3
"""Validate and analyze three independent uninstrumented w2c2 pairs per trace."""
from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
from collections import defaultdict
from pathlib import Path

TRACES = ("hm_0", "prxy_0", "mds_1")
PAIRS = (1, 2, 3)
KERNEL_ALERT = re.compile(
    r"WARNING:|BUG:|hung task|blocked for more than|soft lockup|Out of memory|oom-kill", re.I)
RECLAIM_COUNTERS = (
    "calls", "requested_pages", "returned_folios", "returned_pages", "submitted_folios",
    "submitted_pages", "reclaimed_pages", "fallback_calls", "fallback_scan_pages",
    "zero_return_calls", "short_return_calls", "deferred_clean_pages", "deferred_marked_pages",
    "deferred_still_dirty_pages", "deferred_revisit_still_dirty_pages", "keep_dirty_pages",
    "keep_redirtied_pages", "keep_writeback_pages", "keep_pageout_pages", "node_alloc_fail_folios",
)
RELATIVE_METRICS = (
    "throughput_op_s", "elapsed_s", "cpu_us_op", "user_us_op", "system_us_op",
    "cpu_s_per_wall_s", "user_cpu_s_per_wall_s", "system_cpu_s_per_wall_s",
    "input_receive_s", "input_receive_us_op", "input_receive_fraction",
    "feeder_cpu_s", "feeder_cpu_s_per_wall_s", "refault_op", "pgfault_op", "pgmajfault_op",
    "rbytes_op", "wbytes_op", "rios_op", "wios_op", "pgscan_op", "pgscan_direct_op",
    "pgscan_kswapd_op", "pgsteal_op", "pgsteal_direct_op", "pgsteal_kswapd_op",
    *(f"cache_ext_{name}_op" for name in RECLAIM_COUNTERS),
)
ABSOLUTE_METRICS = ("memory_psi_some_pct", "memory_psi_full_pct")
METRICS = RELATIVE_METRICS + ABSOLUTE_METRICS
REPORT_METRICS = (
    "throughput_op_s", "cpu_us_op", "user_us_op", "system_us_op", "cpu_s_per_wall_s",
    "input_receive_s", "feeder_cpu_s", "memory_psi_some_pct", "memory_psi_full_pct",
    "rbytes_op", "wbytes_op", "refault_op", "pgscan_op", "pgsteal_op",
    "cache_ext_reclaimed_pages_op", "cache_ext_fallback_scan_pages_op",
)


def ratio(value, count, scale=1.0):
    return value / count * scale if value is not None and count else None


def change(new, old):
    if new is None or old is None:
        return None
    if old == 0:
        return 0.0 if new == 0 else None
    return (new / old - 1.0) * 100.0


def read_text(path):
    return path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""


def read_env(path):
    return dict(line.split("=", 1) for line in read_text(path).splitlines() if "=" in line)


def write_csv(path, rows):
    if not rows:
        return
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exp", type=Path,
                        default=Path("/root/cache_ext/results/analysis/budget_mode_20261107T112718Z"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", args.run_id):
        parser.error("invalid run id")
    exp = args.exp.resolve()
    label = f"stage1_w2c2_{args.run_id}"
    arms_root = exp / "arms/blocks" / label
    meta_root = exp / "meta/blocks" / label
    seed_root = exp / "meta/seed_blocks" / label
    output = (args.output or exp / "analysis" / label).resolve()
    output.mkdir(parents=True, exist_ok=False)

    errors = []
    warnings = []
    arm_rows = []
    identities = defaultdict(set)
    boot_ids = set()
    kernel_build_ids = set()

    def check(condition, message):
        if not condition:
            errors.append(message)

    def metrics_for(entry, run_record, location):
        c, r = entry["config"], entry["results"]
        rw = r["resource_window"]
        ops = r["operations"]
        elapsed = r["elapsed_seconds"]
        cpu = rw["cpu_stat"]["delta"]
        mem = rw["memory_stat_delta"]
        io = rw["io_stat"]["253:1"]["delta"]
        psi = rw["memory_psi"]
        reclaim = rw["cache_ext_reclaim_stat"]["delta"]
        feeder = r["trace_input"]["statistics"]
        runtime = run_record["configuration"]
        feeder_cpu = feeder["user_cpu_seconds"] + feeder["system_cpu_seconds"]
        result = {
            "operations": ops, "requests": r["requests"], "read_requests": r["read_requests"],
            "write_requests": r["write_requests"], "bytes_read": r["bytes_read"],
            "bytes_written": r["bytes_written"], "throughput_op_s": r["request_rate"],
            "elapsed_s": elapsed, "resource_elapsed_s": rw["elapsed_s"],
            "cpu_us_op": ratio(cpu["usage_usec"], ops),
            "user_us_op": ratio(cpu["user_usec"], ops),
            "system_us_op": ratio(cpu["system_usec"], ops),
            "cpu_s_per_wall_s": ratio(cpu["usage_usec"], 1e6 * rw["elapsed_s"]),
            "user_cpu_s_per_wall_s": ratio(cpu["user_usec"], 1e6 * rw["elapsed_s"]),
            "system_cpu_s_per_wall_s": ratio(cpu["system_usec"], 1e6 * rw["elapsed_s"]),
            "input_receive_s": r["input_receive_seconds"],
            "input_receive_us_op": ratio(r["input_receive_seconds"] * 1e6, ops),
            "input_receive_fraction": ratio(r["input_receive_seconds"], elapsed),
            "feeder_cpu_s": feeder_cpu,
            "feeder_user_cpu_s": feeder["user_cpu_seconds"],
            "feeder_system_cpu_s": feeder["system_cpu_seconds"],
            "feeder_elapsed_s": feeder["elapsed_seconds"],
            "feeder_cpu_s_per_wall_s": ratio(feeder_cpu, feeder["elapsed_seconds"]),
            "refault_op": ratio(mem["workingset_refault_file"], ops),
            "pgfault_op": ratio(mem["pgfault"], ops),
            "pgmajfault_op": ratio(mem["pgmajfault"], ops),
            "rbytes_op": ratio(io["rbytes"], ops), "wbytes_op": ratio(io["wbytes"], ops),
            "rios_op": ratio(io["rios"], ops), "wios_op": ratio(io["wios"], ops),
            "pgscan_op": ratio(mem["pgscan"], ops),
            "pgscan_direct_op": ratio(mem["pgscan_direct"], ops),
            "pgscan_kswapd_op": ratio(mem["pgscan_kswapd"], ops),
            "pgsteal_op": ratio(mem["pgsteal"], ops),
            "pgsteal_direct_op": ratio(mem["pgsteal_direct"], ops),
            "pgsteal_kswapd_op": ratio(mem["pgsteal_kswapd"], ops),
            "memory_psi_some_pct": psi["some"]["stall_fraction"] * 100,
            "memory_psi_full_pct": psi["full"]["stall_fraction"] * 100,
            "native_sha256": c["native_sha256"], "implementation_sha256": c["implementation_sha256"],
            "policy_sha256": c.get("policy_sha256"), "binary_trace_key": c["binary_trace_key"],
            "binary_sha256": r["trace_input"]["binary_cache"]["sha256"],
            "cgroup_size": c["cgroup_size"], "cpu_ids": ",".join(map(str, c["cpu_ids"])),
            "input_cpu_ids": ",".join(map(str, c["input_cpu_ids"])),
            "max_outstanding_requests": runtime["max_outstanding_requests"],
            "native_dispatch": runtime["native_dispatch"], "result_path": location,
        }
        for name in RECLAIM_COUNTERS:
            value = reclaim.get(name, 0)
            result[f"cache_ext_{name}"] = value
            result[f"cache_ext_{name}_op"] = ratio(value, ops)
        return result

    for trace in TRACES:
        for pair in PAIRS:
            block = f"{trace}_s3fifo/pair{pair}"
            order = "baseline-policy" if pair % 2 else "policy-baseline"
            pair_entries = {}
            seed_meta = seed_root / block
            check((seed_meta / "completed.txt").is_file(), f"{block}: seed block incomplete")
            reference = read_text(seed_meta / "seed_identity.reference.txt")
            check(bool(reference) and reference == read_text(seed_meta / "seed_identity.final.txt"),
                  f"{block}: seed identity/final mismatch")
            check(bool(read_text(seed_meta / "seed.check.log")), f"{block}: missing full seed hash evidence")
            for arm_name in ("baseline", "s3fifo"):
                location = f"{block}/{arm_name}"
                result_dir = arms_root / block / arm_name
                meta = meta_root / block / arm_name
                result_path = result_dir / "results.json"
                if not result_path.is_file():
                    check(False, f"{location}: missing results.json")
                    continue
                env = read_env(meta / "arm.env")
                check(env.get("MODE") == "0" and read_text(meta / "mode.before.txt") == "0"
                      and read_text(meta / "mode.after.txt") == "0", f"{location}: budget mode is not 0")
                check(env.get("DATASET") == "msr" and env.get("TRACE") == trace
                      and env.get("POLICY") == "s3fifo", f"{location}: trace/policy mismatch")
                check(env.get("CPU") == "2" and env.get("WORKERS") == "2"
                      and env.get("REPLAY_DISPATCH") == "async" and env.get("REPLAY_BATCH_SIZE") == "32"
                      and env.get("PERF_MODE") == "none" and env.get("FILL_BACKING") == "false",
                      f"{location}: requested run configuration mismatch")
                expected_skip = "true" if arm_name == "baseline" else "false"
                expected_with_baseline = "true" if arm_name == "baseline" else "false"
                check(env.get("SKIP_POLICY") == expected_skip
                      and env.get("WITH_BASELINE") == expected_with_baseline,
                      f"{location}: stage selection metadata mismatch")
                check(read_text(meta / "exit_status.txt") == "0", f"{location}: nonzero/missing exit status")
                check(not any((meta / marker).exists() for marker in
                              ("FAILED", "ALERT_kernel.log", "INVALID_mode_changed")),
                      f"{location}: failure marker present")
                alert = KERNEL_ALERT.search(read_text(meta / "dmesg.added.log"))
                check(alert is None, f"{location}: kernel alert {alert.group(0) if alert else ''}")
                boot = read_text(meta / "before/boot_id.txt")
                kernel = read_text(meta / "before/kernel_build_id.txt")
                check(bool(boot) and bool(kernel), f"{location}: missing kernel/boot identity")
                boot_ids.add(boot)
                kernel_build_ids.add(kernel)
                phases = ("after",) if env.get("SEED_MODE") == "create" else ("before", "after")
                for phase in phases:
                    check("identity_and_readonly=OK" in read_text(meta / f"seed_identity.{phase}.check.log"),
                          f"{location}: missing {phase} seed identity check")
                try:
                    entries = json.loads(result_path.read_text())
                    identity = json.loads((meta / "identity.json").read_text())
                except Exception as exc:
                    check(False, f"{location}: cannot read results/identity: {exc}")
                    continue
                expected_stages = ["baseline"] if arm_name == "baseline" else ["loader"]
                actual_stages = [entry.get("config", {}).get("policy_mode") for entry in entries]
                check(actual_stages == expected_stages,
                      f"{location}: stages {actual_stages}, expected {expected_stages}")
                check(len(identity) == len(entries), f"{location}: identity/result length mismatch")
                for index, entry in enumerate(entries):
                    stage_location = f"{location}/{entry['config'].get('policy_mode')}"
                    try:
                        c, r = entry["config"], entry["results"]
                        stage = "baseline" if c["policy_mode"] == "baseline" else "s3fifo"
                        artifact = Path(r["artifacts"])
                        run_record = json.loads((artifact / "run.json").read_text())
                        runtime = run_record["configuration"]
                        check(run_record["status"] == "success" and run_record["config"] == c,
                              f"{stage_location}: unsuccessful/mismatched run record")
                        check(c["cpus"] == 2 and c["workers"] == 2 and len(c["cpu_ids"]) == 2,
                              f"{stage_location}: not w2c2")
                        check(c["replay_backend"] == "native" and c["replay_dispatch"] == "async"
                              and c["replay_batch_size"] == 32 and not c["realtime"],
                              f"{stage_location}: dispatch request mismatch")
                        check(runtime["native_dispatch"] == "async"
                              and runtime["max_outstanding_requests"] == 64
                              and r["max_outstanding_requests"] == 64
                              and r["effective_replay_batch_size"] == 32
                              and r["replay_dispatch"] == "bounded-async-v2"
                              and r["request_ordering"] == "page-write-dependencies",
                              f"{stage_location}: actual async/outstanding is not 64")
                        check(c["perf_mode"] == "none" and not c["feeder_diagnostics"],
                              f"{stage_location}: instrumentation/feeder diagnostics enabled")
                        check(runtime.get("mglru_enabled") == "0x0000", f"{stage_location}: MGLRU enabled")
                        check(not c["fill_backing"] and c.get("backing_fill_scheme") is None,
                              f"{stage_location}: backing was filled")
                        check(c["max_events"] == 0 and c["scan_max_events"] == 0,
                              f"{stage_location}: not full trace")
                        check(c["policy_loader"] is None if stage == "baseline"
                              else str(c["policy_loader"]).endswith("/cache_ext_s3fifo.out"),
                              f"{stage_location}: wrong loader")
                        if stage == "s3fifo":
                            policy_hash = read_text(meta / "policy.sha256").split()[0]
                            check(c.get("policy_sha256") == policy_hash,
                                  f"{stage_location}: policy hash mismatch")
                        if index < len(identity):
                            saved = identity[index]
                            for key in ("policy_mode", "native_sha256", "implementation_sha256",
                                        "cgroup_size", "workers", "perf_mode", "native_dispatch",
                                        "max_outstanding_requests"):
                                expected_value = (runtime.get(key) if key in ("native_dispatch", "max_outstanding_requests")
                                                  else c.get(key))
                                check(saved.get(key) == expected_value,
                                      f"{stage_location}: identity {key} mismatch")
                        check(r["requests"] == r["read_requests"] + r["write_requests"]
                              and r["operations"] == r["requests"], f"{stage_location}: operation mismatch")
                        rw = r["resource_window"]
                        check(not rw.get("errors"), f"{stage_location}: resource errors {rw.get('errors')}")
                        check("253:1" in rw["io_stat"], f"{stage_location}: target io_stat missing")
                        events = rw["memory_events"]["delta"]
                        for key in ("oom", "oom_kill", "oom_group_kill"):
                            check(events.get(key, 0) == 0, f"{stage_location}: {key} nonzero")
                        reclaim = rw["cache_ext_reclaim_stat"]["delta"]
                        if stage == "baseline":
                            check(reclaim.get("calls", 0) == 0 and reclaim.get("fallback_calls", 0) == 0,
                                  f"{stage_location}: entered cache_ext/fallback")
                        else:
                            check(reclaim.get("calls", 0) > 0, f"{stage_location}: policy was not exercised")
                        trace_input = r["trace_input"]
                        check(trace_input["binary_cache"]["reused"] is True,
                              f"{stage_location}: binary cache not reused")
                        feeder = trace_input["statistics"]
                        check(feeder["status"] == "success" and feeder["records"] == r["requests"]
                              and feeder["source_requests"] == r["requests"],
                              f"{stage_location}: feeder counts/status mismatch")
                        check(c["cgroup_name"] not in feeder.get("cgroup", ""),
                              f"{stage_location}: feeder joined test cgroup")
                        row = {"trace": trace, "pair": pair, "order": order, "arm": arm_name,
                               "stage": stage, "mode": 0, "kernel": runtime.get("kernel"),
                               "boot_id": boot, "kernel_build_id": kernel}
                        row.update(metrics_for(entry, run_record, str(result_path)))
                        pair_entries.setdefault(stage, []).append(row)
                        identities[(trace, "native")].add(c["native_sha256"])
                        identities[(trace, "implementation")].add(c["implementation_sha256"])
                        identities[(trace, "binary")].add(trace_input["binary_cache"]["sha256"])
                        if stage == "s3fifo":
                            identities[(trace, "policy")].add(c["policy_sha256"])
                    except Exception as exc:
                        check(False, f"{stage_location}: invalid result content: {exc}")
            check(set(pair_entries) == {"baseline", "s3fifo"}
                  and all(len(values) == 1 for values in pair_entries.values()),
                  f"{block}: incomplete baseline/S3FIFO pair")
            if set(pair_entries) == {"baseline", "s3fifo"} and all(len(v) == 1 for v in pair_entries.values()):
                base, policy = pair_entries["baseline"][0], pair_entries["s3fifo"][0]
                for key in ("operations", "requests", "read_requests", "write_requests", "bytes_read",
                            "bytes_written", "cgroup_size", "cpu_ids", "input_cpu_ids", "native_sha256",
                            "implementation_sha256", "binary_trace_key", "binary_sha256"):
                    check(base[key] == policy[key], f"{block}: paired identity/workload mismatch: {key}")
                arm_rows.extend((base, policy))

    for trace in TRACES:
        for kind in ("native", "implementation", "binary", "policy"):
            check(len(identities[(trace, kind)]) == 1, f"{trace}: multiple/missing {kind} identities")
    check(len(boot_ids) == 1, f"boot id changed during run: {sorted(boot_ids)}")
    check(len(kernel_build_ids) == 1, f"kernel build changed during run: {sorted(kernel_build_ids)}")

    by_trace_stage = defaultdict(list)
    for row in arm_rows:
        by_trace_stage[(row["trace"], row["stage"])].append(row)
    pair_rows = []
    for trace in TRACES:
        baselines = {row["pair"]: row for row in by_trace_stage[(trace, "baseline")]}
        policies = {row["pair"]: row for row in by_trace_stage[(trace, "s3fifo")]}
        for pair in PAIRS:
            if pair not in baselines or pair not in policies:
                continue
            base, policy = baselines[pair], policies[pair]
            for metric in METRICS:
                old, new = base.get(metric), policy.get(metric)
                if old is None or new is None:
                    continue
                pair_rows.append({"trace": trace, "pair": pair, "order": base["order"], "metric": metric,
                                  "unit": "percentage_point" if metric in ABSOLUTE_METRICS else "relative",
                                  "baseline": old, "s3fifo": new, "delta_abs": new - old,
                                  "delta_pct": change(new, old) if metric in RELATIVE_METRICS else None})

    summary_rows = []
    variability_rows = []
    for trace in TRACES:
        for metric in METRICS:
            selected = [row for row in pair_rows if row["trace"] == trace and row["metric"] == metric]
            if len(selected) != 3:
                continue
            bases = [row["baseline"] for row in selected]
            policies = [row["s3fifo"] for row in selected]
            deltas = [row["delta_abs"] for row in selected]
            # A zero baseline has no meaningful percent change (notably cache_ext counters).
            # Preserve those effects as absolute per-operation differences instead of dropping them.
            relative = metric in RELATIVE_METRICS and all(value != 0 for value in bases)
            is_psi = metric in ABSOLUTE_METRICS
            paired_changes = [row["delta_pct"] for row in selected] if relative else deltas
            if any(value is None for value in paired_changes):
                continue
            base_mean, policy_mean = statistics.mean(bases), statistics.mean(policies)
            base_cv = statistics.stdev(bases) / base_mean * 100 if base_mean else None
            policy_cv = statistics.stdev(policies) / policy_mean * 100 if policy_mean else None
            base_range = (max(bases) - min(bases)) / base_mean * 100 if relative and base_mean else max(bases) - min(bases)
            policy_range = ((max(policies) - min(policies)) / policy_mean * 100
                            if relative and policy_mean else max(policies) - min(policies))
            noise = (max(value for value in (base_cv, policy_cv) if value is not None)
                     if relative else max(base_range, policy_range))
            effect = statistics.mean(paired_changes)
            same_direction = all(x > 0 for x in paired_changes) or all(x < 0 for x in paired_changes)
            unit = "relative" if relative else "percentage_point" if is_psi else "absolute_per_operation"
            range_suffix = "pct" if relative else "pp" if is_psi else "abs"
            variability_unit = "max_arm_cv_pct" if relative else "max_arm_range_pp" if is_psi else "max_arm_range_abs"
            summary_rows.append({
                "trace": trace, "metric": metric, "unit": unit,
                "baseline_mean": base_mean, "s3fifo_mean": policy_mean,
                "mean_delta_abs": statistics.mean(deltas), "mean_pair_effect": effect,
                "mean_paired_delta_pct": effect if relative else None,
                "mean_paired_delta_pp": effect if is_psi else None,
                "mean_paired_delta_absolute": effect if not relative and not is_psi else None,
                "pair_effects": ";".join(f"{x:.9g}" for x in paired_changes),
                "min_pair_effect": min(paired_changes), "max_pair_effect": max(paired_changes),
                "all_pairs_same_nonzero_direction": same_direction,
                "baseline_cv_pct": base_cv, "s3fifo_cv_pct": policy_cv,
                f"baseline_range_{range_suffix}": base_range,
                f"s3fifo_range_{range_suffix}": policy_range,
                "variability_floor": noise, "variability_unit": variability_unit,
                "effect_exceeds_variability_screen": same_direction and abs(effect) > noise,
                "interpretation_limit": "3 pairs; descriptive variability screen, not a significance test",
            })
            for stage, values in (("baseline", bases), ("s3fifo", policies)):
                mean = statistics.mean(values)
                variability_rows.append({"trace": trace, "stage": stage, "metric": metric, "n": len(values),
                                         "values": ";".join(f"{x:.9g}" for x in values), "mean": mean,
                                         "sample_sd": statistics.stdev(values),
                                         "cv_pct": statistics.stdev(values) / mean * 100 if mean else None,
                                         "min": min(values), "max": max(values),
                                         "range": max(values) - min(values)})

    write_csv(output / "arms.csv", arm_rows)
    write_csv(output / "paired_metrics.csv", pair_rows)
    write_csv(output / "summary.csv", summary_rows)
    write_csv(output / "run_variability.csv", variability_rows)
    validation = {"run_id": args.run_id, "validation_passed": not errors, "errors": errors,
                  "warnings": warnings, "expected_traces": list(TRACES), "pairs_per_trace": 3,
                  "arm_result_rows": len(arm_rows), "boot_ids": sorted(boot_ids),
                  "kernel_build_ids": sorted(kernel_build_ids),
                  "identities": {f"{key[0]}/{key[1]}": sorted(value) for key, value in identities.items()},
                  "scope_notes": [
                      "All arms use budget mode 0, two CPUs/two workers, native async and outstanding 64.",
                      "No perf record, eBPF diagnostic wrapper or feeder diagnostics is enabled.",
                      "memory_psi is cgroup memory pressure; CPU/op is test-cgroup CPU and excludes feeder CPU.",
                      "input_receive_seconds is receive/copy wall time, not pure off-CPU wait.",
                      "io_stat is cgroup device 253:1; no host-wide writeback attribution is inferred.",
                      "Three pairs are descriptive; no statistical significance is claimed.",
                  ]}
    (output / "validation.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2) + "\n")

    report = ["# 阶段一：w2c2 无插桩独立配对", "",
              f"- 运行：`{label}`", f"- 正确性与身份校验：**{'通过' if not errors else '未通过'}**",
              "- 配置：mode0；2 CPU／2 workers；native async；总 outstanding=64；未填充 backing。",
              "- 顺序：baseline→S3FIFO、S3FIFO→baseline、baseline→S3FIFO。",
              "- 三次结果仅作波动筛查，不声称统计显著。输入接收时间不是纯 off-CPU 等待。", ""]
    if errors:
        report += ["## 校验错误", "", *(f"- {error}" for error in errors), ""]
    for trace in TRACES:
        report += [f"## {trace}", "", "| 指标 | baseline 均值 | S3FIFO 均值 | 配对变化 | 波动下限 | 同向且超过波动 |",
                   "|---|---:|---:|---:|---:|---|"]
        selected = [row for row in summary_rows if row["trace"] == trace and row["metric"] in REPORT_METRICS]
        for row in selected:
            if row["unit"] == "percentage_point":
                effect = f"{row['mean_paired_delta_pp']:+.4g} pp"
            elif row["unit"] == "relative":
                effect = f"{row['mean_paired_delta_pct']:+.3f}%"
            else:
                effect = f"{row['mean_paired_delta_absolute']:+.4g} /op"
            report.append(f"| {row['metric']} | {row['baseline_mean']:.6g} | {row['s3fifo_mean']:.6g} | "
                          f"{effect} | {row['variability_floor']:.4g} {row['variability_unit']} | "
                          f"{'是' if row['effect_exceeds_variability_screen'] else '否'} |")
        report.append("")
    (output / "report.md").write_text("\n".join(report), encoding="utf-8")
    print(json.dumps({"output": str(output), "validation_passed": not errors,
                      "arms": len(arm_rows), "summary_rows": len(summary_rows),
                      "errors": errors}, ensure_ascii=False, indent=2))
    if errors:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
