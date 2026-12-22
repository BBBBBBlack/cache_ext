# Block Trace Benchmarks

`../bench/a_bench_blocks.py` adapts the three replayers to `BenchmarkFramework`
configuration and `BenchRun` result formats. The replayers remain standalone.
The remote `run_replay.py` is not renamed or removed.

## Baseline

From the repository root, with an existing backing parent directory:

```bash
sudo python3 bench/a_bench_blocks.py msr \
  --trace-dir /data/MSR --trace-glob hm_0.csv \
  --backing /data/replay-backing/msr.img \
  --default-only --cgroup-sizes 3G --swap-max 0 \
  --prepare --max-events 100000 --iterations 1 \
  --results-file results/msr_baseline.json --output-dir results/msr_runs
```

Use `fiu` with `*.blkparse`, or `baleen` with `full.trace*` by default.
`--trace-glob` selects filenames, not file contents. MSR requires exactly one
unpacked `.csv` logical volume. No gzip decompression is implemented.
All arguments belong to the benchmark: do NOT put replay options after `--`.
Add `--dry-run` to inspect configurations without creating cgroups or files.

## Policies

Replace `--default-only` with `--policy-loader ./policies/cache_ext_s3fifo.out`
for a separately loaded policy. The loader receives `--watch_dir` (the backing
parent) and `--cgroup_path`; S3FIFO also receives `--cgroup_size` automatically.
Other loaders needing that option can use `--policy-cgroup-size`.
Keep a dedicated backing directory, separate from traces and results.
Policy logs are saved per run. Startup uses a configurable wait (default 10 s)
and liveness checks, not a generic BPF attachment-readiness protocol.

For an already attached dispatcher, use `--external-dispatcher` and
`--cache-ext-cgroup NAME`. That cgroup must already exist and be empty, including
descendants. Its memory/swap limits are temporarily changed and restored after
the run; its policy is not unloaded and its cgroup is not deleted. The caller
must ensure exclusive use, manage/reset policy state, and identify the policy
in its experiment records. Result reuse is disabled for this mode because the
adapter cannot identify changes in externally managed policy state.

Baseline/loader runs create fresh cgroups and refuse existing names. Configure
`--baseline-cgroup`/`--cache-ext-cgroup` for concurrent experiments, along with
distinct result files and backing files. Run as root with a writable cgroup v2
mount and the parent's memory controller enabled.
The policy cgroup defaults to `cache_ext_blocks_policy` and custom policy cgroup
names must start with `cache_ext` for kernel cache_ext registration.
For a controlled comparison, pass the same `--backing-seed PATH` to each run:
use `--backing-seed-mode create` only for the first run, then `restore` for every
later run. The first run saves the backing content after `--prepare`; all runs
restore it before cache cleanup, policy startup and replay. Keep the seed outside
the backing directory watched by the loader. The shell comparison runners set
these options and hold MGLRU off during both baseline and policy stages.
The existing `bench_lib` dependency `ruamel.yaml` must be available to Python.
When copying this adapter, include `blocks/convert_trace.py`, `blocks/trace_stream.py`, `blocks/sample_cgroup.py` and
`bench/perf_monitor.py` along with the replayers and existing `bench_lib.py`.

## Phases And Limits

1. Independently convert/reuse the binary trace **outside** the workload cgroup,
   before any measured arm starts. Create/configure cgroup and prepare backing outside it.
2. Clean cache according to the explicit scope; start the policy if requested.
3. Before **every** arm (including baseline), sequentially read and SHA256-check
   the complete binary input outside the workload cgroup, using a 4 MiB buffer.
   This does not read the backing or source text. Start an external trace feeder
   and prefill at most one 2,048-record batch.
   Start the I/O worker inside the cgroup, initially waiting at a gate. Attach
   optional perf to the worker, start the sampler outside the cgroup, enable
   perf with an acknowledgement, then release replay.
4. Collect final samples, stop owned processes, remove owned cgroup or restore
   externally owned limits, and checkpoint successful results.

