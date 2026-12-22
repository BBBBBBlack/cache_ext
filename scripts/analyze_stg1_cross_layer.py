#!/usr/bin/env python3
"""Cross-layer attribution for one eight-arm stg_1 diagnostic sequence.

No kernel or workload data is modified. All effects are descriptive; this is
not an uninstrumented performance trial and not a repeated-variance estimate.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import re

ARMS = (
    "w1c1_b_s3fifo", "w1c1_s3fifo", "w1c1_fifo", "w1c1_b_fifo",
    "w2c2_b_fifo", "w2c2_fifo", "w2c2_s3fifo", "w2c2_b_s3fifo",
)
WIDTHS = {
    "w1c1": {"cpus": 1, "workers": 1, "dispatch": "async-single", "batch": 64},
    "w2c2": {"cpus": 2, "workers": 2, "dispatch": "async", "batch": 32},
}
EXPECTED_NATIVE = "15cc90973ba51627ae349deb48c02d1f4d56019612be6d1e05f0655d2e8a594f"
EXPECTED_KERNEL = "6.6.8-cache-ext-budgetmode1"
GENERIC_DIRTY_FIELDS = (
    "dirty", "writeback", "writeback_tmp", "file_dirty", "file_writeback",
    "file_writeback_tmp", "pgdirty", "pgwriteback",
)
HOST_VMSTAT_FIELDS = ("nr_dirty", "nr_writeback", "nr_writeback_temp", "nr_dirtied", "nr_written")
LAYERS = ("H1", "H2", "H3")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_env(path):
    return dict(line.split("=", 1) for line in Path(path).read_text().splitlines() if "=" in line)


def write_csv(path, rows, fields=None):
    require(rows, f"refusing to write empty CSV: {path}")
    fields = fields or list(dict.fromkeys(key for row in rows for key in row))
    with Path(path).open("x", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def ratio(value, denominator, scale=1.0):
    return None if value is None or not denominator else value * scale / denominator


def percent(new, old):
    return None if new is None or old is None or old == 0 else (new - old) / abs(old) * 100.0


def cell_policy(cell):
    return "s3fifo" if cell.endswith("_s3fifo") else "fifo"


def cell_width(cell):
    return cell.split("_", 1)[0]


def cell_baseline(cell):
    return "_b_" in cell


def cell_stage(cell):
    return "baseline" if cell_baseline(cell) else cell_policy(cell)


def raw_arm_values(cell, metrics):
    return metrics[cell]


def h_values(metric, metrics):
    """Return (from, to, component cells) for each differential observation."""
    if metric is None:
        return None
    bs1, bs2 = metrics["w1c1_b_s3fifo"].get(metric), metrics["w2c2_b_s3fifo"].get(metric)
    bf1, bf2 = metrics["w1c1_b_fifo"].get(metric), metrics["w2c2_b_fifo"].get(metric)
    f1, f2 = metrics["w1c1_fifo"].get(metric), metrics["w2c2_fifo"].get(metric)
    s1, s2 = metrics["w1c1_s3fifo"].get(metric), metrics["w2c2_s3fifo"].get(metric)

    def mean_present(values):
        return None if any(value is None for value in values) else sum(values) / len(values)

    def subtract(a, b):
        return None if a is None or b is None else a - b

    return {
        "H1": (mean_present((bs1, bf1)), mean_present((bs2, bf2))),
        "H2": (subtract(f1, bf1), subtract(f2, bf2)),
        "H3": (subtract(s1, f1), subtract(s2, f2)),
    }


def layer_effect_rows(metrics, metric_names, source="resource"):
    rows = []
    for metric in metric_names:
        values = h_values(metric, metrics)
        for layer in LAYERS:
            old, new = values[layer]
            delta = None if old is None or new is None else new - old
            row = {
                "source": source, "layer": layer, "metric": metric,
                "from": old, "to": new, "absolute_delta": delta,
                "relative_pct": None if delta is None else percent(new, old),
                "availability": "available" if delta is not None else "missing_or_zero_denominator",
                **{cell: metrics[cell].get(metric) for cell in ARMS},
            }
            rows.append(row)
    return rows


def policy_baseline_effect_rows(metrics, metric_names, source="oncpu"):
    """Direct same-width policy-minus-own-baseline effects, distinct from H1/H2/H3."""
    rows = []
    for metric in metric_names:
        for width in WIDTHS:
            for policy in ("fifo", "s3fifo"):
                policy_cell, baseline_cell = f"{width}_{policy}", f"{width}_b_{policy}"
                old, new = metrics[baseline_cell].get(metric), metrics[policy_cell].get(metric)
                delta = None if old is None or new is None else new - old
                rows.append({
                    "source": source, "comparison": f"{width}_{policy}_minus_own_baseline",
                    "width": width, "policy": policy, "metric": metric,
                    "from": old, "to": new, "absolute_delta": delta,
                    "relative_pct": None if delta is None else percent(new, old),
                    "availability": "available" if delta is not None else "missing_or_zero_denominator",
                    **{cell: metrics[cell].get(metric) for cell in ARMS},
                })
    return rows


def effects_by_layer(rows):
    return {layer: [row for row in rows if row["layer"] == layer] for layer in LAYERS}


def effect_formula(layer):
    return {
        "H1": "mean(B_s3(w2),B_fifo(w2))-mean(B_s3(w1),B_fifo(w1))",
        "H2": "(FIFO(w2)-B_fifo(w2))-(FIFO(w1)-B_fifo(w1))",
        "H3": "(S3FIFO(w2)-FIFO(w2))-(S3FIFO(w1)-FIFO(w1))",
    }[layer]


ONCPU_EFFECT_METRICS = (
    "samples_per_million_op", "period_per_million_op", "cycles_per_op", "sample_pct",
)
ONCPU_COST_GROUPS = (
    "ghost_identified",
    "node_lifecycle_identified",
    "node_lookup_identified",
    "registry_list_identified",
    "srcu_identified",
    "ops_rwsem_identified",
    "ops_dispatch_identified",
    "policy_accessed_identified",
    "policy_added_identified",
    "policy_evicted_identified",
    "policy_other_bpf_self_unresolved",
    "bpf_dispatch_identified",
    "cache_ext_other_self_identified",
    "hash_owner_unresolved",
    "lock_owner_unresolved",
    "rwsem_owner_unresolved",
    "unknown_unresolved",
    "kernel_other_self_identified",
    "user_other_self_identified",
)


def normalize_oncpu_symbol(symbol):
    return re.sub(r"^bpf_prog_[0-9a-f]+_", "bpf:", symbol)


def oncpu_ghost(symbol):
    return symbol.startswith(("cache_ext_ghost_", "htab_lru_", "bpf_lru_", "__bpf_lru_"))


def oncpu_node(symbol):
    return symbol.startswith(("valid_folios_", "cache_ext_list_node_"))


def oncpu_node_lookup(symbol):
    return symbol in ("bpf_cache_ext_folio_to_node", "bpf_cache_ext_folio_to_ready_node")


def oncpu_registry(symbol):
    return symbol.startswith((
        "cache_ext_list_", "__cache_ext_list_", "cache_ext_ds_registry_",
        "__bpf_cache_ext_list_", "bpf_cache_ext_list_",
    )) and not oncpu_node(symbol)


def oncpu_lock(symbol):
    return symbol.startswith((
        "_raw_spin_", "_raw_read_", "_raw_write_", "native_queued_spin_", "queued_spin_",
    ))


def oncpu_rwsem(symbol):
    return symbol in ("down_read", "up_read", "down_write", "up_write") or "rwsem" in symbol


def oncpu_ops(symbol):
    return symbol in ("get_cache_ext_ops", "cache_ext_cgroup_enabled")


def oncpu_policy_callback(symbol):
    if not symbol.startswith("bpf:"):
        return None
    for callback, suffixes in (
        ("policy_accessed_identified", ("folio_accessed",)),
        ("policy_added_identified", ("folio_added",)),
        ("policy_evicted_identified", ("folio_evicted", "folios_evicted")),
    ):
        if any(symbol.endswith(suffix) for suffix in suffixes):
            return callback
    return None


def oncpu_nearest_owner(stack):
    """Resolve only visible owners; a shortened BPF stack is not proof of ghost."""
    for index, symbol in enumerate(stack):
        if oncpu_lock(symbol):
            continue
        if oncpu_ghost(symbol):
            return "ghost_identified"
        if oncpu_node(symbol):
            return "node_lifecycle_identified"
        if oncpu_node_lookup(symbol):
            return "node_lookup_identified"
        if oncpu_registry(symbol):
            return "registry_list_identified"
        if oncpu_rwsem(symbol):
            return ("ops_rwsem_identified" if any(oncpu_ops(outer) for outer in stack[index + 1:])
                    else "rwsem_owner_unresolved")
        if oncpu_ops(symbol):
            return "ops_dispatch_identified"
        callback = oncpu_policy_callback(symbol)
        if callback:
            return callback
        if symbol.startswith("bpf:"):
            return None  # Caller selects lock/hash/etc.-specific unresolved group.
        if "srcu" in symbol:
            return "srcu_identified"
    return None


def oncpu_cost_group(stack):
    """Assign exactly one Self group to a sample; never use inclusive totals here."""
    symbols = [normalize_oncpu_symbol(symbol) for symbol, _ in stack]
    leaf, dso = symbols[0], stack[0][1]
    if oncpu_lock(leaf):
        return oncpu_nearest_owner(symbols[1:]) or "lock_owner_unresolved"
    if oncpu_ghost(leaf):
        return "ghost_identified"
    if "srcu" in leaf:
        return "srcu_identified"
    if oncpu_rwsem(leaf):
        return oncpu_nearest_owner(symbols) or "rwsem_owner_unresolved"
    if oncpu_node(leaf):
        return "node_lifecycle_identified"
    if oncpu_node_lookup(leaf):
        return "node_lookup_identified"
    if oncpu_registry(leaf):
        return "registry_list_identified"
    if oncpu_ops(leaf):
        return "ops_dispatch_identified"
    callback = oncpu_policy_callback(leaf)
    if callback:
        return callback
    if "htab_" in leaf or leaf.startswith("bpf_map_"):
        return oncpu_nearest_owner(symbols[1:]) or "hash_owner_unresolved"
    if leaf in (
        "kvfree_call_rcu", "kfree_call_rcu", "__kmalloc", "kmem_cache_alloc",
        "__kmem_cache_alloc_node", "kfree", "kmem_cache_free",
    ):
        owner = oncpu_nearest_owner(symbols[1:])
        if owner in ("node_lifecycle_identified", "registry_list_identified"):
            return owner
    if leaf.startswith("bpf:"):
        return "policy_other_bpf_self_unresolved"
    if leaf.startswith(("__bpf_prog_enter", "__bpf_prog_exit")):
        return "bpf_dispatch_identified"
    if "cache_ext" in leaf:
        return "cache_ext_other_self_identified"
    if leaf == "[unknown]":
        return "unknown_unresolved"
    if "vmlinux" in dso or "[kernel" in dso or ".ko" in dso:
        return "kernel_other_self_identified"
    return "user_other_self_identified"


def offcpu_category(stack_text):
    stack = stack_text.split(";") if stack_text else []
    names = {frame.split("+", 1)[0] for frame in stack}

    def has(*needles):
        return any(any(needle in name for needle in needles) for name in names)

    # Fixed precedence prevents one stack from being counted in several categories.
    if has("do_try_to_free_pages", "try_to_free_pages", "shrink_inactive_list",
           "shrink_folio_list", "cache_ext_isolate_and_reclaim"):
        return "direct_reclaim"
    if has("balance_dirty_pages"):
        return "dirty_throttle"
    if has("folio_wait_writeback", "wait_on_page_writeback", "wait_for_stable_page"):
        return "writeback_wait"
    if has("folio_wait_bit_common", "filemap_fault") and has("filemap", "readahead", "read_pages"):
        return "read_folio_wait"
    if has("jbd2", "__wait_on_buffer", "wait_transaction_locked"):
        return "ext4_jbd2_wait"
    if has("pipe_read"):
        return "input_pipe_wait"
    if has("futex_wait"):
        return "futex_wait"
    if has("mutex_lock", "rwsem_", "spin_lock", "queued_", "down_read", "down_write",
           "schedule", "__schedule", "exit_to_user_mode"):
        return "lock_or_scheduler_wait"
    if has("io_schedule", "bit_wait_io"):
        return "other_io_wait"
    return "other"


def perf_parser(event):
    marker = re.compile(r"\s" + re.escape(event) + r":")
    header = re.compile(
        r"^\s*(?P<comm>.*?)\s+(?P<pid>\d+)(?:\s+|/)(?P<tid>\d+)\s+"
        r"(?P<time>\d+\.\d+):\s+(?P<period>\d+)\s+(?P<event>\S+):\s*(?P<rest>.*)$"
    )
    frame_re = re.compile(r"^\s*[0-9a-fA-F]+\s+(?P<symbol>\S+?)(?:\+0x[0-9a-fA-F]+)?\s+\((?P<dso>.*)\)\s*$")

    def parse(path):
        records = []
        current = None

        def finish():
            nonlocal current
            if current is None:
                return
            stack = current.pop("stack")
            if not stack and current.get("rest"):
                match = frame_re.match(current["rest"])
                if match:
                    stack.append((match.group("symbol"), match.group("dso")))
            if not stack:
                stack = [("[unknown]", "[unknown]")]
            current["leaf"] = stack[0]
            current["stack"] = tuple(dict.fromkeys(stack))
            records.append(current)
            current = None

        with Path(path).open(errors="replace") as stream:
            for line in stream:
                line = line.rstrip("\n")
                if line.lstrip().startswith("#"):
                    continue
                match = header.match(line) if marker.search(line) else None
                if match:
                    finish()
                    current = {key: match.group(key) for key in ("comm", "pid", "tid", "time", "period", "rest")}
                    current["pid"], current["tid"], current["period"] = (
                        int(current["pid"]), int(current["tid"]), int(current["period"])
                    )
                    current["stack"] = []
                    continue
                if current is not None and line[:1].isspace():
                    frame = frame_re.match(line)
                    if frame:
                        current["stack"].append((frame.group("symbol"), frame.group("dso")))
        finish()
        return records

    return parse


def host_snapshot_summary(artifact, operations, diag_window, release_ns):
    path = Path(artifact) / "host_snapshots.jsonl"
    if not path.is_file():
        return {"host_snapshot_status": "not_collected", "host_window_vmstat_samples": 0}, []
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    output = []
    for record in records:
        text = (record.get("files") or {}).get("vmstat")
        if not text:
            continue
        values = dict((key, int(value)) for key, value in
                      (line.split() for line in text.splitlines()) if key in HOST_VMSTAT_FIELDS)
        monotonic = record.get("monotonic_ns")
        scope = ("diagnostic_window" if monotonic is not None and
                 diag_window["enabled_monotonic_ns"] <= monotonic <= diag_window["disabled_monotonic_ns"]
                 else "post_replay_or_other")
        output.append({
            "kind": record.get("kind"), "scope": scope, "monotonic_ns": monotonic,
            "elapsed_after_release_s": (None if monotonic is None or release_ns is None
                                         else (monotonic - release_ns) / 1e9),
            **values,
        })
    window = [row for row in output if row["scope"] == "diagnostic_window"]
    cleanup = [row for row in output if row["kind"] == "after_arm_cache_cleanup"]
    summary = {
        "host_snapshot_status": "available" if window else "no_vmstat_sample_inside_diagnostic_window",
        "host_window_vmstat_samples": len(window),
        "host_vmstat_scope": "host-wide; between in-window 1Hz samples; not cgroup or full-window totals",
    }
    for field in HOST_VMSTAT_FIELDS:
        summary[f"host_{field}_first"] = window[0].get(field) if window else None
        summary[f"host_{field}_last"] = window[-1].get(field) if window else None
        summary[f"host_{field}_min"] = min(row[field] for row in window if field in row) if window else None
        summary[f"host_{field}_max"] = max(row[field] for row in window if field in row) if window else None
        delta = None
        if window and field in window[0] and field in window[-1]:
            delta = window[-1][field] - window[0][field]
        summary[f"host_{field}_delta_between_samples"] = delta
        summary[f"host_{field}_delta_between_samples_per_op"] = ratio(delta, operations)
    if cleanup:
        summary.update({
            "host_post_cleanup_kind": cleanup[-1]["kind"],
            "host_post_cleanup_elapsed_after_release_s": cleanup[-1]["elapsed_after_release_s"],
            "host_post_cleanup_nr_dirty": cleanup[-1].get("nr_dirty"),
            "host_post_cleanup_nr_writeback": cleanup[-1].get("nr_writeback"),
        })
    return summary, output


def histogram_quantile_us(count, slots, quantile):
    if not count:
        return None
    target = max(1, math.ceil(quantile * count))
    cumulative = 0
    for index, value in enumerate(slots):
        cumulative += value
        if cumulative >= target:
            if index == 0:
                return 0.999
            if index == len(slots) - 1:
                return float(1 << (index - 1))
            return ((1 << (index - 1)) + (1 << index)) / 2
    raise ValueError("block histogram does not contain all events")


def fmt(value, digits=4):
    if value is None:
        return "null"
    if isinstance(value, float):
        return f"{value:+.{digits}g}"
    return str(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks-root", type=Path, required=True)
    parser.add_argument("--raw-analysis", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed-meta", type=Path, required=True)
    parser.add_argument("--exp-root", type=Path, help="defaults to three levels above blocks-root")
    args = parser.parse_args()
    root = args.blocks_root.resolve()
    raw_root = args.raw_analysis.resolve()
    output = args.output.resolve()
    seed_meta = args.seed_meta.resolve()
    exp = args.exp_root.resolve() if args.exp_root else root.parents[2]
    require(not output.exists(), f"output already exists: {output}")
    blocks = sorted(path for path in root.iterdir() if path.is_dir())
    require(len(blocks) == 1 and blocks[0].name == "stg_1", f"expected only stg_1 block: {blocks}")
    block = blocks[0]
    require({path.name for path in block.iterdir() if path.is_dir()} == set(ARMS),
            "exactly eight named arms with independent baselines are required")
    raw_validation = read_json(raw_root / "validation.json")
    raw_summary = read_json(raw_root / "summary.json")
    require(raw_validation.get("validation_passed") is True and raw_validation.get("arms") == 8,
            "raw lifecycle/thread coverage validation did not pass all eight arms")
    require(set(raw_summary["blocks"]["stg_1"]) == set(ARMS), "raw analysis does not match eight arms")
    require((seed_meta / "completed.txt").is_file(), "seed block is not complete")
    require((seed_meta / "seed_identity.reference.txt").read_bytes() ==
            (seed_meta / "seed_identity.final.txt").read_bytes(), "seed identity changed")
    output.mkdir(parents=True)

    metrics, artifacts, diags, configs = {}, {}, {}, {}
    host_rows, host_summaries = [], []
    checks = {}
    for cell in ARMS:
        entries = read_json(block / cell / "results.json")
        require(len(entries) == 1, f"{cell}: expected one stage")
        entry = entries[0]
        config, result = entry["config"], entry["results"]
        configs[cell] = config
        width, policy = cell_width(cell), cell_policy(cell)
        baseline = cell_baseline(cell)
        expected = WIDTHS[width]
        meta = exp / "meta/blocks" / root.name / block.name / cell
        env = read_env(meta / "arm.env")
        identity = read_json(meta / "identity.json")
        require(len(identity) == 1, f"{cell}: identity count")
        require((meta / "exit_status.txt").read_text().strip() == "0", f"{cell}: nonzero exit")
        require((meta / "seed_identity.before.txt").read_bytes() ==
                (meta / "seed_identity.after.txt").read_bytes(), f"{cell}: seed changed")
        require((meta / "before/mode.txt").read_text().strip() ==
                (meta / "after/mode.txt").read_text().strip() == "1", f"{cell}: not mode1")
        alert = re.compile(r"WARNING:|BUG:|hung task|blocked for more than|soft lockup|Out of memory|oom-kill", re.I)
        require(not alert.search((meta / "dmesg.added.log").read_text()), f"{cell}: kernel alert")
        artifact = Path(result["artifacts"])
        run = read_json(artifact / "run.json")
        runtime = run["configuration"]
        perf = read_json(artifact / "perf.json")
        diag = read_json(artifact / "io_diag.json")
        raw_arm = raw_summary["blocks"]["stg_1"][cell]
        operations = int(result["operations"])
        resource = result["resource_window"]
        elapsed = float(resource["elapsed_s"])
        require(operations > 0 and elapsed > 0, f"{cell}: invalid operations/window")
        checks.update({
            f"{cell}:run_success": run["status"] == "success" and run["config"] == config,
            f"{cell}:stage": config["policy_mode"] == ("baseline" if baseline else "loader"),
            f"{cell}:policy": baseline or config["policy_loader"].endswith(f"cache_ext_{policy}.out"),
            f"{cell}:width": config["cpus"] == expected["cpus"] and config["workers"] == expected["workers"],
            f"{cell}:dispatch": config["replay_dispatch"] == runtime["native_dispatch"] == expected["dispatch"],
            f"{cell}:batch": config["replay_batch_size"] == runtime["effective_replay_batch_size"] == expected["batch"],
            f"{cell}:outstanding": runtime["max_outstanding_requests"] == result["max_outstanding_requests"] == 64,
            f"{cell}:ordering": runtime["request_ordering"] == result["request_ordering"] == "page-write-dependencies",
            f"{cell}:perf": config["perf_mode"] == env["PERF_MODE"] == "record" and config["perf_frequency"] == 49,
            f"{cell}:kernel": runtime["kernel"] == EXPECTED_KERNEL,
            f"{cell}:seed": config["backing_seed_mode"] == "restore" and config["fill_backing"] is False,
            f"{cell}:native": config["native_sha256"] == EXPECTED_NATIVE,
            f"{cell}:input_cpu": config["input_shares_worker_cpu"] is False,
            f"{cell}:feeder": run["trace_input"]["statistics"]["status"] == "success",
            f"{cell}:no_oom": all(resource["memory_events"]["delta"][name] == 0
                                   for name in ("oom", "oom_kill", "oom_group_kill")),
            f"{cell}:no_sampling_errors": not resource["errors"],
            f"{cell}:thread_coverage": raw_arm["thread_coverage_passed"] is True,
            f"{cell}:baseline_flags": not baseline or env["WITH_BASELINE"] == env["SKIP_POLICY"] == "true",
            f"{cell}:policy_flags": baseline or env["WITH_BASELINE"] == env["SKIP_POLICY"] == "false",
        })
        cpu, io = resource["cpu_stat"], resource["io_stat"][f"{diag['device']['major']}:{diag['device']['first_minor']}"]
        mem, psi = resource["memory_stat_delta"], resource["memory_psi"]
        cache = resource["cache_ext_reclaim_stat"]["delta"]
        feeder = result["trace_input"]["statistics"]
        feeder_cpu = feeder["user_cpu_seconds"] + feeder["system_cpu_seconds"]
        checks[f"{cell}:reclaim_identity"] = ((cache["calls"] == cache["fallback_calls"] == 0)
                                                    if baseline else cache["calls"] > 0)
        row = {
            "arm": cell, "width": width, "stage": cell_stage(cell), "policy": policy,
            "operations": operations, "elapsed_s": result["elapsed_seconds"], "resource_elapsed_s": elapsed,
            "throughput_op_s": operations / result["elapsed_seconds"],
            "cpu_total_s": cpu["delta"]["usage_usec"] / 1e6,
            "cpu_user_s": cpu["delta"]["user_usec"] / 1e6,
            "cpu_system_s": cpu["delta"]["system_usec"] / 1e6,
            "cpu_total_us_op": ratio(cpu["delta"]["usage_usec"], operations),
            "cpu_user_us_op": ratio(cpu["delta"]["user_usec"], operations),
            "cpu_system_us_op": ratio(cpu["delta"]["system_usec"], operations),
            "cpu_total_s_s": ratio(cpu["delta"]["usage_usec"], elapsed, 1e-6),
            "cpu_user_s_s": ratio(cpu["delta"]["user_usec"], elapsed, 1e-6),
            "cpu_system_s_s": ratio(cpu["delta"]["system_usec"], elapsed, 1e-6),
            "read_bytes_op": ratio(io["delta"]["rbytes"], operations),
            "read_ios_op": ratio(io["delta"]["rios"], operations),
            "write_bytes_op": ratio(io["delta"]["wbytes"], operations),
            "write_ios_op": ratio(io["delta"]["wios"], operations),
            "refault_op": ratio(mem["workingset_refault_file"], operations),
            "pgscan_op": ratio(mem["pgscan"], operations),
            "pgsteal_op": ratio(mem["pgsteal"], operations),
            "pgscan_direct_op": ratio(mem["pgscan_direct"], operations),
            "pgsteal_direct_op": ratio(mem["pgsteal_direct"], operations),
            "psi_some_us_op": ratio(psi["some"]["delta_total_us"], operations),
            "psi_full_us_op": ratio(psi["full"]["delta_total_us"], operations),
            "psi_some_s_s": ratio(psi["some"]["delta_total_us"], elapsed, 1e-6),
            "psi_full_s_s": ratio(psi["full"]["delta_total_us"], elapsed, 1e-6),
            "input_receive_s": result["input_receive_seconds"],
            "input_receive_us_op": ratio(result["input_receive_seconds"], operations, 1e6),
            "feeder_cpu_s": feeder_cpu,
            "feeder_cpu_s_s": feeder_cpu / result["elapsed_seconds"],
            "feeder_cpu_us_op": ratio(feeder_cpu, operations, 1e6),
            "input_wait_warnings": json.dumps([
                str(item) for item in (run.get("warnings", []) + result.get("warnings", []))
                if re.search(r"input|feeder|receive|starv", str(item), re.I)
            ], ensure_ascii=False),
            "oncpu_samples": raw_arm["oncpu_samples"],
            "offcpu_total_s": raw_arm["offcpu_total_s"],
            "offcpu_us_op": ratio(raw_arm["offcpu_total_s"], operations, 1e6),
            "offcpu_s_s": raw_arm["offcpu_total_s"] / elapsed,
            "offcpu_pending_starts": diag["offcpu_pending_starts"],
            "io_inflight_at_stop": diag["io_inflight_at_stop"],
        }
        for field in GENERIC_DIRTY_FIELDS:
            row[f"memory_stat_{field}_pages_op"] = ratio(mem.get(field), operations)
        for source, name in (
            ("calls", "cache_ext_calls_op"),
            ("requested_pages", "cache_ext_requested_pages_op"),
            ("returned_pages", "cache_ext_returned_pages_op"),
            ("reclaimed_pages", "cache_ext_reclaimed_pages_op"),
            ("fallback_calls", "cache_ext_fallback_calls_op"),
            ("fallback_scan_pages", "cache_ext_fallback_scan_pages_op"),
            ("deferred_clean_pages", "cache_ext_deferred_clean_pages_op"),
            ("deferred_marked_pages", "cache_ext_deferred_marked_pages_op"),
            ("deferred_still_dirty_pages", "cache_ext_deferred_still_dirty_pages_op"),
            ("deferred_revisit_still_dirty_pages", "cache_ext_deferred_revisit_still_dirty_pages_op"),
            ("keep_dirty_pages", "cache_ext_keep_dirty_pages_op"),
            ("keep_writeback_pages", "cache_ext_keep_writeback_pages_op"),
        ):
            row[name] = ratio(cache.get(source), operations)
        host, host_detail = host_snapshot_summary(
            artifact, operations, diag["window"], perf.get("replay_released_monotonic_ns"))
        row.update(host)
        for detail in host_detail:
            host_rows.append({"arm": cell, **detail})
        host_summaries.append({"arm": cell, **host})
        metrics[cell], artifacts[cell], diags[cell] = row, artifact, diag

    require(all(checks.values()), "identity/config checks failed: " +
            ", ".join(name for name, passed in checks.items() if not passed))
    require(len({row["operations"] for row in metrics.values()}) == 1, "operations differ across arms")
    require(len({config["binary_trace_key"] for config in configs.values()}) == 1, "binary trace differs")
    require(len({config["cgroup_size"] for config in configs.values()}) == 1, "cgroup size differs")
    for policy in ("fifo", "s3fifo"):
        require(len({configs[f"{width}_{policy}"]["policy_sha256"] for width in WIDTHS}) == 1,
                f"{policy}: policy binary differs across widths")
    write_csv(output / "arms.csv", list(metrics.values()))
    write_csv(output / "host_dirty_writeback.csv", host_rows or [{
        "arm": "all", "scope": "not_collected", "kind": None,
        "note": "No host vmstat records were available; cgroup generic dirty/writeback remains null if absent."
    }])

    # First-frame Self and unique-per-sample inclusive symbols, normalized by operations.
    # cycles/op means sum(perf cycles sample.period)/operations for the replay TGID only.
    oncpu_groups = defaultdict(lambda: {"samples": 0, "period": 0})
    cost_groups = defaultdict(lambda: {"samples": 0, "period": 0})
    oncpu_conservation = {}
    for cell in ARMS:
        event = configs[cell].get("perf_event", "cycles")
        require(event == "cycles", f"{cell}: cycles_per_op requires perf_event=cycles, got {event}")
        samples = perf_parser(event)(artifacts[cell] / "perf-script.txt")
        require(len(samples) == metrics[cell]["oncpu_samples"], f"{cell}: parsed perf sample count mismatch")
        for sample in samples:
            cost_group = cost_groups[(cell, oncpu_cost_group(sample["stack"]))]
            cost_group["samples"] += 1
            cost_group["period"] += sample["period"]
            for aggregation, frames in (("leaf_self", (sample["leaf"],)),
                                        ("call_stack_inclusive", sample["stack"])):
                for symbol, dso in frames:
                    group = oncpu_groups[(cell, aggregation, symbol, dso)]
                    group["samples"] += 1
                    group["period"] += sample["period"]
        expected_period = sum(sample["period"] for sample in samples)
        grouped_samples = sum(values["samples"] for (arm, _), values in cost_groups.items() if arm == cell)
        grouped_period = sum(values["period"] for (arm, _), values in cost_groups.items() if arm == cell)
        require(grouped_samples == len(samples) and grouped_period == expected_period,
                f"{cell}: Self cost-group conservation failed")
        oncpu_conservation[cell] = {
            "samples": grouped_samples, "period": grouped_period,
            "one_self_group_per_sample": True, "sample_and_period_conserved": True,
        }
    metric_units = {
        "samples_per_million_op": "samples/1e6_op",
        "period_per_million_op": "cycles/1e6_op",
        "cycles_per_op": "cycles/op",
        "sample_pct": "percent_of_samples",
    }
    oncpu_rows = []
    for (cell, aggregation, symbol, dso), values in sorted(oncpu_groups.items()):
        total_samples = metrics[cell]["oncpu_samples"]
        oncpu_rows.append({
            "arm": cell, "aggregation": aggregation, "symbol": symbol, "dso": dso,
            **values,
            "sample_pct": ratio(values["samples"], total_samples, 100),
            "samples_per_million_op": ratio(values["samples"], metrics[cell]["operations"], 1e6),
            "period_per_million_op": ratio(values["period"], metrics[cell]["operations"], 1e6),
            "cycles_per_op": ratio(values["period"], metrics[cell]["operations"]),
        })
    write_csv(output / "oncpu_symbols.csv", oncpu_rows)
    oncpu_metrics = {cell: {} for cell in ARMS}
    oncpu_keys = sorted({(row["aggregation"], row["symbol"], row["dso"]) for row in oncpu_rows})
    for cell in ARMS:
        for key in oncpu_keys:
            for metric in ONCPU_EFFECT_METRICS:
                oncpu_metrics[cell][(key, metric)] = 0.0
    for row in oncpu_rows:
        key = (row["aggregation"], row["symbol"], row["dso"])
        for metric in ONCPU_EFFECT_METRICS:
            oncpu_metrics[row["arm"]][(key, metric)] = row[metric]
    oncpu_effects, oncpu_pair_effects = [], []
    for key in oncpu_keys:
        aggregation, symbol, dso = key
        for metric in ONCPU_EFFECT_METRICS:
            subset = {cell: {metric: values[(key, metric)]} for cell, values in oncpu_metrics.items()}
            for row in layer_effect_rows(subset, (metric,), source="oncpu"):
                row.update({"aggregation": aggregation, "symbol": symbol, "dso": dso,
                            "unit": metric_units[metric]})
                oncpu_effects.append(row)
            for row in policy_baseline_effect_rows(subset, (metric,), source="oncpu"):
                row.update({"aggregation": aggregation, "symbol": symbol, "dso": dso,
                            "unit": metric_units[metric]})
                oncpu_pair_effects.append(row)
    write_csv(output / "layer_oncpu_effects.csv", oncpu_effects)
    write_csv(output / "policy_baseline_oncpu_effects.csv", oncpu_pair_effects)

    # Mutually exclusive Self groups include eligible helper/lock samples by their
    # nearest visible owner. Inclusive call-stack rows are never added to these totals.
    cost_rows = []
    for cell in ARMS:
        total_period = oncpu_conservation[cell]["period"]
        for cost_group in ONCPU_COST_GROUPS:
            values = cost_groups[(cell, cost_group)]
            cost_rows.append({
                "arm": cell, "cost_group": cost_group, **values,
                "sample_pct": ratio(values["samples"], metrics[cell]["oncpu_samples"], 100),
                "sampled_period_pct": ratio(values["period"], total_period, 100),
                "samples_per_million_op": ratio(values["samples"], metrics[cell]["operations"], 1e6),
                "period_per_million_op": ratio(values["period"], metrics[cell]["operations"], 1e6),
                "cycles_per_op": ratio(values["period"], metrics[cell]["operations"]),
                "attribution": "leaf Self plus nearest-visible-owner helper/lock; zero means no observed sample",
            })
    write_csv(output / "oncpu_cost_groups.csv", cost_rows)
    cost_metrics = {cell: {} for cell in ARMS}
    for cell in ARMS:
        for cost_group in ONCPU_COST_GROUPS:
            for metric in ONCPU_EFFECT_METRICS:
                cost_metrics[cell][(cost_group, metric)] = 0.0
    for row in cost_rows:
        for metric in ONCPU_EFFECT_METRICS:
            cost_metrics[row["arm"]][(row["cost_group"], metric)] = row[metric]
    cost_effects, cost_pair_effects = [], []
    for cost_group in ONCPU_COST_GROUPS:
        for metric in ONCPU_EFFECT_METRICS:
            subset = {cell: {metric: values[(cost_group, metric)]} for cell, values in cost_metrics.items()}
            for row in layer_effect_rows(subset, (metric,), source="oncpu_self_group"):
                row.update({"cost_group": cost_group, "unit": metric_units[metric]})
                cost_effects.append(row)
            for row in policy_baseline_effect_rows(subset, (metric,), source="oncpu_self_group"):
                row.update({"cost_group": cost_group, "unit": metric_units[metric]})
                cost_pair_effects.append(row)
    write_csv(output / "layer_oncpu_group_effects.csv", cost_effects)
    write_csv(output / "policy_baseline_oncpu_group_effects.csv", cost_pair_effects)

    # Preserve raw full stacks in raw/offcpu.csv; this file only aggregates categories.
    offcpu_groups = defaultdict(lambda: {"count": 0, "total_s": 0.0})
    with (raw_root / "offcpu.csv").open(newline="") as stream:
        for item in csv.DictReader(stream):
            category = offcpu_category(item["kernel_stack"])
            group = offcpu_groups[(item["arm"], category)]
            group["count"] += int(item["count"])
            group["total_s"] += float(item["total_s"])
    categories = sorted({category for _, category in offcpu_groups})
    require(categories, "no off-CPU categories")
    offcpu_rows = []
    for cell in ARMS:
        for category in categories:
            values = offcpu_groups[(cell, category)]
            offcpu_rows.append({
                "arm": cell, "category": category, **values,
                "count_per_op": ratio(values["count"], metrics[cell]["operations"]),
                "total_us_per_op": ratio(values["total_s"], metrics[cell]["operations"], 1e6),
                "total_s_per_s": values["total_s"] / metrics[cell]["resource_elapsed_s"],
                "weighted_mean_us": ratio(values["total_s"], values["count"], 1e6),
            })
    write_csv(output / "offcpu_categories.csv", offcpu_rows)
    offcpu_metrics = {cell: {} for cell in ARMS}
    offcpu_effect_metrics = ("count_per_op", "total_us_per_op", "total_s_per_s", "weighted_mean_us")
    for cell in ARMS:
        for category in categories:
            for metric in offcpu_effect_metrics:
                offcpu_metrics[cell][(category, metric)] = None if metric == "weighted_mean_us" else 0.0
    for row in offcpu_rows:
        for metric in offcpu_effect_metrics:
            offcpu_metrics[row["arm"]][(row["category"], metric)] = row[metric]
    offcpu_effects = []
    for category in categories:
        for metric in offcpu_effect_metrics:
            subset = {cell: {metric: values[(category, metric)]} for cell, values in offcpu_metrics.items()}
            for row in layer_effect_rows(subset, (metric,), source="offcpu"):
                row["category"] = category
                offcpu_effects.append(row)
    write_csv(output / "layer_offcpu_effects.csv", offcpu_effects)

    # Aggregate issuers within an arm; retain per-arm histogram quantiles. Never average
    # quantiles across arms or infer a quantile for a cross-arm difference.
    block_groups = defaultdict(lambda: {"count": 0, "total_ns": 0, "max_ns": 0, "slots": [0] * 24})
    for cell in ARMS:
        for item in diags[cell]["block_latency"]:
            issuer_class = ("replay" if item["target_issuer"] else
                            "kworker" if item["issuer_comm"].startswith("kworker") else "other")
            key = (cell, item["operation"], issuer_class)
            group = block_groups[key]
            group["count"] += item["count"]
            group["total_ns"] += item["total_ns"]
            group["max_ns"] = max(group["max_ns"], item["max_ns"])
            require(len(item["histogram_slots"]) == len(group["slots"]), f"{cell}: histogram size changed")
            group["slots"] = [a + b for a, b in zip(group["slots"], item["histogram_slots"])]
    block_rows = []
    for (cell, operation, issuer), group in sorted(block_groups.items()):
        count = group["count"]
        require(sum(group["slots"]) == count, f"{cell}: histogram count mismatch")
        block_rows.append({
            "arm": cell, "operation": operation, "issuer_class": issuer, **group,
            "total_s": group["total_ns"] / 1e9,
            "count_per_op": ratio(count, metrics[cell]["operations"]),
            "total_us_per_op": ratio(group["total_ns"], metrics[cell]["operations"], 1e-3),
            "weighted_mean_us": ratio(group["total_ns"], count, 1e-3),
            "p50_us": histogram_quantile_us(count, group["slots"], 0.50),
            "p95_us": histogram_quantile_us(count, group["slots"], 0.95),
            "p99_us": histogram_quantile_us(count, group["slots"], 0.99),
            "max_us": group["max_ns"] / 1000,
        })
    write_csv(output / "block_latency_summary.csv", block_rows)
    block_keys = sorted({(row["operation"], row["issuer_class"]) for row in block_rows})
    block_effect_metrics = ("count_per_op", "total_us_per_op", "weighted_mean_us")
    block_metrics = {cell: {} for cell in ARMS}
    for cell in ARMS:
        for key in block_keys:
            for metric in block_effect_metrics:
                block_metrics[cell][(key, metric)] = None if metric == "weighted_mean_us" else 0.0
    for row in block_rows:
        key = (row["operation"], row["issuer_class"])
        for metric in block_effect_metrics:
            block_metrics[row["arm"]][(key, metric)] = row[metric]
    block_effects = []
    for key in block_keys:
        operation, issuer = key
        for metric in block_effect_metrics:
            subset = {cell: {metric: values[(key, metric)]} for cell, values in block_metrics.items()}
            for row in layer_effect_rows(subset, (metric,), source="block_latency"):
                row.update({"operation": operation, "issuer_class": issuer})
                block_effects.append(row)
    write_csv(output / "layer_block_latency_effects.csv", block_effects)

    resource_metric_names = [key for key in next(iter(metrics.values())) if key not in {
        "arm", "width", "stage", "policy", "operations", "input_wait_warnings",
    } and not key.startswith("host_") and not key.startswith("oncpu_")
    and not key.startswith("offcpu_pending") and not key.startswith("io_inflight")]
    resource_effects = layer_effect_rows(metrics, resource_metric_names)
    write_csv(output / "layer_effects.csv", resource_effects)

    availability = {
        field: {
            "arms_with_cgroup_delta": sum(metrics[cell][f"memory_stat_{field}_pages_op"] is not None for cell in ARMS),
            "total_arms": len(ARMS),
        } for field in GENERIC_DIRTY_FIELDS
    }
    validation = {
        "schema": "stg1-cross-layer-validation-v2", "validation_passed": True,
        "checks": checks,
        "arms": len(ARMS), "raw_lifecycle_validation_passed": True,
        "seed_identity_unchanged": True, "all_operations_equal": True,
        "oncpu_event": "cycles",
        "oncpu_self_group_conservation": oncpu_conservation,
        "generic_dirty_writeback_availability": availability,
        "host_dirty_writeback_scope": "host-wide snapshots, not cgroup dirty/writeback gauges or exact full-window totals",
        "scope": "One instrumented diagnostic sequence; descriptive attribution only; no repeated-run variance estimate.",
        "raw_results_modified": False,
    }
    (output / "validation.json").write_text(json.dumps(validation, ensure_ascii=False, indent=2) + "\n")
    summary = {
        "schema": "stg1-cross-layer-v2", "trace": "msr/stg_1", "mode": 1,
        "seed": "restore", "fill_backing": False,
        "configuration": WIDTHS, "total_outstanding": 64,
        "arms": metrics, "layer_effects": resource_effects,
        "field_availability": availability,
        "formulas": {layer: effect_formula(layer) for layer in LAYERS},
        "oncpu": {
            "event": "cycles", "cycles_per_op": "sum(perf sample.period)/operations",
            "scope": "Replay PID/TGID and attached threads only; not whole-system or kworker/kswapd cycles.",
            "self_groups": list(ONCPU_COST_GROUPS),
            "self_grouping": "Exactly one group per sample; eligible helper/lock leaves use nearest visible owner.",
            "direct_comparisons": "Same-width FIFO/S3FIFO minus its own baseline, separate from H1/H2/H3.",
            "inclusive_call_stacks_additive": False,
        },
        "notes": [
            "H1/H2/H3 are parallel differential observations, not a closed additive bill.",
            "cycles/op is a period-weighted sampling estimate, not exact per-request hardware counting or CPU microseconds.",
            "Do not convert cycles to time without a stable frequency calibration; report CPU/op and throughput separately.",
            "Self cost groups conserve samples and period; unresolved or truncated owners stay unresolved, not forced into ghost.",
            "Off-CPU totals accumulate across threads and can exceed wall-clock time.",
            "Block p50/p95/p99 are per-arm histogram approximations, never averaged across arms.",
            "No cross-arm block quantile is synthesized; effects use count/op, total time/op and weighted mean.",
            "Absent on-CPU symbols or off-CPU/block groups mean no observed samples/events, not proof of zero cost.",
            "Relative effects for H2/H3 use the absolute value of their from difference as denominator; zero gives null.",
            "This diagnostic sequence has no run-to-run variance estimate and cannot replace the three no-perf rounds.",
        ],
        "source": str(root), "raw_analysis": str(raw_root),
    }
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")

    report = [
        "# stg_1 跨层诊断汇总", "",
        "本报告来自一次八臂插桩诊断，仅用于机制归因；不是 ABBA，不与无插桩轮直接比较吞吐，也不提供运行间波动估计。",
        "FIFO 与 S3FIFO 各自使用独立 baseline；w1／w2 的总 outstanding 均为 64。", "",
        "## 三层定义", "",
        *[f"- `{layer}`：`{effect_formula(layer)}`" for layer in LAYERS],
        "- 三者是并列差分口径，不是可机械相加的闭合账单；H2 不是纯 eBPF，H3 也不直接指认 ghost。", "",
        "## 每臂资源与运行指标", "",
        "| arm | 吞吐 op/s | CPU µs/op | user | system | CPU s/s | PSI some µs/op | read B/op | write B/op | refault/op |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for cell in ARMS:
        row = metrics[cell]
        report.append("| {arm} | {throughput_op_s:.4f} | {cpu_total_us_op:.4f} | {cpu_user_us_op:.4f} | "
                      "{cpu_system_us_op:.4f} | {cpu_total_s_s:.4f} | {psi_some_us_op:.4f} | "
                      "{read_bytes_op:.2f} | {write_bytes_op:.2f} | {refault_op:.5f} |".format(**row))
    selected_metrics = ("throughput_op_s", "cpu_total_us_op", "cpu_user_us_op", "cpu_system_us_op",
                        "cpu_total_s_s", "psi_some_us_op", "psi_full_us_op", "read_bytes_op",
                        "write_bytes_op", "refault_op", "pgscan_direct_op", "pgsteal_direct_op",
                        "cache_ext_fallback_calls_op", "cache_ext_returned_pages_op",
                        "cache_ext_reclaimed_pages_op", "cache_ext_keep_dirty_pages_op",
                        "cache_ext_keep_writeback_pages_op")
    report += ["", "## H1／H2／H3 资源效应", "",
               "相对百分比以 `from` 的绝对值为分母；分母为零或字段缺失时为 `null`。", "",
               "| layer | metric | from | to | 绝对增量 | 相对 % |", "|---|---|---:|---:|---:|---:|"]
    for row in resource_effects:
        if row["metric"] in selected_metrics:
            report.append(f"| {row['layer']} | {row['metric']} | {fmt(row['from'])} | {fmt(row['to'])} | "
                          f"{fmt(row['absolute_delta'])} | {fmt(row['relative_pct'])} |")
    report += ["", "## 同宽度策略相对各自 baseline 的 Self 分组", "",
               "`cycles/op = Σ perf cycles sample.period ÷ operations`，仅覆盖 replay TGID；是采样估计，不是精确逐请求硬件计数或 CPU 微秒。",
               "每行只列该配对绝对增量最大的前六组；完整结果见 `policy_baseline_oncpu_group_effects.csv`。", "",
               "| comparison | cost group | baseline cycles/op | policy cycles/op | Δcycles/op | Δsamples／百万操作 |",
               "|---|---|---:|---:|---:|---:|"]
    comparisons = list(dict.fromkeys(row["comparison"] for row in cost_pair_effects))
    for comparison in comparisons:
        candidates = [row for row in cost_pair_effects if row["comparison"] == comparison and
                      row["metric"] == "cycles_per_op"]
        for row in sorted(candidates, key=lambda item: abs(item["absolute_delta"]), reverse=True)[:6]:
            sample = next(item for item in cost_pair_effects if item["comparison"] == comparison and
                          item["cost_group"] == row["cost_group"] and item["metric"] == "samples_per_million_op")
            report.append(f"| {comparison} | {row['cost_group']} | {fmt(row['from'])} | {fmt(row['to'])} | "
                          f"{fmt(row['absolute_delta'])} | {fmt(sample['absolute_delta'])} |")
    report += ["", "## H1／H2／H3：最大 Self 分组变化", "",
               "每个样本只进入一个 Self 分组；锁和可归属 helper 按最近可见 owner 归类，截断或无法解析的 owner 保持 unresolved。",
               "这些分组可以与同层其他 Self 分组核对守恒，但不能与 inclusive 调用栈行相加。零表示未观察到样本，不证明真实成本为零。", "",
               "| layer | cost group | Δcycles/op | Δsamples／百万操作 |", "|---|---|---:|---:|"]
    for layer in LAYERS:
        candidates = [row for row in cost_effects if row["layer"] == layer and row["metric"] == "cycles_per_op"]
        for row in sorted(candidates, key=lambda item: abs(item["absolute_delta"]), reverse=True)[:8]:
            sample = next(item for item in cost_effects if item["layer"] == layer and
                          item["cost_group"] == row["cost_group"] and item["metric"] == "samples_per_million_op")
            report.append(f"| {layer} | {row['cost_group']} | {fmt(row['absolute_delta'])} | "
                          f"{fmt(sample['absolute_delta'])} |")
    report += ["", "## H1／H2／H3：最大 on-CPU 首帧符号变化", "",
               "仅列 `Δcycles/op` 绝对差最大的首帧 Self 符号，同时保留样本增量以避免过度解释低样本路径。", "",
               "| layer | symbol | dso | Δcycles/op | Δsamples／百万操作 |", "|---|---|---|---:|---:|"]
    for layer in LAYERS:
        candidates = [row for row in oncpu_effects if row["layer"] == layer and
                      row["aggregation"] == "leaf_self" and row["metric"] == "cycles_per_op"]
        for row in sorted(candidates, key=lambda item: abs(item["absolute_delta"]), reverse=True)[:15]:
            sample = next(item for item in oncpu_effects if item["layer"] == layer and
                          item["aggregation"] == row["aggregation"] and item["symbol"] == row["symbol"] and
                          item["dso"] == row["dso"] and item["metric"] == "samples_per_million_op")
            report.append(f"| {layer} | `{row['symbol']}` | `{row['dso']}` | {fmt(row['absolute_delta'])} | "
                          f"{fmt(sample['absolute_delta'])} |")
    report += ["", "## off-CPU 分类效应", "",
               "累计多线程等待可超过墙钟时间；完整原始栈保留在 `raw/offcpu.csv`。", "",
               "| layer | category | Δtotal µs/op | Δtotal s/s |", "|---|---|---:|---:|"]
    for layer in LAYERS:
        candidates = [row for row in offcpu_effects if row["layer"] == layer and row["metric"] == "total_us_per_op"]
        for row in sorted(candidates, key=lambda item: abs(item["absolute_delta"]), reverse=True):
            per_second = next(item for item in offcpu_effects if item["layer"] == layer and
                              item["category"] == row["category"] and item["metric"] == "total_s_per_s")
            report.append(f"| {layer} | {row['category']} | {fmt(row['absolute_delta'])} | "
                          f"{fmt(per_second['absolute_delta'])} |")
    report += ["", "## 块层诊断", "",
               "每臂 read／write、replay 直接发起／kworker／other 的 p50／p95／p99 见 `block_latency_summary.csv`。",
               "跨层只比较 count/op、total time/op 与加权 mean，不平均或拼接跨臂分位数。kworker 请求不会因非 replay 直接发起而被丢弃。",
               "", "## dirty／writeback 数据边界", "",
               "cgroup `memory.stat` 的通用 dirty／writeback 缺失时保持 `null`，不以 cache_ext 的 keep/deferred 处置计数替代。",
               "已有的主机级 `/proc/vmstat` 快照另列于 `host_dirty_writeback.csv`；它们不是 cgroup 指标，两个采样点之间的增量也不是完整窗口总量。",
               "", "## 结论边界", "",
               "本脚本只整理证据，不自动宣布 ghost、SRCU、node、AsyncEngine、写回或读路径为根因。下一步应选择稳定且可归一化复现的最大增量，再提出单因素候选。",
               "首帧与 inclusive 符号见 `oncpu_symbols.csv`；互斥 Self 分组见 `oncpu_cost_groups.csv`。inclusive 每样本每符号只计一次，其行不可相加为总 CPU，也不可再与 Self 分组相加。",
               "on-CPU cycles 不包含独立 kworker／kswapd；没有稳定频率校准时不把时间从 cycles 直接换算出来。", ""]
    (output / "report.md").write_text("\n".join(report), encoding="utf-8")
    print(json.dumps({"output": str(output), "arms": len(ARMS), "validation_passed": True,
                      "layer_effect_rows": len(resource_effects), "oncpu_effect_rows": len(oncpu_effects),
                      "oncpu_pair_effect_rows": len(oncpu_pair_effects),
                      "oncpu_group_effect_rows": len(cost_effects),
                      "oncpu_group_pair_effect_rows": len(cost_pair_effects),
                      "offcpu_effect_rows": len(offcpu_effects), "block_effect_rows": len(block_effects)},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
