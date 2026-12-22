# Twitter traces benchmark

## LevelDB on L1s1 and L1s1nf

For a new Git clone, follow [TRANSFER.md](../../TRANSFER.md) first.
The batch defaults to **one ABBA cycle per cluster** with shortfall mode 1
throughout. A runs native Linux without an attached policy. B runs
`s3fifo_lruvec_cap` with the C1 shadow. The five selected clusters
(`17,18,20,24,25`) give 20 runs if all fit the memory limit.
Each run uses 2 My-YCSB workers, a 45 s warmup and a 1800 s measurement limit.

Preview checks policy artifacts, WSS rows and bench YAML paths. Execution
also checks the running kernel against archived symbols and requires root,
MGLRU off, budget mode 1 and a built My-YCSB. For a short test run:

```bash
bash eval/twitter/a_total_single_policy_compare.sh clusters=17 runtime=120 warmup=30
bash eval/twitter/a_total_single_policy_compare.sh clusters=17 runtime=120 warmup=30 --execute
```

Run alone. The benchmark drops the host page cache, disables swap, adjusts SMT
and changes global VM settings. The batch restores the initial shortfall mode
and, on L1s1, the backend on normal exit and handled failures. Other settings
are outside that restoration. On L1s1nf the backend parameter does not exist.
The plan and result config use 1 to denote lruvec. The archived raw kernel
snapshots preserve the actual fields returned by the verifier.

| Arm | L1s1 mode | L1s1nf mode | Build variant |
|---|---|---|---|
| `base` | 1 | 1 | no loader |
| `fifo_lruvec_cap` | 1 | 1 | `fifo` |
| `s3fifo_lruvec_cap` | 1 | 1 | `s3fifo_shadow_l1` |
| `s3fifo_lruvec_cap_idorder` | 1 | 1 | `s3fifo_shadow_l1_idorder` |
| `fifo_lruvec`, `s3fifo_lruvec` | 0 | 1 | FIFO or S3FIFO |
| `fifo_lruvec_retry`, `s3fifo_lruvec_retry` | 2 | 2 | FIFO or S3FIFO |
| `fifo_node`, `s3fifo_node`, `s3fifo_c1_node` | 0 | unavailable | node controls |

Mode 0 uses the original fallback. Mode 1 caps forced reclaim at the
shortfall. Mode 2 retries the policy before the capped walk. To compare FIFO
with native Linux, use `arms=base,fifo_lruvec_cap`. Setting `arms=` replaces
the entire default selection.

- The batch selects the policy build and kernel helper from the running release.
  L1s1 uses `results/analysis/lruvec_l1s1/policies_r2_w4000000` and
  L1s1nf uses `results/analysis/lruvec_l1s1nf/policies_w4000000`.
  The runner checks `manifest.json`, policy patches, build options and SHA-256
  hashes of the selected loaders and BPF objects. Each variant lives under
  `<policy_build>/<variant>/policies/`. Override with `policy_build=DIR`.
- Each cluster runs `cycles=1` by default. One cycle runs all arms forward,
  then in reverse. Even cycles rotate the starting order by half the arm count.
  Two arms give ABBA, then BAAB. Each pass gets its own `repeat<N>`.
  The alternative `repetitions=N` specifies the **total** runs per arm.
  With odd N the final forward pass contributes to means and unpaired tests only.
  Do not combine these two options.
- Each run defaults to 45 seconds of warmup and 1800 seconds of measurement. `cpu=N` selects CPUs 0 through N−1 (default `nproc`).
  `workers=N` sets `workload.nr_thread` for warmup and measurement independently
  of CPU affinity. Each run saves its effective YAML beside the result JSON.
  The source YAML stays unchanged. Time limits can give different
  completed operation counts across arms. Compare per-operation metrics.
- `cgroup_pct=50` uses half of `leveldb_kv_bytes` from
  `/root/data/twitter/traces/twitter_wss.csv`, rounded up to MiB.
  The runner skips sizes above `MAX_CGROUP_BYTES` (default 12 GiB).
- `fetch=auto` fetches missing traces via rsync. A ready DB has `CURRENT` and
  `.twitter_init_complete_with_bench_keys` and only needs the bench trace.
  A new DB needs the init, bench and up-to-date init_complete traces.
  Only files fetched by this batch are removed when advancing to the next
  cluster. Use `fetch=local` for verified local inputs without network access.
  Set `LOCAL_TRACES_DIR` or `WSS_CSV` in the environment to override paths.
- `test_memory=true memory_poll=auto perf_mode=none` collects snapshots by
  default. See the monitoring options below.
