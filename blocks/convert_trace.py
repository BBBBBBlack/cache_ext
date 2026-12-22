#!/usr/bin/env python3
"""Atomically cache MSR/FIU/Baleen requests as the existing binary pipe stream.

Conversion and source hashing run outside the workload cgroup. Reuse checks
source/path/stat + options + converter version, without rereading source text.
The feeder checks SHA256 while copying batches and withholds the success footer
until the checksum, counters and file identity have been verified.
"""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time

import trace_stream as wire

CACHE_FORMAT = "cached-binary-v1"
HERE = Path(__file__).resolve().parent


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def identity(path):
    s = Path(path).stat()
    if not stat.S_ISREG(s.st_mode):
        raise ValueError(f"not a regular file: {path}")
    return dict(size=s.st_size, mtime_ns=s.st_mtime_ns, ctime_ns=s.st_ctime_ns,
                device=s.st_dev, inode=s.st_ino)


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def descriptor(config):
    dataset = config["dataset"]
    if dataset not in ("msr", "fiu", "baleen"):
        raise ValueError(f"unsupported dataset: {dataset}")
    sources = [{"path": str(Path(e["path"]).resolve(strict=True)),
                **identity(e["path"])} for e in config["traces"]]
    if not sources:
        raise ValueError("no trace files")
    # CPU, policy, cgroup size, speedup and I/O chunk size do not change records.
    keys = ["max_events", "read_only", "realtime"]
    if dataset == "baleen":
        keys += ["address_mode", "block_size", "segment_size", "unknown_policy"]
    options = {k: config[k] for k in keys}
    code = hashlib.sha256()
    for path in (Path(__file__).resolve(), HERE / "trace_stream.py", HERE / f"replay_{dataset}.py"):
        code.update(path.name.encode() + b"\0" + path.read_bytes())
    spec = dict(format=CACHE_FORMAT, wire_protocol=wire.PROTOCOL, dataset=dataset,
                batch_records=wire.BATCH_RECORDS, record_bytes=wire.RECORD.size,
                sources=sources, options=options, converter_sha256=code.hexdigest())
    key = hashlib.sha256(canonical(spec)).hexdigest()
    if config.get("binary_trace_key", key) != key:
        raise ValueError("trace or converter changed since benchmark configuration was recorded")
    cache_dir = config.get("trace_cache_dir") or Path(sources[0]["path"]).parent / ".cache_ext_binary"
    cache_dir = Path(cache_dir).resolve() / dataset
    # Keep a recognizable name; identity/parameters are in the full key.
    stem = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(sources[0]["path"]).stem)[:80]
    binary = cache_dir / f"{stem}.{key}.bin"
    return spec, key, binary, binary.with_suffix(".json")


def lookup(config, verify=False):
    spec, key, binary, metadata = descriptor(config)
    try:
        manifest = json.loads(metadata.read_text())
        if (manifest["status"] != "complete" or manifest["cache_key"] != key
                or manifest["spec"] != spec or manifest["binary_identity"] != identity(binary)
                or not re.fullmatch(r"[0-9a-f]{64}", manifest["binary_sha256"])
                or manifest["required_bytes"] < 0 or manifest["summary"]["records"] < 0):
            return None
        if verify:
            for source, digest in zip(spec["sources"], manifest["source_sha256"], strict=True):
                if sha256_file(source["path"]) != digest:
                    return None
            if sha256_file(binary) != manifest["binary_sha256"]:
                return None
        return manifest, binary
    except (FileNotFoundError, KeyError, TypeError, ValueError):
        return None


