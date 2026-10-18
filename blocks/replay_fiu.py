#!/usr/bin/env python3
import argparse
import glob
import os
import re
import sys
import time
from pathlib import Path

FIU_BLOCK_SIZE = 512
FIU_BLOCKS_PER_PAGE = 8
FIU_PAGE_SIZE = 4096


def natural_key(path: str):
    """
    Natural sort:
    file.1.blkparse, file.2.blkparse, ..., file.10.blkparse
    instead of file.1, file.10, file.2
    """
    name = os.path.basename(path)
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", name)]


def iter_trace_files(trace_dir: str):
    files = glob.glob(os.path.join(trace_dir, "*.blkparse"))
    files.sort(key=natural_key)
    return files


def parse_fiu_line(line: str):
    """
    FIU format:
    [ts ns] [pid] [process] [lba] [size in 512B blocks] [R/W]
    [major] [minor] [MD5]

    Example:
    0 318 kjournald 21128440 8 W 3 0 e790f4...
    """
    parts = line.split()
    if len(parts) < 8:
        return None

    try:
        ts = int(parts[0])
        lba = int(parts[3])
        size_blocks = int(parts[4])
        op = parts[5]
    except ValueError:
        return None

    if size_blocks <= 0:
        return None

    is_write = op.startswith("W")
    return ts, lba, size_blocks, is_write


def expand_to_pages(lba: int, size_blocks: int):
    """
    Same logic as FIU trace reader:

    align = lba % 8
    lba -= align
    size += align

    Then emit one 4KB-page-aligned block address each time.
    Returned address unit is still 512B block, not byte.
    """
    align = lba % FIU_BLOCKS_PER_PAGE
    lba -= align
    size_blocks += align

    pages = size_blocks // FIU_BLOCKS_PER_PAGE
    if size_blocks % FIU_BLOCKS_PER_PAGE != 0:
        pages += 1

    for i in range(pages):
        yield lba + i * FIU_BLOCKS_PER_PAGE


def scan_max_offset(trace_files):
    """
    Scan all trace files and find max byte offset needed by backing file.
    """
    max_end = 0
    n_reqs = 0
    n_pages = 0

    for trace_file in trace_files:
        with open(trace_file, "r", errors="ignore") as f:
            for line in f:
                parsed = parse_fiu_line(line)
                if parsed is None:
                    continue

                _, lba, size_blocks, _ = parsed
                n_reqs += 1

                for page_lba in expand_to_pages(lba, size_blocks):
                    end = page_lba * FIU_BLOCK_SIZE + FIU_PAGE_SIZE
                    if end > max_end:
                        max_end = end
                    n_pages += 1

    return max_end, n_reqs, n_pages


def prepare_backing_file(path: str, size_bytes: int, allocate: bool = False):
    """
    Create or extend backing file.

    Default uses truncate(), so the file may be sparse.
    If allocate=True, try posix_fallocate() to allocate real space.
    """
    flags = os.O_RDWR | os.O_CREAT
    fd = os.open(path, flags, 0o644)

    try:
        current = os.path.getsize(path)
        if current < size_bytes:
            print(f"[prepare] extending backing file to {size_bytes} bytes "
                  f"({size_bytes / (1024 ** 3):.2f} GiB)")

            if allocate and hasattr(os, "posix_fallocate"):
                print("[prepare] using posix_fallocate; this may take time and real disk space")
                os.posix_fallocate(fd, 0, size_bytes)
            else:
                os.ftruncate(fd, size_bytes)
        else:
            print(f"[prepare] backing file already large enough: {current} bytes")
    finally:
        os.close(fd)


