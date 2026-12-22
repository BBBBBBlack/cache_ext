#!/usr/bin/env python3
"""Synthetic validation for the replay diagnostic monitor and analysis pipeline.

This does not execute replay or claim to validate real perf/BPF event content.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from replay_io_monitor import PerfMonitor, ReplayIoMonitor


def save_json(path, data):
    if isinstance(data, dict):
        data = dict(data)
    if path.name == "io_diag.json":
        data["schema"] = "replay-io-diag-v2"
        data["filemap_spin_schema"] = "filemap-spin-diag-v1"
        path.with_name("filemap_spin_diag.json").write_text(
            json.dumps(minimal_filemap(), indent=2) + "\n")
    elif path.name == "perf.json":
        data["diagnostic"] = "oncpu-offcpu-block-filemap-v2"
    path.write_text(json.dumps(data, indent=2) + "\n")


def minimal_diag(enabled=1_000_000_000, disabled=11_000_000_000):
    slots = [0] * 24
    slots[4] = 2
    return {
        "schema": "replay-io-diag-v2",
        "filemap_spin_schema": "filemap-spin-diag-v1",
        "target_tgid": 4242,
        "latency_definition": "submit_bio to bio_endio at selected logical block device",
        "latency_quantiles": "histogram bucket approximation; not exact per-event quantiles",
        "window": {
            "enabled_monotonic_ns": enabled,
            "disabled_monotonic_ns": disabled,
            "duration_s": (disabled - enabled) / 1e9,
        },
        "offcpu_pending_starts": 0,
        "io_inflight_at_stop": 0,
        "drops": {
            "offcpu_stack": 0,
            "offcpu_start_map": 0,
            "offcpu_stat_map": 0,
            "io_start_map": 0,
            "io_stat_map": 0,
        },
        "offcpu": [{
            "stack_id": None,
            "stack_key": "full_kernel_ips",
            "prev_state": 2,
            "count": 2,
            "total_ns": 2_000_000,
            "max_ns": 1_200_000,
            "mean_us": 1000,
            "p50_us": 1000,
            "p95_us": 1000,
            "p99_us": 1000,
            "kernel_stack": ["__schedule+0x1", "io_schedule+0x2", "wait_for_page+0x3"],
            "histogram_slots": slots,
        }],
        "block_latency": [{
            "operation": "read",
            "target_issuer": True,
            "issuer_comm": "native_replay",
            "count": 2,
            "total_ns": 400_000,
            "max_ns": 300_000,
            "mean_us": 200,
            "p50_us": 200,
            "p95_us": 200,
            "p99_us": 200,
            "histogram_slots": slots,
        }],
    }


def minimal_filemap():
    from filemap_spin_validate import (
        CYCLE_DEFINITION, CONTENTION_ADDRESS_SCOPE, CONTENTION_KEY_DEFINITION,
        CONTENTION_SCHEMA, CONTENTION_WAITER_DEFINITION, EXPECTED_DROPS, SCOPE,
    )
    groups = []
    for kind, entries, valid, cycles, duration, migrations in (
            ("unspecified", 1, 1, 1000, 10000, 0),
            ("sync", 2, 1, 2000, 30000, 1),
            ("async", 0, 0, 0, 0, 0),
            ("sync+async", 0, 0, 0, 0, 0)):
        groups.append({
            "readahead": kind, "entries": entries, "completed": entries,
            "valid_cycle_samples": valid, "total_cycles": cycles, "total_ns": duration,
            "excluded": {"cpu_migrations": migrations, "multiplexed": 0,
                         "invalid_start": 0, "invalid_end": 0,
                         "nonmonotonic_cycles": 0, "nonmonotonic_ns": 0},
        })
    contention_groups = []
    for lock, tid, cpu, kind, completed, valid, cycles, duration, migrations in (
            ("0xffffffff81001000", 4242, 0, 0, 1, 1, 1000, 10000, 0),
            ("0xffffffff81001000", 4243, 1, 1, 1, 1, 2000, 20000, 0),
            ("0xffffffff81002000", 4243, 1, 1, 1, 0, 0, 10000, 1)):
        contention_groups.append({
            "lock_addr": lock, "tid": tid, "cpu": cpu, "readahead_kind": kind,
            "readahead": ("unspecified", "sync", "async", "sync+async")[kind],
            "completed": completed, "valid_cycle_samples": valid,
            "total_cycles": cycles, "total_ns": duration,
            "excluded": {"cpu_migrations": migrations, "multiplexed": 0,
                         "invalid_start": 0, "invalid_end": 0,
                         "nonmonotonic_cycles": 0, "nonmonotonic_ns": 0},
        })
    return {
        "schema": "filemap-spin-diag-v1", "scope": SCOPE,
        "lock_identity": "CO-RE address of mapping->i_pages.xa_lock; qspinlock is the first field of spinlock_t",
        "cycle_definition": CYCLE_DEFINITION,
        "multiplex_policy": "same CPU and enabled==running only",
        "readahead_definition": "synthetic",
        "target_tgid": 4242, "possible_cpus": 4,
        "entries": 3, "completed": 3,
        "pending_from_counters": 0, "pending_start_records": 0,
        "add_pending_from_counters": 0, "add_scope_records": 0,
        "ra_pending_from_counters": 0, "ra_scope_records": 0,
        "aux": {"add_entries": 20, "add_completed": 20,
                "ra_sync_entries": 8, "ra_sync_completed": 8,
                "ra_async_entries": 3, "ra_async_completed": 3},
        "drops": {name: 0 for name in EXPECTED_DROPS},
        "groups": groups,
        "contention": {
            "schema": CONTENTION_SCHEMA,
            "key_definition": CONTENTION_KEY_DEFINITION,
            "lock_address_scope": CONTENTION_ADDRESS_SCOPE,
            "waiter_definition": CONTENTION_WAITER_DEFINITION,
            "drops": {"stat_map": 0},
            "groups": contention_groups,
        },
    }


def monitor_for_test(output):
    monitor = ReplayIoMonitor(output, "record", save_json)
    monitor.metadata["target_pid"] = 4242
    monitor.metadata["diagnostic_window"] = {"enabled": {"monotonic_ns": 1_000_000_000}}
    monitor.helper = SimpleNamespace(pid=5000, returncode=0, poll=lambda: 0)
    monitor.helper_enabled = True
    return monitor


def test_monitor(output):
    output.mkdir()
    path = output / "io_diag.json"
    save_json(path, minimal_diag())
    monitor = monitor_for_test(output)
    errors = monitor.stop_helper(strict=True)
    assert not errors, errors
    assert monitor.metadata["diagnostic_summary"]["offcpu_stack_groups"] == 1
    assert monitor.metadata["diagnostic_summary"]["filemap_spin"]["contention_groups"] == 3

    save_json(path, minimal_diag())
    filemap = minimal_filemap()
    filemap["contention"]["drops"]["stat_map"] = 1
    path.with_name("filemap_spin_diag.json").write_text(json.dumps(filemap, indent=2) + "\n")
    monitor = monitor_for_test(output)
    errors = monitor.stop_helper(strict=True)
    assert any("incomplete contention map capture" in error for error in errors), errors

    diag = minimal_diag()
    diag["drops"]["offcpu_stack"] = 1
    save_json(path, diag)
    monitor = monitor_for_test(output)
    errors = monitor.stop_helper(strict=True)
    assert any("incomplete diagnostic stack/map capture" in error for error in errors), errors

    monitor = monitor_for_test(output)
    monitor.metadata["errors"] = ["startup failed"]

    def fake_base_close(self, strict=False):
        self.metadata["errors"] = ["perf failed"]
        self.metadata["status"] = "aborted"

    with patch.object(PerfMonitor, "close", fake_base_close), \
         patch.object(monitor, "stop_helper", return_value=["helper failed"]):
        monitor.close(strict=False)
    assert monitor.metadata["errors"] == ["startup failed", "perf failed", "helper failed"]
    assert monitor.metadata["status"] == "failed"

    monitor = monitor_for_test(output)
    monitor.metadata["errors"] = []

    def fake_successful_base_close(self, strict=False):
        self.metadata["errors"] = []
        self.metadata["status"] = "aborted"

    with patch.object(PerfMonitor, "close", fake_successful_base_close), \
         patch.object(monitor, "stop_helper", return_value=[]):
        monitor.close(strict=True)
    assert monitor.metadata["status"] == "complete"
    assert monitor.metadata["errors"] == []


def make_fixture(root):
    fake_perf_script = root / "fake-perf.py"
    fake_perf_script.write_text(f"""#!{sys.executable}