def ensure(config, verify=False):
    """Publish only complete files; serialize competing converters per cache key."""
    if config.get("cgroup_name"):
        wire.require_outside(config["cgroup_name"])
    spec, key, binary, metadata = descriptor(config)
    binary.parent.mkdir(parents=True, exist_ok=True)
    with binary.with_suffix(".lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cached = lookup(config, verify)
        if cached is not None:
            return cached[0], binary, True
        print(f"[convert] {config['dataset']}: creating {binary}", flush=True)
        started = time.monotonic()
        # First creation only. Reuse uses stat identities, not a full source scan.
        source_hashes = [sha256_file(s["path"]) for s in spec["sources"]]
        summary = {}
        required = 0
        last_report = started

        def records():
            nonlocal required, last_report
            for record in wire.trace_records(config, summary):
                required = max(required, record[0] + record[1])
                if summary["records"] % 1_000_000 == 0:
                    now = time.monotonic()
                    if now - last_report >= 5:
                        print(f"[convert] records={summary['records']:,}", flush=True)
                        last_report = now
                yield record

        tmp = meta_tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix=binary.name + ".tmp-", dir=binary.parent)
            digest = hashlib.sha256()
            with os.fdopen(fd, "wb", buffering=0) as output:
                def emit(data):
                    wire.write_all(output.fileno(), data)
                    digest.update(data)
                wire.send_records(output.fileno(), records(), summary, emit=emit)
                os.fsync(output.fileno())
            if descriptor(config)[:2] != (spec, key):
                raise ValueError("source trace changed during conversion; refusing partial/mixed cache")
            os.replace(tmp, binary)
            tmp = None
            manifest = dict(status="complete", cache_key=key, spec=spec,
                            source_sha256=source_hashes, binary_sha256=digest.hexdigest(),
                            binary_identity=identity(binary), summary=summary,
                            required_bytes=required, elapsed_seconds=time.monotonic() - started)
            fd, meta_tmp = tempfile.mkstemp(prefix=metadata.name + ".tmp-", dir=binary.parent)
            with os.fdopen(fd, "w") as output:
                json.dump(manifest, output, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(meta_tmp, metadata)
            meta_tmp = None
            dir_fd = os.open(binary.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
            return manifest, binary, False
        finally:
            # Never remove prior caches or sources. SIGKILL may leave *.tmp-*;
            # those cannot pass lookup and are never used as replay input.
            for path in (tmp, meta_tmp):
                if path is not None:
                    Path(path).unlink(missing_ok=True)


def discard_source_cache(config, manifest, binary):
    """Advise only validated original trace files; never flush global caches.

    DONTNEED is best-effort for clean pages. We deliberately do not fsync source
    files or promise that dirty, mapped or concurrently read pages are evicted.
    """
    started = time.monotonic_ns()
    protected = set()
    for path in (binary, config.get('backing'), config.get('backing_seed')):
        if path and Path(path).exists():
            st = Path(path).stat()
            protected.add((st.st_dev, st.st_ino))
    entries, seen = [], set()
    diagnostics = config.get('feeder_diagnostics', False)
    if diagnostics:
        from input_memory_diagnostics import input_residency, memory_environment
        before_environment = memory_environment()
    for expected in manifest['spec']['sources']:
        path = Path(expected['path'])
        with path.open('rb', buffering=0) as source:
            st = os.fstat(source.fileno())
            actual = dict(size=st.st_size, mtime_ns=st.st_mtime_ns,
                          ctime_ns=st.st_ctime_ns, device=st.st_dev, inode=st.st_ino)
            if not stat.S_ISREG(st.st_mode) or any(actual[k] != expected[k] for k in actual):
                raise ValueError(f'source changed before cache cleanup: {path}')
            key = (st.st_dev, st.st_ino)
            if key in protected:
                raise ValueError(f'refusing source cache cleanup of binary/backing/seed alias: {path}')
            if key in seen:
                continue
            seen.add(key)
            entry = dict(path=str(path), identity=actual)
            if diagnostics:
                entry['residency_before'] = input_residency(path)
            try:
                os.posix_fadvise(source.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError as exc:
                raise RuntimeError(f'source cache advice failed for {path}: {exc}') from exc
            entry['status'] = 'advised'
            if diagnostics:
                entry['residency_after'] = input_residency(path)
            entries.append(entry)
    result = dict(mode='source-fadvise-dontneed-v1', status='advised', files=entries,
                  note='clean-page advisory only; no guaranteed eviction, no fsync or global cache drop')
    if diagnostics:
        result['environment_before'] = before_environment
        result['environment_after'] = memory_environment()
    result['duration_ns'] = time.monotonic_ns() - started
    return result


def warm_input(config):
    """Read only the binary input, outside the workload cgroup and timing.

    This standardizes preparation, not guaranteed residency during replay.
    First advise away source-file cache on EVERY arm, including cache reuse.
    Never open the backing or reread source text here.
    """
    membership = wire.require_outside(config["cgroup_name"])
    if config.get("input_cpu_ids"):
        os.sched_setaffinity(0, set(config["input_cpu_ids"]))
    cached = lookup(config)
    if cached is None:
        raise ValueError("binary input is not prepared; run input preflight first")
    manifest, binary = cached
    source_cleanup = discard_source_cache(config, manifest, binary)
    started = time.monotonic()
    digest, total = hashlib.sha256(), 0
    buffer = bytearray(4 * 1024 * 1024)
    with binary.open("rb", buffering=0) as source:
        while True:
            count = source.readinto(buffer)
            if not count:
                break
            digest.update(memoryview(buffer)[:count])
            total += count
    if (total != manifest["binary_identity"]["size"]
            or identity(binary) != manifest["binary_identity"]
            or digest.hexdigest() != manifest["binary_sha256"]):
        raise ValueError("binary input changed or checksum failed during prewarm")
    result = dict(status="success", mode="source-dontneed-then-sequential-read-v2",
                source_cache_cleanup=source_cleanup,
                binary_trace=str(binary), cache_key=manifest["cache_key"],
                bytes_read=total, sha256=digest.hexdigest(),
                elapsed_seconds=time.monotonic() - started, cgroup=membership,
                cpu_ids=sorted(os.sched_getaffinity(0)), buffer_bytes=len(buffer))
    if config.get("feeder_diagnostics", False):
        from input_memory_diagnostics import checkpoint
        result["diagnostic_checkpoint"] = checkpoint(binary, "after_input_prewarm")
    return result


def relay(binary, manifest, output_fd, ready=None, diagnostics=None):
    """Copy frames, not records. The worker never receives a success on corruption."""
    digest = hashlib.sha256()
    count_total = 0
    started = False
    with Path(binary).open("rb") as source:
        if identity(binary) != manifest["binary_identity"]:
            raise ValueError("binary trace changed before feeding")

        def read_exact(size):
            before = time.monotonic_ns() if diagnostics else 0
            data = source.read(size)
            if diagnostics:
                diagnostics.read_ns += time.monotonic_ns() - before
            if len(data) != size:
                raise EOFError("truncated binary trace cache")
            digest.update(data)
            return data

        def write(data):
            before = time.monotonic_ns() if diagnostics else 0
            try:
                wire.write_all(output_fd, data)
            finally:
                if diagnostics:
                    diagnostics.write_ns += time.monotonic_ns() - before

        def start():
            nonlocal started
            if not started:
                if ready:
                    ready()
                write(wire.MAGIC)
                started = True

        if read_exact(len(wire.MAGIC)) != wire.MAGIC:
            raise ValueError("invalid binary trace magic")
        while True:
            batch_start = diagnostics.begin_batch() if diagnostics else None
            header = read_exact(wire.COUNT.size)
            count, = wire.COUNT.unpack(header)
            if count == 0:
                size_bytes = read_exact(wire.COUNT.size)
                size, = wire.COUNT.unpack(size_bytes)
                if size > wire.MAX_FOOTER_BYTES:
                    raise ValueError("oversized binary trace footer")
                footer = read_exact(size)
                summary = json.loads(footer)
                if (source.read(1) or summary != manifest["summary"]
                        or count_total != summary["records"]
                        or digest.hexdigest() != manifest["binary_sha256"]
                        or identity(binary) != manifest["binary_identity"]):
                    raise ValueError("binary trace checksum/counters/identity mismatch")
                start()
                write(header + size_bytes + footer)
                if diagnostics:
                    diagnostics.end_batch(batch_start, 0, 0)
                return summary
            if count > wire.BATCH_RECORDS:
                raise ValueError("oversized binary trace batch")
            payload = read_exact(count * wire.RECORD.size)
            count_total += count
            start()
            write(header + payload)
            if diagnostics:
                diagnostics.end_batch(batch_start, count, len(payload))


def cli_config(args):
    if args.config:
        data = json.loads(args.config.read_text())
        config = data.get("config", data)
        if args.cache_dir:
            config["trace_cache_dir"] = str(args.cache_dir.resolve())
        return config
    if not args.dataset or not args.trace_dir:
        raise ValueError("supply DATASET --trace-dir, or --config RUN_JSON")
    directory = args.trace_dir.resolve(strict=True)
    pattern = args.trace_glob or {"msr": "*.csv", "fiu": "*.blkparse", "baleen": "full.trace*"}[args.dataset]
    if "/" in pattern or "**" in pattern:
        raise ValueError("trace-glob must be a nonrecursive filename pattern")
    files = [p.resolve() for p in directory.glob(pattern) if p.is_file()]
    files.sort(key=lambda p: [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", p.name)])
    if not files or (args.dataset == "msr" and (len(files) != 1 or files[0].suffix != ".csv")):
        raise ValueError("select existing traces (MSR requires exactly one .csv volume)")
    if args.dataset == "fiu" and any(p.suffix != ".blkparse" for p in files):
        raise ValueError("FIU requires .blkparse files")
    return dict(dataset=args.dataset, traces=[{"path": str(p)} for p in files],
                max_events=args.max_events, read_only=args.read_only, realtime=args.realtime,
                address_mode=args.address_mode, block_size=args.block_size,
                segment_size=args.segment_size, unknown_policy=args.unknown_policy,
                trace_cache_dir=str(args.cache_dir.resolve()) if args.cache_dir else None)


def main():
    def interrupted(signum, frame):
        raise InterruptedError("binary trace conversion interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", nargs="?", choices=("msr", "fiu", "baleen"))
    parser.add_argument("--config", type=Path, help="Benchmark run.json (or its config object)")
    parser.add_argument("--trace-dir", type=Path)
    parser.add_argument("--trace-glob")
    parser.add_argument("--cache-dir", type=Path, help="Default: first trace's parent/.cache_ext_binary")
    parser.add_argument("--verify", action="store_true", help="Rehash sources and cache before reuse (outside timing)")
    parser.add_argument("--warm-only", action="store_true",
                        help="Read/checksum prepared binary only; requires a benchmark --config")
    parser.add_argument("--max-events", type=int, default=0)
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--realtime", action="store_true")
    parser.add_argument("--address-mode", choices=("raw", "compact-block", "compact-segment"), default="compact-segment")
    parser.add_argument("--block-size", type=int, default=8 * 1024**2)
    parser.add_argument("--segment-size", type=int, default=128 * 1024)
    parser.add_argument("--unknown-policy", choices=("skip", "read", "write"), default="skip")
    args = parser.parse_args()
    config = cli_config(args)
    if args.warm_only:
        if not args.config or args.verify:
            parser.error("--warm-only requires --config and cannot be combined with --verify")
        print("[input_prewarm] " + json.dumps(warm_input(config)))
        return
    if config["max_events"] < 0 or min(config["block_size"], config["segment_size"]) <= 0:
        parser.error("invalid count/block/segment size")
    if config["dataset"] == "baleen" and config["read_only"]:
        parser.error("Baleen does not support read-only conversion")
    manifest, binary, reused = ensure(config, args.verify)
    print("[binary_cache] " + json.dumps(dict(binary_trace=str(binary), metadata=str(binary.with_suffix('.json')),
                          reused=reused, cache_key=manifest["cache_key"],
                          records=manifest["summary"]["records"],
                          binary_bytes=manifest["binary_identity"]["size"])))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
