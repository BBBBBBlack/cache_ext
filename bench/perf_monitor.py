"""PID-scoped perf collection with control acknowledgements before replay starts."""

import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import time

DEFAULT_EVENTS = ("filemap:mm_filemap_add_to_page_cache",
                  "filemap:mm_filemap_add_to_page_cache_prefetch")


class PerfMonitor:
    def __init__(self, output, mode, save_json, binary="perf", event="cycles", frequency=99,
                 tracepoints=DEFAULT_EVENTS, timeout=10):
        self.output, self.mode, self.save_json = Path(output), mode, save_json
        self.binary, self.event, self.frequency = binary, event, frequency
        self.tracepoints, self.timeout = tuple(tracepoints), timeout
        self.monitors = []
        self.closed = False
        self.metadata = {"mode": mode, "status": "disabled" if mode == "none" else "pending",
                         "scope": "replay PID including exec/startup and trace parsing; excludes preparation",
                         "note": "PID-scoped raw counts, not demand misses or cache hit rate",
                         "monitors": []}

    def save(self):
        self.save_json(self.output / "perf.json", self.metadata)

    def check_available(self):
        if self.mode == "none":
            return
        if not shutil.which(self.binary):
            raise RuntimeError(f"perf binary not found: {self.binary}")
        if self.mode in ("tracepoint", "both"):
            roots = [Path("/sys/kernel/tracing/events"), Path("/sys/kernel/debug/tracing/events")]
            for event in self.tracepoints:
                parts = event.split(":")
                if len(parts) != 2 or not all(parts) or any("/" in part or part in (".", "..") for part in parts):
                    raise ValueError(f"invalid tracepoint: {event}")
                if not any((root / parts[0] / parts[1] / "id").is_file() for root in roots):
                    raise RuntimeError(f"tracepoint unavailable/unreadable: {event}; choose perf_mode=record "
                                       "or explicitly supply supported --perf-tracepoints")

    def command(self, kind, pid, control, ack):
        common = ["-p", str(pid), "--delay=-1", f"--control=fd:{control},{ack}"]
        if kind == "record":
            return [self.binary, "record", "-g", "-e", self.event, "-F", str(self.frequency),
                    "-o", str(self.output / "perf.data"), *common]
        # These events execute in kernel context. Do not let perf silently
        # restrict them to userspace when kernel profiling is forbidden.
        events = ",".join(event + ":k" for event in self.tracepoints)
        return [self.binary, "stat", "-x,", "--no-big-num", "-e", events,
                "-o", str(self.output / "perf-stat.csv"), *common]

    def control(self, monitor, message):
        os.write(monitor["control"], (message + "\n").encode())
        deadline, response = time.monotonic() + self.timeout, b""
        while time.monotonic() < deadline:
            if monitor["process"].poll() is not None:
                raise RuntimeError(f"perf {monitor['kind']} exited before {message} acknowledgement; see perf logs")
            ready, _, _ = select.select([monitor["ack"]], [], [], 0.05)
            if ready:
                chunk = os.read(monitor["ack"], 4096)
                if not chunk:
                    raise RuntimeError("perf acknowledgement pipe closed")
                # Some perf versions include the terminating NUL in their ack.
                # A trailing NUL can arrive in the next read/control exchange.
                response = (response + chunk).lstrip(b"\0")
                if b"\n" in response:
                    line, rest = response.split(b"\n", 1)
                    if line == b"ack" and not rest.strip(b"\0"):
                        return
                    raise RuntimeError(f"unexpected perf acknowledgement: {response!r}")
        raise RuntimeError(f"perf {message} acknowledgement timed out")

    def start(self, pid):
        self.metadata["target_pid"] = pid
        kinds = [] if self.mode == "none" else ["record", "tracepoint"] if self.mode == "both" else [self.mode]
        self.save()
        for kind in kinds:
            ctl_read, ctl_write = os.pipe()
            ack_read, ack_write = os.pipe()
            process = None
            try:
                command = self.command(kind, pid, ctl_read, ack_write)
                with (self.output / f"perf-{kind}.log").open("x") as stream:
                    process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                               start_new_session=True, pass_fds=(ctl_read, ack_write),
                                               env={**os.environ, "LC_ALL": "C"})
                details = {"kind": kind, "pid": process.pid, "command": command,
                           "started_monotonic_ns": time.monotonic_ns()}
                self.monitors.append({"kind": kind, "process": process, "control": ctl_write,
                                      "ack": ack_read, "metadata": details})
                self.metadata["monitors"].append(details)
            finally:
                os.close(ctl_read)
                os.close(ack_write)
                if process is None:
                    os.close(ctl_write)
                    os.close(ack_read)
            self.save()
            # Acknowledgement proves perf has opened the events, not merely forked.
            self.control(self.monitors[-1], "disable")
        if kinds:
            self.metadata["status"] = "ready"
        self.save()

    def enable(self):
        for monitor in self.monitors:
            self.control(monitor, "enable")
            monitor["metadata"]["enabled_monotonic_ns"] = time.monotonic_ns()
        if self.monitors:
            self.metadata["status"] = "enabled"
        self.save()

    def released(self):
        self.metadata["replay_released_monotonic_ns"] = time.monotonic_ns()
        self.save()

    def check(self, target):
        for monitor in self.monitors:
            if monitor["process"].poll() is not None and target.poll() is None:
                raise RuntimeError(f"perf {monitor['kind']} exited while replay was running")

    def close(self, strict=False):
        if self.closed:
            return
        errors = []
        for monitor in self.monitors:
            process = monitor["process"]
            interrupted = False
            try:
                if process.poll() is None:
                    try:
                        os.killpg(process.pid, signal.SIGINT)
                        interrupted = True
                    except ProcessLookupError:
                        pass
                try:
                    process.wait(timeout=self.timeout)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
                    errors.append(f"perf {monitor['kind']} shutdown timed out")
                monitor["metadata"].update(exit_code=process.returncode, shutdown_sigint=interrupted,
                                           stopped_monotonic_ns=time.monotonic_ns())
                # perf may re-raise SIGINT after flushing its output successfully.
                expected = (0, -signal.SIGINT, 128 + signal.SIGINT) if interrupted else (0,)
                if process.returncode not in expected:
                    errors.append(f"perf {monitor['kind']} exited with {process.returncode}")
            except OSError as error:
                errors.append(f"perf {monitor['kind']} cleanup: {error}")
            finally:
                for name in ("control", "ack"):
                    try:
                        os.close(monitor[name])
                    except OSError as error:
                        errors.append(f"perf {monitor['kind']} close {name}: {error}")
        self.closed = True
        try:
            if strict and self.mode in ("tracepoint", "both"):
                path = self.output / "perf-stat.csv"
                text = path.read_text() if path.exists() else ""
                if not text.strip() or "<not supported>" in text or "<not counted>" in text:
                    errors.append("perf stat has missing/unsupported/uncounted events; see perf-stat.csv")
            if strict and self.mode in ("record", "both"):
                path = self.output / "perf.data"
                if not path.exists() or path.stat().st_size == 0:
                    errors.append("perf record produced no data file")
        except OSError as error:
            errors.append(f"perf output validation: {error}")
        if self.mode != "none":
            self.metadata["status"] = "failed" if errors else "complete" if strict else "aborted"
        self.metadata["errors"] = errors
        self.save()
        if strict and errors:
            raise RuntimeError("; ".join(errors))
