# Blocks Policy Comparisons

These runners follow the Twitter policy/iteration/monitoring-mode flow, with
an optional Linux baseline before a standalone cache_ext policy. They call
`bench/a_bench_blocks.py`; the Python
benchmark owns the workload cgroup, sampling and policy process lifecycle.
Dispatcher startup is not implemented by these shell runners. Optional perf
collection is managed by the Python benchmark using the replay PID.
The single runner disables MGLRU for both baseline and policy stages by default,
then restores its original global setting on exit. Use `mglru=keep` to retain the
current setting for both stages. A global lock prevents concurrent Blocks runners
from changing the setting during a comparison. Readahead, cache, swap and SMT
settings are not changed globally.
With MGLRU enabled, this kernel bypasses the cache_ext reclaim path for memcg
reclaim, so `mglru=keep` is intended for diagnostic comparisons only.

## WSS And Layout

For the FIU mail-07 monitoring-order check, use:

```bash
bash eval/blocks/mail07_perf_sequence.sh policies=s3fifo,fifo,lfu \
  cgroup_pct=50 cpu=1 workers=1 perf_mode=record \
  results_dir=/root/cache_ext/results/blocks/fiu/mail-07/perf_abba_01
```

This runs `perf -> no_perf -> no_perf -> perf`, with one fresh baseline per
round followed by the listed policies. Results are separate under
`round01_perf/<policy>/`, `round02_no_perf/<policy>/`, `round03_no_perf/<policy>/`
and `round04_perf/<policy>/`. Baseline references never cross rounds.
Supply `backing_seed=EXISTING_FILE` to restore a historical initial backing in
every arm; otherwise the first arm creates one shared seed. Independent input
conversion and per-arm external binary prewarming apply automatically. The
script refuses existing output directories and stops on an arm failure or a
changed loader hash. `dry_run=true` prints/checks commands without a benchmark.
This sequence tests monitoring/order sensitivity, not a randomized estimate of
all policy-order effects; policy order remains fixed within each round.

Memory limit (single runner defaults to 70%; total runner currently defaults to
50%, preserving the local experiment configuration):

```text
memory.max = ceil(wss_bytes * cgroup_pct / 100 / 1048576) * 1048576
```

The WSS table must contain unique `trace` names and positive integer `wss_bytes`.
Extra columns such as `unique_pages` and `requests` are preserved in the source
table but are not needed for sizing. Override column names with
`wss_trace_column=... wss_bytes_column=...` when necessary.

| Dataset | WSS table | Default trace location |
| --- | --- | --- |
| MSR | `/root/data/msr/msr_wss.csv` | `/root/data/msr/<trace>.csv` |
| FIU | `/root/data/fiu/fiu_wss.csv` | `/root/data/fiu/<trace>/*.blkparse` |
| Baleen | `/root/data/baleen/baleen_wss.csv` | `/root/data/baleen/<trace>/full.trace*` |

The single runner accepts `trace_dir` and `trace_glob` overrides. The total runner
uses this conventional layout. FIU/Baleen tables/data can be added later; their
actual schemas have not yet been checked. The table is never computed from a
trace file's byte size or from the backing file's maximum offset.

For the current MSR `src2_2`, WSS is **21,811,376,128 bytes**; 70% rounded to MiB
is **14561M = 15,268,315,136 bytes**, approximately 14.22 GiB.
Unlike the Twitter runner's 12 GiB cap, the default here is unlimited so this
uploaded trace is not silently excluded. To impose that cap, use
`max_cgroup_bytes=12884901888`; at 70%, `src2_2` will be skipped, not clamped.

This is a whole-trace footprint ratio, not a measurement of instantaneous WSS.
`max_events` does not recompute WSS for the replayed prefix. Also, `memory.max`
includes Python, anonymous memory and trace-file cache, not only backing cache.
For very small WSS values, 70% may be insufficient even for the Python runtime;
there is no hidden minimum-memory adjustment.

## Single Comparison

Preview the exact commands without any writes or workload execution:

```bash
./eval/blocks/a_single_policy_compare.sh msr src2_2 s3fifo \
  max_events=100000 dry_run=true
```

