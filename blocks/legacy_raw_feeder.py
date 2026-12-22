#!/usr/bin/env python3
"""Pre-binary-cache feeder: parse original trace outside cgroup and pipe batches.

Restores the feeder path from the historical pre-conversion implementation.
Parsing and wire encoding use the archived transport's trace_records() and
send_records(); the archived single worker consumes the same pipe protocol.
"""

import argparse
import json
import os
from pathlib import Path
import resource
import sys
import time

from legacy_single_worker import load_archive, verify_archive


INPUT_SOURCE = "raw-text-v1"


def feed(config, stats_path, ready_fd):
    wire = load_archive()
    if config.get("replay_backend") != "legacy" or config.get("workers") != 1:
        raise ValueError("raw feeder requires replay_backend=legacy and workers=1")
    if config.get("feeder_source") != "raw":
        raise ValueError("raw feeder requires feeder_source=raw")
    if config.get("legacy_source_sha256") != verify_archive():
        raise ValueError("run config has a different archived transport hash")
    membership = wire.require_outside(config["cgroup_name"])
    os.sched_setaffinity(0, config["input_cpu_ids"])
    summary = {}
    started = time.monotonic()
    usage = resource.getrusage(resource.RUSAGE_SELF)
    status = "failed"
    error = None

    def ready():
        nonlocal ready_fd
        if ready_fd is not None:
            wire.write_all(ready_fd, b"1")
            os.close(ready_fd)
            ready_fd = None

    try:
        # Historical feeder call chain, before the binary-cache relay was added.
        wire.send_records(1, wire.trace_records(config, summary), summary, ready)
        status = "success"
    except BaseException as exc:
        error = str(exc) or type(exc).__name__
        raise
    finally:
        if ready_fd is not None:
            os.close(ready_fd)
        end = resource.getrusage(resource.RUSAGE_SELF)
        stats = dict(summary, status=status, error=error, pid=os.getpid(), cgroup=membership,
                     cpu_ids=sorted(os.sched_getaffinity(0)), protocol=wire.PROTOCOL,
                     input_source=INPUT_SOURCE, batch_records=wire.BATCH_RECORDS,
                     record_bytes=wire.RECORD.size,
                     elapsed_seconds=time.monotonic() - started,
                     user_cpu_seconds=end.ru_utime - usage.ru_utime,
                     system_cpu_seconds=end.ru_stime - usage.ru_stime,
                     max_rss_kib=end.ru_maxrss)
        with stats_path.open("x") as out:
            json.dump(stats, out, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--stats", required=True, type=Path)
    parser.add_argument("--ready-fd", type=int)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["config"]
    feed(config, args.stats, args.ready_fd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, KeyError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
