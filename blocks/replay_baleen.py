#!/usr/bin/env python3
import argparse
import glob
import math
import os
import re
import sys
import time

BALEEN_BLOCK_SIZE = 8 * 1024 * 1024       # 8 MiB Tectonic block
BALEEN_SEGMENT_SIZE = 128 * 1024          # 128 KiB Baleen cache segment

# Official Baleen trace op_name mapping
GET_TEMP = 1
GET_PERM = 2
PUT_TEMP = 3
PUT_PERM = 4
GET_NOT_INIT = 5
PUT_NOT_INIT = 6
UNKNOWN = 100

GET_OPS = {GET_TEMP, GET_PERM, GET_NOT_INIT}
PUT_OPS = {PUT_TEMP, PUT_PERM, PUT_NOT_INIT}


def natural_key(path: str):
    name = os.path.basename(path)
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name)]


def iter_trace_files(trace_path: str, trace_glob: str = "full.trace*"):
    if "/" in trace_glob or "**" in trace_glob:
        raise ValueError("trace-glob must be a nonrecursive filename pattern")
    if os.path.isdir(trace_path):
        files = glob.glob(os.path.join(trace_path, trace_glob))
        files = [f for f in files if os.path.isfile(f)]
        files.sort(key=natural_key)
        return files
    return [trace_path]


def parse_baleen_line(line: str):
    """
    Baleen format:
    block_id io_offset io_size op_time op_name pipeline user_namespace user_name
    Example:
    310 262144 4325376 1572074461.57806 1 24 3 5
    """
    line = line.strip()
    if not line or line.startswith("#"):
        return None

    parts = line.split()
    if len(parts) < 8:
        return None

    try:
        block_id = int(parts[0])
        io_offset = int(parts[1])
        io_size = int(parts[2])
        op_time = float(parts[3])
        op_name = int(parts[4])
        pipeline = int(parts[5])
        user_namespace = int(parts[6])
        user_name = int(parts[7])
    except ValueError:
        return None

    if io_size <= 0:
        return None

    return {
        "block_id": block_id,
        "io_offset": io_offset,
        "io_size": io_size,
        "op_time": op_time,
        "op_name": op_name,
        "pipeline": pipeline,
        "user_namespace": user_namespace,
        "user_name": user_name,
    }


def classify_op(op_name: int, unknown_policy: str):
    """
    Return 'read', 'write', or 'skip'.
    """
    if op_name in GET_OPS:
        return "read"
    if op_name in PUT_OPS:
        return "write"
    if unknown_policy == "read":
        return "read"
    if unknown_policy == "write":
        return "write"
    return "skip"


class CompactIdMap:
    """
    In-memory compact mapping. This avoids creating a sparse file whose offset is
    block_id * 8MiB, which can be hundreds of TiB for Baleen traces.
    """
    def __init__(self):
        self._map = {}

    def get(self, key):
        v = self._map.get(key)
        if v is None:
            v = len(self._map)
            self._map[key] = v
        return v

    @property
    def count(self):
        return len(self._map)


def iter_ranges_raw(req, block_size, segment_size, mapper=None):
    """Original address mapping: global_offset = block_id * 8MiB + io_offset."""
    del segment_size, mapper
    yield req["block_id"] * block_size + req["io_offset"], req["io_size"]


def iter_ranges_compact_block(req, block_size, segment_size, mapper):
    """
    Compact block mapping:
    block_id -> compact_block_id, then offset = compact_block_id * 8MiB + io_offset.
    Preserves byte-range layout inside each 8MiB block, but still reserves 8MiB
    per unique block.
    """
    del segment_size
    compact_block = mapper.get(req["block_id"])
    yield compact_block * block_size + req["io_offset"], req["io_size"]