- The batch creates `results/twitter/<kernel>_<UTC>/cluster<N>/<arm>/repeat<N>/no_perf/`
  (or `perf/`). Use `results_dir=NEW_DIR` to override the batch root.
  Each arm has a separate JSON result, console log, command and kernel identity
  before and after execution. Policy arms also save the loader hash.
  The runner stops on failure and refuses to overwrite a batch directory.

## Whole-stage monitoring and multi-arm analysis

`plan.tsv` records the ordered matrix before execution. Each arm saves its
cycle, pass, direction and position alongside the kernel and loader details.
The batch defaults to `host_snapshots=auto`, which follows `test_memory=true`.
The standalone single-policy script needs explicit `host_snapshots=true`.
Use `host_snapshots=false` to keep only My-YCSB snapshots, or
`test_memory=false` to run without either collector. The latter reports
My-YCSB throughput and available per-operation latencies only.

The parent process watches the flushed My-YCSB JSONL every 50 ms. It uses
the blocks host collector at Trace begin, approximately every second throughout
Trace, and at Trace end. It excludes DB preparation and warmup. Each
`*.jsonl.host.jsonl` also records the marker timestamps and visible kswapd
CPU ticks. Host endpoints follow the markers with a small delay.
The analyzer records both delays and the maximum gap, flags gaps over 2 s
and rejects endpoint delays of 1 s or more. The host CPU estimate outside
the target cgroup includes unrelated work and the collector itself.
kswapd CPU is reported separately only if the same threads are visible at
both endpoints. Host vmstat covers all tasks and cgroups. Device latency is
the diskstats change in read/write milliseconds per completed device request,
converted to µs. It includes other tasks using that device.

The batch automatically writes `analysis/README.md` and five tables.
To regenerate them offline, set BATCH to the printed batch directory.

```bash
python3 -B scripts/analyze_twitter_l1_ab.py "$BATCH"
python3 -B scripts/analyze_twitter_l1_ab.py "$BATCH" --device 253:1 --disk nvme0c0n1 --output "$BATCH/physical"
```

- `per_run.csv` uses one complete Trace per row. Cgroup CPU, IO, file
  refaults and forced reclaim use end minus begin divided by actual completed
  operations. Bytes and CPU µs are per op. IO counts and page counts use
  1,000 ops (kop). Mean latency weights operation types by their counts.
  P99s are specific to each operation type. Missing counters stay blank.
- `host_disks.csv` separates block layers. The default IO device is the
  DB filesystem major:minor (legacy default 253:1). Override cgroup IO with
  `--device` and host diskstats with `--disk`. Check device names locally.
- `means.csv` averages individual runs equally. `contrasts.csv` compares all
  arm pairs within each cluster, with absolute changes, percentage changes
  where the reference is nonzero and two-sided Mann–Whitney p-values for
  at least two observations per arm. P-values are exploratory and unadjusted
  for multiple comparisons. One cycle cannot establish significance at 5%.
- `cycles.csv` compares the forward/reverse mean of each arm within a
  complete cycle. For at least two complete cycles, `contrasts.csv` includes
  the two-sided paired sign test, dropping ties. Even three unanimous
  cycles give p = 0.25. Use more cycles for stronger paired evidence.

## Single-policy monitoring comparison

`a_single_policy_compare.sh` accepts `perf_mode=none|record|tracepoint|both`:

| Mode | perf record, 60 seconds | Page-cache tracepoint counting, runtime seconds |
| --- | --- | --- |
| `none` | Off | Off |
| `record` | On | Off |
| `tracepoint` | Off | On |
| `both` | On | On |

The legacy `test_perf=true/false` options map to `both/none`. An explicit
`perf_mode` takes precedence regardless of argument order. `test_memory`
remains independent, as do the readahead settings. Thus `none` means no perf
instrumentation; also set `test_memory=false` to disable the memory/throughput
log monitor. **Perf** monitor
timing is unchanged: discovery of run_leveldb followed by a fixed warmup delay,
not synchronization to the actual measurement start. The benchmark snapshots
below instead use actual workload-stage boundaries.

```bash
./eval/twitter/a_single_policy_compare.sh 17 s3fifo 770M \
    perf_mode=record test_memory=true runtime=3600 warmup=45
```

JSON and monitoring filenames include the mode. For example, the result is
`twitter_spc_s3fifo_cluster17_770M_record.json`. The unsuffixed JSON remains a
copy of the latest successful run for existing callers. Result configs record
the selected mode and memory-monitor settings. `results_dir=<path>` changes
the output directory for the JSON and all monitor logs.

## Benchmark snapshots (Twitter and YCSB)

`test_memory=true` enables begin / approximately 30-second / end snapshots
of completed operations and the selected cgroup's `io.stat`, `memory.stat`,
`memory.pressure`, `memory.current`, and `memory.cache_ext_reclaim_stat`.
Existing worker counters are reused: no extra per-op or per-read updates.
The writer lives in `My-YCSB/leveldb/benchmark_snapshots.cpp`, not LevelDB.
Periodic and end snapshots are serialized; workers are not paused.

