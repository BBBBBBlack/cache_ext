#!/usr/bin/env python3
"""Periodically sample cgroup v2 memory, CPU and I/O counters, without BPF."""

import argparse
import json
import math
import os
from pathlib import Path
import signal
import sys
import threading
import time


COUNTERS = (
    "workingset_refault_file", "workingset_activate_file", "workingset_restore_file",
    "pgscan", "pgsteal", "pgscan_kswapd", "pgscan_direct",
    "pgsteal_kswapd", "pgsteal_direct", "pgfault", "pgmajfault",
)
CPU_COUNTERS = ("usage_usec", "user_usec", "system_usec", "nr_periods", "nr_throttled",
                "throttled_usec", "nr_bursts", "burst_usec")
IO_COUNTERS = ("rbytes", "wbytes", "rios", "wios", "dbytes", "dios")
RECLAIM_STAT = "memory.cache_ext_reclaim_stat"


def positive_seconds(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("interval must be a finite positive number")
    return value


def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def parse_stat(raw):
    return {key: int(value) for key, value in (line.split() for line in raw.splitlines())}


def parse_pressure(raw):
    result = {}
    for line in raw.splitlines():
        mode, *fields = line.split()
        result[mode] = {}
        for field in fields:
            key, value = field.split("=", 1)
            result[mode][key] = int(value) if key == "total" else float(value)
    return result


def parse_io(raw):
    result = {}
    for line in raw.splitlines():
        device, *fields = line.split()
        result[device] = {key: int(value) for key, value in
                          (field.split("=", 1) for field in fields)}
    return result


def read_sample(cgroup, index, kind):
    start = time.monotonic_ns()
    sample = {"schema_version": 2, "sample_index": index, "kind": kind,
              "unix_ns": time.time_ns(), "monotonic_ns": start,
              "values": {}, "errors": {}, "unavailable": []}
    st = cgroup.stat()
    sample["cgroup_identity"] = [st.st_dev, st.st_ino]
    for filename, parser in (
        ("memory.current", int), ("memory.stat", parse_stat),
        ("memory.pressure", parse_pressure),
        ("cpu.stat", parse_stat), ("io.stat", parse_io),
        ("memory.events", parse_stat), (RECLAIM_STAT, parse_stat),
    ):
        try:
            sample["values"][filename] = parser((cgroup / filename).read_text())
        except FileNotFoundError as error:
            sample["values"][filename] = None
            if filename == RECLAIM_STAT:
                sample["unavailable"].append(filename)
            else:
                sample["errors"][filename] = str(error)
        except (OSError, ValueError) as error:
            sample["values"][filename] = None
            sample["errors"][filename] = str(error)
    sample["read_duration_ns"] = time.monotonic_ns() - start
    return sample


def window_features(previous, current):
    if previous is None:
        return None
    elapsed_ns = current["monotonic_ns"] - previous["monotonic_ns"]
    if elapsed_ns <= 0:
        return {"elapsed_s": None, "errors": ["nonpositive sample interval"]}
    elapsed_s = elapsed_ns / 1e9
    old_stat = previous["values"].get("memory.stat") or {}
    new_stat = current["values"].get("memory.stat") or {}
    delta, rate, invalid = {}, {}, []
    for key in COUNTERS:
        if key not in old_stat or key not in new_stat:
            delta[key] = rate[key] = None
        elif new_stat[key] < old_stat[key]:
            delta[key] = rate[key] = None
            invalid.append(key + ": counter decreased")
        else:
            delta[key] = new_stat[key] - old_stat[key]
            rate[key] = delta[key] / elapsed_s
    pressure = {}
    for mode in ("some", "full"):
        old = (previous["values"].get("memory.pressure") or {}).get(mode, {}).get("total")
        new = (current["values"].get("memory.pressure") or {}).get(mode, {}).get("total")
        valid = old is not None and new is not None and new >= old
        pressure[mode] = {"delta_total_us": new - old if valid else None,
                          "stall_fraction": (new - old) / (elapsed_ns / 1000) if valid else None}
        if old is not None and new is not None and new < old:
            invalid.append("memory.pressure." + mode + ": counter decreased")

    def counter_window(old, new, keys, prefix):
        if old is None and new is None:
            return None
        old, new = old or {}, new or {}
        deltas = {}
        for key in keys:
            if key not in old or key not in new:
                deltas[key] = None
            elif new[key] < old[key]:
                deltas[key] = None
                invalid.append(prefix + "." + key + ": counter decreased")
            else:
                deltas[key] = new[key] - old[key]
        return {"delta": deltas, "rate_per_s": {
            key: value / elapsed_s if value is not None else None for key, value in deltas.items()}}

    old_values, new_values = previous["values"], current["values"]
    cpu = counter_window(old_values.get("cpu.stat"), new_values.get("cpu.stat"), CPU_COUNTERS, "cpu.stat")
    old_io, new_io = old_values.get("io.stat"), new_values.get("io.stat")
    same_group = previous.get("cgroup_identity") == current.get("cgroup_identity")
    if not same_group:
        invalid.append("io.stat: cgroup identity changed")

    def io_before(device):
        # A successful empty io.stat is not a failed read. Devices appear
        # lazily on first I/O. Never zero-fill missing fields or a failed read.
        if (same_group and isinstance(old_io, dict) and isinstance(new_io, dict)
                and device not in old_io):
            return dict.fromkeys(IO_COUNTERS, 0)
        return (old_io or {}).get(device) if same_group else None

    io = None if old_io is None and new_io is None else {
        device: counter_window(io_before(device), (new_io or {}).get(device),
                               IO_COUNTERS, "io.stat." + device)
        for device in sorted(set(old_io or {}) | set(new_io or {}))}
    extra = {}
    for filename in ("memory.events", RECLAIM_STAT):
        old, new = old_values.get(filename), new_values.get(filename)
        extra[filename] = counter_window(old, new, sorted(set(old or {}) | set(new or {})), filename)
    return {"elapsed_s": elapsed_s, "memory_stat_delta": delta,
            "memory_stat_rate_per_s": rate, "memory_psi": pressure,
            "cpu_stat": cpu, "io_stat": io, "memory_events": extra["memory.events"],
            "cache_ext_reclaim_stat": extra[RECLAIM_STAT],
            "errors": invalid}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cgroup", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--metadata", type=Path, help="default: <output>.meta.json; also acts as readiness notification")
    parser.add_argument("--interval", type=positive_seconds, default=1.0)
    args = parser.parse_args()
    cgroup = args.cgroup.resolve(strict=True)
    if not (cgroup / "cgroup.controllers").is_file():
        parser.error("target is not a cgroup v2 directory")
    if str(os.getpid()) in (cgroup / "cgroup.procs").read_text().split():
        parser.error("sampler must run outside the target cgroup")
    output = args.output.resolve()
    metadata_path = args.metadata.resolve() if args.metadata else output.with_suffix(".meta.json")
    if output == metadata_path or output.exists() or metadata_path.exists():
        parser.error("output and metadata must be distinct new files")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda signum, frame: stop.set())
    start_cpu = time.process_time_ns()
    metadata = {"schema_version": 2, "pid": os.getpid(),
                "self_cgroup": Path("/proc/self/cgroup").read_text().strip(),
                "target_cgroup": str(cgroup), "interval_s": args.interval,
                "started_unix_ns": time.time_ns(), "ready": False,
                "samples": 0, "samples_with_read_errors": 0,
                "skipped_intervals": 0, "read_duration_ns_total": 0,
                "read_duration_ns_max": 0,
                "units": {"memory.current": "bytes", "memory.stat": "kernel-defined per field; unchanged",
                          "cpu.stat": "*_usec: microseconds; nr_*: counts",
                          "io.stat": "*bytes: bytes; *ios: operations; separate per device",
                          "memory.events": "event counts",
                          RECLAIM_STAT: "kernel-defined cumulative counters; optional",
                          "psi_total": "microseconds", "stall_fraction": "0..1 nominal; not percent"}}
    previous = None
    exit_code = 0
    interval_ns = max(1, round(args.interval * 1e9))
    try:
        with output.open("x", buffering=65536) as stream:
            def emit(kind):
                nonlocal previous
                sample = read_sample(cgroup, metadata["samples"], kind)
                sample["window"] = window_features(previous, sample)
                stream.write(json.dumps(sample, separators=(",", ":")) + "\n")
                # Flush userspace buffers so live readers can follow; never fsync.
                stream.flush()
                previous = sample
                metadata["samples"] += 1
                metadata["samples_with_read_errors"] += bool(sample["errors"])
                duration = sample["read_duration_ns"]
                metadata["read_duration_ns_total"] += duration
                metadata["read_duration_ns_max"] = max(metadata["read_duration_ns_max"], duration)

            emit("initial")
            metadata["ready"] = True
            atomic_json(metadata_path, metadata)
            deadline = time.monotonic_ns() + interval_ns
            while not stop.wait(max(0, deadline - time.monotonic_ns()) / 1e9):
                if not cgroup.exists():
                    metadata["error"] = "target cgroup disappeared"
                    exit_code = 1
                    break
                emit("periodic")
                deadline += interval_ns
                now = time.monotonic_ns()
                if deadline <= now:
                    missed = (now - deadline) // interval_ns + 1
                    metadata["skipped_intervals"] += missed
                    deadline += missed * interval_ns
            emit("final")
    except BaseException as error:
        metadata["error"] = str(error) or type(error).__name__
        exit_code = 1
        raise
    finally:
        metadata["finished_unix_ns"] = time.time_ns()
        metadata["sampler_cpu_ns"] = time.process_time_ns() - start_cpu
        metadata["exit_code"] = exit_code
        atomic_json(metadata_path, metadata)
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print("[sampler error] " + str(error), file=sys.stderr)
        sys.exit(1)
