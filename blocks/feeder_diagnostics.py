"""Opt-in batch measurements, buffered until feeder completion."""
import json
from pathlib import Path
import resource
import time
from input_memory_diagnostics import input_residency, memory_environment


class FeederDiagnostics:
    def __init__(self, path, binary=None):
        self.path = Path(path)
        self.binary = binary
        self.next_residency_ns = 0
        self.read_ns = self.write_ns = self.batch_ns = self.processing_ns = 0
        self.batches = self.records = self.bytes = 0
        self.rows = []
        self.sample("initial")

    def sample(self, kind):
        now = time.monotonic_ns()
        u = resource.getrusage(resource.RUSAGE_SELF)
        errors = {}
        io = sched = None
        try:
            io = {k: int(v) for k, v in
                  (line.split(":", 1) for line in Path("/proc/self/io").read_text().splitlines())}
        except (OSError, ValueError) as exc:
            errors["io"] = str(exc)
        try:
            values = list(map(int, Path("/proc/self/schedstat").read_text().split()))
            sched = dict(zip(("runtime_ns", "runqueue_wait_ns", "timeslices"), values))
        except (OSError, ValueError) as exc:
            errors["schedstat"] = str(exc)
        environment = memory_environment()
        residency = None
        if self.binary is not None and (now >= self.next_residency_ns or kind == "final"):
            residency = input_residency(self.binary)
            self.next_residency_ns = time.monotonic_ns() + 10_000_000_000
        self.rows.append(dict(kind=kind, monotonic_ns=now, batches=self.batches,
            records=self.records, payload_bytes=self.bytes,
            file_read_wall_ns=self.read_ns, pipe_write_wall_ns=self.write_ns,
            batch_wall_ns=self.batch_ns, processing_wall_ns=self.processing_ns,
            user_cpu_s=u.ru_utime, system_cpu_s=u.ru_stime,
            minor_faults=u.ru_minflt, major_faults=u.ru_majflt,
            voluntary_switches=u.ru_nvcsw, involuntary_switches=u.ru_nivcsw,
            io=io, schedstat=sched, errors=errors, environment=environment,
            input_residency=residency, snapshot_duration_ns=time.monotonic_ns()-now))
        self.next_ns = time.monotonic_ns() + 1_000_000_000

    def begin_batch(self):
        return time.monotonic_ns(), self.read_ns, self.write_ns

    def end_batch(self, start, count, size):
        now = time.monotonic_ns()
        duration = now - start[0]
        self.batch_ns += duration
        self.processing_ns += duration - (self.read_ns - start[1]) - (self.write_ns - start[2])
        self.batches += 1
        self.records += count
        self.bytes += size
        if now >= self.next_ns:
            self.sample("periodic")

    def finish(self, status):
        self.sample("final")
        # No diagnostic disk writes while feeding. A blocked batch may make
        # windows longer than 1s; timestamps record their actual boundaries.
        with self.path.open("x") as stream:
            for row in self.rows:
                stream.write(json.dumps(row) + "\n")
        return dict(path=str(self.path), status=status, interval_seconds=1,
            residency_interval_seconds=10, residency_method="read-only mmap + mincore; no populate/lock/touch",
            samples=len(self.rows), scope="external feeder; includes startup/gate pipe waits",
            timing="cumulative wall times, not CPU; processing includes hash/framing and scheduling; "
                   "CPU and schedstat overlap wall time; align by monotonic_ns",
            schedstat_note="runqueue_wait may be zero when kernel schedstats are disabled")
