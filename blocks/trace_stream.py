#!/usr/bin/env python3
"""Bounded trace feeder (outside the workload cgroup) and backing-I/O worker.

The standalone replay_*.py entry points are unchanged. This transport reuses
their parsers, address mappings and I/O functions, without opening trace files
or building an address map in the measured worker.
"""

import argparse
import json
import math
import multiprocessing
import os
from pathlib import Path
import pickle
import resource
import select
import struct
import sys
import time

MAGIC = b"CEXTIN01"
RECORD = struct.Struct("<QQdQ")  # byte offset, byte length, relative seconds, flags
COUNT = struct.Struct("<I")
BATCH_RECORDS = 2048
MAX_FOOTER_BYTES = 16384
WRITE, START, END = 1, 2, 4
TASK_GENERIC = 1 << 63
IO_RESULT = struct.Struct("<BqI")  # success, I/O calls, error-message bytes
PROTOCOL = "external-batched-v1"


_PROCESS_IO = None


def _init_process_io(dataset, fd, chunk, write_buf):
    global _PROCESS_IO
    import replay_msr as msr
    import replay_fiu as fiu
    import replay_baleen as baleen
    _PROCESS_IO = dataset, fd, chunk, write_buf, msr, fiu, baleen


def _process_transfer(item):
    dataset, fd, chunk, write_buf, msr, fiu, baleen = _PROCESS_IO
    spans, write, _, _ = item
    calls = 0
    for offset, size in spans:
        if dataset == "msr":
            calls += msr.transfer(fd, offset, size, write_buf if write else None, chunk)
        elif dataset == "fiu":
            fiu.transfer_page(fd, offset, write_buf if write else None)
        elif write:
            baleen.write_range(fd, offset, size, chunk, write_buf)
        else:
            baleen.read_range(fd, offset, size, chunk)
    return calls


def _read_exact_fd(fd, count, eof_ok=False):
    data = bytearray()
    while len(data) < count:
        block = os.read(fd, count - len(data))
        if not block:
            if eof_ok and not data:
                return None
            raise EOFError("I/O process channel closed unexpectedly")
        data.extend(block)
    return data


def _read_frame(fd):
    size, = COUNT.unpack(_read_exact_fd(fd, COUNT.size))
    return _read_exact_fd(fd, size)


def _write_frame(fd, payload):
    if payload is None:
        write_all(fd, COUNT.pack(0))
    else:
        write_all(fd, COUNT.pack(len(payload)) + payload)


def _process_worker(dataset, fd, chunk, write_buf, command_fd, result_fd, inherited_fds):
    for inherited in inherited_fds:
        if inherited not in (command_fd, result_fd):
            try:
                os.close(inherited)
            except OSError:
                pass
    _init_process_io(dataset, fd, chunk, write_buf)
    while True:
        if dataset in ("msr", "fiu"):
            data = _read_exact_fd(command_fd, RECORD.size, eof_ok=True)
            if data is None:
                return
            offset, size, relative, flags = RECORD.unpack(data)
            if flags & TASK_GENERIC:
                item = pickle.loads(_read_exact_fd(command_fd, size))
            else:
                if size == 0:
                    return
                item = ((offset, size),), bool(flags & WRITE), relative, bool(flags & START)
        else:
            header = _read_exact_fd(command_fd, COUNT.size, eof_ok=True)
            if header is None:
                return
            size, = COUNT.unpack(header)
            if size == 0:
                return
            item = pickle.loads(_read_exact_fd(command_fd, size))
        try:
            result = IO_RESULT.pack(1, _process_transfer(item), 0)
        except BaseException as exc:
            message = f"{type(exc).__name__}: {exc}".encode()
            result = IO_RESULT.pack(0, 0, len(message)) + message
        write_all(result_fd, result)