Run baseline and S3FIFO, with one repetition of each:

```bash
sudo ./eval/blocks/a_single_policy_compare.sh msr src2_2 s3fifo \
  max_events=100000 test_memory=true memory_interval=1 \
  results_dir=/root/cache_ext/results/blocks/src2_2_s3fifo_01
```

`results_dir` must not already exist; outputs are never overwritten or silently
reused. Without it a new timestamp/PID path is selected. Defaults include
`prepare=true`, `max_events=0` (whole trace), `test_memory=true`, and
`cache_cleanup=backing`. Run `--help` for other options.

Policy cgroups default to `cache_ext_blocks_policy_<pid>`. The kernel enables
cache_ext only for cgroup names starting with `cache_ext`; custom
`cache_ext_cgroup=...` names must use that prefix too.

`prepare=false` requires a pre-existing, sufficiently sized backing file.
Default backing is `/root/data/blocks_backing/<dataset>/<trace>/backing.img`,
separate from traces/results and shared sequentially across stages. A persistent
`.compare.lock` sibling is used for `flock`; do not delete an in-use lock file.
This lock coordinates these runners, not unrelated programs accessing the file.

Preparation may create sparse/unwritten extents, which do not model real disk
reads. After initial preparation, the runner saves the backing content in
`results_dir/backing_seed.img`; before every stage, including the first, it
restores that content and its sparse layout.
The total runner shares one seed per trace across policies, repetitions and perf
modes under `results_dir/.backing_seeds/`. Seeds are retained with the results and
can consume as much disk space as the populated backing (reflinks are used when
available). For storage-performance conclusions, supply a consistently populated
backing file. FIU/MSR can use `read_only=true`
to convert writes to reads, but that changes the original workload. Baleen
does not currently support that option. No write-mode flag is silently changed.

## Multiple Comparisons

### Input prewarm and managed cache cleanup

Every binary-feeder arm prewarms its input outside the worker cgroup and measured
interval. Input mlock support and its CLI parameters have been removed; no host
RAM is reserved for the input. Keep the same preparation in baseline and policy.

```bash
./eval/blocks/a_total_single_policy_compare.sh dataset=fiu traces=mail-09 \
  policies=s3fifo cpu=1 workers=1 cgroup_pct=50 test_perf=false \
  cache_cleanup=backing feeder_diagnostics=true
```

Source-cache advice plus prewarm does **not** guarantee residency during replay.
Managed-file cleanup reduces historical cache leftovers; feeder disk-read and
input-receive statistics still need checking under stronger memory pressure.
`feeder_diagnostics=true` is now available in both total/single scripts. Even
when it is off, the current binary feeder records two `/proc/self/io` snapshots
around relay as `trace_input.statistics.relay_process_io_delta`, excluding final
diagnostic log writes. This is process I/O attribution, not a disk-latency probe.

Binary-feeder arms now use `input_preparation=preflight-source-dontneed-prewarm-v2`.
After backing restore/cleanup and before binary prewarm, **every arm** (converted
or reused input, baseline or policy) opens only the manifest-listed source traces
read-only and issues `POSIX_FADV_DONTNEED` for their clean cached pages. File
identity is checked; aliases of binary input, backing or backing seed are refused.
Failed advice stops preparation rather than silently claiming a standardized arm.
This source-advice step performs no source fsync, global drop_caches or data
deletion. Separately, default `cache_cleanup=backing` now clears managed historical
backing/binary caches before each arm and clears its own backing/seed/input after
shutdown. See `blocks/README.md` → Cache And Isolation for exact directory scope
and the cross-process lock. Cleanup does not change the replay loop.
Advice is best-effort, not proof of eviction; mapped/dirty/concurrently accessed
pages can remain. Do not run unrelated consumers of these same source files in
parallel: page cache is shared and this preparation can affect them.
`trace_warm.log` and `results.json` → `trace_input.prewarm.source_cache_cleanup`
record files, identities, advice status and duration; with diagnostics enabled,
source residency and host/cgroup environment before/after are also saved.
Compare this preparation protocol separately from older results, and verify that
input residency remains high and feeder disk reads disappear. The existing
`feeder_diagnostics=true` ABBA/SBBS commands require no new options.

