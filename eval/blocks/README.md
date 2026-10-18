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
enablement. Preparation and policy startup are excluded; Python exec/startup
and trace parsing are included. There is no fixed warmup or perf-duration timer.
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

## Tests

```bash
PYTHONDONTWRITEBYTECODE=1 python3 eval/blocks/test_compare.py -v
bash -n eval/blocks/a_single_policy_compare.sh eval/blocks/a_total_single_policy_compare.sh
```

Tests use temporary tables/traces and a mock benchmark for orchestration; they
do not attach BPF programs, allocate real dataset backing, or alter cgroups.