class _ProcessWorkers:
    """Long-lived forked I/O workers with no executor management thread."""

    def __init__(self, count, dataset, fd, chunk, write_buf):
        self._dataset = dataset
        self._processes = []
        self._channels = []
        self._fds = set()
        pipes = []
        try:
            for _ in range(count):
                command_read, command_write = os.pipe()
                result_read, result_write = os.pipe()
                pipes.append((command_read, command_write, result_read, result_write))
                self._fds.update((command_read, command_write, result_read, result_write))
            inherited = [channel for pipe in pipes for channel in pipe]
            context = multiprocessing.get_context("fork")
            for index, (command_read, _, _, result_write) in enumerate(pipes):
                process = context.Process(
                    target=_process_worker,
                    args=(dataset, fd, chunk, write_buf, command_read, result_write, inherited),
                    name=f"blocks-io-{index}")
                process.start()
                self._processes.append(process)
            for command_read, command_write, result_read, result_write in pipes:
                os.close(command_read)
                os.close(result_write)
                self._fds.remove(command_read)
                self._fds.remove(result_write)
                self._channels.append((command_write, result_read))
        except BaseException:
            self._close_fds()
            self._terminate()
            raise

    def _close_fds(self):
        for channel in list(self._fds):
            try:
                os.close(channel)
            except OSError:
                pass
        self._fds.clear()

    def _terminate(self):
        for process in self._processes:
            if process.is_alive():
                process.terminate()
        for process in self._processes:
            process.join()

    def submit(self, worker, item):
        if self._dataset in ("msr", "fiu"):
            spans, write, relative, start = item
            if len(spans) == 1:
                flags = (WRITE if write else 0) | (START if start else 0) | END
                write_all(self._channels[worker][0],
                          RECORD.pack(spans[0][0], spans[0][1], relative, flags))
            else:
                payload = pickle.dumps(item, protocol=4)
                write_all(self._channels[worker][0],
                          RECORD.pack(0, len(payload), 0.0, TASK_GENERIC) + payload)
        else:
            _write_frame(self._channels[worker][0], pickle.dumps(item, protocol=4))

    def finish(self, worker):
        data = _read_exact_fd(self._channels[worker][1], IO_RESULT.size)
        ok, calls, error_size = IO_RESULT.unpack(data)
        if not ok:
            message = _read_exact_fd(self._channels[worker][1], error_size).decode(errors="replace")
            raise RuntimeError(f"I/O process {worker} failed: {message}")
        return calls

    def ready(self, workers, block=False):
        """Wait for any pending result, including EOF from a failed child.

        Register only busy workers: an idle child's EOF must not cause a busy
        loop while waiting for a different request. poll has no FD_SETSIZE cap.
        """
        channels = {self._channels[w][1]: w for w in workers}
        if not channels:
            return []
        poller = select.poll()
        for fd in channels:
            poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)
        return [channels[fd] for fd, _ in poller.poll(None if block else 0)]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        normal = exc_type is None
        try:
            if normal:
                try:
                    for command, _ in self._channels:
                        if self._dataset in ("msr", "fiu"):
                            write_all(command, bytes(RECORD.size))
                        else:
                            _write_frame(command, None)
                except BaseException:
                    normal = False
                    raise
        finally:
            self._close_fds()
            if not normal:
                self._terminate()
            else:
                for process in self._processes:
                    process.join(timeout=10)
                self._terminate()
        if normal:
            failed = [process.exitcode for process in self._processes if process.exitcode != 0]
            if failed:
                raise RuntimeError(f"I/O processes exited abnormally: {failed}")
        return False


