#!/usr/bin/env python3
"""Recalculate filemap entry-count and whole-slowpath-cost effects for one eight-arm round."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys

ARMS = (
    "w1c1_b_s3fifo", "w1c1_s3fifo", "w1c1_fifo", "w1c1_b_fifo",
    "w2c2_b_fifo", "w2c2_fifo", "w2c2_s3fifo", "w2c2_b_s3fifo",
)
CONTEXTS = ("all", "sync", "async", "unspecified", "sync+async")
METRICS = (
    ("entries_per_op", "entries/op"),
    ("total_cycles_per_op", "whole_slowpath_cycles/op"),
    ("total_ns_per_op", "whole_slowpath_ns/op"),
    ("cycles_per_valid_entry", "cycles/valid_entry"),
    ("ns_per_completed_entry", "ns/completed_entry"),
)
PAIRS = (
    ("w1_fifo_minus_own_baseline", "w1c1_fifo", "w1c1_b_fifo"),
    ("w2_fifo_minus_own_baseline", "w2c2_fifo", "w2c2_b_fifo"),
    ("w1_s3fifo_minus_own_baseline", "w1c1_s3fifo", "w1c1_b_s3fifo"),
    ("w2_s3fifo_minus_own_baseline", "w2c2_s3fifo", "w2c2_b_s3fifo"),
    ("w1_s3fifo_minus_fifo", "w1c1_s3fifo", "w1c1_fifo"),
    ("w2_s3fifo_minus_fifo", "w2c2_s3fifo", "w2c2_fifo"),
)


def number(row, key):
    return float(row[key]) if row[key] else None


def h_metrics(values):
    return {
        "H1": (values["w2c2_b_s3fifo"] + values["w2c2_b_fifo"]) / 2
              - (values["w1c1_b_s3fifo"] + values["w1c1_b_fifo"]) / 2,
        "H2": (values["w2c2_fifo"] - values["w2c2_b_fifo"])
              - (values["w1c1_fifo"] - values["w1c1_b_fifo"]),
        "H3": (values["w2c2_s3fifo"] - values["w2c2_fifo"])
              - (values["w1c1_s3fifo"] - values["w1c1_fifo"]),
    }


def main():
    root = Path(sys.argv[1]).resolve()
    with (root / "raw/filemap_spin.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        row["total_ns_per_op"] = str(int(row["total_ns"]) / int(row["operations"]))
    data = {(row["arm"], row["readahead"]): row for row in rows}
    assert set(arm for arm, _ in data) == set(ARMS)
    assert set(context for _, context in data) == set(CONTEXTS)
    operations = {int(row["operations"]) for row in rows}
    assert len(operations) == 1

    integrity = {}
    for arm in ARMS:
        arm_rows = [row for row in rows if row["arm"] == arm]
        integrity[arm] = {
            "entries_equal_completed_all_contexts": all(row["entries"] == row["completed"] for row in arm_rows),
            "cycle_coverage_one_for_nonempty": all(
                row["cycle_sample_coverage"] == "1.0" for row in arm_rows if int(row["entries"])),
            "no_exclusions_or_pending_drops": all(
                int(row[key]) == 0 for row in arm_rows for key in (
                    "excluded_cycle_samples", "excluded_cpu_migrations", "excluded_multiplexed",
                    "excluded_invalid_start", "excluded_invalid_end",
                    "excluded_nonmonotonic_cycles", "excluded_nonmonotonic_ns")),
        }
    assert all(all(item.values()) for item in integrity.values())

    direct = []
    for context in CONTEXTS:
        for name, policy, baseline in PAIRS:
            p, b = data[policy, context], data[baseline, context]
            for key, label in METRICS:
                pv, bv = number(p, key), number(b, key)
                direct.append({
                    "comparison": name, "readahead": context, "metric": label,
                    "from": bv, "to": pv, "delta": None if pv is None or bv is None else pv - bv,
                })

    layers = []
    for context in CONTEXTS:
        for key, label in METRICS:
            values = {arm: number(data[arm, context], key) for arm in ARMS}
            for layer, delta in h_metrics(values).items() if all(v is not None for v in values.values()) else []:
                if layer == "H1":
                    start = (values["w1c1_b_s3fifo"] + values["w1c1_b_fifo"]) / 2
                    end = (values["w2c2_b_s3fifo"] + values["w2c2_b_fifo"]) / 2
                elif layer == "H2":
                    start = values["w1c1_fifo"] - values["w1c1_b_fifo"]
                    end = values["w2c2_fifo"] - values["w2c2_b_fifo"]
                else:
                    start = values["w1c1_s3fifo"] - values["w1c1_fifo"]
                    end = values["w2c2_s3fifo"] - values["w2c2_fifo"]
                layers.append({"layer": layer, "readahead": context, "metric": label,
                               "from": start, "to": end, "delta": delta})

    # Exact arithmetic decomposition for S3FIFO minus FIFO at each width:
    # Δcycles/op = Δentries/op * FIFO_cycles/entry
    #              + S3FIFO_entries/op * Δcycles/entry.
    # This is an accounting identity, not a causal attribution or a unique decomposition.
    decomposition = []
    for context in CONTEXTS:
        for width in ("w1", "w2"):
            s = data[f"{width}c{1 if width == 'w1' else 2}_s3fifo", context]
            f = data[f"{width}c{1 if width == 'w1' else 2}_fifo", context]
            if not int(s["entries"]) or not int(f["entries"]):
                continue
            ns, nf = number(s, "entries_per_op"), number(f, "entries_per_op")
            cs, cf = number(s, "cycles_per_valid_entry"), number(f, "cycles_per_valid_entry")
            count_component = (ns - nf) * cf
            per_entry_component = ns * (cs - cf)
            total = number(s, "total_cycles_per_op") - number(f, "total_cycles_per_op")
            assert abs(count_component + per_entry_component - total) < 1e-6
            decomposition.append({
                "readahead": context, "width": width,
                "count_component_cycles_per_op": count_component,
                "per_entry_component_cycles_per_op": per_entry_component,
                "total_delta_cycles_per_op": total,
            })
    h3_components = {}
    for context in CONTEXTS:
        items = [row for row in decomposition if row["readahead"] == context]
        if len(items) != 2:
            continue
        by_width = {row["width"]: row for row in items}
        h3_components[context] = {
            key: by_width["w2"][key] - by_width["w1"][key]
            for key in ("count_component_cycles_per_op", "per_entry_component_cycles_per_op",
                        "total_delta_cycles_per_op")
        }

    output = root / "cross_layer/filemap_focused_analysis.json"
    payload = {
        "schema": "stg1-filemap-focused-analysis-v1",
        "run_id": root.name,
        "operations_per_arm": next(iter(operations)),
        "integrity": integrity,
        "definitions": {
            "H1": "mean(w2 baselines)-mean(w1 baselines)",
            "H2": "(w2 FIFO-own baseline)-(w1 FIFO-own baseline)",
            "H3": "(w2 S3FIFO-FIFO)-(w1 S3FIFO-FIFO)",
            "cycles": "per-CPU hardware cycles from fentry to fexit; includes probes and whole slowpath, not pure lock-body spinning",
            "ratio_layers": "H formulas are applied to each arm-level normalized ratio; not a ratio of H deltas",
            "decomposition": "S3FIFO-FIFO: delta_entries*FIFO_cycles_per_entry + S3FIFO_entries*delta_cycles_per_entry; arithmetic, not causal",
        },
        "direct_effects": direct,
        "layer_effects": layers,
        "s3fifo_minus_fifo_decomposition": decomposition,
        "h3_decomposition": h3_components,
    }
    output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for filename, fieldnames, items in (
        ("filemap_direct_effects.csv", ("comparison", "readahead", "metric", "from", "to", "delta"), direct),
        ("filemap_layer_effects.csv", ("layer", "readahead", "metric", "from", "to", "delta"), layers),
    ):
        with (root / "cross_layer" / filename).open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(items)

    print(json.dumps({
        "output": str(output),
        "all_layer_effects": [row for row in layers if row["readahead"] == "all"],
        "h3_decomposition_all": h3_components.get("all"),
        "h3_decomposition_sync_async": {key: h3_components.get(key) for key in ("sync", "async")},
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
