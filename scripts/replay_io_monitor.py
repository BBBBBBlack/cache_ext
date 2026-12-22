#!/usr/bin/env python3
"""Run the normal replay with aligned on-CPU, off-CPU and block-latency diagnostics.

Activated through BLOCKS_REPLAY_MONITOR_WRAPPER; not used by default no-perf runs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bench"), str(ROOT / "blocks")]
from perf_monitor import PerfMonitor


class ReplayIoMonitor(PerfMonitor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = None
        self.helper_log = None
        self.helper_buffer = b""
        self.helper_enabled = False
        self.replay_threads = {}
        self.profile = os.environ.get("BLOCKS_DIAG_PROFILE", "full")
        if self.profile not in ("full", "filemap", "contention"):
            raise ValueError("BLOCKS_DIAG_PROFILE must be full, filemap or contention")
        self.metadata.update(
            diagnostic_profile=self.profile,
            diagnostic="oncpu-offcpu-block-filemap-v2",
            note="Instrumented diagnostic run; rates are not no-perf performance results. "
                 "Off-CPU includes sleep/futex/scheduler waits. Block latency is host-wide on the selected device. "
                 "Filemap cycles include fentry/fexit and whole-slowpath overhead, not pure lock-body spinning.",
        )

    def observe_replay_threads(self):
        """Union of live replay TIDs observed by the existing 50 ms monitor loop."""
        pid = self.metadata.get("target_pid")
        if not pid:
            return
        task_root = Path(f"/proc/{pid}/task")
        try:
            tasks = sorted((int(path.name), path) for path in task_root.iterdir()
                           if path.name.isdigit())
        except FileNotFoundError:
            return
        now = time.monotonic_ns()
        for tid, path in tasks:
            try:
                comm = (path / "comm").read_text().strip()
            except (FileNotFoundError, ProcessLookupError):
                continue
            record = self.replay_threads.setdefault(tid, {
                "tid": tid, "first_seen_monotonic_ns": now, "observations": 0,
                "comm_history": [],
            })
            record["last_seen_monotonic_ns"] = now
            record["observations"] += 1
            record["comm"] = comm
            if comm and comm not in record["comm_history"]:
                record["comm_history"].append(comm)
        self.metadata["replay_threads"] = [self.replay_threads[tid]
                                            for tid in sorted(self.replay_threads)]
        self.metadata["replay_thread_observation"] = (
            "Union of /proc/target/task observed at monitor start, release and the existing 50 ms check loop; "
            "not a claim about threads too short-lived to be observed.")

    def command(self, kind, pid, control, ack):
        if kind != "record":
            raise RuntimeError("replay I/O diagnostic supports perf record only")
        return [self.binary, "record", "--call-graph", "dwarf,8192",
                "-e", self.event, "-F", str(self.frequency),
                "-o", str(self.output / "perf.data"),
                "-p", str(pid), "--delay=-1", f"--control=fd:{control},{ack}"]

    def check_available(self):
        super().check_available()
        if self.mode == "none":
            return
        sources = [ROOT / "scripts" / name for name in
                   ("replay_io_diag.bpf.c", "replay_io_diag.c", "filemap_spin_output.c",
                    "build_replay_io_diag.sh")]
        binary = ROOT / "scripts" / "replay_io_diag"
        if not binary.exists() or any(path.stat().st_mtime_ns > binary.stat().st_mtime_ns for path in sources):
            subprocess.run(["bash", str(ROOT / "scripts" / "build_replay_io_diag.sh")],
                           cwd=ROOT, check=True)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise RuntimeError(f"diagnostic helper is not executable: {binary}")

    def helper_ack(self, expected, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.helper is None:
                raise RuntimeError("diagnostic helper was not started")
            if self.helper.poll() is not None:
                raise RuntimeError(f"diagnostic helper exited with {self.helper.returncode}; see replay-io-helper.log")
            ready, _, _ = select.select([self.helper.stdout.fileno()], [], [], 0.05)
            if not ready:
                continue
            chunk = os.read(self.helper.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("diagnostic helper acknowledgement pipe closed")
            self.helper_buffer += chunk
            while b"\n" in self.helper_buffer:
                raw, self.helper_buffer = self.helper_buffer.split(b"\n", 1)
                try:
                    message = json.loads(raw)
                except json.JSONDecodeError as error:
                    raise RuntimeError(f"invalid helper acknowledgement: {raw!r}") from error
                if message.get("event") == expected:
                    return message
                raise RuntimeError(f"expected helper {expected}, got {message}")
        raise TimeoutError(f"diagnostic helper {expected} acknowledgement timed out")

    def start(self, pid):
        super().start(pid)
        if self.mode == "none":
            return
        command = [str(ROOT / "scripts" / "replay_io_diag"), "--pid", str(pid),
                   "--output", str(self.output),
                   "--major", os.environ.get("BLOCKS_DIAG_MAJOR", "253"),
                   "--minor", os.environ.get("BLOCKS_DIAG_MINOR", "1")]
        command.extend(["--profile", self.profile])
        self.helper_log = (self.output / "replay-io-helper.log").open("x")
        self.helper = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=self.helper_log, start_new_session=True)
        details = {"kind": "replay_io_diag", "pid": self.helper.pid, "command": command,
                   "started_monotonic_ns": time.monotonic_ns()}
        self.metadata["monitors"].append(details)
        self.helper_ack("ready")
        self.observe_replay_threads()
        self.metadata["status"] = "ready"
        self.save()

    def enable(self):
        super().enable()
        if self.helper is None:
            return
        self.helper.stdin.write(b"enable\n")
        self.helper.stdin.flush()
        message = self.helper_ack("enabled")
        self.helper_enabled = True
        self.observe_replay_threads()
        self.metadata["diagnostic_window"] = {"enabled": message}
        self.save()

    def check(self, target):
        super().check(target)
        if self.helper is not None and self.helper.poll() is not None and target.poll() is None:
            raise RuntimeError("diagnostic helper exited while replay was running; see replay-io-helper.log")
        self.observe_replay_threads()

    def stop_helper(self, strict):
        errors = []
        if self.helper is None:
            return errors
        try:
            if self.helper.poll() is None and self.helper_enabled:
                self.helper.stdin.write(b"disable\n")
                self.helper.stdin.flush()
                self.helper_ack("disabled")
            if self.helper.poll() is None:
                self.helper.stdin.close()
                self.helper.wait(timeout=self.timeout)
            if self.helper.returncode:
                errors.append(f"diagnostic helper exited with {self.helper.returncode}")
            if strict and self.helper_enabled:
                path = self.output / "io_diag.json"
                if not path.is_file() or not path.stat().st_size:
                    errors.append("missing io_diag.json")
                else:
                    data = json.loads(path.read_text())
                    if data.get("schema") != "replay-io-diag-v2":
                        errors.append("unexpected io_diag schema")
                    if data.get("diagnostic_profile") != self.profile:
                        errors.append("diagnostic profile differs from requested profile")
                    if data.get("filemap_spin_schema") != "filemap-spin-diag-v1":
                        errors.append("missing filemap spin schema link")
                    if self.profile == "full" and not data.get("offcpu"):
                        errors.append("off-CPU capture has no completed intervals")
                    if self.profile == "full" and not data.get("block_latency"):
                        errors.append("block capture has no completed read/write requests")
                    drops = data.get("drops", {})
                    expected_drops = {"offcpu_stack", "offcpu_start_map", "offcpu_stat_map",
                                      "io_start_map", "io_stat_map"}
                    if set(drops) != expected_drops:
                        errors.append(f"missing or unknown diagnostic drop counters: {drops}")
                    elif any(drops.values()):
                        errors.append(f"incomplete diagnostic stack/map capture: {drops}")
                    if data.get("target_tgid") != self.metadata.get("target_pid"):
                        errors.append("diagnostic target TGID differs from replay PID")
                    enabled = self.metadata.get("diagnostic_window", {}).get("enabled", {})
                    window = data.get("window", {})
                    if enabled.get("monotonic_ns") != window.get("enabled_monotonic_ns"):
                        errors.append("diagnostic enable timestamp mismatch")
                    filemap_path = self.output / "filemap_spin_diag.json"
                    filemap_data = None
                    if not filemap_path.is_file():
                        errors.append("missing filemap_spin_diag.json")
                    else:
                        from filemap_spin_validate import (validate_filemap_contention,
                                                           validate_filemap_spin)
                        filemap_data = json.loads(filemap_path.read_text())
                        if filemap_data.get("target_tgid") != self.metadata.get("target_pid"):
                            errors.append("filemap target TGID differs from replay PID")
                        if filemap_data.get("contention_enabled") != (self.profile != "filemap"):
                            errors.append("filemap contention switch differs from requested profile")
                        errors.extend(f"filemap: {error}" for error in
                                      validate_filemap_spin(filemap_data))
                        if self.profile != "filemap":
                            errors.extend(f"filemap contention: {error}" for error in
                                          validate_filemap_contention(filemap_data))
                    self.metadata["diagnostic_summary"] = {
                        "offcpu_stack_groups": len(data.get("offcpu", [])),
                        "block_groups": len(data.get("block_latency", [])),
                        "offcpu_pending_starts": data.get("offcpu_pending_starts"),
                        "io_inflight_at_stop": data.get("io_inflight_at_stop"),
                        "drops": drops,
                        "filemap_spin": {
                            "entries": filemap_data.get("entries"),
                            "completed": filemap_data.get("completed"),
                            "pending": filemap_data.get("pending_start_records"),
                            "groups": filemap_data.get("groups"),
                            "drops": filemap_data.get("drops"),
                            "contention_groups": len(filemap_data.get("contention", {}).get("groups", [])),
                            "contention_drops": filemap_data.get("contention", {}).get("drops"),
                        } if filemap_data is not None else None,
                    }
        except (OSError, subprocess.TimeoutExpired, TimeoutError, RuntimeError,
                json.JSONDecodeError) as error:
            errors.append(f"diagnostic helper shutdown/validation: {error}")
            if self.helper.poll() is None:
                try:
                    os.killpg(self.helper.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.helper.wait()
        finally:
            if self.helper_log is not None:
                self.helper_log.close()
                self.helper_log = None
        return errors

    def close(self, strict=False):
        if self.closed:
            return
        # Preserve earlier startup/enable failures: PerfMonitor.close replaces
        # its error list, so helper errors must be merged only afterwards.
        self.observe_replay_threads()
        prior_errors = list(self.metadata.get("errors", []))
        helper_errors = self.stop_helper(strict)
        super().close(strict=False)
        errors = [*prior_errors, *self.metadata.get("errors", []), *helper_errors]
        self.metadata["errors"] = list(dict.fromkeys(errors))
        if self.metadata["errors"]:
            self.metadata["status"] = "failed"
        elif strict and self.mode != "none":
            # The base was called non-strict so both helper and perf errors could
            # be merged; a successful strict outer close is still complete.
            self.metadata["status"] = "complete"
        self.save()
        if strict and self.metadata["errors"]:
            raise RuntimeError("; ".join(self.metadata["errors"]))


def run_arm():
    import a_bench_blocks
    a_bench_blocks.PerfMonitor = ReplayIoMonitor
    sys.argv = [str(ROOT / "bench" / "a_bench_blocks.py"), *sys.argv[2:]]
    a_bench_blocks.main()


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--arm":
        run_arm()
        return
    raise SystemExit("internal wrapper: invoke through a_single_policy_compare.sh with --arm")


if __name__ == "__main__":
    main()