def replay_parallel(config, stream, fd, capacity, chunk, write_buf, started,
                    progress_interval):
    """Issue independent requests concurrently; serialize page-overlapping writes.

    The pending set is bounded by the worker count. All ranges belonging to a
    logical request execute on one worker in their original order.
    """
    import replay_fiu as fiu

    dataset = config["dataset"]
    workers = config["workers"]
    result = dict(requests=0, read_requests=0, write_requests=0,
                  bytes_read=0, bytes_written=0)
    ranges = source_requests = io_calls = 0
    wall_start = None
    page_size = os.sysconf("SC_PAGE_SIZE")

    def requests():
        nonlocal ranges, source_requests
        current = []
        current_write = None
        current_relative = 0.0
        current_start = False
        for offset, size, relative, flags in stream:
            if flags & ~(WRITE | START | END) or size <= 0 or offset + size > capacity:
                raise ValueError("invalid input range/flags or backing is too small")
            if dataset == "fiu" and size != fiu.FIU_PAGE_SIZE:
                raise ValueError("FIU record must be one expanded page")
            if flags & START:
                if current:
                    raise ValueError("new request started before previous request ended")
                source_requests += 1
            elif not current and dataset != "fiu":
                raise ValueError("request range missing START flag")
            write = bool(flags & WRITE)
            if current and write != current_write:
                raise ValueError("mixed read/write ranges within one request")
            if not current:
                current_write = write
                current_relative = relative
                current_start = bool(flags & START)
            current.append((offset, size))
            ranges += 1
            if dataset == "fiu" or flags & END:
                yield tuple(current), current_write, current_relative, current_start
                current = []
        if current:
            raise ValueError("incomplete request in trace input")

    def overlaps_with_write(a, b):
        if not (a[1] or b[1]):
            return False
        for x, xn in a[0]:
            for y, yn in b[0]:
                if x // page_size <= (y + yn - 1) // page_size and y // page_size <= (x + xn - 1) // page_size:
                    return True
        return False

    def finish(entry):
        nonlocal io_calls
        worker, item = entry
        io_calls += pool.finish(worker)
        free_workers.append(worker)
        spans, write, _, _ = item
        result["requests"] += 1
        result["write_requests" if write else "read_requests"] += 1
        result["bytes_written" if write else "bytes_read"] += sum(size for _, size in spans)
        if progress_interval and result["requests"] % progress_interval == 0:
            print(f"[progress] requests={result['requests']:,}, "
                  f"elapsed={time.monotonic() - started:.1f}s", flush=True)

    pending = []

    def collect(block=False):
        ready = set(pool.ready((entry[0] for entry in pending), block=block))
        for entry in pending[:]:
            if entry[0] in ready:
                # Free the slot/dependency only after a successful completion.
                finish(entry)
                pending.remove(entry)

    with _ProcessWorkers(workers, dataset, fd, chunk, write_buf) as pool:
        free_workers = list(range(workers))
        for item in requests():
            if item[3] and config["realtime"]:
                if not math.isfinite(item[2]):
                    raise ValueError("non-finite trace timestamp")
                if wall_start is None:
                    wall_start = time.monotonic()
                delay = item[2] / config["speedup"] - (time.monotonic() - wall_start)
                if delay > 0:
                    time.sleep(delay)
            collect()
            # Do not bypass this trace request while its dependencies remain.
            # Consume other completions too, instead of blocking on one pipe.
            while any(overlaps_with_write(entry[1], item) for entry in pending):
                collect(block=True)
            while not free_workers:
                collect(block=True)
            worker = free_workers.pop(0)
            pool.submit(worker, item)
            pending.append((worker, item))
        while pending:
            collect(block=True)
    return result, ranges, source_requests, io_calls


def cgroup_path():
    for line in Path("/proc/self/cgroup").read_text().splitlines():
        if line.startswith("0::"):
            return line[3:]
    raise RuntimeError("cgroup v2 membership unavailable")


def require_outside(target_name):
    current = cgroup_path()
    target = "/" + target_name.strip("/")
    if current == target or current.startswith(target + "/"):
        raise RuntimeError("trace input must run outside the workload cgroup")
    return current


def ranges_with_flags(ranges, write, relative_time):
    """One-range lookahead, not a list proportional to request size."""
    it = iter(ranges)
    first = True
    current = next(it, None)
    while current is not None:
        following = next(it, None)
        offset, size = current
        if offset < 0 or size <= 0 or offset + size > 2**63 - 1:
            raise ValueError("invalid trace byte range")
        flags = (WRITE if write else 0) | (START if first else 0)
        if following is None:
            flags |= END
        yield offset, size, relative_time, flags
        first, current = False, following