def iter_ranges_compact_segment(req, block_size, segment_size, mapper):
    """
    Compact segment mapping:
    (block_id, 128KiB segment_index) -> compact_segment_id.

    This is usually the best mode for Baleen, because Baleen's cacheable unit is
    a 128KiB segment. It avoids reserving a full 8MiB block for every block_id.
    """
    del block_size
    start = req["io_offset"]
    end = req["io_offset"] + req["io_size"]

    first_seg = start // segment_size
    last_seg_excl = (end + segment_size - 1) // segment_size

    for seg_idx in range(first_seg, last_seg_excl):
        seg_start = seg_idx * segment_size
        local_start = max(start - seg_start, 0)
        local_end = min(end - seg_start, segment_size)
        if local_end <= local_start:
            continue
        compact_seg = mapper.get((req["block_id"], seg_idx))
        yield compact_seg * segment_size + local_start, local_end - local_start


def get_range_iterator(address_mode):
    if address_mode == "raw":
        return iter_ranges_raw
    if address_mode == "compact-block":
        return iter_ranges_compact_block
    if address_mode == "compact-segment":
        return iter_ranges_compact_segment
    raise ValueError(f"unknown address_mode: {address_mode}")


def scan_required_size(trace_files, block_size, segment_size, address_mode,
                       unknown_policy, scan_max_events=0):
    range_iter = get_range_iterator(address_mode)
    mapper = None if address_mode == "raw" else CompactIdMap()

    max_end = 0
    n_req = 0
    n_read = 0
    n_write = 0
    n_skip = 0
    n_ranges = 0

    for trace_file in trace_files:
        print(f"[scan] {trace_file}")
        with open(trace_file, "r", errors="ignore") as f:
            for line in f:
                req = parse_baleen_line(line)
                if req is None:
                    continue

                action = classify_op(req["op_name"], unknown_policy)
                if action == "skip":
                    n_skip += 1
                    continue
                if action == "read":
                    n_read += 1
                else:
                    n_write += 1

                for off, size in range_iter(req, block_size, segment_size, mapper):
                    n_ranges += 1
                    end = off + size
                    if end > max_end:
                        max_end = end

                n_req += 1

                if scan_max_events and n_req >= scan_max_events:
                    break
                if n_req % 1_000_000 == 0:
                    if mapper is not None:
                        print(f"[scan progress] req={n_req:,}, ranges={n_ranges:,}, compact_ids={mapper.count:,}")
                    else:
                        print(f"[scan progress] req={n_req:,}, ranges={n_ranges:,}, max_end={max_end:,}")

        if scan_max_events and n_req >= scan_max_events:
            break

    if address_mode == "compact-block":
        required = mapper.count * block_size
    elif address_mode == "compact-segment":
        required = mapper.count * segment_size
    else:
        required = max_end

    stats = {
        "requests": n_req,
        "read_requests": n_read,
        "write_requests": n_write,
        "skipped_requests": n_skip,
        "ranges": n_ranges,
        "compact_ids": mapper.count if mapper is not None else None,
        "max_end": max_end,
        "required": required,
    }
    return required, stats


def prepare_backing_file(path: str, size_bytes: int, allocate: bool = False):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        cur = os.path.getsize(path)
        if cur < size_bytes:
            print(f"[prepare] extend backing file to {size_bytes} bytes ({size_bytes / (1024 ** 3):.2f} GiB)")
            if allocate and hasattr(os, "posix_fallocate"):
                print("[prepare] posix_fallocate: this consumes real disk space")
                os.posix_fallocate(fd, 0, size_bytes)
            else:
                os.ftruncate(fd, size_bytes)
        else:
            print(f"[prepare] backing file already large enough: {cur} bytes")
    finally:
        os.close(fd)


def read_range(fd, offset, size, chunk_size):
    if chunk_size <= 0:
        raise ValueError("chunk-size must be positive")
    done = 0
    while done < size:
        n = min(chunk_size, size - done)
        try:
            amount = len(os.pread(fd, n, offset + done))
        except InterruptedError:
            continue
        if amount == 0:
            raise EOFError(f"unexpected EOF at offset {offset + done}; backing may be too small")
        done += amount


