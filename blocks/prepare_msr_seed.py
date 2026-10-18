#!/usr/bin/env python3
"""Initialize every trace-touched page with real nonzero data, outside timing.

Untouched address ranges remain sparse. This supplies synthetic pre-existing
storage contents, not the original MSR contents. Never overwrites a seed.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time

from replay_msr import iter_requests

PAGE_SIZE = 4096
CHUNK_SIZE = 1024 * 1024


def trace_ranges(trace):
    ranges = []
    counts = {"Read": 0, "Write": 0}
    blocks = {"Read": 0, "Write": 0}
    for req in iter_requests(trace):
        start = req["offset"] // PAGE_SIZE * PAGE_SIZE
        end = (req["offset"] + req["size"] + PAGE_SIZE - 1) // PAGE_SIZE * PAGE_SIZE
        ranges.append((start, end))
        counts[req["operation"]] += 1
        blocks[req["operation"]] += (end - start) // PAGE_SIZE
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged, counts, blocks


def verify(fd, ranges, pattern):
    """Verify every touched byte and require SEEK_HOLE coverage after fsync."""
    verified = 0
    for start, end in ranges:
        if os.lseek(fd, start, os.SEEK_HOLE) < end:
            raise RuntimeError(f"hole inside initialized range {start}:{end}")
        for offset in range(start, end, len(pattern)):
            length = min(len(pattern), end - offset)
            if os.pread(fd, length, offset) != pattern[:length]:
                raise RuntimeError(f"seed content mismatch at {offset}")
            verified += length
    return verified


def prepare(trace, output):
    trace, output = Path(trace).resolve(), Path(output).resolve()
    manifest = output.with_name(output.name + ".json")
    if output.exists() or manifest.exists():
        raise FileExistsError(f"refusing to overwrite seed/manifest: {output}")
    before = trace.stat()
    ranges, requests, blocks = trace_ranges(trace)
    total = sum(end - start for start, end in ranges)
    output.parent.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(output.parent).free < total + 1024**3:
        raise RuntimeError("insufficient space for initialized seed plus 1 GiB reserve")
    # Every byte is nonzero so cp --sparse=always cannot turn the seed into holes.
    pattern = bytes(range(1, 256)) * (CHUNK_SIZE // 255 + 1)
    pattern = pattern[:CHUNK_SIZE]
    fd, tmp = tempfile.mkstemp(prefix=f".{output.name}.partial-", dir=output.parent)
    started = time.monotonic()
    try:
        os.ftruncate(fd, ranges[-1][1])
        written = 0
        next_log = 1024**3
        for start, end in ranges:
            for offset in range(start, end, CHUNK_SIZE):
                data = memoryview(pattern)[:min(CHUNK_SIZE, end - offset)]
                done = 0
                while done < len(data):
                    amount = os.pwrite(fd, data[done:], offset + done)
                    if amount <= 0:
                        raise OSError("short seed write")
                    done += amount
                written += len(data)
                if written >= next_log:
                    print(f"[populate] {written}/{total} bytes", flush=True)
                    next_log += 1024**3
        os.fsync(fd)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        print("[verify] reading all initialized bytes and checking holes", flush=True)
        verified = verify(fd, ranges, pattern)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        digest = hashlib.sha256()
        with trace.open("rb") as stream:
            for data in iter(lambda: stream.read(CHUNK_SIZE), b""):
                digest.update(data)
        after = trace.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError("trace changed during initialization")
        result = dict(trace=str(trace), trace_sha256=digest.hexdigest(),
                      seed=str(output), page_size=PAGE_SIZE, requests=requests,
                      page_accesses=blocks, wss_bytes=total,
                      logical_bytes=os.fstat(fd).st_size,
                      allocated_bytes=os.fstat(fd).st_blocks * 512,
                      merged_ranges=len(ranges), verified_bytes=verified,
                      content="nonzero synthetic pattern; all touched pages initialized",
                      pattern_sha256=hashlib.sha256(pattern).hexdigest(),
                      elapsed_seconds=time.monotonic() - started)
        os.link(tmp, output)  # Atomic publication, never replaces an existing seed.
        with manifest.open("x") as stream:
            json.dump(result, stream, indent=2)
            stream.write("\n")
        print(json.dumps(result, indent=2), flush=True)
        return result
    finally:
        os.close(fd)
        os.unlink(tmp)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trace", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    prepare(args.trace, args.output)