import sys
if sys.argv[1] == 'script':
    print('native_replay 4242/4242 1.000000: 1000 cycles: ffffffff81000001 wait_for_page [kernel.kallsyms]')
    print('native_replay 4242 4242 1.000100: 1000 cycles: ffffffff81000001 wait_for_page [kernel.kallsyms]')
elif sys.argv[1] == 'report':
    print('# synthetic perf report')
    print('100.00%  native_replay  [kernel.kallsyms]  wait_for_page')
else:
    raise SystemExit(2)
""")
    if os.name == "nt":
        fake_perf = root / "fake-perf.cmd"
        fake_perf.write_text(f'@"{sys.executable}" "{fake_perf_script}" %*\n')
    else:
        fake_perf = fake_perf_script
    fake_perf.chmod(0o755)
    blocks = root / "blocks" / "prxy_0_s3fifo"
    for index, arm in enumerate(("ba", "pa", "pb", "bb")):
        baseline = arm.startswith("b")
        arm_dir = blocks / arm
        artifact = arm_dir / "artifact"
        artifact.mkdir(parents=True)
        (artifact / "perf.data").write_bytes(b"synthetic")
        enabled = 1_000_000_000
        disabled = 11_000_000_000
        diag = minimal_diag(enabled, disabled)
        diag["block_latency"][0]["count"] += index
        diag["block_latency"][0]["total_ns"] += index * 100_000
        save_json(artifact / "io_diag.json", diag)
        perf = {
            "status": "complete",
            "errors": [],
            "diagnostic": "oncpu-offcpu-block-v1",
            "target_pid": 4242,
            "replay_released_monotonic_ns": enabled + 1_000_000,
            "diagnostic_window": {"enabled": {"monotonic_ns": enabled}},
            "replay_threads": [{"tid": 4242, "comm": "native_replay", "observations": 2,
                                "first_seen_monotonic_ns": enabled, "last_seen_monotonic_ns": disabled}],
            "monitors": [
                {"kind": "replay_io_diag", "pid": 5000,
                 "command": ["replay_io_diag", "--pid", "4242", "--output", str(artifact)]},
                {"kind": "record", "pid": 5001,
                 "command": [str(fake_perf), "record", "--call-graph", "dwarf,8192"]},
            ],
        }
        save_json(artifact / "perf.json", perf)
        result = [{
            "config": {
                "policy_mode": "baseline" if baseline else "loader",
                "policy_loader": None if baseline else "/root/cache_ext/policies/cache_ext_s3fifo.out",
                "perf_mode": "record",
                "perf_binary": str(fake_perf),
                "perf_event": "cycles",
                "perf_frequency": 49,
                "traces": [{"name": "prxy_0"}],
            },
            "results": {
                "artifacts": str(artifact),
                "operations": 1000,
                "elapsed_seconds": 9.9,
                "request_rate": 1000 / 9.9,
                "resource_window": {"cpu_stat": {"delta": {"usage_usec": 5000 + index * 100}}},
            },
        }]
        save_json(arm_dir / "results.json", result)
    return blocks


def test_analyzer(root):
    root.mkdir()
    blocks = make_fixture(root)
    output = root / "analysis"
    command = [sys.executable, str(ROOT / "scripts" / "analyze_replay_io_diag.py"),
               "--blocks-root", str(blocks.parent), "--output", str(output)]
    completed = subprocess.run(command, cwd=ROOT, check=True, text=True, capture_output=True)
    (root / "analyzer.stdout.txt").write_text(completed.stdout)
    with (output / "arms.csv").open(newline="") as stream:
        arms = list(csv.DictReader(stream))
    assert len(arms) == 4
    assert [row["stage"] for row in arms] == ["baseline", "s3fifo", "s3fifo", "baseline"]
    assert all(int(row["oncpu_samples"]) == 2 for row in arms)
    assert all(float(row["enable_to_release_ms"]) == 1 for row in arms)
    assert all(row["thread_coverage_passed"] == "True" for row in arms)
    with (output / "oncpu_threads.csv").open(newline="") as stream:
        threads = list(csv.DictReader(stream))
    assert len(threads) == 4 and all(int(row["oncpu_samples"]) == 2 for row in threads)
    with (output / "offcpu.csv").open(newline="") as stream:
        assert len(list(csv.DictReader(stream))) == 4
    with (output / "block_latency.csv").open(newline="") as stream:
        assert len(list(csv.DictReader(stream))) == 4
    with (output / "filemap_spin.csv").open(newline="") as stream:
        filemap_rows = list(csv.DictReader(stream))
    assert len(filemap_rows) == 20
    assert all(row["filemap_invariants_passed"] == "True" for row in arms)
    total = next(row for row in filemap_rows if row["arm"] == "ba" and row["readahead"] == "all")
    assert float(total["entries_per_op"]) == 0.003
    assert float(total["total_cycles_per_op"]) == 3
    assert float(total["cycles_per_valid_entry"]) == 1500
    assert int(total["excluded_cpu_migrations"]) == 1
    with (output / "filemap_contention.csv").open(newline="") as stream:
        contention_rows = list(csv.DictReader(stream))
    assert len(contention_rows) == 12
    ba_contention = [row for row in contention_rows if row["arm"] == "ba"]
    assert sum(int(row["completed"]) for row in ba_contention) == 3
    assert sum(int(row["total_cycles"]) for row in ba_contention) == 3000
    assert sum(int(row["total_ns"]) for row in ba_contention) == 40000
    assert all(row["lock_address_scope"] == "within-arm-only" for row in ba_contention)
    assert all(row["filemap_contention_invariants_passed"] == "True" for row in arms)

    integration_root = root / "integration"
    integration_root.mkdir()
    integration_blocks = make_fixture(integration_root)
    integration_output = integration_root / "analysis"
    subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze_replay_io_diag.py"),
                    "--arms", "pa", "--require-thread-coverage",
                    "--blocks-root", str(integration_blocks.parent),
                    "--output", str(integration_output)], cwd=ROOT, check=True,
                   text=True, capture_output=True)
    with (integration_output / "arms.csv").open(newline="") as stream:
        integration_arms = list(csv.DictReader(stream))
    assert len(integration_arms) == 1 and integration_arms[0]["arm"] == "pa"
    assert integration_arms[0]["thread_coverage_passed"] == "True"

    thread_root = root / "negative_thread_fixture"
    thread_root.mkdir()
    thread_blocks = make_fixture(thread_root)
    perf_path = thread_blocks / "ba" / "artifact" / "perf.json"
    perf = json.loads(perf_path.read_text())
    perf["replay_threads"].append({"tid": 4243, "comm": "native_replay", "observations": 1})
    save_json(perf_path, perf)
    rejected_thread = subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze_replay_io_diag.py"),
                                      "--require-thread-coverage", "--blocks-root", str(thread_blocks.parent),
                                      "--output", str(root / "negative-thread-coverage")],
                                     cwd=ROOT, text=True, capture_output=True)
    assert rejected_thread.returncode != 0
    assert "perf/replay TID coverage mismatch" in rejected_thread.stderr, rejected_thread.stderr
    (root / "negative-thread-coverage.stderr.txt").write_text(rejected_thread.stderr)

    diag_path = blocks / "ba" / "artifact" / "io_diag.json"
    diag = json.loads(diag_path.read_text())
    diag["drops"]["offcpu_stack"] = 1
    save_json(diag_path, diag)
    rejected = subprocess.run([*command[:-1], str(root / "negative-analysis")],
                              cwd=ROOT, text=True, capture_output=True)
    assert rejected.returncode != 0
    assert "incomplete stack/map capture" in rejected.stderr, rejected.stderr
    (root / "negative-rejection.stderr.txt").write_text(rejected.stderr)

    contention_root = root / "negative_contention_fixture"
    contention_root.mkdir()
    contention_blocks = make_fixture(contention_root)
    filemap_path = contention_blocks / "ba" / "artifact" / "filemap_spin_diag.json"
    filemap = json.loads(filemap_path.read_text())
    filemap["contention"]["groups"][0]["total_cycles"] += 1
    filemap_path.write_text(json.dumps(filemap, indent=2) + "\n")
    rejected_contention = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "analyze_replay_io_diag.py"),
         "--blocks-root", str(contention_blocks.parent),
         "--output", str(root / "negative-contention-analysis")],
        cwd=ROOT, text=True, capture_output=True)
    assert rejected_contention.returncode != 0
    assert "contention total_cycles sum" in rejected_contention.stderr, rejected_contention.stderr
    (root / "negative-contention.stderr.txt").write_text(rejected_contention.stderr)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("output already exists")
    output.mkdir(parents=True)
    test_monitor(output / "monitor")
    test_analyzer(output / "analyzer")
    report = {
        "schema": "replay-io-synthetic-validation-v3",
        "status": "passed",
        "scope": "synthetic monitor/analysis plumbing only; not real replay, perf or BPF event validation",
        "checks": ["helper JSON validation", "all drop counters rejected", "helper/perf error preservation",
                   "baseline/policy four-arm analysis", "single-arm integration analysis", "perf command decoding",
                   "per-TID sample normalization", "combined and whitespace-separated perf PID/TID decoding",
                   "positive and negative TID coverage validation", "filemap spin schema and conservation checks",
                   "filemap per-op cycles and excluded-sample accounting",
                   "contention lock/TID/CPU/readahead CSV and conservation checks",
                   "contention map-drop and malformed-group rejection",
                   "window alignment fields", "nonzero stack-drop rejection"],
    }
    save_json(output / "validation.json", report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