def trace_records(config, summary):
    """Expand only in the feeder. Limits retain each format's original units."""
    files = [e["path"] for e in config["traces"]]
    limit = config["max_events"]
    realtime = config["realtime"]
    first_ts = previous_ts = None
    summary.update(source_requests=0, records=0, skipped_requests=0,
                   timestamp_regressions=0, compact_ids=None)
    dataset = config["dataset"]
    if dataset == "msr":
        import replay_msr as source
        for req in source.iter_requests(files[0], limit):
            ts = req["timestamp"]
            if first_ts is None:
                first_ts = ts
            if previous_ts is not None and ts < previous_ts:
                summary["timestamp_regressions"] += 1
            previous_ts = ts
            relative = (ts - first_ts) / source.TICKS_PER_SECOND if realtime else 0.0
            summary["source_requests"] += 1
            summary["records"] += 1
            yield from ranges_with_flags([(req["offset"], req["size"])],
                                         req["operation"] == "Write" and not config["read_only"], relative)
        return

    if dataset == "fiu":
        import replay_fiu as source
        for path in files:
            with open(path, "r", errors="ignore") as stream:
                for line in stream:
                    req = source.parse_fiu_line(line)
                    if req is None:
                        continue
                    ts, lba, blocks, write = req
                    if first_ts is None:
                        first_ts = ts
                    relative = (ts - first_ts) / 1_000_000_000 if realtime else 0.0
                    summary["source_requests"] += 1
                    ranges = ((page * source.FIU_BLOCK_SIZE, source.FIU_PAGE_SIZE)
                              for page in source.expand_to_pages(lba, blocks))
                    for record in ranges_with_flags(ranges, write and not config["read_only"], relative):
                        summary["records"] += 1
                        yield record
                        if limit and summary["records"] >= limit:
                            return
        return

    if dataset != "baleen":
        raise ValueError(f"unsupported dataset: {dataset}")
    import replay_baleen as source
    mapper = None if config["address_mode"] == "raw" else source.CompactIdMap()
    ranges = source.get_range_iterator(config["address_mode"])
    for path in files:
        with open(path, "r", errors="ignore") as stream:
            for line in stream:
                req = source.parse_baleen_line(line)
                if req is None:
                    continue
                action = source.classify_op(req["op_name"], config["unknown_policy"])
                if action == "skip":
                    summary["skipped_requests"] += 1
                    continue
                if first_ts is None:
                    first_ts = req["op_time"]
                relative = req["op_time"] - first_ts if realtime else 0.0
                summary["source_requests"] += 1
                for record in ranges_with_flags(
                        ranges(req, config["block_size"], config["segment_size"], mapper),
                        action == "write", relative):
                    summary["records"] += 1
                    yield record
                summary["compact_ids"] = mapper.count if mapper is not None else None
                if limit and summary["source_requests"] >= limit:
                    return


def write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("trace pipe made no progress")
        view = view[n:]