Conversion and per-arm input prewarming finish before perf starts, the initial
resource snapshot, and the replay gate. They are excluded from worker timing
and CPU accounting. Feeder CPU is also excluded, but input-supply stalls remain
in measured throughput. Global cache/IO effects are not automatically equivalent
to a pristine machine; prewarming does not pin the input or guarantee residency
throughout replay (especially when input exceeds available memory).
Failed runs retain diagnostic artifacts and are not inserted into the
successful results list. Producer failure or a truncated stream is a failure,
not a shorter successful trace.

- `--max-events`: FIU counts expanded 4 KiB page events; Baleen/MSR count requests.
  Zero runs to trace EOF. There is no fixed-runtime stopping option.
- `--scan-max-events`: Baleen/MSR preparation defaults to `--max-events` and must
  cover the replay limit; FIU preparation always scans all selected shards.
- `--iterations`: repetitions per configuration, default 1.
- `--cgroup-sizes 1G,3G`: test each capacity. `--memory-max` is an alias.
- `--cpu`: CPU count(s), selected from the caller's allowed CPU set. This sets
  affinity, not the number of workers.
- `--replay-backend native|python`: default `native`; Python still manages the
  experiment, but C++ decodes batches, checks dependencies and performs I/O.
  `python` retains the previous inline/fork-pipe backend for comparison.
- `--workers`: backing-I/O concurrency, default 1 (inline); independent of `--cpu`.
  Independent requests can overlap; requests with page-overlapping writes
  retain their issue order.
- `--realtime --speedup N`: optionally pace source timestamps.
- `--read-only`: FIU/MSR convert writes into reads; unsupported for Baleen.
- `--random-advice`, `--fsync-at-end`: supported for Baleen/MSR, not FIU.
- `--address-mode`: Baleen raw/compact-block/compact-segment mapping.

## Cache And Isolation

Default `--cache-cleanup backing` uses **file-scoped** `fsync` followed by
`POSIX_FADV_DONTNEED`, outside timing, perf and resource-window accounting:

1. Before preparation, clean historical managed files under
   `/root/data/blocks_backing/*/*/backing.img` and
   `/root/data/{msr,fiu,metastorage,baleen}/**/.cache_ext_binary/*/*.bin`,
   plus the configured binary-cache directory (`*/*.bin`) and current arm files.
2. After restore, clean the current backing, seed and binary input. Then perform
   the existing source-cache advice and binary prewarm. Input pages are not locked.
3. After the final resource snapshot, stop worker/feeder/sampler/policy and clean
   the current backing, seed and binary input
   again, **before removing the cgroup**. Raw feeder sources receive clean-page
   advice only, without fsync, at startup/end.

`cache_cleanup.jsonl` records each phase's paths, identities, status and duration.
`cache_hygiene=managed-files-before-after-v1` identifies this preparation in the
configuration. Missing files before first preparation are recorded; other cleanup
errors fail the arm. No data files are deleted or rewritten. Custom historical
backing/cache paths outside the listed roots are not discovered automatically;
clean those explicitly if migrating an older experiment layout.

All updated benchmark managers (including preflight and cleanup-disabled runs)
hold `/run/cache_ext_blocks_cache.lock` throughout execution and fail fast if it
is held. This does **not** protect against old scripts, standalone converters or
unrelated readers: do not run them concurrently against these managed files.
Advice remains best-effort: it does not guarantee eviction, equal free memory or
equal zone watermarks. Keep host snapshots enabled when validating preparation.
`cgroup` retains the existing `memory.reclaim` behavior; `none` disables this
managed-file hygiene (existing source advice/prewarm remains). No global
drop_caches, swapoff, SMT changes, global sync or readahead changes are performed.

Sparse/unwritten backing extents can return zeros without real storage reads.
`--prepare`/`--allocate` alone do not populate original data. Use the opt-in
`--fill-backing` described below, or initialized backing files, for storage-latency
experiments. The worker's Python runtime, bounded
input buffer and backing file cache remain in the workload cgroup. Trace
scanning, CSV/text parsing, FIU expansion and Baleen compact-ID maps run in an
external converter before timing. During replay the external feeder only reads
binary batches, verifies their stream checksum and sends them. Cleanup does not guarantee
a cold trace cache, exclusive global I/O bandwidth, or reproducible physical
cache contents.

### External trace input (default for all benchmark runs)

