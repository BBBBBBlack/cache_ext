"""Low-frequency host diagnostics, called only by the external experiment parent."""
import json
import os
from pathlib import Path
import time


FILES = ('meminfo', 'vmstat', 'zoneinfo', 'buddyinfo', 'stat', 'diskstats',
         'pressure/memory', 'pressure/io', 'pressure/cpu', 'self/cgroup',
         'sys/vm/min_free_kbytes', 'sys/vm/watermark_scale_factor',
         'sys/vm/watermark_boost_factor', 'sys/vm/dirty_ratio',
         'sys/vm/dirty_background_ratio', 'sys/vm/dirty_bytes',
         'sys/vm/dirty_background_bytes')


class HostSnapshots:
    """Preparation checkpoints plus ~1Hz polling for the first 45 replay seconds.

    No background thread, BPF, mincore, trace reads, or workload-path hooks.
    Missed polling deadlines are skipped, never caught up in a burst.
    """
    def __init__(self, output, proc_root=Path('/proc'), clock=time.monotonic_ns):
        self.stream = Path(output).open('x')
        self.proc_root = Path(proc_root)
        self.clock = clock
        self.release_ns = None
        self.next_second = 1
        self.snapshots = 0
        self.collection_ns = 0
        self.closed = False

    def emit(self, record):
        self.stream.write(json.dumps(record, separators=(',', ':')) + '\n')
        self.stream.flush()

    def capture(self, kind, scheduled_second=None):
        started = self.clock()
        files, errors = {}, {}
        for name in FILES:
            try:
                files[name] = (self.proc_root / name).read_text()
            except OSError as error:
                errors[name] = str(error)
        self.emit(dict(schema_version=1, kind=kind, owner_pid=os.getpid(),
                       unix_ns=time.time_ns(), monotonic_ns=started,
                       release_monotonic_ns=self.release_ns,
                       elapsed_s=None if self.release_ns is None else
                           (started-self.release_ns)/1e9,
                       scheduled_second=scheduled_second, files=files, errors=errors,
                       read_duration_ns=self.clock()-started))
        self.snapshots += 1
        self.collection_ns += self.clock()-started

    def released(self, timestamp_ns):
        self.release_ns = timestamp_ns
        self.emit(dict(schema_version=1, kind='worker_release',
                       monotonic_ns=timestamp_ns, duration_s=45, interval_s=1))

    def poll(self):
        if self.closed or self.release_ns is None:
            return
        elapsed = (self.clock()-self.release_ns)/1e9
        if self.next_second <= elapsed <= 45:
            self.capture('periodic', self.next_second)
            self.next_second = int((self.clock()-self.release_ns)/1e9) + 1

    def close(self):
        if self.closed:
            return
        try:
            self.emit(dict(schema_version=1, kind='collector_end',
                           monotonic_ns=self.clock(), snapshots=self.snapshots,
                           collection_ns=self.collection_ns))
        finally:
            self.closed = True
            self.stream.close()