def send_records(fd, records, summary, ready=None, emit=None):
    """One bounded batch plus the kernel pipe; backpressure stops parsing."""
    batch = bytearray()
    started = False
    if emit is None:
        emit = lambda data: write_all(fd, data)

    def start():
        nonlocal started
        if not started:
            if ready is not None:
                ready()
            emit(MAGIC)
            started = True

    for record in records:
        batch.extend(RECORD.pack(*record))
        if len(batch) == RECORD.size * BATCH_RECORDS:
            start()
            emit(COUNT.pack(BATCH_RECORDS))
            emit(batch)
            batch.clear()
    start()
    if batch:
        emit(COUNT.pack(len(batch) // RECORD.size))
        emit(batch)
    footer = json.dumps(summary).encode("utf-8")
    if len(footer) > MAX_FOOTER_BYTES:
        raise ValueError("trace stream footer too large")
    emit(COUNT.pack(0) + COUNT.pack(len(footer)) + footer)


class RecordStream:
    def __init__(self, fd):
        self.fd = fd
        self.summary = None
        self.receive_seconds = 0.0
        self.batches = 0

    def read_exact(self, count):
        parts = bytearray()
        started = time.monotonic()
        try:
            while len(parts) < count:
                block = os.read(self.fd, count - len(parts))
                if not block:
                    raise EOFError("truncated trace input (missing batch or success footer)")
                parts.extend(block)
            return parts
        finally:
            # Receive/copy time, NOT a claim of pure off-CPU waiting.
            self.receive_seconds += time.monotonic() - started

    def __iter__(self):
        if self.read_exact(len(MAGIC)) != MAGIC:
            raise ValueError("unsupported trace stream protocol")
        while True:
            count, = COUNT.unpack(self.read_exact(COUNT.size))
            if not count:
                size, = COUNT.unpack(self.read_exact(COUNT.size))
                if size > MAX_FOOTER_BYTES:
                    raise ValueError("oversized trace footer")
                self.summary = json.loads(self.read_exact(size))
                return
            if count > BATCH_RECORDS:
                raise ValueError("oversized trace input batch")
            self.batches += 1
            yield from RECORD.iter_unpack(self.read_exact(count * RECORD.size))


def replay_stream(config, input_fd=0, progress_interval=None):
    import replay_msr as msr
    import replay_fiu as fiu
    import replay_baleen as baleen
    dataset = config["dataset"]
    expected = "/" + config["cgroup_name"].strip("/")
    if cgroup_path() != expected:
        raise RuntimeError("I/O worker is not in the configured workload cgroup")
    stream = RecordStream(input_fd)
    chunk = fiu.FIU_PAGE_SIZE if dataset == "fiu" else config["chunk_size"]
    if chunk <= 0 or not math.isfinite(config["speedup"]) or config["speedup"] <= 0:
        raise ValueError("invalid chunk size or replay speedup")
    readonly = config["read_only"] and dataset != "baleen"
    fd = msr.open_backing(config["backing"], os.O_RDONLY if readonly else os.O_RDWR)
    result = dict(requests=0, read_requests=0, write_requests=0,
                  bytes_read=0, bytes_written=0)
    ranges = source_requests = io_calls = 0
    if progress_interval is None:
        progress_interval = 1_000_000 if dataset == "fiu" else 100_000
    started = time.monotonic()
    wall_start = None
    try:
        capacity = os.fstat(fd).st_size
        write_buf = bytes(chunk)
        if config["random_advice"]:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)
        workers = config.get("workers", 1)
        if workers < 1:
            raise ValueError("workers must be positive")
        records = stream
        if workers > 1:
            result, ranges, source_requests, io_calls = replay_parallel(
                config, stream, fd, capacity, chunk, write_buf, started, progress_interval)
            records = ()
        for offset, size, relative, flags in records:
            if flags & ~(WRITE | START | END) or size <= 0 or offset + size > capacity:
                raise ValueError("invalid input range/flags or backing is too small")
            if flags & START:
                source_requests += 1
                if config["realtime"]:
                    if not math.isfinite(relative):
                        raise ValueError("non-finite trace timestamp")
                    if wall_start is None:
                        wall_start = time.monotonic()
                    delay = relative / config["speedup"] - (time.monotonic() - wall_start)
                    if delay > 0:
                        time.sleep(delay)
            write = bool(flags & WRITE)
            if dataset == "msr":
                io_calls += msr.transfer(fd, offset, size, write_buf if write else None, chunk)
            elif dataset == "fiu":
                if size != fiu.FIU_PAGE_SIZE:
                    raise ValueError("FIU record must be one expanded page")
                fiu.transfer_page(fd, offset, write_buf if write else None)
            elif write:
                baleen.write_range(fd, offset, size, chunk, write_buf)
            else:
                baleen.read_range(fd, offset, size, chunk)
            ranges += 1
            result["bytes_written" if write else "bytes_read"] += size
            if dataset == "fiu" or flags & END:
                result["requests"] += 1
                result["write_requests" if write else "read_requests"] += 1
                if progress_interval and result["requests"] % progress_interval == 0:
                    print(f"[progress] requests={result['requests']:,}, "
                          f"elapsed={time.monotonic() - started:.1f}s", flush=True)
        if stream.summary is None or stream.summary["records"] != ranges or (
                stream.summary["source_requests"] != source_requests):
            raise ValueError("trace input counters do not match executed records")
        if dataset != "fiu" and result["requests"] != source_requests:
            raise ValueError("incomplete request in trace input")
        if config["fsync_at_end"]:
            os.fsync(fd)
    finally:
        os.close(fd)
    elapsed = time.monotonic() - started
    result.update(elapsed_seconds=elapsed, request_rate=result["requests"] / elapsed,
                  input_receive_seconds=stream.receive_seconds, input_batches=stream.batches,
                  input_protocol=PROTOCOL)
    if dataset == "msr":
        result.update(io_calls=io_calls, timestamp_regressions=stream.summary["timestamp_regressions"])
    elif dataset == "fiu":
        result.update(page_events=ranges, trace_lines=source_requests,
                      reads=result["read_requests"], writes=result["write_requests"],
                      throughput=ranges / elapsed, elapsed=elapsed)
    else:
        result.update(ranges=ranges, skipped_requests=stream.summary["skipped_requests"],
                      compact_ids=stream.summary["compact_ids"], elapsed=elapsed,
                      throughput=result["requests"] / elapsed)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("feed", "worker"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--stats", type=Path)
    parser.add_argument("--ready-fd", type=int)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["config"]
    if args.mode == "worker":
        print("[done] " + json.dumps(replay_stream(config)), flush=True)
        return
    if not args.stats:
        parser.error("feed requires --stats")
    membership = require_outside(config["cgroup_name"])
    os.sched_setaffinity(0, config["input_cpu_ids"])
    summary = {}
    started = time.monotonic()
    usage = resource.getrusage(resource.RUSAGE_SELF)
    status = "failed"
    error = None
    diagnostics = None
    relay_io_before = None

    def process_io():
        try:
            return {k: int(v) for k, v in
                    (line.split(':', 1) for line in Path('/proc/self/io').read_text().splitlines())}
        except (OSError, ValueError):
            return None

    def ready():
        if args.ready_fd is not None:
            write_all(args.ready_fd, b"1")
            os.close(args.ready_fd)
            args.ready_fd = None

    try:
        # Conversion is completed by the launcher BEFORE policy/perf startup.
        # This process only copies cached batches; never parse the source here.
        import convert_trace
        cached = convert_trace.lookup(config)
        if cached is None:
            raise RuntimeError("binary trace cache missing/stale; run convert_trace.py before replay")
        manifest, binary = cached
        if config.get("feeder_diagnostics", False):
            from feeder_diagnostics import FeederDiagnostics
            diagnostics = FeederDiagnostics(args.stats.with_suffix(".diagnostics.jsonl"), binary)
        relay_io_before = process_io()
        summary.update(convert_trace.relay(binary, manifest, 1, ready, diagnostics))
        status = "success"
    except BaseException as exc:
        error = str(exc) or type(exc).__name__
        raise
    finally:
        relay_io_after = process_io()
        if args.ready_fd is not None:
            os.close(args.ready_fd)
        end = resource.getrusage(resource.RUSAGE_SELF)
        stats = dict(summary, status=status, error=error, pid=os.getpid(), cgroup=membership,
                     cpu_ids=sorted(os.sched_getaffinity(0)), protocol=PROTOCOL,
                     batch_records=BATCH_RECORDS, record_bytes=RECORD.size,
                     elapsed_seconds=time.monotonic() - started,
                     user_cpu_seconds=end.ru_utime - usage.ru_utime,
                     system_cpu_seconds=end.ru_stime - usage.ru_stime,
                     max_rss_kib=end.ru_maxrss)
        if 'manifest' in locals():
            stats.update(input_source=convert_trace.CACHE_FORMAT,
                         binary_trace=str(binary), binary_sha256=manifest["binary_sha256"],
                         cache_key=manifest["cache_key"])
        # This file is written by the external feeder, never by the worker.
        stats['relay_process_io_delta'] = ({k: relay_io_after[k]-v
            if k in relay_io_after and relay_io_after[k] >= v else None
            for k, v in relay_io_before.items()}
            if relay_io_before is not None and relay_io_after is not None else None)
        if diagnostics:
            stats["diagnostics"] = diagnostics.finish(status)
        with args.stats.open("x") as out:
            json.dump(stats, out, indent=2)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, KeyError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