`a_bench_blocks.py` uses `trace_stream.py`; the standalone `replay_*.py` commands
retain their old in-process parsing behavior. Existing shell benchmark
commands need no extra option. New results record
`input_protocol=external-batched-v1`, `input_source=cached-binary-v1`,
`input_preparation=preflight-source-dontneed-prewarm-v2` and a
changed implementation hash, so old live-parsing results are not reused as
equivalent configurations. The worker and wire format are unchanged.

The feeder sends 32-byte binary records in batches of at most 2,048 records
(64 KiB), through a blocking kernel pipe. The actual pipe capacity is recorded
in `run.json`/`results.json`. Both sides retain only bounded transport batches;
there is no whole-trace preload. Persistent binary input is generated once and
shared across policies/repetitions. The existing Baleen compact-ID map still
grows with unique IDs, but only during conversion, not during measurement.
The default single-worker path retains original request/completion order,
read/write operations, byte ranges, chunk sizes, realtime pacing and optional
fsync/advice. Multi-worker async/wave modes preserve parent submission order and conflicting-write
dependencies, but independent syscalls/completions may be reordered, changing cache behavior. FIU
limits/counts remain page-based; MSR/Baleen remain request-based.

The native backend enters a C++ library once via ctypes (GIL released for the
whole call). Optional `replay_dispatch=pull` is a separate, relaxed-order mode:
workers lock the shared iterator to claim the next logical task, unlock before
I/O, and do not check cross-worker page dependencies. The main thread is also
an I/O worker; workers=N creates N-1 peers. FIU still claims page events, MSR and
Baleen whole requests (all spans stay on one worker). Batch size is ignored,
there is no dispatcher queue, and realtime pacing is explicitly unsupported.
Its results must not be treated as strict dependency-preserving replay. The
default remains async. See `eval/blocks/README.md` for commands and metadata.

In the default path, one worker runs inline; multiple workers are persistent native
threads in the same process. Default `replay_dispatch=async` uses a shared ready
queue and bounds registered unfinished requests to `workers*replay_batch_size`
(default factor32). Async v2 additionally holds at most 8 decoded complete tasks
locally before registration; these cannot execute and are flushed before any
potentially blocking input read. Dependencies include queued and running predecessors. An idle worker
can run later independent requests while earlier conflicting ones remain blocked;
completion immediately releases successors. No wave/input-batch drain is required.
All request ranges stay on one worker. A mutex/condition-variable handoff
replaces per-request Python decoding, pipe round trips and poll construction.
`replay_dispatch=wave` retains the former batch-barrier control. Read/read can overlap.
Actual syscall order among independent requests is not guaranteed.
Input remains batched (2048 wire records); backing I/O is not coalesced, task
ready/capacity notifications remain event-driven. Async v2 publishes up to 8
already available tasks under one lock; partial groups are not held across an
input-batch boundary. On a full window it coalesces space wakeups for a small
credit group (at most 8, never more than half the capacity except capacity1),
not for an empty window. Completion releases dependencies immediately; EOF
drain waits for all tasks, as before. See `scripts/REPLAY_ASYNC_GROUP.md`.
Thread creation, per-worker buffers and synchronization remain measured costs.
Native read buffers are reused (unlike Python pread's returned bytes objects);
each worker has separate chunk-sized read and zero-write buffers.

Build automatically happens outside the measured cgroup, before an arm starts,
using `g++ -O3 -std=c++17 -pthread`. Source/compiler/flags key the cached library
in `blocks/.native_build/`. Config records `replay_backend`, `native_build_key`,
`native_library` and `native_sha256`; worker checks its binary hash before use.
No compiler is invoked in the measured worker. Manual prebuild:
`python3 blocks/native_replay.py`. Native tests (small temporary files only):
`python3 blocks/tests/test_native_replay.py -v`.
Input conversion and wire code are unchanged: switching backend does not
invalidate existing binary trace caches when source identities/options match.

Run metadata records `replay_processes`, `io_worker_processes`,
`io_worker_threads`, `dispatcher_processes`, `worker_backend` and
`max_inflight_io`. Native has one process total; multiworker dispatch and I/O
share that process, so process-role counts must not be summed. Its N extra
I/O threads (zero for inline) inherit cgroup and CPU affinity. The Python
backend retains N children plus the parent when workers>1. All replay threads
and processes are included in cgroup CPU/op and inherited PID-scoped perf.

The feeder inherits the launcher's cgroup (which must be outside the workload
cgroup). It uses one allowed CPU outside the worker's affinity if available;
otherwise it shares a worker CPU, logs a warning and records that condition.
`--cpu` selects the shared replay affinity; `--workers` sets concurrency,
not exclusive per-worker core binding.
This extra input process changes the experiment protocol; rerun baseline and
policy under the same protocol instead of claiming its throughput difference
from historical Python parsing runs as a cache_ext optimization.