To verify whether the w1c1 FIU mail-03/mail-09 input-receive gap depends on
arm order, use `fiu_input_abba.sh`. It fixes native replay, one worker/CPU,
binary feeder, 50% WSS, full trace, 1s memory sampling, and no perf. Each
trace runs baseline → S3FIFO → S3FIFO → baseline with four independent result
files and the same restored backing seed from the earlier w1c1 run. It
also accepts `order=sbbs` for S3FIFO → baseline → baseline → S3FIFO. The script
preflights the binary input once, then the benchmark prewarms it for every
arm. The script checks the seed identity after every arm, and the final
`summary.csv` verifies trace, capacity, binary input, native implementation,
and S3FIFO hashes. It will not overwrite previous results or seeds.

```bash
./eval/blocks/fiu_input_abba.sh dry_run=true
./eval/blocks/fiu_input_abba.sh traces=mail-03,mail-09
./eval/blocks/fiu_input_abba.sh traces=mail-03,mail-09 order=sbbs
```

For first-arm input stalls, enable the same optional diagnostics in every arm:

```bash
./eval/blocks/fiu_input_abba.sh traces=mail-09 order=abba feeder_diagnostics=true
./eval/blocks/fiu_input_abba.sh traces=mail-09 order=sbbs feeder_diagnostics=true
```

`--feeder-diagnostics` is also accepted directly by `a_bench_blocks.py` (current
native/python binary feeder only). Default is off. `trace_input.diagnostics.jsonl`
contains cumulative batch-level file-read, pipe-write and processing wall time,
plus approximately 1-second `/proc/self/io`, schedstat, CPU, faults and context
switch snapshots. Processing is the remaining batch wall time, including hashing,
framing and any scheduling within those regions, not pure CPU. Buffered Python
file reads are measured, not individual kernel read syscalls. All snapshots use
monotonic timestamps and are buffered until feeding ends; a blocked batch creates
a longer window, not a fictitious 1-second sample. Startup/gate pipe waits are
included: align with the worker start, not just feeder elapsed time. CPU, runqueue
wait and wall-time regions overlap and must not be added together. Zero schedstat
wait does not establish no scheduling delay if kernel schedstats are disabled.
Input conversion code hashes change with this update; the first preflight may
reconvert outside measurement. Do not mix old/new implementation hashes as a
clean policy comparison.

The same diagnostic switch also records input residency and memory pressure:

- `input_before_prepare.json`: host/feeder-cgroup environment before backing preparation.
- `trace_warm.log` / `trace_input.prewarm.diagnostic_checkpoint`: after the full input prewarm.
- `input_pre_release.json`: input residency and environment before the gated worker is released.
  `trace_input.worker_release_monotonic_ns` is the actual release marker in results.json.
- `trace_input.diagnostics.jsonl`: environment snapshots about every second; complete
  input residency at feeder initialization, about every 10 seconds and at completion.

Residency uses read-only private mmap + mincore without touching, populating or
locking input pages. It reports file identity, total/resident pages, fraction and
four file-position quarters. Empty files report no fraction; failures report an
error, not zero residency. The measurement requires file ownership or root to
avoid unprivileged mincore's optimistic privacy fallback. These are instantaneous
observations, not a residency guarantee or eviction attribution.
Environment snapshots contain meminfo (kB), selected cumulative vmstat counters,
per-NUMA-node/zone free/min/low/high/boost (pages), host memory PSI, and memory
limits/current/stat/events/PSI of the feeder cgroup and its ancestors. Pre-start
snapshots run in the launcher/prewarm process in the same external cgroup as the
feeder. This does not sample the worker's limited cgroup; its existing resources
log does that. Diagnostic durations and actual monotonic timestamps are included.
No global cache drop, mlock, sysctl adjustment or policy change is performed.
Runtime snapshots are synchronous at batch boundaries: a blocked batch delays
sampling, and snapshot CPU time is part of feeder CPU cost. Evaluate overhead
using `snapshot_duration_ns`, environment `duration_ns` and residency `duration_ns`.

