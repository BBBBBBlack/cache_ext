"""Follow flushed My-YCSB Trace boundaries from outside the workload cgroup."""
import json
import os
from pathlib import Path
import re
import sys
import threading

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'blocks'))
from host_snapshots import HostSnapshots


def kswapd_ticks(proc):
    """Identify per-node kswapd tasks by PID and start time. Empty if hidden."""
    ticks = {}
    for path in proc.glob('[0-9]*/stat'):
        try:
            fields = path.read_text(errors='replace').split()
        except OSError:
            continue
        if len(fields) >= 22 and re.fullmatch(r'\(kswapd\d+\)', fields[1]):
            ticks[fields[0] + '/' + fields[21]] = int(fields[13]) + int(fields[14])
    return ticks


class TwitterHost:
    """Use blocks captures at 1 Hz until Trace end, without the 45 s replay limit."""
    def __init__(self, io_log, output):
        self.io_log = Path(io_log)
        self.output = Path(output)
        self.stop = threading.Event()
        self.error = None
        self.thread = threading.Thread(target=self._run, name='twitter-host', daemon=True)

    def start(self):
        self.thread.start()

    def cancel(self):
        self.stop.set()
        self.thread.join()

    def close(self):
        self.cancel()
        if self.error:
            raise RuntimeError(f'Host snapshot failure: {self.error}') from self.error

    def _run(self):
        try:
            host = HostSnapshots(self.output)
            try:
                self._follow(host)
            finally:
                host.close()
        except Exception as exc:
            self.error = exc

    def _follow(self, host):
        offset = 0
        start = None
        next_second = 1
        while True:
            done = self.stop.is_set()
            # Each record is flushed by My-YCSB. Leave partial lines for the next poll.
            if self.io_log.exists() and self.io_log.stat().st_size > offset:
                with self.io_log.open('rb') as stream:
                    stream.seek(offset)
                    for line in stream:
                        if not line.endswith(b'\n'):
                            break
                        offset += len(line)
                        event = json.loads(line)
                        if event.get('event') != 'snapshot' or event['stage'] != 'Trace':
                            continue
                        boundary = event['boundary']
                        if boundary == 'begin':
                            start = host.release_ns = event['mono_ns']
                        if boundary in ('begin', 'end'):
                            host.capture('trace_' + boundary)
                            host.emit(dict(kind='trace_marker', boundary=boundary,
                                           monotonic_ns=event['mono_ns'], clock_ticks=os.sysconf('SC_CLK_TCK'),
                                           kswapd_ticks=kswapd_ticks(host.proc_root)))
                            if boundary == 'end':
                                return
            if done:
                raise RuntimeError('no complete Trace stage')
            if start is not None and host.clock() - start >= next_second * 10**9:
                host.capture('periodic', next_second)
                next_second = (host.clock() - start) // 10**9 + 1
            self.stop.wait(0.05)