Throughput includes input-supply stalls and binary decoding. Worker CPU/op and
perf exclude feeder CPU; `trace_input.json` separately reports feeder user/system
CPU, lifetime elapsed time (including prefill/gate/backpressure), peak RSS,
membership, affinity and record counts. Do not add its lifetime to worker wall
time. Conversion time is logged separately in `input_prepare/<key>/<attempt>/convert.log`
under the preparation output directory and in the cache manifest. Each arm's
`trace_warm.log` and `trace_input.prewarm` record prewarming duration, bytes,
checksum, cgroup and CPU affinity. Neither stage is included in worker
throughput or feeder CPU. `input_receive_seconds`
times batch reads including waiting and copying;
it is **not** pure off-CPU time and cannot be subtracted to derive a hypothetical
"zero-input-cost" throughput. A slow feeder or shared device pressure can still
limit replay; this isolation does not guarantee an I/O-bound benchmark.

### Persistent binary trace cache

Existing comparison commands automatically invoke `convert_trace.py` before
replay. Default storage is `<trace-directory>/.cache_ext_binary/<dataset>/`:

```text
prxy_1.<cache-key>.bin   # 32-byte records, bounded batch framing, success footer
prxy_1.<cache-key>.json  # identities/options/version, SHA256, counts, max offset
prxy_1.<cache-key>.lock # concurrent-converter lock; retain this small file
```

To prepare manually (same defaults as the benchmark):

```bash
python3 blocks/convert_trace.py msr --trace-dir /root/data/msr --trace-glob prxy_1.csv
# Or reproduce the exact transformation options from a recorded benchmark:
python3 blocks/convert_trace.py --config /absolute/path/to/run.json
```

For FIU/Baleen use `fiu`/`baleen` and the same trace selection and mapping
options as replay. `--max-events`, `--read-only`, `--realtime` and Baleen
mapping/unknown-operation settings affect the key. Speedup, chunk size,
cgroup size, CPU, policy and perf mode do not, since they do not change records.
FIU limits still count expanded pages. The default full-trace preparation can
reuse the manifest's maximum offset without scanning text again; an explicitly
wider preparation scan (or FIU preparation with a truncated replay) retains the
original full/wider scan outside the cgroup.

Override storage with converter `--cache-dir PATH`, benchmark
`--trace-cache-dir PATH`, or shell runner `trace_cache_dir=PATH`. Keep this
directory outside the backing watch directory. No new option is needed for
automatic reuse. A full prxy_1 cache is approximately 5.4 GB; source/parameter/code
changes create separate files and **old caches are not automatically deleted**.
Ensure sufficient disk space, especially if rebuilding an invalid existing file.

Conversion hashes source files once and records ordered absolute paths, device/
inode, size, nanosecond mtime/ctime, transformation options and converter/parser
code digest. Reuse checks these identities without rereading source text; keep
sources available and immutable. `--verify` additionally rehashes sources and
binary data before reuse. Stat identities are not a content proof (e.g. restored
timestamps or coarse inode timestamp resolution); use `--verify` when source
immutability cannot be assumed. Conversion detects changed source identities, uses a per-key
lock, fsyncs data and atomically publishes the binary and completed manifest;
missing/mismatched manifests or truncated/changed files trigger reconversion
in the independent preflight stage only. A formal arm refuses to convert if
the prepared input is subsequently missing or changed.
Incomplete `*.tmp-*` files are never used (SIGKILL can leave these behind).