I/O windows now treat a newly appearing device as starting at zero only when
both io.stat reads succeed and the cgroup identity is unchanged. Failed reads,
missing fields, vanished devices and decreased counters remain unknown.
`scripts/recompute_blocks_io.py ROOT [ROOT ...]` creates `io_corrected.csv`
from saved per-arm before/after snapshots without altering old results. Each
device has its own row: never sum stacked dm and physical-device statistics.

Use `seed_dir=EXISTING_DIR` to select different immutable initial backing
seeds; the default is
`results/blocks/total_fiu_20261029-111039_109501/.backing_seeds`.
This isolates order sensitivity; it does not by itself identify which part of
pipe-read time is feeder waiting versus scheduling.

To reproduce the pre-multiworker transport, use
`b_total_single_policy_compare.sh`. It fixes one external feeder and one
inline Python I/O worker (`replay_backend=legacy workers=1`). Select the
feeder using `feeder_source=binary|raw` (default `binary`):

- `binary`: `a_total` → `a_single` → `a_bench_blocks.py` → `convert_trace.py`
  preflight (original text → cached binary) → binary prewarm → archived
  `trace_stream.py` feeder (`convert_trace.lookup` → `relay` → pipe) → archived
  `RecordStream`/`replay_stream` worker → `replay_*.py` backing I/O.
- `raw`: `a_total` → `a_single` → `a_bench_blocks.py` →
  `legacy_raw_feeder.py` (`trace_records` reads/parses the original text →
  `send_records` encodes bounded pipe batches) → the **same** archived
  `RecordStream`/`replay_stream` worker → `replay_*.py` backing I/O. No binary
  conversion, lookup or prewarm runs in this mode.

Both paths use the SHA256-checked archived transport at
`backups/blocks_single_worker/pre_multi_binary/blocks/trace_stream.py`.
The raw feeder restores its pre-binary-cache call path using that archive's
`trace_records()` and `send_records()` functions; the archive itself is not
edited. Cgroup setup, policy loading, result collection and the current
`replay_*.py` I/O primitives remain the current versions; this does **not**
restore an entire historical benchmark checkout. The raw feeder parses text
**during** each measured arm but remains outside the workload cgroup and perf
worker scope. It can compete for host CPU/IO; feeder bottlenecks can still
affect throughput. Results default to separate
`results/blocks/legacy_<feeder>_<dataset>_*` directories, overridable with
`results_dir=`. `run.json` records `feeder_source` and `input_source`, and
`trace_input.json` records feeder CPU/time plus the input source.

```bash
./eval/blocks/b_total_single_policy_compare.sh dataset=msr traces=src2_2 dry_run=true
./eval/blocks/b_total_single_policy_compare.sh dataset=msr traces=src2_2 \
  policies=s3fifo,fifo,lfu test_perf=false cgroup_pct=50 feeder_source=binary
./eval/blocks/b_total_single_policy_compare.sh dataset=msr traces=src2_2 \
  policies=s3fifo,fifo,lfu test_perf=false cgroup_pct=50 feeder_source=raw
```

```bash
# Default: MSR src2_2, S3FIFO, 50% WSS, one repetition, no_perf, baseline + policy.
./eval/blocks/a_total_single_policy_compare.sh dry_run=true

sudo ./eval/blocks/a_total_single_policy_compare.sh \
  dataset=msr traces=src2_2 policies=s3fifo,fifo,lfu repetitions=1 \
  test_perf=true,false perf_mode=record skip_baseline=false \
  max_events=100000 results_dir=/root/cache_ext/results/blocks/msr_compare_01

# Once FIU data and its WSS table are uploaded:
./eval/blocks/a_total_single_policy_compare.sh dataset=fiu traces=all dry_run=true
```

