#!/usr/bin/env python3
"""Benchmark FIU, Baleen and MSR buffered replay with optional cache_ext policy."""

import argparse
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from bench_lib import (
    BenchmarkFramework, BenchResults, BenchRun, checkpoint_results,
    exists_config_in_results, parse_numbers_string, parse_results_file,
    validate_cgroup_name,
)

ROOT = Path(__file__).resolve().parents[1]
BLOCKS = ROOT / "blocks"
CGROUP_ROOT = Path("/sys/fs/cgroup")
sys.path.insert(0, str(BLOCKS))
import sample_cgroup as sampling
import trace_stream
import convert_trace
import cache_cleanup
import native_replay
import legacy_single_worker
import legacy_raw_feeder
from perf_monitor import DEFAULT_EVENTS, PerfMonitor

log = logging.getLogger(__name__)
ENTER_CGROUP = """
import os, sys
from pathlib import Path
(Path(sys.argv[1]) / 'cgroup.procs').write_text(str(os.getpid()))
os.sched_setaffinity(0, {int(cpu) for cpu in sys.argv[2].split(',')})
print('[child] ' + Path('/proc/self/cgroup').read_text().strip(), flush=True)
ready = os.environ.pop('BLOCKS_READY_FD', None)
gate = os.environ.pop('BLOCKS_GATE_FD', None)
if ready is not None:
    os.write(int(ready), b'1')
    os.close(int(ready))
    if os.read(int(gate), 1) != b'1':
        raise SystemExit('replay gate closed before start')
    os.close(int(gate))
os.execv(sys.argv[3], sys.argv[3:])
"""
STAT_FILES = (
    "memory.max", "memory.high", "memory.swap.max", "memory.current", "memory.peak",
    "memory.stat", "memory.pressure", "memory.events", "cpu.stat", "io.stat", "cgroup.events",
    "memory.cache_ext_reclaim_stat",
)


def size_bytes(value):
    match = re.fullmatch(r"([0-9]+)([KMGT]?)(?:I?B)?", str(value).strip().upper())
    if not match:
        raise argparse.ArgumentTypeError("expected bytes or integer K/M/G/T, KB/MB or KiB/MiB")
    return int(match[1]) * 1024 ** ("KMGT".index(match[2]) + 1 if match[2] else 0)