The feeder verifies the whole binary SHA256 incrementally, with no per-record
Python encoding/decoding, and sends the success footer only after verification.
Corruption discovered during feeding fails the run; some prior IO may already
have executed, so restore backing before retry. There is no timed fallback to
text parsing. Each result records cache path/key/hash and whether it was reused.
All formal arms record `trace_input.binary_cache.reused=true`: conversion is no
longer attributed to the first baseline. Every arm prewarms the binary input
after backing preparation/cleanup and policy startup, immediately before feeder
startup. This standardizes input preparation, not global machine state, and
does not prove that every historical first-arm slowdown was input-related.

To prepare without running any arm, append `--prepare-input-only` to a valid
`a_bench_blocks.py` command. Both shell comparison runners do this automatically
before baseline/policy runs; conversion failure stops the comparison. They
record the preflight output in `input_prepare.console.log` at the comparison
root. Do not mix new measurements with old non-prewarmed arms.

## Outputs

`--results-file` is a JSON list of `{config, results}` records, like other
`a_bench_*` scripts. Matching configurations are reused; `--no-reuse-results`
writes a new numbered results file. Use separate results files when changing
kernel/readahead/environment settings that are not part of the config key.

Each run has an independent directory under `--output-dir`:

| File | Contents |
| --- | --- |
| `run.json` | Config, phase/status, command, resource/prefetch settings, errors |
| `prepare.log` | Optional preparation scan/output, separate from replay |
| `trace_warm.log` | Per-arm source-cache DONTNEED advice then binary prewarm before sampling/perf/timing; source identities/advice, SHA256, bytes, time, cgroup and CPU |
| `trace_input.log`, `trace_input.json` | External feeder diagnostics, CPU/memory/accounting identity and completion counters |
| `replay.log` | Replay stdout/stderr and cgroup membership |
| `policy.log` | Optional loader stdout/stderr |
| `before.json`, `after.json` | Raw memory, PSI, CPU and I/O boundary snapshots |
| `resources.jsonl` | Initial/periodic/final memory, PSI, CPU, per-device I/O and reclaim samples/deltas |
| `sampler.json`, `sampler.log` | Sampling metadata and diagnostics |
| `perf.json` | Mode, exact commands, process IDs, enable/release times, exit status |
| `perf.data`, `perf-record.log` | Optional perf call-stack samples and diagnostics |
| `perf-stat.csv`, `perf-tracepoint.log` | Optional tracepoint counts and diagnostics |

`--no-sampling` disables periodic sampling, not boundary snapshots. Counter
absence/reset is represented as missing, not zero. `resource_window` contains
counter deltas/rates and PSI stall fractions. These are not direct cache-hit
rates. Replay summaries preserve their original counters; `operation_unit`
distinguishes pages from requests. `process_elapsed_seconds` includes worker
Python startup, binary decoding, input waiting and supervision latency,
not just backing I/O service time.

Sampling schema version 2 preserves raw values and adds `cpu_stat`, `io_stat`,
`memory_events` and `cache_ext_reclaim_stat` window deltas/rates. CPU `*_usec`
values are microseconds, I/O `*bytes` are bytes and `*ios` are operation counts.
I/O devices are kept separate: summing logical and underlying devices can
double-count I/O. A device appearing during a window has unknown initial
counters, so that window's deltas are null. The optional cache_ext file is null
and listed under `unavailable` on kernels without it, not treated as zero or a
sampling failure. Sampler overhead is recorded in `sampler.json`; reads across
multiple cgroup files are not an atomic snapshot.

## Perf

Add `--perf-mode none|record|tracepoint|both` (default `none`). This is independent
of `--no-sampling`. Record defaults to `--perf-event cycles --perf-frequency 99`;
the executable can be selected with `--perf-binary`. Default tracepoints are
`filemap:mm_filemap_add_to_page_cache` and the custom-kernel
`filemap:mm_filemap_add_to_page_cache_prefetch`. Override with
`--perf-tracepoints SYSTEM:EVENT,SYSTEM:EVENT` when intentionally using a
different event set.

Perf must support `--delay=-1` and `--control=fd:...` with acknowledgements.
Missing events, attachment failures and unsupported/uncounted stat events fail
the run instead of silently producing zeros. No perf permission settings are
changed automatically. Tracepoints explicitly request kernel context (`:k`),
preventing perf from silently applying a userspace-only restriction. Record's
event privilege filters follow perf semantics; use e.g. `--perf-event cycles:uk`
to require both domains or `cycles:u` for intentionally userspace-only sampling.
A valid record file can contain few or no samples for
very short replays; record sampling is not an exact operation counter.