def write_range(fd, offset, size, chunk_size, write_buf):
    if chunk_size <= 0 or len(write_buf) < chunk_size:
        raise ValueError("chunk-size must be positive and fit in write buffer")
    done = 0
    while done < size:
        n = min(chunk_size, size - done)
        buf = memoryview(write_buf)[:n]
        written = 0
        while written < n:
            try:
                amount = os.pwrite(fd, buf[written:], offset + done + written)
            except InterruptedError:
                continue
            if amount <= 0:
                raise OSError(f"zero-length write at offset {offset + done + written}")
            written += amount
        done += n


def replay(trace_files, backing, block_size, segment_size, address_mode, chunk_size,
           unknown_policy="skip", realtime=False, speedup=1.0, max_events=0,
           random_advice=False, fsync_at_end=False):
    range_iter = get_range_iterator(address_mode)
    mapper = None if address_mode == "raw" else CompactIdMap()

    fd = os.open(backing, os.O_RDWR)
    try:
        capacity = os.fstat(fd).st_size
        if random_advice and hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)

        write_buf = b"\0" * chunk_size
        first_ts = None
        wall_start = None

        n_req = 0
        n_read = 0
        n_write = 0
        n_skip = 0
        n_ranges = 0
        bytes_read = 0
        bytes_written = 0

        for trace_file in trace_files:
            print(f"[replay] {trace_file}")
            with open(trace_file, "r", errors="ignore") as f:
                for line in f:
                    req = parse_baleen_line(line)
                    if req is None:
                        continue

                    action = classify_op(req["op_name"], unknown_policy)
                    if action == "skip":
                        n_skip += 1
                        continue

                    if realtime:
                        if first_ts is None:
                            first_ts = req["op_time"]
                            wall_start = time.monotonic()
                        trace_elapsed = req["op_time"] - first_ts
                        target_elapsed = trace_elapsed / speedup
                        now_elapsed = time.monotonic() - wall_start
                        if target_elapsed > now_elapsed:
                            time.sleep(target_elapsed - now_elapsed)

                    for offset, size in range_iter(req, block_size, segment_size, mapper):
                        if offset < 0 or offset + size > capacity:
                            raise ValueError(
                                f"range [{offset}, {offset + size}) exceeds backing size {capacity}; "
                                "rerun --prepare with a sufficient scan limit")
                        if action == "write":
                            write_range(fd, offset, size, chunk_size, write_buf)
                            bytes_written += size
                        else:
                            read_range(fd, offset, size, chunk_size)
                            bytes_read += size
                        n_ranges += 1

                    if action == "write":
                        n_write += 1
                    else:
                        n_read += 1
                    n_req += 1

                    if max_events and n_req >= max_events:
                        raise StopIteration

                    if n_req % 100_000 == 0:
                        msg = f"[progress] req={n_req:,}, read={n_read:,}, write={n_write:,}, skip={n_skip:,}, ranges={n_ranges:,}"
                        if mapper is not None:
                            msg += f", compact_ids={mapper.count:,}"
                        print(msg)

    except StopIteration:
        pass
    finally:
        try:
            if fsync_at_end:
                os.fsync(fd)
        finally:
            os.close(fd)

    return {
        "requests": n_req,
        "read_requests": n_read,
        "write_requests": n_write,
        "skipped_requests": n_skip,
        "ranges": n_ranges,
        "bytes_read": bytes_read,
        "bytes_written": bytes_written,
        "compact_ids": mapper.count if mapper is not None else None,
    }


def print_stats(prefix, stats):
    for k, v in stats.items():
        if v is not None:
            print(f"{prefix}{k}={v:,}" if isinstance(v, int) else f"{prefix}{k}={v}")


