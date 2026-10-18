#!/usr/bin/env python3
"""Replay one MSR Cambridge logical-volume trace using buffered file I/O.

Format: Timestamp,Hostname,DiskNumber,Type,Offset,Size,ResponseTime.
Offsets/sizes are bytes; timestamps and response times are 100 ns ticks.
ResponseTime is source-system metadata, not a delay to reproduce.
"""

import argparse
import csv
import json
import math
import os
from pathlib import Path
import stat
import sys
import time

TICKS_PER_SECOND = 10_000_000
HEADER = ["Timestamp", "Hostname", "DiskNumber", "Type", "Offset", "Size", "ResponseTime"]


def parse_msr_row(row):
    if not row or not any(value.strip() for value in row):
        return None
    row = [value.strip() for value in row]
    if row == HEADER:
        return None
    if len(row) != 7:
        raise ValueError("expected seven CSV fields")
    ts, host, disk, op, offset, size, response = row
    req = dict(timestamp=int(ts), hostname=host, disk=int(disk),
               operation=op, offset=int(offset), size=int(size),
               response_time=int(response))
    if not host or op not in ("Read", "Write"):
        raise ValueError("expected a hostname and Read/Write operation")
    if any(req[key] < 0 for key in ("timestamp", "disk", "offset", "response_time")):
        raise ValueError("negative timestamp, disk, offset or response time")
    if req["size"] <= 0 or req["offset"] + req["size"] > 2**63 - 1:
        raise ValueError("invalid size or file offset overflow")
    return req


def parse_msr_line(line):
    return parse_msr_row(next(csv.reader([line], strict=True)))


def select_trace(path, pattern=None):
    path = Path(path)
    if path.is_dir():
        files = sorted(p for p in path.glob(pattern or "*.csv")
                       if p.is_file() and p.name.endswith(".csv"))
        if len(files) != 1:
            raise ValueError(f"found {len(files)} traces; select ONE volume with --trace FILE "
                             "or --trace-glob (do not concatenate different volumes)")
        path = files[0]
    elif pattern:
        raise ValueError("--trace-glob requires a directory")
    if not path.is_file() or not path.name.endswith(".csv"):
        raise ValueError("expected an existing unpacked .csv trace")
    return path