def load_replayer(dataset):
    path = BLOCKS / f"replay_{dataset}.py"
    spec = importlib.util.spec_from_file_location(f"replay_{dataset}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def select_traces(dataset, directory, pattern=None):
    pattern = pattern or {"fiu": "*.blkparse", "baleen": "full.trace*", "msr": "*.csv"}[dataset]
    if "/" in pattern or "**" in pattern:
        raise ValueError("trace-glob must be a nonrecursive filename pattern")
    files = [p.resolve() for p in directory.glob(pattern) if p.is_file()]
    files.sort(key=lambda p: [int(s) if s.isdigit() else s for s in re.split(r"(\d+)", p.name)])
    if not files:
        raise ValueError(f"no traces match {directory / pattern}")
    if dataset == "fiu" and any(p.suffix != ".blkparse" for p in files):
        raise ValueError("FIU requires .blkparse files")
    if dataset == "msr" and (len(files) != 1 or files[0].suffix != ".csv"):
        raise ValueError("MSR requires exactly one unpacked .csv logical volume")
    return files


BACKING_FILL_SCHEME = "nonzero-full-file-v1"
BACKING_FILL_CHUNK = 1024**2
BACKING_FILL_PATTERN = (bytes(range(1, 256)) * (BACKING_FILL_CHUNK // 255 + 1))[:BACKING_FILL_CHUNK]


def populate_backing_file(path):
    """Write and sync the full nonzero pattern, checking extents without readback."""
    path = Path(path)
    started = time.monotonic()
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        logical_bytes = os.fstat(fd).st_size
        if logical_bytes <= 0:
            raise ValueError("cannot populate an empty backing file")
        written = 0
        next_log = 1024**3
        for offset in range(0, logical_bytes, BACKING_FILL_CHUNK):
            data = memoryview(BACKING_FILL_PATTERN)[:min(BACKING_FILL_CHUNK, logical_bytes - offset)]
            done = 0
            while done < len(data):
                amount = os.pwrite(fd, data[done:], offset + done)
                if amount <= 0:
                    raise OSError(f"short backing fill write at {offset + done}")
                done += amount
            written += len(data)
            if written >= next_log:
                print(f"[backing_fill] written={written}/{logical_bytes}", flush=True)
                next_log += 1024**3
        print(f"[backing_fill] phase=fsync written={written}/{logical_bytes}", flush=True)
        os.fsync(fd)
        # The first hole must be at EOF. This checks filesystem extents without
        # rereading the payload; do not charge another full-device read per arm.
        print("[backing_fill] phase=extent_check content_readback=false", flush=True)
        try:
            hole = os.lseek(fd, 0, os.SEEK_HOLE)
        except OSError as error:
            raise RuntimeError("filesystem cannot verify backing fill extents with SEEK_HOLE") from error
        if hole < logical_bytes:
            raise RuntimeError(f"hole inside populated backing at {hole}")
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        info = os.fstat(fd)
        result = {
            "scheme": BACKING_FILL_SCHEME,
            "logical_bytes": info.st_size,
            "allocated_bytes": info.st_blocks * 512,
            "written_bytes": written,
            "extent_checked_bytes": logical_bytes,
            "verified_bytes": 0,
            "content_readback": False,
            "elapsed_seconds": time.monotonic() - started,
            "content": "synthetic nonzero data, not original trace payload",
        }
        print("[backing_fill] " + json.dumps(result), flush=True)
        return result
    finally:
        os.close(fd)


def prepare_backing(config):
    """Scan inputs outside the target cgroup; never charge trace cache to it."""
    trace_stream.require_outside(config["cgroup_name"])
    module = load_replayer(config["dataset"])
    files = [entry["path"] for entry in config["traces"]]
    cached = convert_trace.lookup(config) if config.get("input_source") == convert_trace.CACHE_FORMAT else None
    # Preserve explicit wider preparation scans and FIU's all-shard scan contract.
    covered = config["scan_max_events"] == config["max_events"] and (
        config["dataset"] != "fiu" or config["max_events"] == 0)
    if cached is not None and covered:
        required = cached[0]["required_bytes"]
    elif config["dataset"] == "fiu":
        required, _, _ = module.scan_max_offset(files)
    elif config["dataset"] == "baleen":
        required, _ = module.scan_required_size(
            files, config["block_size"], config["segment_size"], config["address_mode"],
            config["unknown_policy"], config["scan_max_events"])
    else:
        required = module.scan_required_size(files[0], config["scan_max_events"])["required_bytes"]
    if required <= 0:
        raise ValueError("trace scan found no data to prepare")
    module.prepare_backing_file(config["backing"], required, config["allocate"])
    fill = populate_backing_file(config["backing"]) if config.get("fill_backing", False) else None
    print(json.dumps({"required_bytes": required, "backing_fill": fill}), flush=True)


def copy_backing_atomic(source, destination, *, create=False):
    """Copy content (including sparse ranges) without exposing a partial destination."""
    if create and destination.exists():
        raise FileExistsError(f"backing seed already exists: {destination}")
    if not source.is_file():
        raise FileNotFoundError(f"backing source missing: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    try:
        subprocess.run(["cp", "--reflink=auto", "--sparse=always", "--",
                        str(source), temporary], check=True)
        shutil.copymode(source, temporary)
        if create:
            os.link(temporary, destination)  # Fails atomically if another seed already exists.
        else:
            os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def backing_fill_manifest(seed):
    return Path(str(seed) + ".fill_backing.json")


def publish_fill_manifest(seed, backing):
    path = backing_fill_manifest(seed)
    if path.exists():
        raise FileExistsError(f"backing fill manifest already exists: {path}")
    backing = Path(backing)
    info = backing.stat()
    record = {
        "scheme": BACKING_FILL_SCHEME,
        "logical_bytes": info.st_size,
        "seed_allocated_bytes": info.st_blocks * 512,
        "seed": str(seed),
    }
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def reset_backing_for_stage(backing, seed, mode, fill_backing=False):
    manifest = backing_fill_manifest(seed)
    if mode == "create":
        if manifest.exists():
            raise FileExistsError(f"refusing to create a seed beside an existing fill manifest: {manifest}")
        copy_backing_atomic(backing, seed, create=True)
        if fill_backing:
            publish_fill_manifest(seed, backing)
    elif not seed.is_file():
        raise FileNotFoundError(f"backing seed missing: {seed}")
    elif fill_backing:
        if not manifest.is_file():
            raise FileNotFoundError(f"filled seed provenance missing: {manifest}")
        record = json.loads(manifest.read_text())
        if record.get("scheme") != BACKING_FILL_SCHEME or record.get("logical_bytes") != seed.stat().st_size:
            raise ValueError(f"filled seed provenance does not match seed scheme/size: {manifest}")
    elif manifest.exists():
        raise ValueError(f"filled seed cannot be restored as an unfilled arm: {manifest}")
    # Restore the first stage too: sparse extents may differ from the source's
    # allocated zero extents even when their byte contents are identical.
    copy_backing_atomic(seed, backing)


def snapshot(cgroup):
    result = {"monotonic_ns": time.monotonic_ns(), "values": {}, "errors": {}, "unavailable": []}
    st = cgroup.stat()
    result["cgroup_identity"] = [st.st_dev, st.st_ino]
    for name in STAT_FILES:
        try:
            result["values"][name] = (cgroup / name).read_text().strip()
        except OSError as error:
            result["values"][name] = None
            if isinstance(error, FileNotFoundError) and name == sampling.RECLAIM_STAT:
                result["unavailable"].append(name)
            else:
                result["errors"][name] = str(error)
    return result


def configuration(cgroup, backing, config):
    native_pull = config.get("replay_backend") == "native" and config.get("replay_dispatch") == "pull"
    native_async_single = (config.get("replay_backend") == "native"
                           and config.get("replay_dispatch") == "async-single")
    grouped_async = (config.get("replay_backend") == "native" and not config["realtime"]
                     and (native_async_single or (config.get("replay_dispatch") == "async"
                                                  and config["workers"] > 1)))
    native_batched = (config.get("replay_backend") == "native" and not config["realtime"]
                      and (native_async_single or (config["workers"] > 1 and not native_pull)))
    submit_group = config.get("native_async_submission_group", 1) if grouped_async else 1
    ancestors = []
    for node in (cgroup, *cgroup.parents):
        if not (node / "cgroup.controllers").exists():
            break
        ancestors.append({"path": str(node), "limits": {
            key: (node / key).read_text().strip() for key in
            ("memory.max", "memory.high", "memory.low", "memory.min", "memory.swap.max")
            if (node / key).exists()}})
    device = backing.stat().st_dev
    device_path = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}")
    devices, pending, visited = [], [device_path.resolve()], set()
    while pending:
        node = pending.pop()
        if node in visited or not node.exists():
            continue
        visited.add(node)
        setting = node / "queue/read_ahead_kb"
        devices.append({"path": str(node), "read_ahead_kb": setting.read_text().strip()
                        if setting.exists() else None})
        if (node / "partition").exists():
            pending.append(node.parent)
        if (node / "slaves").exists():
            pending.extend(p.resolve() for p in (node / "slaves").iterdir())
    mglru = Path("/sys/kernel/mm/lru_gen/enabled")
    return {"kernel": os.uname().release, "page_size": os.sysconf("SC_PAGE_SIZE"),
            "mglru_enabled": mglru.read_text().strip() if mglru.exists() else None,
            "limits_by_cgroup": ancestors, "backing_devices": devices,
            "io_worker_processes": 1 if config.get("replay_backend") == "native" else config["workers"],
            "io_worker_threads": (config["workers"] - 1 if native_pull else
                                  config["workers"] if grouped_async or config["workers"] > 1 else 0)
                                 if config.get("replay_backend") == "native" else 0,
            "dispatcher_processes": 0 if native_pull else 1 if grouped_async or config["workers"] > 1 else 0,
            "worker_backend": (("native-pull" if native_pull else
                                "native-threads" if grouped_async or config["workers"] > 1 else "native-inline")
                               if config.get("replay_backend") == "native" else
                               "legacy-inline" if config.get("replay_backend") == "legacy" else
                               ("fork-pipe" if config["workers"] > 1 else "inline")),
            "replay_processes": (1 if config.get("replay_backend") == "native" or config["workers"] == 1
                                 else config["workers"] + 1),
            "max_inflight_io": config["workers"],
            "native_dispatch": config.get("replay_dispatch", "async") if config.get("replay_backend") == "native" else None,
            "async_submission_group": submit_group,
            "async_pending_decode_limit": submit_group if submit_group > 1 else 0,
            "max_outstanding_requests": (config["workers"] * config.get("replay_batch_size", 32)
                if native_batched else config["workers"]),
            "effective_replay_batch_size": config.get("replay_batch_size", 32) if native_batched else 1,
            "request_ordering": ("claim-order-only-no-cross-worker-dependencies"
                if native_pull and config["workers"] > 1 else
                "page-write-dependencies" if grouped_async or config["workers"] > 1 else "serial"),
            "sampling_scope": "gated I/O worker through completion; excludes external trace feeder and preparation",
            "prefetch_note": "device setting/application advice, not actual prefetch utility"}


def terminate(process, sig=signal.SIGTERM):
    if process is None:
        return
    if process.poll() is None:
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()


class BlocksBenchmark(BenchmarkFramework):
    def __init__(self, cli_args=None):
        super().__init__("blocks_benchmark", cli_args=cli_args)
        self.validate()
        self.child = self.sampler = self.policy = None
        self.input_feeder = None
        self.input_fd = None
        self.input_metadata = {}
        self.host_snapshots = None
        self.cache_cleanup_config = None
        self.perf = None
        self.cgroup = None
        self.owned_cgroup = False
        self.original_limits = {}

    def add_arguments(self, parser):
        parser.set_defaults(results_file=str(ROOT / "results/blocks.json"))
        parser.add_argument("dataset", choices=("fiu", "baleen", "msr"))
        parser.add_argument("--trace-dir", required=True, type=Path)
        parser.add_argument("--trace-glob")
        parser.add_argument("--trace-cache-dir", type=Path,
                            help="Reusable binary input cache; default: trace directory/.cache_ext_binary")
        parser.add_argument("--backing", required=True, type=Path)
        parser.add_argument("--backing-seed", type=Path,
                            help="Saved initial backing content shared by comparison rounds")
        parser.add_argument("--backing-seed-mode", choices=("create", "restore"),
                            help="Create the seed after preparation, or restore it before replay")
        parser.add_argument("--cgroup-sizes", "--memory-max", default="3G")
        parser.add_argument("--swap-max", type=size_bytes, default=0)
        parser.add_argument("--baseline-cgroup", default="blocks_baseline")
        parser.add_argument("--cache-ext-cgroup", default="cache_ext_blocks_policy")
        parser.add_argument("--policy-loader", type=Path)
        parser.add_argument("--external-dispatcher", action="store_true",
                            help="Use an existing empty cgroup; do not unload its policy or delete it")
        parser.add_argument("--policy-startup-seconds", type=sampling.positive_seconds, default=10.0)
        parser.add_argument("--policy-cgroup-size", action="store_true",
                            help="Pass --cgroup_size to loader (automatic for cache_ext_s3fifo.out)")
        parser.add_argument("--output-dir", type=Path, default=ROOT / "results/blocks")
        parser.add_argument("--sample-interval", type=sampling.positive_seconds, default=1.0)
        parser.add_argument("--no-sampling", action="store_true")
        parser.add_argument("--perf-mode", choices=("none", "record", "tracepoint", "both"), default="none")
        parser.add_argument("--perf-binary", default="perf")
        parser.add_argument("--perf-event", default="cycles", help="perf record event")
        parser.add_argument("--perf-frequency", type=int, default=99)
        parser.add_argument("--perf-tracepoints", default=",".join(DEFAULT_EVENTS))
        parser.add_argument("--cache-cleanup", choices=("backing", "cgroup", "none"), default="backing",
                            help="backing: managed-file startup + per-arm backing/seed/input cleanup; no global drop_caches")
        parser.add_argument("--prepare", action="store_true")
        parser.add_argument("--allocate", action="store_true")
        parser.add_argument("--fill-backing", action="store_true",
                            help="Write and verify nonzero data across the full prepared backing; requires --prepare")
        parser.add_argument("--max-events", type=int, default=0)
        parser.add_argument("--workers", type=int, default=1,
                            help="Backing-I/O concurrency; native uses threads, python uses processes; 1 is inline by default")
        parser.add_argument("--replay-batch-size", type=int, default=32,
                            help="Native outstanding bound workers*N in async, tasks/worker/wave in wave (1..256)")
        parser.add_argument("--replay-dispatch", choices=("async", "async-single", "wave", "pull"), default="async",
                            help="Native async dependencies; async-single explicitly enables AsyncEngine at workers=1")
        parser.add_argument("--replay-backend", choices=("native", "python", "legacy"), default="native",
                            help="Native C++ (default), current Python, or archived single-feeder/single-worker replay")
        parser.add_argument("--feeder-source", choices=("binary", "raw"), default="binary",
                            help="Binary cache relay (default), or original text-trace parser for legacy backend")
        parser.add_argument("--scan-max-events", type=int)
        parser.add_argument("--feeder-diagnostics", action="store_true",
                            help="Batch timing and ~1s external feeder CPU/IO/scheduling snapshots")
        parser.add_argument("--host-snapshots", action="store_true",
                            help="External host checkpoints and 1Hz snapshots for first 45s; no BPF")
        parser.add_argument("--read-only", action="store_true")
        parser.add_argument("--realtime", action="store_true")
        parser.add_argument("--speedup", type=sampling.positive_seconds, default=1.0)
        parser.add_argument("--random-advice", action="store_true")
        parser.add_argument("--fsync-at-end", action="store_true")
        parser.add_argument("--address-mode", choices=("raw", "compact-block", "compact-segment"),
                            default="compact-segment")
        parser.add_argument("--block-size", type=int, default=8 * 1024**2)
        parser.add_argument("--segment-size", type=int, default=128 * 1024)
        parser.add_argument("--chunk-size", type=int, default=1024**2)
        parser.add_argument("--unknown-policy", choices=("skip", "read", "write"), default="skip")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--prepare-input-only", action="store_true",
                            help="Convert/check binary trace in a separate preflight; no cgroup or replay")

    def validate(self):
        a = self.args
        a.trace_dir = a.trace_dir.resolve(strict=True)
        a.backing = a.backing.resolve()
        if bool(a.backing_seed) != bool(a.backing_seed_mode):
            raise ValueError("--backing-seed and --backing-seed-mode must be used together")
        if a.backing_seed:
            a.backing_seed = a.backing_seed.resolve()
            if (a.backing_seed == a.backing or a.backing_seed.is_relative_to(a.backing.parent)
                    or (a.backing_seed.exists() and a.backing.exists()
                        and os.path.samefile(a.backing_seed, a.backing))):
                raise ValueError("backing seed must be outside the backing watch directory")
        self.traces = select_traces(a.dataset, a.trace_dir, a.trace_glob)
        a.trace_cache_dir = (a.trace_cache_dir or self.traces[0].parent / ".cache_ext_binary").resolve()
        if (a.policy_loader or a.external_dispatcher) and a.trace_cache_dir.is_relative_to(a.backing.parent):
            raise ValueError("keep binary trace cache outside the backing directory")
        if not a.backing.parent.is_dir() or (a.backing.exists() and not a.backing.is_file()):
            raise ValueError("backing must be a regular file with an existing parent directory")
        if any(p == a.backing or (a.backing.exists() and os.path.samefile(p, a.backing)) for p in self.traces):
            raise ValueError("backing cannot be a trace file")
        if not a.prepare and (not a.backing.exists() or a.backing.stat().st_size == 0):
            raise ValueError("backing missing/empty; use --prepare")
        if a.allocate and not a.prepare:
            raise ValueError("--allocate requires --prepare")
        if a.fill_backing and not a.prepare:
            raise ValueError("--fill-backing requires --prepare")
        self.sizes = [size_bytes(v) for v in a.cgroup_sizes.split(",")]
        if min(self.sizes) <= 0 or a.iterations <= 0 or a.max_events < 0:
            raise ValueError("memory sizes/iterations must be positive; max-events must be nonnegative")
        if a.scan_max_events is None:
            a.scan_max_events = a.max_events
        if a.scan_max_events < 0:
            raise ValueError("scan-max-events must be nonnegative")
        if a.dataset == "fiu" and a.scan_max_events not in (0, a.max_events):
            raise ValueError("FIU preparation always scans all shards; a separate scan limit is unsupported")
        if a.prepare and a.dataset != "fiu" and a.scan_max_events and (
                a.max_events == 0 or a.scan_max_events < a.max_events):
            raise ValueError("preparation scan limit must cover replay limit")
        if min(a.block_size, a.segment_size, a.chunk_size) <= 0:
            raise ValueError("block/segment/chunk sizes must be positive")
        if a.dataset == "baleen" and a.read_only:
            raise ValueError("Baleen replayer does not support --read-only")
        if a.dataset == "fiu" and (a.random_advice or a.fsync_at_end):
            raise ValueError("FIU replayer does not support --random-advice or --fsync-at-end")
        for name in (a.baseline_cgroup, a.cache_ext_cgroup):
            validate_cgroup_name(name)
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ValueError("invalid cgroup name")
        trace_stream.require_outside(a.baseline_cgroup if a.default_only else a.cache_ext_cgroup)
        if not a.cache_ext_cgroup.startswith("cache_ext"):
            raise ValueError("--cache-ext-cgroup must start with cache_ext")
        if a.default_only:
            if a.policy_loader or a.external_dispatcher:
                raise ValueError("--default-only cannot be combined with a policy loader/dispatcher")
        elif bool(a.policy_loader) == bool(a.external_dispatcher):
            raise ValueError("choose --default-only, --policy-loader, or --external-dispatcher")
        if a.policy_loader:
            a.policy_loader = a.policy_loader.resolve(strict=True)
            if not a.policy_loader.is_file() or not os.access(a.policy_loader, os.X_OK):
                raise ValueError("policy-loader must be executable")
            if any(p.is_relative_to(a.backing.parent) for p in self.traces):
                raise ValueError("keep traces outside the backing watch directory for policy experiments")
            if a.output_dir.resolve().is_relative_to(a.backing.parent):
                raise ValueError("keep result files outside the backing watch directory")
        cpus = parse_numbers_string(a.cpu)
        if not cpus or min(cpus) < 1 or max(cpus) > len(os.sched_getaffinity(0)):
            raise ValueError("--cpu is a count within this process's available CPU affinity")
        if a.workers < 1:
            raise ValueError("--workers must be positive")
        if not 1 <= a.replay_batch_size <= 256:
            raise ValueError("--replay-batch-size must be in 1..256")
        if a.replay_backend != "native" and a.replay_batch_size != 32:
            raise ValueError("--replay-batch-size is only supported by native replay")
        if a.replay_backend != "native" and a.replay_dispatch != "async":
            raise ValueError("--replay-dispatch is only supported by native replay")
        if a.replay_dispatch == "pull" and a.realtime:
            raise ValueError("pull dispatch does not support realtime pacing")
        if a.replay_dispatch == "async-single" and (a.workers != 1 or a.realtime):
            raise ValueError("async-single requires --workers 1 without realtime pacing")
        if a.replay_backend == "legacy" and a.workers != 1:
            raise ValueError("archived single-worker replay requires --workers 1")
        if a.feeder_source == "raw" and a.replay_backend != "legacy":
            raise ValueError("raw feeder is supported only with --replay-backend legacy")
        if a.feeder_diagnostics and (a.feeder_source != "binary" or a.replay_backend == "legacy"):
            raise ValueError("feeder diagnostics require current native/python binary feeder")
        if a.replay_backend == "native" and (a.workers > 1024 or a.chunk_size > 2147483647):
            raise ValueError("native replay requires workers <= 1024 and chunk-size <= 2147483647")
        if a.debug_segfault:
            raise ValueError("--debug-segfault is not supported by the Python replay adapter")
        if a.perf_frequency <= 0 or not a.perf_event.strip():
            raise ValueError("perf-frequency must be positive and perf-event must not be empty")
        if not a.perf_tracepoints or any(not event.strip() for event in a.perf_tracepoints.split(",")):
            raise ValueError("perf-tracepoints must be a nonempty comma-separated event list")

    def generate_configs(self, configs):
        a = self.args
        common = {key: getattr(a, key) for key in (
            "dataset", "prepare", "allocate", "fill_backing", "max_events", "scan_max_events", "read_only",
            "realtime", "speedup", "random_advice", "fsync_at_end", "address_mode", "block_size",
            "segment_size", "chunk_size", "unknown_policy", "cache_cleanup", "swap_max",
            "no_sampling", "sample_interval", "external_dispatcher", "policy_cgroup_size",
            "backing_seed_mode",
            "policy_startup_seconds", "perf_mode", "perf_binary", "perf_event", "perf_frequency", "perf_tracepoints")}
        common["backing_fill_scheme"] = BACKING_FILL_SCHEME if a.fill_backing else None
        common["workers"] = a.workers
        common["replay_batch_size"] = a.replay_batch_size
        common["replay_dispatch"] = a.replay_dispatch
        common["replay_backend"] = a.replay_backend
        common["feeder_source"] = a.feeder_source
        common["feeder_diagnostics"] = a.feeder_diagnostics
        common["host_snapshots"] = a.host_snapshots
        common["cache_hygiene"] = ("managed-files-before-after-v1" if a.cache_cleanup == "backing" else "disabled")
        if a.replay_backend == "legacy":
            common["legacy_source_sha256"] = legacy_single_worker.verify_archive()
        if a.replay_backend == "native":
            trace_stream.require_outside(a.baseline_cgroup if a.default_only else a.cache_ext_cgroup)
            common.update(native_replay.build())
        common["input_preparation"] = ("direct-raw-feeder-v1" if a.feeder_source == "raw"
                                       else "preflight-source-dontneed-prewarm-v2")
        common["trace_cache_dir"] = str(a.trace_cache_dir)
        common.update(backing=str(a.backing), backing_seed=str(a.backing_seed) if a.backing_seed else None,
                      traces=[{"path": str(p), "size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns}
                              for p in self.traces],
                      cgroup_name=a.baseline_cgroup if a.default_only else a.cache_ext_cgroup,
                      policy_loader=str(a.policy_loader) if a.policy_loader else None,
                      policy_mode="baseline" if a.default_only else "external" if a.external_dispatcher else "loader",
                      input_protocol=trace_stream.PROTOCOL,
                      input_source=(legacy_raw_feeder.INPUT_SOURCE if a.feeder_source == "raw"
                                    else convert_trace.CACHE_FORMAT),
                      input_batch_records=trace_stream.BATCH_RECORDS,
                      implementation_sha256=hashlib.sha256(b"".join(path.read_bytes() for path in (
                          Path(__file__), BLOCKS / "trace_stream.py", BLOCKS / "convert_trace.py", BLOCKS / "replay_msr.py",
                          BLOCKS / "replay_fiu.py", BLOCKS / "replay_baleen.py",
                          BLOCKS / "sample_cgroup.py", BLOCKS / "feeder_diagnostics.py",
                          BLOCKS / "host_snapshots.py",
                          BLOCKS / "cache_cleanup.py",
                          BLOCKS / "input_memory_diagnostics.py", BLOCKS / "native_replay.cpp",
                          BLOCKS / "native_replay.py", Path(__file__).with_name("perf_monitor.py")))).hexdigest())
        if a.replay_backend == "legacy":
            common["implementation_sha256"] = hashlib.sha256(
                (common["implementation_sha256"] + common["legacy_source_sha256"]).encode()
                + (BLOCKS / "legacy_single_worker.py").read_bytes()
                + ((BLOCKS / "legacy_raw_feeder.py").read_bytes() if a.feeder_source == "raw" else b"")).hexdigest()
        if a.feeder_source == "binary":
            _, key, binary, _ = convert_trace.descriptor(common)
            common.update(binary_trace_key=key, binary_trace=str(binary))
        if a.policy_loader:
            common["policy_sha256"] = hashlib.sha256(a.policy_loader.read_bytes()).hexdigest()
        result = []
        available = sorted(os.sched_getaffinity(0))
        for base in configs:
            worker_cpus = available[:base["cpus"]]
            feeder_cpus = [cpu for cpu in available if cpu not in worker_cpus][:1] or worker_cpus[:1]
            for size in self.sizes:
                for iteration in range(1, a.iterations + 1):
                    result.append({**base, **common, "iteration": iteration, "cgroup_size": size,
                                   "cpu_ids": worker_cpus, "input_cpu_ids": feeder_cpus,
                                   "input_shares_worker_cpu": bool(set(worker_cpus) & set(feeder_cpus))})
        return result

    def enter_command(self, command, config):
        return [sys.executable, "-u", "-c", ENTER_CGROUP, str(self.cgroup),
                ",".join(map(str, config["cpu_ids"])), *map(str, command)]

    def start_input_feeder(self, config):
        """Keep input files/maps outside memory.max and bound outstanding input."""
        membership = trace_stream.require_outside(config["cgroup_name"])
        read_fd, write_fd = os.pipe()
        ready_read, ready_write = os.pipe()
        self.input_fd = read_fd
        if config.get("feeder_source") == "raw":
            command = [sys.executable, "-u", str(BLOCKS / "legacy_raw_feeder.py")]
        else:
            transport = "legacy_single_worker.py" if config.get("replay_backend") == "legacy" else "trace_stream.py"
            command = [sys.executable, "-u", str(BLOCKS / transport), "feed"]
        command += ["--config", str(self.output / "run.json"),
                    "--stats", str(self.output / "trace_input.json"),
                    "--ready-fd", str(ready_write)]
        self.input_metadata.update(command=command, cgroup=membership,
                                   pipe_bytes=fcntl.fcntl(read_fd, fcntl.F_GETPIPE_SZ),
                                   batch_records=trace_stream.BATCH_RECORDS,
                                   batch_bytes=trace_stream.BATCH_RECORDS * trace_stream.RECORD.size,
                                   cpu_ids=config["input_cpu_ids"],
                                   shares_worker_cpu=config["input_shares_worker_cpu"])
        try:
            with (self.output / "trace_input.log").open("x") as log_file:
                self.input_feeder = subprocess.Popen(command, stdout=write_fd, stderr=log_file,
                                                     pass_fds=(ready_write,), start_new_session=True)
            self.input_metadata["pid"] = self.input_feeder.pid
        finally:
            os.close(write_fd)
            os.close(ready_write)
            if self.input_feeder is None:
                os.close(ready_read)
                os.close(read_fd)
                self.input_fd = None
        try:
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if select.select([ready_read], [], [], 0.05)[0]:
                    if os.read(ready_read, 1) == b"1":
                        if config["input_shares_worker_cpu"]:
                            log.warning("Trace feeder shares worker CPU affinity; input supply may limit throughput")
                        return
                    raise RuntimeError("trace feeder failed before first batch; see trace_input.log")
                if self.input_feeder.poll() is not None:
                    raise RuntimeError("trace feeder exited before ready; see trace_input.log")
            raise RuntimeError("trace feeder first-batch timeout; see trace_input.log")
        finally:
            os.close(ready_read)

    def run_child(self, command, logfile, monitored=False, config=None):
        start = time.monotonic()
        descriptors = []
        env = os.environ.copy()
        for key in ("BLOCKS_READY_FD", "BLOCKS_GATE_FD"):
            env.pop(key, None)
        pass_fds = ()
        if monitored:
            ready_read, ready_write = os.pipe()
            gate_read, gate_write = os.pipe()
            descriptors = [ready_read, ready_write, gate_read, gate_write]
            pass_fds = (ready_write, gate_read)
            env.update(BLOCKS_READY_FD=str(ready_write), BLOCKS_GATE_FD=str(gate_read))
        try:
            if monitored:
                self.prepare_trace_input(config)
                self.warm_trace_input(config)
                self.start_input_feeder(config)
            with logfile.open("x") as stream:
                self.child = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                              stdin=self.input_fd if monitored else subprocess.DEVNULL,
                                              start_new_session=True, pass_fds=pass_fds, env=env)
                if monitored:
                    os.close(self.input_fd)
                    self.input_fd = None
                if monitored:
                    for fd in pass_fds:
                        os.close(fd)
                        descriptors.remove(fd)
                    if not select.select([ready_read], [], [], 10)[0] or os.read(ready_read, 1) != b"1":
                        raise RuntimeError("replay failed to enter cgroup/start gate; see replay.log")
                    if config.get("feeder_diagnostics", False):
                        from input_memory_diagnostics import checkpoint
                        check = checkpoint(self.input_metadata["binary_cache"]["path"], "before_worker_release")
                        self.input_metadata["pre_release_checkpoint"] = check
                        sampling.atomic_json(self.output / "input_pre_release.json", check)
                    if self.host_snapshots:
                        self.host_snapshots.capture("before_worker_release")
                    self.perf.start(self.child.pid)
                    self.before_benchmark(config)
                    self.perf.enable()
                    start = time.monotonic()
                    self.perf.released()
                    if config.get("feeder_diagnostics", False):
                        self.input_metadata["worker_release_monotonic_ns"] = time.monotonic_ns()
                    released_ns = time.monotonic_ns()
                    os.write(gate_write, b"1")
                    if self.host_snapshots:
                        self.host_snapshots.released(released_ns)
                while self.child.poll() is None:
                    if monitored:
                        if self.host_snapshots:
                            self.host_snapshots.poll()
                        if self.input_feeder.poll() not in (None, 0):
                            raise RuntimeError("trace feeder failed during replay; see trace_input.log")
                        self.perf.check(self.child)
                        for name, process in (("sampler", self.sampler), ("policy loader", self.policy)):
                            if process and process.poll() is not None:
                                raise RuntimeError(f"{name} exited during replay; see {self.output}")
                    time.sleep(0.05)
                if self.child.returncode:
                    raise subprocess.CalledProcessError(self.child.returncode, command,
                                                        output=f"see {logfile}")
                if monitored:
                    try:
                        status = self.input_feeder.wait(timeout=10)
                    except subprocess.TimeoutExpired as exc:
                        raise RuntimeError("trace feeder did not finish after I/O worker") from exc
                    if status:
                        raise RuntimeError("trace feeder failed; see trace_input.log")
                    self.input_metadata["statistics"] = json.loads((self.output / "trace_input.json").read_text())
                    if self.input_metadata["statistics"]["status"] != "success":
                        raise RuntimeError("trace feeder has no successful completion")
        finally:
            try:
                terminate(self.child)
            finally:
                self.child = None
                for fd in descriptors:
                    os.close(fd)
                if self.input_fd is not None:
                    os.close(self.input_fd)
                    self.input_fd = None
                if monitored:
                    terminate(self.input_feeder)
        return time.monotonic() - start

    def prepare_inputs(self, configs):
        """Independent conversion stage, before any measured arm is created."""
        if self.args.feeder_source == "raw":
            return
        seen = set()
        for config in configs:
            trace_stream.require_outside(config["cgroup_name"])
            _, key, _, _ = convert_trace.descriptor(config)
            if key in seen:
                continue
            seen.add(key)
            cached = convert_trace.lookup(config)
            if cached is None:
                directory = self.args.output_dir.resolve() / "input_prepare" / key / uuid.uuid4().hex[:8]
                directory.mkdir(parents=True)
                path = directory / "config.json"
                sampling.atomic_json(path, {"config": config})
                command = [sys.executable, "-u", str(BLOCKS / "convert_trace.py"),
                           "--config", str(path)]
                log.info("Independent input conversion; log: %s", directory / "convert.log")
                self.run_child(command, directory / "convert.log")
                cached = convert_trace.lookup(config)
                if cached is None:
                    raise RuntimeError("input preflight did not publish a valid binary cache")
            log.info("Input preflight ready: %s", cached[1])

    def prepare_trace_input(self, config):
        if config.get("feeder_source") == "raw":
            self.input_metadata["input_source"] = legacy_raw_feeder.INPUT_SOURCE
            self.input_metadata["raw_traces"] = [entry["path"] for entry in config["traces"]]
            return
        if "binary_cache" in self.input_metadata:
            return
        trace_stream.require_outside(config["cgroup_name"])
        cached = convert_trace.lookup(config)
        if cached is None:
            raise RuntimeError("binary input missing/changed after preflight; refusing conversion inside an arm")
        manifest, binary = cached
        self.input_metadata["binary_cache"] = dict(
            path=str(binary), metadata=str(binary.with_suffix(".json")),
            reused=True,
            cache_key=manifest["cache_key"], sha256=manifest["binary_sha256"],
            identity=manifest["binary_identity"],
            bytes=manifest["binary_identity"]["size"], summary=manifest["summary"])

    def warm_trace_input(self, config):
        if config.get("feeder_source") == "raw":
            return
        if "prewarm" in self.input_metadata:
            return
        trace_stream.require_outside(config["cgroup_name"])
        command = [sys.executable, "-u", str(BLOCKS / "convert_trace.py"),
                   "--config", str(self.output / "run.json"), "--warm-only"]
        logfile = self.output / "trace_warm.log"
        self.run_child(command, logfile)
        info = json.loads(logfile.read_text().rsplit("[input_prewarm] ", 1)[1])
        if info.get("status") != "success":
            raise RuntimeError("input prewarm did not complete; see trace_warm.log")
        self.input_metadata["prewarm"] = info

    def benchmark_prepare(self, config):
        if config["cache_cleanup"] == "backing":
            self.cache_cleanup_config = config
            if self.host_snapshots:
                self.host_snapshots.capture("before_managed_cache_cleanup")
            cache_cleanup.discard(cache_cleanup.startup_files(config),
                                  self.output / "cache_cleanup.jsonl", "startup_managed_files")
            if self.host_snapshots:
                self.host_snapshots.capture("after_managed_cache_cleanup")
        self.prepare_trace_input(config)
        if config.get("feeder_diagnostics", False):
            from input_memory_diagnostics import memory_environment
            check = memory_environment()
            self.input_metadata["before_backing_prepare_environment"] = check
            sampling.atomic_json(self.output / "input_before_prepare.json", check)
        cgroup = CGROUP_ROOT / config["cgroup_name"]
        if "memory" not in (CGROUP_ROOT / "cgroup.subtree_control").read_text().split():
            raise RuntimeError("enable the parent memory controller explicitly before running")
        if config["external_dispatcher"]:
            if not cgroup.is_dir() or "populated 0" not in (cgroup / "cgroup.events").read_text():
                raise RuntimeError("external dispatcher requires an existing empty cgroup")
            self.original_limits = {key: (cgroup / key).read_text() for key in ("memory.max", "memory.swap.max")}
        else:
            cgroup.mkdir()  # Refuse existing groups rather than deleting someone else's group.
            self.owned_cgroup = True
        self.cgroup = cgroup
        (cgroup / "memory.max").write_text(str(config["cgroup_size"]))
        (cgroup / "memory.swap.max").write_text(str(config["swap_max"]))
        if config["prepare"]:
            if self.host_snapshots:
                self.host_snapshots.capture("before_backing_prepare")
            command = [sys.executable, "-u", str(Path(__file__).resolve()), "--_prepare", str(self.output / "run.json")]
            self.run_child(command, self.output / "prepare.log")
        if config["backing_seed"]:
            if self.host_snapshots:
                self.host_snapshots.capture("before_backing_restore")
            seed = Path(config["backing_seed"])
            reset_backing_for_stage(self.args.backing, seed, config["backing_seed_mode"],
                                    config.get("fill_backing", False))
        if config["cache_cleanup"] == "backing":
            # Copying can populate the seed as well as the restored backing.
            # Clear both before warming/locking the binary input for this arm.
            cache_cleanup.discard(cache_cleanup.own_files(config),
                                  self.output / "cache_cleanup.jsonl", "after_backing_restore")
        elif config["cache_cleanup"] == "cgroup":
            from bench_lib import drop_page_cache
            drop_page_cache(scope="cgroup", cgroup=config["cgroup_name"])
        if self.host_snapshots:
            self.host_snapshots.capture("after_backing_cleanup")
        if config["policy_loader"]:
            command = [config["policy_loader"], "--watch_dir", str(self.args.backing.parent),
                       "--cgroup_path", str(cgroup)]
            if config["policy_cgroup_size"] or Path(config["policy_loader"]).name == "cache_ext_s3fifo.out":
                command += ["--cgroup_size", str(config["cgroup_size"])]
            with (self.output / "policy.log").open("x") as stream:
                self.policy = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                               start_new_session=True)
            deadline = time.monotonic() + config["policy_startup_seconds"]
            while time.monotonic() < deadline:
                if self.policy.poll() is not None:
                    raise RuntimeError("policy loader exited during startup; see policy.log")
                time.sleep(0.05)

    def benchmark_cmd(self, config):
        if config.get("replay_backend") == "native":
            cmd = [sys.executable, "-u", str(BLOCKS / "native_replay.py")]
        elif config.get("replay_backend") == "legacy":
            cmd = [sys.executable, "-u", str(BLOCKS / "legacy_single_worker.py"), "worker"]
        else:
            cmd = [sys.executable, "-u", str(BLOCKS / "trace_stream.py"), "worker"]
        cmd += ["--config", str(self.output / "run.json")]
        return self.enter_command(cmd, config)

    def before_benchmark(self, config):
        self.before = sampling.read_sample(self.cgroup, 0, "initial")
        sampling.atomic_json(self.output / "before.json", snapshot(self.cgroup))
        if config["no_sampling"]:
            return
        command = [sys.executable, "-u", str(BLOCKS / "sample_cgroup.py"),
                   "--cgroup", str(self.cgroup), "--output", str(self.output / "resources.jsonl"),
                   "--metadata", str(self.output / "sampler.json"), "--interval", str(config["sample_interval"])]
        with (self.output / "sampler.log").open("x") as stream:
            self.sampler = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self.sampler.poll() is not None:
                raise RuntimeError("sampler failed to start; see sampler.log")
            metadata = self.output / "sampler.json"
            if metadata.exists() and json.loads(metadata.read_text()).get("ready"):
                return
            time.sleep(0.01)
        raise RuntimeError("sampler startup timed out")

    def after_benchmark(self, config):
        if self.policy and self.policy.poll() is not None:
            raise RuntimeError("policy loader exited before replay completed")
        if self.sampler:
            if self.sampler.poll() is not None:
                raise RuntimeError("sampler exited before replay completed")
            terminate(self.sampler)
            if self.sampler.returncode:
                raise RuntimeError("sampler failed at shutdown")
            self.sampler = None
        after = sampling.read_sample(self.cgroup, 1, "final")
        self.feedback = sampling.window_features(self.before, after)
        sampling.atomic_json(self.output / "after.json", snapshot(self.cgroup))

    def parse_results(self, stdout):
        if "[done]" not in stdout:
            raise ValueError("missing replay success summary")
        summary = stdout.rsplit("[done]", 1)[1].strip()
        if summary.startswith("{"):
            result = json.loads(summary)
        else:
            result = {}
            for line in summary.splitlines():
                if "=" not in line:
                    continue
                key, value = line.split("=", 1)
                match = re.match(r"([0-9]+(?:\.[0-9]+)?)", value.replace(",", ""))
                if match:
                    number = match[1]
                    result[key] = float(number) if "." in number else int(number)
        count_key = "page_events" if self.args.dataset == "fiu" else "requests"
        if count_key not in result:
            raise ValueError(f"missing {count_key} in replay summary")
        result.update(operations=result[count_key], operation_unit="page" if count_key == "page_events" else "request",
                      process_elapsed_seconds=self.elapsed, resource_window=self.feedback,
                      artifacts=str(self.output), trace_input=self.input_metadata)
        return BenchResults(result)

    def cleanup(self):
        errors = []
        if self.perf:
            try:
                self.perf.close()
            except Exception as error:
                errors.append(str(error))
            self.perf = None
        for name, sig in (("child", signal.SIGTERM), ("input_feeder", signal.SIGTERM),
                          ("sampler", signal.SIGTERM), ("policy", signal.SIGINT)):
            try:
                terminate(getattr(self, name), sig)
                setattr(self, name, None)
            except Exception as error:
                errors.append(str(error))
        if self.cache_cleanup_config is not None:
            try:
                # Never advise files while a failed-to-stop child/policy may
                # still be using them.
                if any(getattr(self, name) is not None for name in
                       ("child", "input_feeder", "sampler", "policy")):
                    raise RuntimeError("cache cleanup skipped: processes did not stop")
                cache_cleanup.discard(cache_cleanup.own_files(self.cache_cleanup_config),
                                      self.output / "cache_cleanup.jsonl", "after_arm")
                if self.host_snapshots:
                    self.host_snapshots.capture("after_arm_cache_cleanup")
            except Exception as error:
                errors.append(str(error))
            self.cache_cleanup_config = None
        if self.host_snapshots:
            try:
                self.host_snapshots.close()
            except Exception as error:
                errors.append(str(error))
            self.host_snapshots = None
        if self.cgroup:
            try:
                if self.owned_cgroup:
                    self.cgroup.rmdir()
                else:
                    for key, value in self.original_limits.items():
                        (self.cgroup / key).write_text(value)
            except OSError as error:
                errors.append(str(error))
            self.cgroup = None
            self.owned_cgroup = False
            self.original_limits = {}
        if errors:
            raise RuntimeError("cleanup incomplete: " + "; ".join(errors))

    def execute(self, config):
        self.input_metadata = {}
        self.output = self.args.output_dir.resolve() / f"{self.args.dataset}-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        self.output.mkdir(parents=True)
        record = {"config": config, "status": "preparing", "started_unix_ns": time.time_ns()}
        sampling.atomic_json(self.output / "run.json", record)
        try:
            if config.get("host_snapshots", False):
                trace_stream.require_outside(config["cgroup_name"])
                from host_snapshots import HostSnapshots
                self.host_snapshots = HostSnapshots(self.output / "host_snapshots.jsonl")
            self.perf = PerfMonitor(self.output, config["perf_mode"], sampling.atomic_json,
                                    config["perf_binary"], config["perf_event"], config["perf_frequency"],
                                    [event.strip() for event in config["perf_tracepoints"].split(",")])
            self.perf.metadata["scope"] = (
                "Replay parent PID and inherited I/O threads/processes, including exec/startup, "
                "pipe decode, dispatch/IPC and backing I/O; excludes external trace preparation and feeder CPU")
            self.perf.check_available()
            self.benchmark_prepare(config)
            record["configuration"] = configuration(self.cgroup, self.args.backing, config)
            command = self.benchmark_cmd(config)
            record.update(status="replaying", command=command)
            sampling.atomic_json(self.output / "run.json", record)
            self.elapsed = self.run_child(command, self.output / "replay.log", monitored=True, config=config)
            self.after_benchmark(config)
            self.perf.close(strict=True)
            record["perf"] = self.perf.metadata
            result = self.parse_results((self.output / "replay.log").read_text())
            record["status"] = "success"
            return result
        except BaseException as error:
            record.update(status="failed", error=str(error) or type(error).__name__)
            raise
        finally:
            try:
                if self.cgroup and not (self.output / "after.json").exists():
                    terminate(self.child)
                    terminate(self.sampler)
                    sampling.atomic_json(self.output / "after.json", snapshot(self.cgroup))
            finally:
                try:
                    self.cleanup()
                except Exception as error:
                    record.update(status="failed", cleanup_error=str(error))
                    raise
                finally:
                    record["trace_input"] = self.input_metadata
                    record["finished_unix_ns"] = time.time_ns()
                    sampling.atomic_json(self.output / "run.json", record)

    def benchmark(self):
        # Hold across preflight, worker execution and cleanup, including when
        # --cache-cleanup=none, so another updated manager cannot evict our input.
        if self.args.dry_run:
            return self._benchmark_locked()
        with cache_cleanup.experiment_lock():
            return self._benchmark_locked()

    def _benchmark_locked(self):
        # Keep bench_lib's config/result contracts, but guarantee per-run cleanup
        # even when preparation, child execution, sampling or parsing fails.
        configs = self.generate_configs([{"name": self.name, "cpus": n}
                                         for n in parse_numbers_string(self.args.cpu)])
        if self.args.dry_run:
            print(json.dumps(configs, indent=2))
            return []
        if self.args.prepare_input_only:
            def stop_preflight(signum, frame):
                raise KeyboardInterrupt(signal.Signals(signum).name)
            previous = signal.signal(signal.SIGTERM, stop_preflight)
            try:
                self.prepare_inputs(configs)
            finally:
                signal.signal(signal.SIGTERM, previous)
            return []
        if os.geteuid() != 0:
            raise PermissionError("run with sudo/root to manage cgroups and policies")
        path = Path(self.args.results_file).resolve()
        results = []
        if path.exists():
            if self.args.no_reuse_results:
                index = 1
                while path.with_name(f"{path.stem}_{index}{path.suffix}").exists():
                    index += 1
                path = path.with_name(f"{path.stem}_{index}{path.suffix}")
            else:
                results = parse_results_file(str(path), BenchResults)
        path.parent.mkdir(parents=True, exist_ok=True)
        log.info("Results: %s", path)
        previous = signal.getsignal(signal.SIGTERM)

        def interrupted(signum, frame):
            raise KeyboardInterrupt(signal.Signals(signum).name)

        signal.signal(signal.SIGTERM, interrupted)
        try:
            self.prepare_inputs(configs)
            for config in configs:
                if not self.args.external_dispatcher and exists_config_in_results(results, config):
                    log.info("Reusing %s iteration %s", config["dataset"], config["iteration"])
                    continue
                log.info("Running %s: %s bytes, iteration %s", config["dataset"], config["cgroup_size"], config["iteration"])
                result = self.execute(config)
                results.append(BenchRun(config, result))
                checkpoint_results(str(path), results)
        finally:
            signal.signal(signal.SIGTERM, previous)
        return results


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--_prepare":
        prepare_backing(json.loads(Path(sys.argv[2]).read_text())["config"])
        return
    logging.basicConfig(level=logging.INFO)
    BlocksBenchmark().benchmark()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as error:
        log.error("%s", error)
        sys.exit(1)