Environment defaults include `DATASET`, `TRACES`, `POLICIES`, `REPETITIONS`,
`DATA_DIR`, `WSS_CSV`, `CGROUP_PCT`, `MAX_CGROUP_BYTES`, `RESULTS_DIR`,
`BACKING_ROOT`, `TEST_MEMORY`, `MEMORY_INTERVAL`, and `MAX_EVENTS`.
`TEST_PERF`, `PERF_MODE` and `SKIP_BASELINE` also set experiment defaults.
CLI key/value arguments override them. Policies/traces are comma-separated.

To append unstarted traces to an existing result root, pass
`append_results=true results_dir=EXISTING_DIRECTORY traces=NAME,...`.
The runner checks the entire selected trace list before starting: an existing
trace directory, seed or fill manifest is an error, including partial failed
traces. This mode does not resume individual arms or overwrite earlier results.
`traces=all` is rejected in append mode. The default still requires a new root;
`APPEND_RESULTS` supplies the environment default for this option.

The total runner reads the WSS table, skips unavailable traces and missing
standalone loaders, and iterates **trace -> policy -> iteration -> test_perf**.
`test_perf=false` is the default, matching the current Twitter loop; use
`test_perf=true,false` to run perf followed by no_perf for each iteration.
`false,true` reverses this innermost order; `true` runs only perf.

`skip_baseline=false` is the default. The first available policy runs a baseline for each
trace/iteration/test_perf combination. Later policies reuse that same baseline,
with `baseline_source.txt` pointing to its `results.json`; select the
`policy_mode=baseline` record when comparing. Baselines are never shared across
traces, iterations or perf/no_perf modes.
Set `skip_baseline=true` to omit baselines and `baseline_source.txt`.
No batching layer is added; repetitions default to **1**.

Available direct policies depend on executable `policies/cache_ext_<name>.out`
files. In particular, dispatcher-only LRU/ARC plugins are not automatically
substituted for missing standalone loaders.

## Memory And Perf Monitoring

`test_memory=true` (default) starts periodic cgroup sampling outside the workload
cgroup. It collects memory usage, workingset counters, PSI, CPU usage, per-device
I/O, memory events and optional `memory.cache_ext_reclaim_stat` counters.
`test_memory=false` disables periodic samples but retains boundary snapshots.
This reuses the existing blocks sampler rather than Twitter's LevelDB PID lookup.

Perf is independent of `test_memory`. The single runner supports:

| Option | Collection |
| --- | --- |
| `perf_mode=none` | No perf process |
| `perf_mode=record` | Call-stack sampling, default `cycles` at 99 Hz |
| `perf_mode=tracepoint` | Page-cache add/prefetch event counts |
| `perf_mode=both` | Both record and tracepoint collection |

In the **single runner**, `test_perf=true` is an alias for `both` and false means
`none`; an explicit `perf_mode` takes precedence regardless of argument order.
In the **total runner**, `perf_mode=record|tracepoint|both` selects only the
true/perf round (default `record`). The false/no_perf round always uses `none`,
even when `perf_mode=both` is supplied. Total rejects `perf_mode=none`; use
`test_perf=false` instead. Each baseline and its policies use identical monitoring.

```bash
sudo ./eval/blocks/a_total_single_policy_compare.sh \
  dataset=msr traces=src2_2 policies=s3fifo repetitions=1 \
  test_memory=true memory_interval=1 test_perf=true,false perf_mode=both \
  skip_baseline=false \
  results_dir=/root/cache_ext/results/blocks/msr_both_01
```

Replay waits at a startup gate until perf has attached and acknowledged event
enablement. Preparation, policy startup and the external trace feeder are
excluded; worker Python exec/startup, binary decoding and backing IO are
included. There is no fixed warmup or perf-duration timer.

