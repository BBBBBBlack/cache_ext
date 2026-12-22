"""Build outside the measured cgroup; enter C++ once for the entire replay."""
import argparse
import ctypes as C
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading

SOURCE = Path(__file__).with_suffix(".cpp")
FLAGS = ("-O3", "-std=c++17", "-pthread", "-shared", "-fPIC", "-Wall", "-Wextra")


def build():
    """Content-addressed build, never overwrite a library used by another arm."""
    compiler = os.environ.get("CXX", "g++")
    version = subprocess.check_output([compiler, "--version"])
    key = hashlib.sha256(SOURCE.read_bytes() + version + repr(FLAGS).encode()).hexdigest()
    directory = SOURCE.parent / ".native_build"
    directory.mkdir(exist_ok=True)
    library = directory / f"replay-{key}.so"
    with (directory / "build.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not library.exists():
            fd, temp = tempfile.mkstemp(prefix="build-", suffix=".so", dir=directory)
            os.close(fd)
            try:
                subprocess.run([compiler, *FLAGS, str(SOURCE), "-o", temp], check=True)
                os.replace(temp, library)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
    features = C.CDLL(str(library))
    group_fn = getattr(features, "cache_ext_async_submit_group", None)
    if group_fn is not None:
        group_fn.restype = C.c_uint
    return {"native_library": str(library),
            "native_sha256": hashlib.sha256(library.read_bytes()).hexdigest(),
            "native_build_key": key,
            "native_async_submission_group": group_fn() if group_fn is not None else 1}


class Result(C.Structure):
    _fields_ = [(name, C.c_uint64) for name in (
        "requests", "read_requests", "write_requests", "bytes_read", "bytes_written",
        "ranges", "source_requests", "io_calls", "input_batches")] + [
        ("elapsed_seconds", C.c_double), ("input_receive_seconds", C.c_double),
        ("footer", C.c_char * 16385), ("error", C.c_char * 512)]


def replay(config, input_fd=0, progress_interval=None):
    import replay_msr as msr
    import trace_stream as wire

    expected = "/" + config["cgroup_name"].strip("/")
    if wire.cgroup_path() != expected:
        raise RuntimeError("I/O worker is not in the configured workload cgroup")
    library = Path(config["native_library"])
    if hashlib.sha256(library.read_bytes()).hexdigest() != config["native_sha256"]:
        raise RuntimeError("native replay binary changed after configuration was recorded")
    lib = C.CDLL(str(library))  # CDLL releases GIL for the entire native call.
    if lib.cache_ext_replay_abi() != 4:
        raise RuntimeError("unsupported native replay ABI")
    # Historical ABI4 libraries remain loadable with accurate metadata.
    submit_group = lib.cache_ext_async_submit_group() if hasattr(lib, "cache_ext_async_submit_group") else 1
    fn = lib.cache_ext_replay
    fn.argtypes = [C.c_int, C.c_int, C.c_uint64, C.c_uint64, C.c_uint,
                   C.c_int, C.c_int, C.c_double, C.c_int, C.c_uint64, C.c_uint, C.c_int, C.POINTER(Result)]
    fn.restype = C.c_int
    dataset = config["dataset"]
    if dataset not in ("msr", "fiu", "baleen"):
        raise ValueError("unsupported native replay dataset")
    workers = config.get("workers", 1)
    batch_size = config.get("replay_batch_size", 32)
    dispatch = config.get("replay_dispatch", "async")
    if dispatch not in ("async", "async-single", "wave", "pull"):
        raise ValueError("invalid native replay dispatch")
    if dispatch == "pull" and config["realtime"]:
        raise ValueError("pull dispatch does not support realtime pacing")
    if dispatch == "async-single" and (workers != 1 or config["realtime"]):
        raise ValueError("async-single requires workers=1 and no realtime pacing")
    async_single = dispatch == "async-single"
    async_enabled = async_single or (dispatch == "async" and workers > 1 and not config["realtime"])
    batched = async_single or (workers > 1 and not config["realtime"] and dispatch != "pull")
    chunk = 4096 if dataset == "fiu" else config["chunk_size"]
    if not 1 <= workers <= 1024 or not 1 <= chunk <= 2147483647 or not 1 <= batch_size <= 256:
        raise ValueError("invalid native worker count or chunk size")
    if progress_interval is None:
        progress_interval = 1_000_000 if dataset == "fiu" else 100_000
    readonly = config["read_only"] and dataset != "baleen"
    fd = msr.open_backing(config["backing"], os.O_RDONLY if readonly else os.O_RDWR)
    result = Result()
    previous_sigint = None
    try:
        if config["random_advice"]:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_RANDOM)
        # Python handlers are deferred until CDLL returns. Use ordinary process
        # termination for Ctrl-C instead of leaving native threads running.
        if threading.current_thread() is threading.main_thread():
            previous_sigint = signal.signal(signal.SIGINT, signal.SIG_DFL)
        rc = fn(input_fd, fd, os.fstat(fd).st_size, chunk, workers, {"msr": 0, "fiu": 1, "baleen": 2}[dataset],
                config["realtime"], config["speedup"], config["fsync_at_end"],
                progress_interval, batch_size,
                {"wave": 0, "async": 1, "pull": 2, "async-single": 3}[dispatch], C.byref(result))
    finally:
        if previous_sigint is not None:
            signal.signal(signal.SIGINT, previous_sigint)
        os.close(fd)
    if rc:
        raise RuntimeError(result.error.decode(errors="replace"))
    summary = json.loads(result.footer)
    if summary["records"] != result.ranges or summary["source_requests"] != result.source_requests:
        raise ValueError("trace input counters do not match executed records")
    if dataset != "fiu" and result.requests != result.source_requests:
        raise ValueError("incomplete request in trace input")
    out = {name: getattr(result, name) for name in (
        "requests", "read_requests", "write_requests", "bytes_read", "bytes_written",
        "elapsed_seconds", "input_receive_seconds", "input_batches")}
    out.update(request_rate=result.requests / result.elapsed_seconds,
               input_protocol=wire.PROTOCOL, replay_backend="native",
               replay_batch_size=batch_size,
               effective_replay_batch_size=batch_size if batched else 1,
               replay_dispatch=("pull-inline-v1" if workers == 1 else "shared-pull-v1") if dispatch == "pull" else
                   "inline" if workers == 1 and not async_enabled else
                   "single-task" if config["realtime"] else
                   ("bounded-async-v2" if submit_group > 1 else "bounded-async-v1") if async_enabled else
                   "single-task" if batch_size == 1 else "bounded-wave-v1",
               max_outstanding_requests=workers * batch_size if batched else workers,
               request_ordering="serial" if workers == 1 and not async_enabled else
                   "claim-order-only-no-cross-worker-dependencies" if dispatch == "pull" else
                   "page-write-dependencies")
    if async_enabled:
        out.update(async_submission_group=submit_group,
                   async_pending_decode_limit=submit_group if submit_group > 1 else 0,
                   async_space_wakeup=("group-credit-edge" if submit_group > 1 else "per-completion"))
    if dataset == "msr":
        out.update(io_calls=result.io_calls, timestamp_regressions=summary["timestamp_regressions"])
    elif dataset == "fiu":
        out.update(page_events=result.ranges, trace_lines=result.source_requests,
                   reads=result.read_requests, writes=result.write_requests,
                   throughput=result.ranges / result.elapsed_seconds, elapsed=result.elapsed_seconds)
    else:
        out.update(ranges=result.ranges, skipped_requests=summary["skipped_requests"],
                   compact_ids=summary["compact_ids"], elapsed=result.elapsed_seconds,
                   throughput=result.requests / result.elapsed_seconds)
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Run a prebuilt worker; omit to prebuild outside measurement")
    args = parser.parse_args()
    try:
        if args.config:
            config = json.loads(args.config.read_text())["config"]
            print("[done] " + json.dumps(replay(config)), flush=True)
        else:
            print(json.dumps(build(), indent=2))
    except (OSError, ValueError, RuntimeError, EOFError, KeyError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
