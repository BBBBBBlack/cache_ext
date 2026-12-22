#!/usr/bin/env python3
"""Equal drive idle time before the replay, for baseline-vs-policy runs (scripts/run_settle_ab.sh).

Why: with fill_backing=true and backing_seed_mode=refill the harness rewrites the whole backing
file before every arm, then waits policy_startup_seconds (10 s) for the policy loader - in policy
arms only. Baseline arms therefore release the replay ~0.5 s after the rewrite and policy arms
~10.8 s after it, and in c1_readlat_diag_20261128T153255Z the drive served reads more slowly for
the first ~13 s of every policy arm. This wrapper makes that interval the same for every arm.

How: activated through BLOCKS_REPLAY_MONITOR_WRAPPER with perf_mode=none and host_snapshots=true.
In PerfMonitor.start() - the replay child is in its cgroup and waiting at the start gate; the
'before' sample, the cgroup sampler and the worker release all come after - it sleeps until
BLOCKS_SETTLE_SECONDS have passed since the harness's after_backing_cleanup host snapshot. The
replay itself is unchanged. If that interval has already passed the target when start() runs,
the arm fails: its delay would not match the other arms.

Output, settle.json in the arm's artifact directory: target, interval at start(), sleep, the
interval actually reached at the worker release, block I/O completed per NVMe/dm disk during the
sleep (/proc/diskstats), and NVMe temperatures from hwmon when the kernel exposes them (sleep
start, sleep end, replay exit). Nothing on the host is changed.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bench"), str(ROOT / "blocks")]
from perf_monitor import PerfMonitor  # noqa: E402

SCHEMA = "settle-delay-v1"
DISK_RE = re.compile(r"^(nvme\d+(c\d+)?n\d+|dm-\d+)$")
MIN_S, MAX_S = 0.5, 600.0


def target_seconds():
    raw = os.environ.get("BLOCKS_SETTLE_SECONDS", "")
    if not re.fullmatch(r"\d+(\.\d+)?", raw):
        raise ValueError("BLOCKS_SETTLE_SECONDS must be a number of seconds")
    value = float(raw)
    if not MIN_S <= value <= MAX_S:
        raise ValueError(f"BLOCKS_SETTLE_SECONDS must be in [{MIN_S}, {MAX_S}]")
    return value


def read_diskstats(proc):
    """{disk: [reads, reads_merged, sectors_read, ms_reading, writes, ..., in_flight, ...]}."""
    out = {}
    for line in (Path(proc) / "diskstats").read_text().splitlines():
        p = line.split()
        if len(p) >= 14 and DISK_RE.fullmatch(p[2]):
            out[p[2]] = [int(x) for x in p[3:14]]
    return out


def nvme_temperatures(hwmon_root):
    """{'hwmonN/<label>': degrees C} for hwmon devices named 'nvme'; {} if none are readable."""
    out = {}
    try:
        devices = sorted(Path(hwmon_root).glob("hwmon*"), key=lambda p: p.name)
    except OSError:
        return out
    for dev in devices:
        try:
            if (dev / "name").read_text().strip() != "nvme":
                continue
            for sensor in sorted(dev.glob("temp*_input")):
                label_file = dev / sensor.name.replace("_input", "_label")
                label = label_file.read_text().strip() if label_file.exists() else sensor.name[:-6]
                out[f"{dev.name}/{label}"] = int(sensor.read_text().strip()) / 1000
        except (OSError, ValueError):
            continue
    return out


class SettleMonitor(PerfMonitor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.target_s = target_seconds()
        self.proc = Path(os.environ.get("BLOCKS_SETTLE_PROC", "/proc"))
        self.hwmon = Path(os.environ.get("BLOCKS_SETTLE_HWMON", "/sys/class/hwmon"))
        self.settle = {"schema": SCHEMA, "target_s": self.target_s, "status": "configured",
                       "errors": [], "temperature_c": {}}
        self.metadata.update(settle_schema=SCHEMA, settle_target_s=self.target_s)

    # test hook
    def pause(self, seconds):
        time.sleep(seconds)

    def save_settle(self):
        self.save_json(self.output / "settle.json", self.settle)

    def cleanup_ns(self):
        last = None
        with (self.output / "host_snapshots.jsonl").open() as stream:
            for line in stream:
                record = json.loads(line)
                if record.get("kind") == "after_backing_cleanup":
                    last = int(record["monotonic_ns"])
        if last is None:
            raise RuntimeError("no after_backing_cleanup host snapshot to measure the delay from")
        return last

    def fail(self, message):
        self.settle["errors"].append(message)
        self.settle["status"] = "failed"
        self.save_settle()
        raise RuntimeError(message)

    # ---- PerfMonitor hooks ---------------------------------------------------------------------
    def check_available(self):
        super().check_available()
        if self.mode != "none":
            raise RuntimeError("the settle monitor requires perf_mode=none")
        config = json.loads((self.output / "run.json").read_text())["config"]
        if not config.get("host_snapshots"):
            raise RuntimeError("the settle monitor requires host_snapshots=true")
        self.save_settle()

    def start(self, pid):
        super().start(pid)
        cleanup = self.cleanup_ns()
        now = time.monotonic_ns()
        elapsed = (now - cleanup) / 1e9
        self.settle.update(target_pid=pid, after_backing_cleanup_monotonic_ns=cleanup,
                           start_monotonic_ns=now, elapsed_at_start_s=elapsed)
        if elapsed > self.target_s:
            self.fail(f"{elapsed:.2f} s had already passed since the backing rewrite, more than the "
                      f"{self.target_s:g} s target; use a longer BLOCKS_SETTLE_SECONDS")
        wait = self.target_s - elapsed
        before = read_diskstats(self.proc)
        self.settle["temperature_c"]["sleep_start"] = nvme_temperatures(self.hwmon)
        self.settle.update(sleep_s=wait, status="sleeping")
        self.save_settle()
        self.pause(wait)
        after = read_diskstats(self.proc)
        self.settle["temperature_c"]["sleep_end"] = nvme_temperatures(self.hwmon)
        self.settle["io_during_sleep"] = {
            disk: {"reads": a[0] - before[disk][0], "writes": a[4] - before[disk][4], "in_flight_at_end": a[8]}
            for disk, a in after.items() if disk in before}
        self.settle.update(slept_until_monotonic_ns=time.monotonic_ns(), status="settled")
        self.save_settle()

    def released(self):
        super().released()
        cleanup = self.settle.get("after_backing_cleanup_monotonic_ns")
        if cleanup is not None:
            now = time.monotonic_ns()
            self.settle.update(released_monotonic_ns=now, achieved_s=(now - cleanup) / 1e9)
            self.save_settle()

    def replay_exited(self):
        """Called first in after_benchmark: the replay child has exited."""
        self.settle["replay_exit_monotonic_ns"] = time.monotonic_ns()
        self.settle["temperature_c"]["replay_exit"] = nvme_temperatures(self.hwmon)
        self.save_settle()

    def close(self, strict=False):
        if self.closed:
            return
        super().close(strict=False)
        errors = list(self.settle["errors"]) + list(self.metadata.get("errors", []))
        if strict and "achieved_s" not in self.settle:
            errors.append("worker release was not recorded")
        errors = list(dict.fromkeys(errors))
        self.settle["errors"] = errors
        self.settle["status"] = "failed" if errors else "complete" if strict else "aborted"
        self.metadata["errors"] = errors
        self.metadata["settle_status"] = self.settle["status"]
        self.save_settle()
        self.save()
        if strict and errors:
            raise RuntimeError("; ".join(errors))


def run_arm():
    import a_bench_blocks
    a_bench_blocks.PerfMonitor = SettleMonitor
    original = a_bench_blocks.BlocksBenchmark.after_benchmark

    def after_benchmark(self, config):
        if isinstance(self.perf, SettleMonitor):
            self.perf.replay_exited()
        return original(self, config)

    a_bench_blocks.BlocksBenchmark.after_benchmark = after_benchmark
    sys.argv = [str(ROOT / "bench" / "a_bench_blocks.py"), *sys.argv[2:]]
    try:
        a_bench_blocks.main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:  # same exit contract as a_bench_blocks.py
        a_bench_blocks.log.error("%s", error)
        sys.exit(1)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--arm":
        run_arm()
        return
    raise SystemExit("internal wrapper: invoke through a_single_policy_compare.sh with --arm")


if __name__ == "__main__":
    main()