Collection attaches to the replay parent before gate release, with perf's default
inheritance for subsequently forked I/O children. It includes Python startup,
binary decoding and dispatch/IPC, not external trace parsing or preparation.
Unrelated background tasks are outside that process tree. Events can include
files other than backing; inspect recorded PID/TID coverage when checking a run.
Page-cache additions/prefetch events are not demand misses or cache-hit rates.
This uses the same monitoring modes as Twitter, but not its `run_leveldb` PID
search or fixed warmup/runtime windows. View call stacks with:

```bash
perf report --stdio -i <run-directory>/perf.data
```

## Optional full backing population

The default remains `fill_backing=false`: preparation retains the existing sparse
or allocated-but-unwritten behavior. For MSR, FIU and Baleen, `--fill-backing`
(shell option `fill_backing=true`) writes a repeated nonzero synthetic pattern to
**every logical byte of the prepared backing**. This covers the superset of all
trace-touched addresses; it does not reproduce original application payload and
does not guarantee a physical read for every replay miss on every storage stack.

Population requires `--prepare`/`prepare=true`. It runs before cache cleanup,
policy startup, perf and replay timing. The preparation log records the scheme,
logical and allocated bytes, written bytes, extent-checked bytes and elapsed time.
The implementation uses bounded 1 MiB writes, `fsync`, a `SEEK_HOLE` extent check
and `POSIX_FADV_DONTNEED`. It does **not** read the payload back. Logs explicitly
record `content_readback=false` and `verified_bytes=0`; extent checking does not
verify byte contents. Filling a large backing still takes time and disk space,
even though that time is excluded from replay throughput. Earlier logs with
nonzero `verified_bytes` describe the older full-readback preparation.

Use a separate filled seed. The shell runner writes
`<seed>.fill_backing.json`; restore requires scheme and logical-size agreement.
A seed with this manifest is rejected for an unfilled arm, and an unfilled seed
is rejected when `fill_backing=true`. The older manual MSR `.img.json` workflow
below is independent and remains supported.

For limited storage, both comparison shell runners also accept
`backing_seed_mode=refill prepare=true fill_backing=true`. This omits seed
creation/restoration and regenerates the same full-file synthetic pattern before
**every** baseline and policy arm, using full writes, fsync and extent checking
path outside replay timing. Only one working backing is needed. The batch runner
still retains working files by default; a sequential caller may delete each
experiment-owned backing after that trace finishes. Replay results, fill logs and
the `nonzero-full-file-v1` scheme remain as provenance, but there is no seed image.
The default seed-copy workflow is unchanged.

For the installed F1 kernel, `bash scripts/run_msr_filled_f1.sh --execute`
runs all locally available MSR traces sequentially with FIFO/S3FIFO, a shared
baseline per repetition, three repetitions, w1c1 async-single/batch64, 50% WSS,
and no perf. It uses the refill mode above. After each trace exits, it deletes
only that run's working `backing.img` before starting the next trace; failed
traces are recorded in `status.tsv` and do not prevent later traces from running
(interrupts or failed kernel-identity checks stop the run). Results and fill
preparation logs remain under `results/blocks/msr_filled_f1_w1c1_<run-id>`.
Use `--run-id ID`, `--traces NAME,...`, or `--repetitions N` to override these
choices. Without `--execute`, it only prints the dry-run plan.

The budget-mode `run_lib.sh` helpers accept an optional final boolean while
preserving old calls. Filled blocks use `$EXP/seeds/<dataset>_<trace>.filled.img`;
unfilled blocks retain `$EXP/seeds/<dataset>_<trace>.img`. Use a new result label
for every block and do not mix filled and unfilled arms in one paired comparison:

```bash
# First filled block: create and then protect the filled seed.
run_ab_block perf_filled/global/stg_1_s3fifo msr stg_1 s3fifo create 1 true

# Later filled block: restore the same seed, with a different result label.
run_ab_block perf_filled/global/stg_1_s3fifo_r2 msr stg_1 s3fifo restore 1 true

# Existing behavior; the final false may also be omitted.
run_ab_block perf_sparse/global/stg_1_s3fifo msr stg_1 s3fifo restore 1 false
```