Input conversion is an independent preflight before any measured arm, outside
the tested cgroup. Later runs reuse it when source identities, options
and code version match. Before **each** baseline/policy arm, a separate process
reads and SHA256-checks the complete binary input with a 4 MiB buffer, outside
the tested cgroup and before perf/sampling/timing starts. It does not read source
text or backing, or perform a global cache drop. This standardizes preparation,
not guaranteed input residency throughout replay; larger-than-memory traces
can still stall the feeder. During measurement the feeder reads/checksums/copies binary batches,
with a bounded 64 KiB record batch plus a kernel pipe. The worker remains
single-process inline by default. `replay_backend=native` is now the default:
set `cpu=4 workers=2` for two C++ I/O threads plus a native dispatch loop in
one tested process, sharing the selected CPU affinity. The C++ library is built
outside the measured cgroup before execution; its SHA256 is recorded and checked.
Use `replay_backend=python` to retain the prior Python inline/fork-pipe backend.

### Native multi-worker dispatch

Available modes are `replay_dispatch=async|wave|pull`; the default stays `async`.

#### Worker-pull mode (explicitly relaxed ordering)

`replay_dispatch=pull` follows the Twitter shared-iterator model. Each worker
locks the shared binary iterator, claims the next logical task, unlocks, and
executes that task's original pread/pwrite calls. It publishes its previous
completion when next acquiring the iterator lock; EOF still joins all I/O.
The main replay thread is worker0, so workers=N uses N I/O contexts in total
(main plus N-1 threads), with no dedicated dispatcher, ready/completion queues,
dependency graph or page-range calculations. All remain inside the tested
cgroup/CPU affinity. The external feeder is unchanged.

FIU claims one expanded page event (including the existing partial-source
max_events convention); MSR/Baleen claim a whole logical request and all its
spans, even across2048-record transport batches. At most N claimed tasks can
be in flight. `replay_batch_size` is ignored (effective value1). No page I/O is
coalesced and workers never hold the iterator lock during backing I/O. The
iterator may hold the lock while waiting for another input batch; input feeding
can still bottleneck all workers. Worker errors cancel transport input waits
at100ms poll checkpoints; malformed/truncated streams cannot publish success.

**Pull claims in trace order but DOES NOT serialize overlapping cross-worker
reads/writes.** The kernel's file/folio locking is not trace-order enforcement.
It measures concurrent replay throughput, not dependency-preserving replay.
Read results, dirty/writeback timing, and cache behavior may differ. Compare
baseline/policies under the SAME mode. Existing writes contain zeros and reads
do not validate historic values, so equal final backing contents alone do not
prove equivalent trace semantics. Timestamp-paced (`realtime=true`) pull is
explicitly rejected in this first version rather than silently changing modes.

```bash
./eval/blocks/a_total_single_policy_compare.sh \
  dataset=fiu traces=mail-09 policies=s3fifo \
  cpu=2 workers=2 replay_backend=native replay_dispatch=pull \
  cgroup_pct=50 test_perf=false cache_cleanup=backing feeder_diagnostics=true
```

Results report `shared-pull-v1` (or `pull-inline-v1` for one worker),
`request_ordering=claim-order-only-no-cross-worker-dependencies` for multiple
workers, the effective batch factor and outstanding bound. `run.json` configuration
records zero dispatcher processes and N-1 additional I/O threads.

#### Dependency-preserving async and wave modes

`replay_dispatch=async` is the default for native multi-worker, non-realtime
replay. The dispatcher and workers remain in the same process/cgroup and share
the selected CPUs. Single-worker inline execution is unchanged. Timestamp-paced
replay stays on the prior immediate-submission path. Python/legacy are unchanged.

In async mode, `replay_batch_size=N` (1..256, default32) bounds the number of
**all unfinished requests** to `workers*N`: RUNNING, READY and dependency-blocked
requests all consume capacity. This option is now a window limit, NOT a minimum
batch fill, execution batch, or completed-batch requirement. `workers=2 N=32`
allows at most64 unfinished requests, but still only2 concurrent backing syscalls.

Each new request scans all older unfinished requests using cached inclusive
page ranges. A page overlap with at least one write adds a dependency edge.
Only requests with zero unfinished dependencies enter the shared ready queue;
any idle worker may execute one. A completion immediately releases successors
and frees capacity. Slot recycling consumes all outgoing edges under the same
mutex, preventing stale edges from reaching a reused slot. Same-page different-byte
accesses remain ordered, read/read can overlap, and all spans of a task stay on
one worker. No I/O coalescing, per-request probes or dispatcher process split.