Removed: `test_leveldb_io`, `sst_sample_every`, all `diagnostic_*` switches,
read-source attribution, per-SST timing/counters, extra compaction event logging,
and short-window BPF observers. Removed switches fail explicitly even when
false/zero. Ordinary `test_perf` / `perf_mode` monitoring is unchanged.
This removes added instrumentation, not real compaction, native LevelDB
LOG/stats or native read sampling used to schedule compaction.

Build userspace from the repository root:

```bash
cmake -S My-YCSB -B My-YCSB/build -DCMAKE_BUILD_TYPE=Release
cmake --build My-YCSB/build --target run_leveldb init_leveldb -j4
My-YCSB/build/run_leveldb --diagnostics-version
```

The capability output must be `benchmark-snapshots-v1`. An old instrumented
binary is rejected when snapshots are requested. My-YCSB links in-tree LevelDB.

Filenames remain compatible; contents now use JSONL schema version 2:

- `*_leveldb_io_<mode>_<stage>.jsonl`: completed-op and cgroup snapshots only.
- `*_io_windows_<mode>_<stage>.csv`: deltas, throughput and per-op IO.
- `*_throughput_<mode>_<stage>.log`: the same measured windows.

No read-source/compaction fields are emitted (missing is NOT zero). The offline
parser still accepts historical schema 1 logs. JSONL is rotated to `.previous`;
use a fresh results directory for every comparison.

`memory_poll=auto` adds no duplicate 5-second poller. Set
`memory_poll=true test_memory=true` for additional independent sampling.
The mem log has a disabled marker when that poller is off.

Intervals use measured monotonic time and completed-op differences, not rounded
throughput multiplied by assumed duration. Boundaries include a small collection/
gate/join margin. IO completion may cross boundaries. Final partial windows are
retained; incomplete stages have `stage_complete=false`. CSV has one row per
window per device: never sum stacked dm/physical device counters or duplicate
operation counts. Missing/reset counters stay blank. PSI uses total-time deltas.
Snapshots still have nonzero cost; `test_memory=false` is the control.

Removing custom kernel tracepoints requires rebuilding/installing the kernel
and rebooting.

### Operation-count boundaries

All workers rendezvous once at stage start. No operation executes before the
coordinator's begin snapshot and common measurement start time. Every returned
`do_operation()` counts once and contributes one latency sample, even if a stop
request arrives while it is in flight. This is a completed-attempt count, not a
new success/error classification of database requests.

A worker reaching its finite operation limit/EOF no longer stops its peers.
Runtime expiry stops fetching new operations; already fetched operations finish
(including ones being decoded/paced) so trace entries are not silently lost. The
last worker records the end time, so overall throughput includes their drain
time. The existing monitor still checks runtime on its 10-second cadence (it is
not a hard per-operation deadline). Each warmup/benchmark stage has a new
measurement object and separate counters. Startup synchronization adds no lock
to the per-operation statistics path.

`op_count_arr` is also the latency denominator. Realtime throughput uses the
monitor's previous cumulative count instead of a second per-op increment/reset.
Both `latency_count_arr` and `rt_op_count_arr` were removed, saving two atomic
updates per completed operation. Historical results from the old early-stop /
dropped-boundary-op behavior are not strictly equivalent; rerun baseline and
policies with the same new binary for comparisons.

The unused LevelDB `key_fails` and empty `reset_stats()` were removed. Printed
LevelDB compaction statistics remain cumulative since DB open (including
warmup); use stage-aligned diagnostic deltas to exclude warmup. FIFO still prints
`cb_continue`, computed from its three skip counters rather than maintained
separately. The disabled LFU debug stats map/keys/updates were removed without
changing LFU scoring or list behavior.

### Statistics audit

Removed the duplicate embedded Twitter/YCSB `append_validation_summary` code:
its IO window could include warmup, denominator was throughput × configured
runtime, result selection was positional, and add-minus-prefetch was labeled
`demand_miss_estimate`. New outputs do not generate that estimate or pretend the
PID-attached perf window matches the full benchmark. Historical logs/scripts
are not deleted or rewritten.

Retained the raw perf/tracepoint logs, memory/PSI/IO logs, latency/throughput,
requested/returned/submitted/reclaimed/fallback and keep/deferred reason counters:
they answer different questions. In particular, `pgscan` does **not** measure all
cache_ext policy scanning, and dirty keeps count attempts, not unique pages.
No kernel or policy counters were removed in this userspace-only change.

Offline regeneration/tests:

```bash
python3 scripts/leveldb_io_windows.py path/to/leveldb_io.jsonl
python3 -B scripts/tests/test_twitter_l1s1.py -v
```