Each arm records `fill_backing` and `backing_fill_scheme` in result configuration,
`comparison.txt`, `arm.env`, `block.env` and `identity.json`. Filled-block seed
identity also includes the provenance-manifest SHA256.

## Populated MSR backing (legacy manual workflow)

`replay_msr.py --prepare` only extends a file; holes and unwritten extents do
not reproduce reads from pre-existing storage data. For a paired experiment,
create a separate seed with real nonzero data in every trace-touched 4KB page:

```bash
python3 blocks/prepare_msr_seed.py --trace /root/data/msr/src2_2.csv \
  --output /root/data/blocks_populated/seeds/src2_2.img
bash eval/blocks/a_single_policy_compare.sh msr src2_2 s3fifo \
  cgroup_pct=50 test_perf=false perf_mode=none test_memory=true \
  backing=/root/data/blocks_populated/work/src2_2/backing.img \
  backing_seed=/root/data/blocks_populated/seeds/src2_2.img \
  backing_seed_mode=restore results_dir=/root/cache_ext/results/blocks/populated_pair1
```

The initializer refuses existing outputs, merges overlapping page ranges,
checks available space, writes and fsyncs nonzero synthetic data, verifies all
initialized bytes and checks SEEK_HOLE coverage. Untouched regions remain
sparse. Its `.img.json` manifest records the trace SHA256, read/write page
access counts, WSS, allocated size and verification result. Counts are accesses,
**not simulated misses**. The nonzero pattern survives the runner's sparse-copy
reset. A fresh result directory is required for each repetition. Initialization
and seed restoration are outside the replay timing; replay semantics and the
existing default sparse preparation are unchanged. This represents initialized
synthetic storage, not the original MSR data payload.

`scripts/analyze_msr_pairs.py` exports real replay comparisons from completed
results.json files; select one IO device
layer and never sum stacked-device counters or interpret missing values as zero.

## Optional host-state snapshots

Pass `host_snapshots=true` to either Blocks comparison shell script, or
`--host-snapshots` to `bench/a_bench_blocks.py`. Disabled by default; independent
of `test_memory`, perf and `feeder_diagnostics`. Enable identically on all arms.

Each arm writes `host_snapshots.jsonl` beside `run.json`. It records raw host
meminfo/vmstat, zone watermarks, buddy free lists, CPU/disk counters, PSI and VM
watermark/dirty settings. Checkpoints are before backing preparation, before seed
restore, after backing cleanup, and after input prewarm but before
worker release. Managed-file hygiene also adds before/after startup cleanup and
after-arm cleanup checkpoints. Preparation/restore checkpoints occur only when those operations
are enabled. Periodic snapshots run approximately once per second for the first
45 seconds after release, stopping early if replay ends. Missed deadlines are
skipped, not replayed. Monotonic timestamps align with `resources.jsonl`;
`worker_release` supplies the replay origin. `errors`, `read_duration_ns` and the
final `collection_ns` expose missing data and collector cost.

Sampling uses the existing external experiment parent, not the worker or its
cgroup. It does not read trace/backing contents, invoke mincore, add BPF probes,
or change memory settings. Its host CPU/IO cost is small but not zero; do not
silently mix instrumented and uninstrumented arms. This captures evidence, not a
fix for first-arm host memory pressure.

Unit test (no benchmark or privileged changes):
`python3 -B scripts/tests/test_blocks_host_snapshots.py -v`.

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/tests/test_blocks_benchmark.py -v
PYTHONDONTWRITEBYTECODE=1 python3 scripts/tests/test_blocks_monitoring.py -v
# Optional real perf test on a short synthetic process, without creating cgroups:
PYTHONDONTWRITEBYTECODE=1 BLOCKS_PERF_TESTS=1 \
  python3 scripts/tests/test_blocks_monitoring.py -v
# Opt-in: creates/removes unique temporary cgroups, uses only synthetic traces.
sudo env PYTHONDONTWRITEBYTECODE=1 BLOCKS_CGROUP_TESTS=1 \
  python3 scripts/tests/test_blocks_benchmark.py -v
# Add BLOCKS_PERF_TESTS=1 to also exercise real cgroup replay with both perf modes.
```
