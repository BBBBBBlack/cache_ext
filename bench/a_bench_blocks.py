#!/usr/bin/env python3
"""Benchmark FIU, Baleen and MSR buffered replay with optional cache_ext policy."""

import argparse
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


def prepare_backing(config):
    """Called in a separate child inside the target cgroup, before sampling."""
    module = load_replayer(config["dataset"])
    files = [entry["path"] for entry in config["traces"]]
    if config["dataset"] == "fiu":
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
    print(json.dumps({"required_bytes": required}), flush=True)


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


def reset_backing_for_stage(backing, seed, mode):
    if mode == "create":
        copy_backing_atomic(backing, seed, create=True)
    elif not seed.is_file():
        raise FileNotFoundError(f"backing seed missing: {seed}")
    # Restore the first stage too: sparse extents may differ from the source's
    # allocated zero extents even when their byte contents are identical.
    copy_backing_atomic(seed, backing)


def snapshot(cgroup):
    result = {"monotonic_ns": time.monotonic_ns(), "values": {}, "errors": {}, "unavailable": []}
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


def configuration(cgroup, backing):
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
            "worker_threads": 1, "max_inflight_io": 1,
            "sampling_scope": "gated replay through completion; excludes preparation, policy/perf startup",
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
        self.perf = None
        self.cgroup = None
        self.owned_cgroup = False
        self.original_limits = {}
        self.selected = None

    def add_arguments(self, parser):
        parser.set_defaults(results_file=str(ROOT / "results/blocks.json"))
        parser.add_argument("dataset", choices=("fiu", "baleen", "msr"))
        parser.add_argument("--trace-dir", required=True, type=Path)
        parser.add_argument("--trace-glob")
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
                            help="backing: fsync + FADV_DONTNEED only this file; no global drop_caches")
        parser.add_argument("--prepare", action="store_true")
        parser.add_argument("--allocate", action="store_true")
        parser.add_argument("--max-events", type=int, default=0)
        parser.add_argument("--scan-max-events", type=int)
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
        if not a.backing.parent.is_dir() or (a.backing.exists() and not a.backing.is_file()):
            raise ValueError("backing must be a regular file with an existing parent directory")
        if any(p == a.backing or (a.backing.exists() and os.path.samefile(p, a.backing)) for p in self.traces):
            raise ValueError("backing cannot be a trace file")
        if not a.prepare and (not a.backing.exists() or a.backing.stat().st_size == 0):
            raise ValueError("backing missing/empty; use --prepare")
        if a.allocate and not a.prepare:
            raise ValueError("--allocate requires --prepare")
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
        if a.debug_segfault:
            raise ValueError("--debug-segfault is not supported by the Python replay adapter")
        if a.perf_frequency <= 0 or not a.perf_event.strip():
            raise ValueError("perf-frequency must be positive and perf-event must not be empty")
        if not a.perf_tracepoints or any(not event.strip() for event in a.perf_tracepoints.split(",")):
            raise ValueError("perf-tracepoints must be a nonempty comma-separated event list")

    def generate_configs(self, configs):
        a = self.args
        common = {key: getattr(a, key) for key in (
            "dataset", "prepare", "allocate", "max_events", "scan_max_events", "read_only",
            "realtime", "speedup", "random_advice", "fsync_at_end", "address_mode", "block_size",
            "segment_size", "chunk_size", "unknown_policy", "cache_cleanup", "swap_max",
            "no_sampling", "sample_interval", "external_dispatcher", "policy_cgroup_size",
            "backing_seed_mode",
            "policy_startup_seconds", "perf_mode", "perf_binary", "perf_event", "perf_frequency", "perf_tracepoints")}
        common.update(backing=str(a.backing), backing_seed=str(a.backing_seed) if a.backing_seed else None,
                      traces=[{"path": str(p), "size": p.stat().st_size, "mtime_ns": p.stat().st_mtime_ns}
                              for p in self.traces],
                      cgroup_name=a.baseline_cgroup if a.default_only else a.cache_ext_cgroup,
                      policy_loader=str(a.policy_loader) if a.policy_loader else None,
                      policy_mode="baseline" if a.default_only else "external" if a.external_dispatcher else "loader",
                      implementation_sha256=hashlib.sha256(
                          Path(__file__).read_bytes() + (BLOCKS / f"replay_{a.dataset}.py").read_bytes()
                          + (BLOCKS / "sample_cgroup.py").read_bytes()
                          + Path(__file__).with_name("perf_monitor.py").read_bytes()).hexdigest())
        if a.policy_loader:
            common["policy_sha256"] = hashlib.sha256(a.policy_loader.read_bytes()).hexdigest()
        return [{**base, **common, "iteration": iteration, "cgroup_size": size,
                 "cpu_ids": sorted(os.sched_getaffinity(0))[:base["cpus"]]}
                for base in configs for size in self.sizes for iteration in range(1, a.iterations + 1)]

    def enter_command(self, command, config):
        return [sys.executable, "-u", "-c", ENTER_CGROUP, str(self.cgroup),
                ",".join(map(str, config["cpu_ids"])), *map(str, command)]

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
            with logfile.open("x") as stream:
                self.child = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT,
                                              start_new_session=True, pass_fds=pass_fds, env=env)
                if monitored:
                    for fd in pass_fds:
                        os.close(fd)
                        descriptors.remove(fd)
                    if not select.select([ready_read], [], [], 10)[0] or os.read(ready_read, 1) != b"1":
                        raise RuntimeError("replay failed to enter cgroup/start gate; see replay.log")
                    self.perf.start(self.child.pid)
                    self.before_benchmark(config)
                    self.perf.enable()
                    start = time.monotonic()
                    self.perf.released()
                    os.write(gate_write, b"1")
                while self.child.poll() is None:
                    if monitored:
                        self.perf.check(self.child)
                        for name, process in (("sampler", self.sampler), ("policy loader", self.policy)):
                            if process and process.poll() is not None:
                                raise RuntimeError(f"{name} exited during replay; see {self.output}")
                    time.sleep(0.05)
                if self.child.returncode:
                    raise subprocess.CalledProcessError(self.child.returncode, command,
                                                        output=f"see {logfile}")
        finally:
            try:
                terminate(self.child)
            finally:
                self.child = None
                for fd in descriptors:
                    os.close(fd)
        return time.monotonic() - start

    def benchmark_prepare(self, config):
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
        self.selected = tempfile.TemporaryDirectory(prefix="blocks-traces-")
        for index, path in enumerate(self.traces):
            suffix = ".blkparse" if config["dataset"] == "fiu" else ".trace"
            (Path(self.selected.name) / f"part.{index:012d}{suffix}").symlink_to(path)
        if config["prepare"]:
            command = [sys.executable, "-u", str(Path(__file__).resolve()), "--_prepare", str(self.output / "run.json")]
            self.run_child(self.enter_command(command, config), self.output / "prepare.log")
        if config["backing_seed"]:
            seed = Path(config["backing_seed"])
            reset_backing_for_stage(self.args.backing, seed, config["backing_seed_mode"])
        if config["cache_cleanup"] == "backing":
            with self.args.backing.open("r+b") as stream:
                os.fsync(stream.fileno())
                os.posix_fadvise(stream.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        elif config["cache_cleanup"] == "cgroup":
            from bench_lib import drop_page_cache
            drop_page_cache(scope="cgroup", cgroup=config["cgroup_name"])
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
        dataset = config["dataset"]
        cmd = [sys.executable, "-u", str(BLOCKS / f"replay_{dataset}.py")]
        if dataset == "msr":
            cmd += ["--trace", config["traces"][0]["path"]]
        elif dataset == "fiu":
            cmd += ["--trace-dir", self.selected.name]
        else:
            cmd += ["--trace", self.selected.name, "--trace-glob", "*.trace",
                    "--address-mode", config["address_mode"], "--block-size", str(config["block_size"]),
                    "--segment-size", str(config["segment_size"]), "--unknown-policy", config["unknown_policy"]]
        cmd += ["--backing", config["backing"], "--max-events", str(config["max_events"]),
                "--speedup", str(config["speedup"])]
        if dataset != "fiu":
            cmd += ["--chunk-size", str(config["chunk_size"])]
        for option in ("read_only", "realtime", "random_advice", "fsync_at_end"):
            if config[option]:
                cmd.append("--" + option.replace("_", "-"))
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
        if self.args.dataset == "msr":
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
                      artifacts=str(self.output))
        return BenchResults(result)

    def cleanup(self):
        errors = []
        if self.perf:
            try:
                self.perf.close()
            except Exception as error:
                errors.append(str(error))
            self.perf = None
        for name, sig in (("child", signal.SIGTERM), ("sampler", signal.SIGTERM), ("policy", signal.SIGINT)):
            try:
                terminate(getattr(self, name), sig)
                setattr(self, name, None)
            except Exception as error:
                errors.append(str(error))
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
        if self.selected:
            self.selected.cleanup()
            self.selected = None
        if errors:
            raise RuntimeError("cleanup incomplete: " + "; ".join(errors))

    def execute(self, config):
        self.output = self.args.output_dir.resolve() / f"{self.args.dataset}-{time.time_ns()}-{uuid.uuid4().hex[:8]}"
        self.output.mkdir(parents=True)
        record = {"config": config, "status": "preparing", "started_unix_ns": time.time_ns()}
        sampling.atomic_json(self.output / "run.json", record)
        try:
            self.perf = PerfMonitor(self.output, config["perf_mode"], sampling.atomic_json,
                                    config["perf_binary"], config["perf_event"], config["perf_frequency"],
                                    [event.strip() for event in config["perf_tracepoints"].split(",")])
            self.perf.check_available()
            self.benchmark_prepare(config)
            record["configuration"] = configuration(self.cgroup, self.args.backing)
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
                    record["finished_unix_ns"] = time.time_ns()
                    sampling.atomic_json(self.output / "run.json", record)

    def benchmark(self):
        # Keep bench_lib's config/result contracts, but guarantee per-run cleanup
        # even when preparation, child execution, sampling or parsing fails.
        configs = self.generate_configs([{"name": self.name, "cpus": n}
                                         for n in parse_numbers_string(self.args.cpu)])
        if self.args.dry_run:
            print(json.dumps(configs, indent=2))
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