The producer waits only when the bounded window is full. A blocked request does
not stop later independent requests from becoming ready within that window.
Workers may continue while the producer receives the next2048-record input batch.
Only EOF drains all remaining work; worker errors abort without publishing success.
Notifications happen as work becomes ready when consumers may be sleeping, and
as capacity becomes available when the producer is waiting. A shared mutex still
protects queues/edges, so this does not eliminate per-request synchronization or
guarantee a speedup on very cheap cache-hit I/O. Dependency scanning and edges
remain bounded by the configured window; many overlapping writes may serialize.

Use `replay_dispatch=wave` to select the previous implementation as a runtime
control **in the same native binary**:

Wave mode uses **bounded waves**, not an asynchronous deep queue:
each worker receives at most N original tasks and executes them sequentially,
with one publication/completion per batch. Requests conflicting at page granularity
(with at least one write) go to the same worker in trace order. If a new request
depends on multiple workers, the current wave completes before it is queued.
Full queues, input-batch boundaries and EOF also drain the wave. Read/read or
nonoverlapping tasks can run in parallel. Actual `pread`/`pwrite` sizes, short-I/O
handling, logical request counters and final fsync settings are unchanged; no
4KiB events are combined into larger I/O.

Wave mode amortizes synchronization but introduces a batch barrier and may delay
independent work behind a slow task. It is not guaranteed to speed up I/O-bound
traces, nor does it preserve the timing/order of independent concurrent accesses.
Dependency checks still scan bounded pending batches. Do not interpret a smaller
policy/baseline gap alone as success: compare absolute throughput and CPU/request.
Native page-range caching computes each span's inclusive first/last page once
at multi-worker submission, before locking or staging; predecessor comparisons
and wave retries reuse these endpoints. The conflict predicate and wave schedule
are unchanged. Inline replay skips this computation. Each span now stores two
additional 64-bit endpoints (16 bytes), without a separate allocation. This does
not change the binary input format or I/O byte ranges. Batch size 1 also uses the
cached predicate. `replay_dispatch=wave replay_batch_size=1` is the old per-task
dispatch control, not a frozen old binary. `async` with size1 is NOT that control.
The native library is automatically built outside measurement and its SHA is
archived. Results include requested/effective batch sizes and dispatch mode
(`inline`, `single-task`, `bounded-wave-v1`, `bounded-async-v1`, `shared-pull-v1`,
`pull-inline-v1`) and the maximum
outstanding request bound. Legacy `effective_replay_batch_size` records the
window factor in async mode, not a batch actually held for execution.
No kernel/policy rebuild is needed. ABI4 libraries are content-addressed; old
ABI2/ABI3 libraries remain archived but cannot be loaded by the ABI4 worker.

First reproduce mail-09 under identical input-preparation conditions:

```bash
./eval/blocks/a_total_single_policy_compare.sh \
  dataset=fiu traces=mail-09 policies=s3fifo \
  cpu=2 workers=2 replay_backend=native replay_dispatch=async replay_batch_size=32 \
  cgroup_pct=50 test_perf=false cache_cleanup=backing feeder_diagnostics=true
```

Compare against the same command with `replay_dispatch=wave`, keeping size32,
then reverse the order (wave→async→async→wave). Do not change the policy or
CPU/cgroup settings between modes. Default total-script output directories are unique. A w1c1
reference should use the same prewarm and managed-file cleanup, not old preparation data.

