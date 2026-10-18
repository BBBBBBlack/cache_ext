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
When copying this adapter, include `blocks/sample_cgroup.py` and
`bench/perf_monitor.py` along with the replayers and existing `bench_lib.py`.

## Phases And Limits

1. Create/configure cgroup; optionally scan and prepare backing inside it.
2. Clean cache according to the explicit scope; start the policy if requested.
3. Start the replay child inside the cgroup, initially waiting at a gate. Attach
   optional perf, start the sampler outside the cgroup, enable perf with an
   acknowledgement, then release replay.
4. Collect final samples, stop owned processes, remove owned cgroup or restore
   externally owned limits, and checkpoint successful results.

Preparation is excluded from replay sampling, but its cache effects are not
automatically equivalent to a pristine machine. Failed runs retain diagnostic
artifacts and are not inserted into the successful results list.

- `--max-events`: FIU counts expanded 4 KiB page events; Baleen/MSR count requests.
  Zero runs to trace EOF. There is no fixed-runtime stopping option.
- `--scan-max-events`: Baleen/MSR preparation defaults to `--max-events` and must
  cover the replay limit; FIU preparation always scans all selected shards.
- `--iterations`: repetitions per configuration, default 1.
- `--cgroup-sizes 1G,3G`: test each capacity. `--memory-max` is an alias.
- `--cpu`: CPU count(s), selected from the caller's allowed CPU set. Replayers
  remain single-worker synchronous programs; this does not add concurrency.
- `--realtime --speedup N`: optionally pace source timestamps.
- `--read-only`: FIU/MSR convert writes into reads; unsupported for Baleen.
- `--random-advice`, `--fsync-at-end`: supported for Baleen/MSR, not FIU.
- `--address-mode`: Baleen raw/compact-block/compact-segment mapping.

## Cache And Isolation

Default `--cache-cleanup backing` uses `fsync` and `POSIX_FADV_DONTNEED` only on
the backing file, before replay. This is best-effort and may affect other users
of that same file; concurrent runs must not share backing files. `cgroup` uses
the existing `memory.reclaim` helper, which cannot reclaim pages charged to
other cgroups; `none` skips cleanup. No global drop_caches, swapoff, SMT changes,
global sync or global readahead changes are performed.

Sparse/unwritten backing extents can return zeros without real storage reads.
`--prepare`/`--allocate` do not populate original data. Use initialized backing
files for storage-latency experiments. Trace reading and Python runtime memory
are also charged to the workload cgroup. Cleanup does not guarantee a cold
trace cache, exclusive I/O bandwidth, or reproducible physical cache contents.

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
distinguishes pages from requests. `process_elapsed_seconds` includes Python
startup/parsing and supervision latency, not just backing I/O service time.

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

Collection covers the known replay PID from gate release through completion,
including Python startup/trace parsing, not preparation. PID-scoped events
exclude background worker activity and include files other than backing.
Page-cache additions/prefetch events are not demand misses or cache-hit rates.
This uses the same monitoring modes as Twitter, but not its `run_leveldb` PID
search or fixed warmup/runtime windows. View call stacks with:

```bash
perf report --stdio -i <run-directory>/perf.data
```

## Populated MSR backing (cache-miss cost experiments)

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

### Split simulated misses by read/write

`cachesim_rw_split.c` uses the installed libCacheSim reader and policies directly
on the existing ordered `pages.csv`; it does not filter writes or reimplement
LRU/S3FIFO. Build against matching installed headers and library, for example:

```bash
cc -O2 -Wall -Wextra blocks/cachesim_rw_split.c -I/usr/local/include \
  $(pkg-config --cflags glib-2.0) -L/usr/local/lib -Wl,-rpath,/usr/local/lib \
  -llibCacheSim_shared $(pkg-config --libs glib-2.0) -o /tmp/cachesim_rw_split
/tmp/cachesim_rw_split pages.csv lru 10905686016 lru_rw.csv
/tmp/cachesim_rw_split pages.csv s3fifo 10905686016 s3fifo_rw.csv
```

Validate total request counts and rounded total miss ratios against a fresh run
of the original CLI with the same capacity and no warmup/prefetch. Installed
CLI and library builds can differ; do not assume equivalence without checking.
Outputs refuse overwriting. `scripts/analyze_msr_pairs.py` separately exports
real replay comparisons from completed results.json files; select one IO device
layer and never sum stacked-device counters or interpret missing values as zero.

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