def replay(trace_files, backing_path, realtime=False, speedup=1.0,
           max_events=0, read_only=False, progress_interval=1_000_000):
    """
    Replay FIU traces against backing file using buffered pread/pwrite.
    """
    fd = os.open(backing_path, os.O_RDONLY if read_only else os.O_RDWR)

    write_buf = b"\0" * FIU_PAGE_SIZE

    total_lines = 0
    total_pages = 0
    reads = 0
    writes = 0

    first_ts = None
    wall_start = None

    try:
        capacity = os.fstat(fd).st_size
        for trace_file in trace_files:
            print(f"[replay] {trace_file}")

            with open(trace_file, "r", errors="ignore") as f:
                for line in f:
                    parsed = parse_fiu_line(line)
                    if parsed is None:
                        continue

                    ts, lba, size_blocks, is_write = parsed
                    total_lines += 1

                    if realtime:
                        if first_ts is None:
                            first_ts = ts
                            wall_start = time.monotonic()

                        trace_elapsed = (ts - first_ts) / 1_000_000_000.0
                        target_elapsed = trace_elapsed / speedup
                        now_elapsed = time.monotonic() - wall_start

                        if target_elapsed > now_elapsed:
                            time.sleep(target_elapsed - now_elapsed)

                    for page_lba in expand_to_pages(lba, size_blocks):
                        offset = page_lba * FIU_BLOCK_SIZE
                        if offset < 0 or offset + FIU_PAGE_SIZE > capacity:
                            raise ValueError(
                                f"page [{offset}, {offset + FIU_PAGE_SIZE}) exceeds backing size {capacity}; "
                                "rerun --prepare")

                        if is_write and not read_only:
                            transfer_page(fd, offset, write_buf)
                            writes += 1
                        else:
                            transfer_page(fd, offset)
                            reads += 1

                        total_pages += 1

                        if max_events and total_pages >= max_events:
                            print("[replay] max events reached")
                            return total_lines, total_pages, reads, writes

                        if progress_interval > 0 and total_pages % progress_interval == 0:
                            print(f"[progress] pages={total_pages:,}, "
                                  f"reads={reads:,}, writes={writes:,}")

    finally:
        os.close(fd)

    return total_lines, total_pages, reads, writes


def transfer_page(fd, offset, write_buf=None):
    done = 0
    while done < FIU_PAGE_SIZE:
        try:
            if write_buf is None:
                amount = len(os.pread(fd, FIU_PAGE_SIZE - done, offset + done))
            else:
                amount = os.pwrite(fd, memoryview(write_buf)[done:], offset + done)
        except InterruptedError:
            continue
        if amount <= 0:
            raise OSError(f"zero-length I/O at offset {offset + done}; backing may be too small")
        done += amount


def main():
    parser = argparse.ArgumentParser(
        description="Replay FIU .blkparse traces through Linux page cache."
    )

    parser.add_argument(
        "--trace-dir",
        required=True,
        help="Directory containing FIU .blkparse files."
    )

    parser.add_argument(
        "--backing",
        required=True,
        help="Backing file path used for pread/pwrite replay."
    )

    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Scan traces and create/extend backing file before replay."
    )

    parser.add_argument(
        "--allocate",
        action="store_true",
        help="Use posix_fallocate when preparing backing file. Uses real disk space."
    )

    parser.add_argument(
        "--realtime",
        action="store_true",
        help="Replay according to original FIU nanosecond timestamps."
    )

    parser.add_argument(
        "--speedup",
        type=float,
        default=1.0,
        help="Speedup factor for realtime replay. Example: 100 means 100x faster."
    )

    parser.add_argument(
        "--max-events",
        type=int,
        default=0,
        help="Stop after N page-level events. 0 means no limit."
    )

    parser.add_argument(
        "--read-only",
        action="store_true",
        help="Convert all operations to reads. Useful for cache hit/miss experiments."
    )

    parser.add_argument(
        "--progress-interval",
        type=int,
        default=1_000_000,
        help="Print progress every N page-level events. 0 disables progress."
    )

    args = parser.parse_args()

    trace_files = iter_trace_files(args.trace_dir)

    if not trace_files:
        print(f"no .blkparse files found in {args.trace_dir}", file=sys.stderr)
        sys.exit(1)

    print("[trace files]")
    for f in trace_files:
        print("  ", f)

    if args.prepare:
        print("[prepare] scanning traces for max offset...")
        max_size, n_reqs, n_pages = scan_max_offset(trace_files)
        print(f"[prepare] requests={n_reqs:,}, page_events={n_pages:,}")
        print(f"[prepare] required backing size={max_size} bytes "
              f"({max_size / (1024 ** 3):.2f} GiB)")
        prepare_backing_file(args.backing, max_size, allocate=args.allocate)

    if not os.path.exists(args.backing):
        print(f"backing file does not exist: {args.backing}", file=sys.stderr)
        print("run with --prepare first", file=sys.stderr)
        sys.exit(1)

    t0 = time.monotonic()
    lines, pages, reads, writes = replay(
        trace_files=trace_files,
        backing_path=args.backing,
        realtime=args.realtime,
        speedup=args.speedup,
        max_events=args.max_events,
        read_only=args.read_only,
        progress_interval=args.progress_interval,
    )
    elapsed = time.monotonic() - t0

    print("[done]")
    print(f"trace_lines={lines:,}")
    print(f"page_events={pages:,}")
    print(f"reads={reads:,}")
    print(f"writes={writes:,}")
    print(f"elapsed={elapsed:.2f}s")
    if elapsed > 0:
        print(f"throughput={pages / elapsed:,.0f} page-events/s")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, EOFError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