def iter_requests(path, max_events=0):
    volume = None
    count = 0
    with open(path, "rt", encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        try:
            for row in reader:
                req = parse_msr_row(row)
                if req is None:
                    continue
                identity = (req["hostname"], req["disk"])
                if volume is not None and identity != volume:
                    raise ValueError("multiple logical volumes in one trace")
                volume = identity
                yield req
                count += 1
                if max_events and count >= max_events:
                    break
        except (ValueError, csv.Error) as exc:
            raise ValueError(f"{path}:{reader.line_num}: {exc}") from exc
    if not count:
        raise ValueError(f"no requests in {path}")


def scan_required_size(path, max_events=0, progress_interval=100000):
    result = dict(requests=0, read_requests=0, write_requests=0,
                  bytes_read=0, bytes_written=0, required_bytes=0,
                  page_references_4k=0, timestamp_regressions=0)
    previous = None
    for req in iter_requests(path, max_events):
        result["requests"] += 1
        write = req["operation"] == "Write"
        result["write_requests" if write else "read_requests"] += 1
        result["bytes_written" if write else "bytes_read"] += req["size"]
        end = req["offset"] + req["size"]
        result["required_bytes"] = max(result["required_bytes"], end)
        result["page_references_4k"] += (end - 1) // 4096 - req["offset"] // 4096 + 1
        if previous is not None and req["timestamp"] < previous:
            result["timestamp_regressions"] += 1
        if previous is None:
            result["first_timestamp"] = req["timestamp"]
            result["volume"] = [req["hostname"], req["disk"]]
        previous = req["timestamp"]
        result["last_timestamp"] = previous
        if progress_interval and result["requests"] % progress_interval == 0:
            print(f"[scan] requests={result['requests']:,}, required_bytes={result['required_bytes']:,}", flush=True)
    return result


def open_backing(path, flags):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError("backing must be a regular file, not a device or pipe")
    return fd


def prepare_backing_file(path, size_bytes, allocate=False):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fd = open_backing(path, os.O_RDWR | os.O_CREAT)
    try:
        if allocate:
            os.posix_fallocate(fd, 0, size_bytes)
        elif os.fstat(fd).st_size < size_bytes:
            os.ftruncate(fd, size_bytes)
    finally:
        os.close(fd)


def transfer(fd, offset, size, write_buf=None, chunk_size=1024 * 1024):
    done = calls = 0
    while done < size:
        length = min(chunk_size, size - done)
        try:
            if write_buf is None:
                amount = len(os.pread(fd, length, offset + done))
            else:
                amount = os.pwrite(fd, memoryview(write_buf)[:length], offset + done)
        except InterruptedError:
            continue
        if amount <= 0:
            raise OSError(f"zero-length I/O at offset {offset + done}; backing may be too small")
        done += amount
        calls += 1
    return calls


def replay(path, backing, max_events=0, chunk_size=1024 * 1024, read_only=False,
           realtime=False, speedup=1.0, random_advice=False, fsync_at_end=False,
           progress_interval=100000):
    fd = open_backing(backing, os.O_RDONLY if read_only else os.O_RDWR)
    result = dict(requests=0, read_requests=0, write_requests=0,
                  bytes_read=0, bytes_written=0, io_calls=0, timestamp_regressions=0)
    first_ts = previous = None
    start = time.monotonic()
    write_buf = bytes(chunk_size)
    try:
        capacity = os.fstat(fd).st_size
        if random_advice:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)
        for req in iter_requests(path, max_events):
            if req["offset"] + req["size"] > capacity:
                raise ValueError("request exceeds backing size; rerun --prepare with a sufficient scan limit")
            ts = req["timestamp"]
            if first_ts is None:
                first_ts = ts
                wall_start = time.monotonic()
            if previous is not None and ts < previous:
                result["timestamp_regressions"] += 1
            previous = ts
            if realtime:
                # Subtract integer FILETIME values before converting to seconds.
                delay = (ts - first_ts) / TICKS_PER_SECOND / speedup - (time.monotonic() - wall_start)
                if delay > 0:
                    time.sleep(delay)
            write = req["operation"] == "Write" and not read_only
            result["io_calls"] += transfer(fd, req["offset"], req["size"],
                                            write_buf if write else None, chunk_size)
            result["requests"] += 1
            result["write_requests" if write else "read_requests"] += 1
            result["bytes_written" if write else "bytes_read"] += req["size"]
            if progress_interval and result["requests"] % progress_interval == 0:
                print(f"[progress] requests={result['requests']:,}, io_calls={result['io_calls']:,}, "
                      f"elapsed={time.monotonic() - start:.1f}s", flush=True)
        if fsync_at_end:
            os.fsync(fd)
    finally:
        os.close(fd)
    result["elapsed_seconds"] = time.monotonic() - start
    result["request_rate"] = result["requests"] / result["elapsed_seconds"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", "--trace-dir", dest="trace", required=True,
                        help="One unpacked MSR .csv file, or a directory with one matching file")
    parser.add_argument("--trace-glob", help="Select one volume from a directory")
    parser.add_argument("--backing", help="Dedicated regular backing file; writes overwrite its contents")
    parser.add_argument("--prepare", action="store_true", help="Scan and create/extend backing before replay")
    parser.add_argument("--prepare-only", action="store_true", help="Prepare without replay (implies --prepare)")
    parser.add_argument("--scan-only", action="store_true", help="Report trace sizes without creating or accessing backing")
    parser.add_argument("--allocate", action="store_true", help="posix_fallocate instead of sparse truncate")
    parser.add_argument("--scan-max-events", type=int, default=None,
                        help="Preparation request limit; defaults to --max-events; 0 means all")
    parser.add_argument("--max-events", type=int, default=0, help="Replay original requests, not pages; 0 means all")
    parser.add_argument("--chunk-size", type=int, default=1024 * 1024, help="Maximum bytes per I/O syscall")
    parser.add_argument("--read-only", action="store_true", help="Convert writes to reads, not filter them out")
    parser.add_argument("--realtime", action="store_true", help="Pace request issue times (100 ns FILETIME ticks)")
    parser.add_argument("--speedup", type=float, default=1.0)
    parser.add_argument("--random-advice", action="store_true", help="Apply per-file POSIX_FADV_RANDOM")
    parser.add_argument("--fsync-at-end", action="store_true")
    parser.add_argument("--progress-interval", type=int, default=100000, help="Progress every N requests; 0 disables")
    args = parser.parse_args()
    if args.max_events < 0 or args.progress_interval < 0 or args.chunk_size <= 0:
        parser.error("limits must be nonnegative; chunk-size must be positive")
    if args.scan_max_events is None:
        args.scan_max_events = args.max_events
    if args.scan_max_events < 0 or not math.isfinite(args.speedup) or args.speedup <= 0:
        parser.error("scan limit must be nonnegative; speedup must be finite and positive")
    prepare = args.prepare or args.prepare_only
    if not args.scan_only and not args.backing:
        parser.error("--backing is required unless --scan-only")
    if args.allocate and not prepare:
        parser.error("--allocate requires --prepare or --prepare-only")
    if prepare and not args.prepare_only and not args.scan_only and args.scan_max_events:
        if args.max_events == 0 or args.scan_max_events < args.max_events:
            parser.error("preparation limit must cover replay limit")
    trace = select_trace(args.trace, args.trace_glob)
    if args.backing and Path(args.backing).exists() and os.path.samefile(trace, args.backing):
        parser.error("backing must not be the trace file")
    print(f"[trace] {trace}", flush=True)
    if prepare or args.scan_only:
        stats = scan_required_size(trace, args.scan_max_events, args.progress_interval)
        print("[scan] " + json.dumps(stats), flush=True)
        if args.scan_only:
            return
        print("[prepare] sparse/unwritten ranges do not reproduce original disk contents or I/O costs", flush=True)
        prepare_backing_file(args.backing, stats["required_bytes"], args.allocate)
        if args.prepare_only:
            return
    result = replay(trace, args.backing, args.max_events, args.chunk_size, args.read_only,
                    args.realtime, args.speedup, args.random_advice, args.fsync_at_end,
                    args.progress_interval)
    print("[done] " + json.dumps(result), flush=True)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, EOFError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