def main():
    p = argparse.ArgumentParser(description="Replay Baleen traces through Linux page cache.")
    p.add_argument("--trace", required=True, help="Baleen trace file or directory")
    p.add_argument("--trace-glob", default="full.trace*",
                   help="Directory filename filter (default: full.trace*); ignored for a file")
    p.add_argument("--backing", required=True, help="Backing file used for replay")
    p.add_argument("--prepare", action="store_true", help="Scan trace and create/extend backing file")
    p.add_argument("--prepare-only", action="store_true", help="Only prepare backing file, do not replay")
    p.add_argument("--allocate", action="store_true", help="Use posix_fallocate; consumes real disk space")
    p.add_argument("--address-mode", choices=["raw", "compact-block", "compact-segment"], default="compact-segment",
                   help="raw uses block_id*8MiB; compact-block remaps block_id; compact-segment remaps 128KiB segments. Default: compact-segment")
    p.add_argument("--block-size", type=int, default=BALEEN_BLOCK_SIZE, help="Baleen block size. Default: 8MiB")
    p.add_argument("--segment-size", type=int, default=BALEEN_SEGMENT_SIZE, help="Baleen segment size. Default: 128KiB")
    p.add_argument("--chunk-size", type=int, default=1024 * 1024, help="pread/pwrite chunk size. Default: 1MiB")
    p.add_argument("--unknown-policy", choices=["skip", "read", "write"], default="skip",
                   help="How to handle op_name=100 or unknown op codes. Default: skip")
    p.add_argument("--scan-max-events", type=int, default=0, help="Limit prepare scan to N requests. 0 means unlimited")
    p.add_argument("--max-events", type=int, default=0, help="Stop replay after N requests. 0 means unlimited")
    p.add_argument("--realtime", action="store_true", help="Replay according to op_time")
    p.add_argument("--speedup", type=float, default=1.0, help="Speedup factor for realtime replay")
    p.add_argument("--random-advice", action="store_true", help="Use POSIX_FADV_RANDOM to reduce readahead effects")
    p.add_argument("--fsync-at-end", action="store_true", help="fsync backing file before exit")
    args = p.parse_args()

    if min(args.block_size, args.segment_size, args.chunk_size) <= 0:
        p.error("block-size, segment-size and chunk-size must be positive")
    if min(args.scan_max_events, args.max_events) < 0:
        p.error("event limits must be nonnegative")
    if not math.isfinite(args.speedup) or args.speedup <= 0:
        p.error("speedup must be finite and positive")
    if args.prepare_only:
        args.prepare = True

    trace_files = iter_trace_files(args.trace, args.trace_glob)
    if not trace_files:
        print("no trace files found", file=sys.stderr)
        sys.exit(1)

    if os.path.exists(args.backing) and any(os.path.samefile(f, args.backing) for f in trace_files):
        p.error("backing must not be a selected trace file")

    print("[trace files]")
    for f in trace_files:
        print("  ", f)
    print(f"[config] address_mode={args.address_mode}, unknown_policy={args.unknown_policy}")

    if args.prepare:
        print("[prepare] scanning required backing size...")
        required, stats = scan_required_size(
            trace_files, args.block_size, args.segment_size, args.address_mode,
            args.unknown_policy, args.scan_max_events
        )
        print_stats("[prepare] ", stats)
        print(f"[prepare] required backing size={required:,} bytes ({required / (1024 ** 3):.2f} GiB)")
        prepare_backing_file(args.backing, required, allocate=args.allocate)
        if args.prepare_only:
            print("[prepare] done")
            return

    if not os.path.exists(args.backing):
        print(f"backing file does not exist: {args.backing}", file=sys.stderr)
        print("run with --prepare first", file=sys.stderr)
        sys.exit(1)

    t0 = time.monotonic()
    stats = replay(
        trace_files, args.backing, args.block_size, args.segment_size,
        args.address_mode, args.chunk_size, args.unknown_policy,
        args.realtime, args.speedup, args.max_events,
        args.random_advice, args.fsync_at_end
    )
    elapsed = time.monotonic() - t0

    print("[done]")
    print_stats("", stats)
    print(f"elapsed={elapsed:.2f}s")
    if elapsed > 0:
        print(f"request_rate={stats['requests'] / elapsed:,.0f} req/s")
        print(f"range_rate={stats['ranges'] / elapsed:,.0f} ranges/s")
        print(f"read_bandwidth={stats['bytes_read'] / elapsed / (1024 ** 2):.2f} MiB/s")
        print(f"write_bandwidth={stats['bytes_written'] / elapsed / (1024 ** 2):.2f} MiB/s")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, EOFError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