Validation: `python3 -m unittest discover -s blocks/tests -p 'test_*.py' -v`.
Independent syscalls/completions may reorder; compare baseline
and policy at the same dispatch mode, worker count AND backend. Native uses
shared task slots, not per-request pipe IPC; original backing-I/O chunking is retained.
One local two-CPU hot-cache run had wave 575k/660k versus async 432k/441k
events/s, with CPU/event about1.80µs versus4.14/4.04µs. This negative result is
retained: removing the barrier is a correctness/concurrency capability, not proof
of a throughput improvement. Per-request queue/edge synchronization can cost
more than it saves on very cheap I/O. Real trace comparison remains necessary.
Run metadata records `replay_processes`, `io_worker_processes`,
`io_worker_threads`, `dispatcher_processes`, `worker_backend` and
`max_inflight_io`. cgroup CPU/op includes dispatch and I/O work, including
thread startup/buffers for native and fork/IPC for Python. Dispatcher and I/O
process-role counts overlap for native; use `replay_processes` for totals.
`trace_input.json` reports feeder CPU/RSS, cgroup,
affinity and completion counters; worker `input_receive_seconds` includes
batch-read waiting/copying. The feeder uses a separate allowed CPU when possible
and is not included in worker CPU/op or PID-scoped perf. New results are marked
`input_protocol=external-batched-v1`, `input_source=cached-binary-v1`,
`input_preparation=preflight-source-dontneed-prewarm-v2`; compare baseline and policy using this
same protocol, not mixed with old in-process parsing runs. See
`../../blocks/README.md` for the measurement boundaries and remaining global
memory/device interference.

The default cache is `<trace-directory>/.cache_ext_binary/<dataset>/`; use
`trace_cache_dir=PATH` in either shell runner to relocate it. No extra option is
needed to create/reuse it automatically. `input_prepare.console.log` records the
independent preflight; if conversion is needed, detailed logs are under
`input_prepare/<key>/<attempt>/convert.log`. All formal arms now have
`trace_input.binary_cache.reused=true`. Per-arm `trace_warm.log` and
`trace_input.prewarm` record prewarm bytes, SHA256, duration, cgroup and CPU.
The formal arm fails rather than converting on a missing/changed cache.
A full `prxy_1` cache is
about 5.4 GB; old cache versions are retained, never automatically deleted.
For manual preparation:

```bash
python3 blocks/convert_trace.py msr --trace-dir /root/data/msr --trace-glob prxy_1.csv
```
The default tracepoints are `filemap:mm_filemap_add_to_page_cache` and
`filemap:mm_filemap_add_to_page_cache_prefetch`; the latter requires the custom
kernel. Missing events, unsupported control options or insufficient permissions
fail explicitly. Tracepoints explicitly request kernel context (`:k`) to avoid
silent userspace-only counts. Choose `record` or explicitly override supported events using
`perf_tracepoints=SYSTEM:EVENT,...`; do not compare different event sets as if
they were identical. Other overrides: `perf_event`, `perf_frequency`, `perf_binary`.

Each run saves `perf.json`, plus `perf.data`/`perf-record.log` for record and
`perf-stat.csv`/`perf-tracepoint.log` for tracepoint mode. Inspect stacks with
`perf report --stdio -i <run-directory>/perf.data`. Counts are scoped to the
replay PID, not exclusively the backing file; they are not demand misses or a
cache-hit rate, and exclude background work executed by other tasks.

## Outputs And Failure Handling

```text
<total-results>/<trace>/<policy>/repeat1/<perf|no_perf>/
  results.json          # bench_lib-compatible config/results list
  wss.json              # table, row, WSS, ratio and rounded memory limit
  comparison.txt
  commands.sh           # exact Python commands
  command.sh            # total runner's invocation of the single runner
  baseline_source.txt   # only when baseline collection is enabled
  baseline.console.log  # only when this comparison ran baseline
  direct_<policy>.console.log
  baseline/<run-id>/    # Python run metadata, snapshots and resource samples
  direct_<policy>/<run-id>/
```

Only successful benchmarks enter `results.json`; failures stop the comparison
and total runner, preserving diagnostic logs. Signals are forwarded only to
the processes started by these scripts. No global `pkill`, BPF pin-directory
deletion, automatic trace download or trace deletion is performed.

There is no fixed `runtime`, warmup or automatic WSS estimation:
unsupported options fail rather than being ignored.
Replayer event counts are FIU pages versus MSR/Baleen original requests.

## Shell Syntax Check

```bash
bash -n eval/blocks/a_single_policy_compare.sh eval/blocks/a_total_single_policy_compare.sh
```

This only checks shell syntax; it does not run benchmarks or alter cgroups.
