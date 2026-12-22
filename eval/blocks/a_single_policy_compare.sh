#!/bin/bash
set -euo pipefail

SCRIPT_DIR=$(dirname "$(realpath -- "$0")")
BASE_DIR=$(realpath -- "$SCRIPT_DIR/../..")
PYTHON="${PYTHON:-python3}"

usage() {
    cat <<'EOF'
Usage: a_single_policy_compare.sh <msr|fiu|baleen> <trace> <policy> [key=value ...]
Runs Linux baseline, then a standalone cache_ext policy on identical inputs.
  data_dir=/root/data/<dataset>    wss_csv=<data_dir>/<dataset>_wss.csv
  cgroup_pct=70                   max_cgroup_bytes=0 (unlimited)
  trace_dir=PATH                  trace_glob=PATTERN (optional overrides)
  trace_cache_dir=PATH            persistent binary cache (default: beside traces)
  wss_trace_column=trace          wss_bytes_column=wss_bytes
  backing=PATH                   results_dir=NEW_DIRECTORY
  prepare=true                   allocate=false           fill_backing=false
  fill_backing=true writes/fsyncs the full backing and checks extents, without payload readback; requires prepare=true
  max_events=0                   scan_max_events=N (defaults to max_events)
  test_memory=true                memory_interval=1
  test_perf=false                 perf_mode=none|record|tracepoint|both
  perf_event=cycles               perf_frequency=99     perf_binary=perf
  perf_tracepoints=SYSTEM:EVENT,SYSTEM:EVENT
  read_only=false                 realtime=false       speedup=1
  random_advice=false             fsync_at_end=false    cache_cleanup=backing
  cpu=1                          workers=1             swap_max=0            skip_baseline=false
  skip_policy=false              baseline-only arm for explicit reverse-order pairs
  replay_backend=native|python|legacy   native is the default (built before measurement)
  replay_dispatch=async|async-single|wave|pull  async-single: explicit AsyncEngine at workers=1
  replay_batch_size=32             native async capacity=workers*N; wave tasks/worker (1..256)
  feeder_source=binary|raw         raw requires replay_backend=legacy
  feeder_diagnostics=false        binary input is prewarmed outside the test cgroup
  host_snapshots=false            host checkpoints + 1Hz for first 45s; outside cgroup
  address_mode=compact-segment    block_size=8388608    segment_size=131072
  chunk_size=1048576              unknown_policy=skip
  policy_loader=PATH              policy_startup_seconds=10
  cache_ext_cgroup=NAME           baseline_cgroup=NAME  dry_run=false
  mglru=off|keep                  backing_seed=PATH      backing_seed_mode=create|restore|refill
  backing_seed_mode=refill requires prepare=true fill_backing=true; regenerates identical data before every arm without seed copies
Policy defaults to policies/cache_ext_<policy>.out; missing loaders are errors.
MGLRU defaults to off for both stages and is restored on exit; keep preserves its current value.
No global cache, swap, SMT, or device readahead changes are made.
cache_cleanup=backing cleans managed historical backing/binary caches before each arm
and current backing/seed/input after shutdown, outside measurement; see blocks/README.md.
Explicit perf_mode overrides test_perf; true=both and false=none otherwise.
Perf covers the gated replay PID, not preparation; replay ends at max_events/EOF.
EOF
}

if [[ ${1:-} == --help || ${1:-} == -h ]]; then usage; exit 0; fi
if (( $# < 3 )); then usage >&2; exit 2; fi
DATASET=$1 TRACE=$2 POLICY=$3
shift 3
case "$DATASET" in msr|fiu|baleen) ;; *) echo "Invalid dataset: $DATASET" >&2; exit 2 ;; esac
for value in "$TRACE" "$POLICY"; do
    [[ $value =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || { echo "Invalid name: $value" >&2; exit 2; }
done

DATA_DIR="/root/data/$DATASET"
WSS_CSV="" TRACE_DIR="" TRACE_GLOB="" RESULTS_DIR="" TRACE_CACHE_DIR=""
WSS_TRACE_COLUMN=trace WSS_BYTES_COLUMN=wss_bytes
CGROUP_PCT=70 MAX_CGROUP_BYTES=0
BACKING="/root/data/blocks_backing/$DATASET/$TRACE/backing.img"
PREPARE=true ALLOCATE=false FILL_BACKING=false MAX_EVENTS=0 SCAN_MAX_EVENTS=""
TEST_MEMORY=true MEMORY_INTERVAL=1 READ_ONLY=false REALTIME=false SPEEDUP=1
TEST_PERF=false PERF_MODE="" PERF_EVENT=cycles PERF_FREQUENCY=99 PERF_BINARY=perf PERF_TRACEPOINTS=""
RANDOM_ADVICE=false FSYNC_AT_END=false CACHE_CLEANUP=backing CPU=1 WORKERS=1 SWAP_MAX=0
REPLAY_BACKEND=native
REPLAY_BATCH_SIZE=32
REPLAY_DISPATCH=async
FEEDER_SOURCE=binary
FEEDER_DIAGNOSTICS=false
HOST_SNAPSHOTS=false
ADDRESS_MODE=compact-segment BLOCK_SIZE=8388608 SEGMENT_SIZE=131072 CHUNK_SIZE=1048576 UNKNOWN_POLICY=skip
SKIP_BASELINE=false SKIP_POLICY=false DRY_RUN=false POLICY_STARTUP_SECONDS=10
MGLRU_MODE=off BACKING_SEED="" BACKING_SEED_MODE=create
MGLRU_PATH=${BLOCKS_MGLRU_PATH:-/sys/kernel/mm/lru_gen/enabled}
MGLRU_LOCK_PATH=${BLOCKS_MGLRU_LOCK:-/run/cache_ext_blocks_mglru.lock}
POLICY_LOADER="$BASE_DIR/policies/cache_ext_${POLICY}.out"
BASELINE_CGROUP="blocks_base_$$" CACHE_EXT_CGROUP="cache_ext_blocks_policy_$$"
for arg in "$@"; do
    case "$arg" in
        data_dir=*) DATA_DIR=${arg#*=} ;; wss_csv=*) WSS_CSV=${arg#*=} ;;
        trace_dir=*) TRACE_DIR=${arg#*=} ;; trace_glob=*) TRACE_GLOB=${arg#*=} ;;
        trace_cache_dir=*) TRACE_CACHE_DIR=${arg#*=} ;;
        wss_trace_column=*) WSS_TRACE_COLUMN=${arg#*=} ;; wss_bytes_column=*) WSS_BYTES_COLUMN=${arg#*=} ;;
        cgroup_pct=*) CGROUP_PCT=${arg#*=} ;; max_cgroup_bytes=*) MAX_CGROUP_BYTES=${arg#*=} ;;
        backing=*) BACKING=${arg#*=} ;; results_dir=*) RESULTS_DIR=${arg#*=} ;;
        prepare=*) PREPARE=${arg#*=} ;; allocate=*) ALLOCATE=${arg#*=} ;;
        fill_backing=*) FILL_BACKING=${arg#*=} ;;
        max_events=*) MAX_EVENTS=${arg#*=} ;; scan_max_events=*) SCAN_MAX_EVENTS=${arg#*=} ;;
        test_memory=*) TEST_MEMORY=${arg#*=} ;; memory_interval=*) MEMORY_INTERVAL=${arg#*=} ;;
        test_perf=*) TEST_PERF=${arg#*=} ;; perf_mode=*) PERF_MODE=${arg#*=} ;;
        perf_event=*) PERF_EVENT=${arg#*=} ;; perf_frequency=*) PERF_FREQUENCY=${arg#*=} ;;
        perf_binary=*) PERF_BINARY=${arg#*=} ;; perf_tracepoints=*) PERF_TRACEPOINTS=${arg#*=} ;;
        read_only=*) READ_ONLY=${arg#*=} ;; realtime=*) REALTIME=${arg#*=} ;; speedup=*) SPEEDUP=${arg#*=} ;;
        random_advice=*) RANDOM_ADVICE=${arg#*=} ;; fsync_at_end=*) FSYNC_AT_END=${arg#*=} ;;
        cache_cleanup=*) CACHE_CLEANUP=${arg#*=} ;; cpu=*) CPU=${arg#*=} ;; workers=*) WORKERS=${arg#*=} ;; swap_max=*) SWAP_MAX=${arg#*=} ;;
        replay_backend=*) REPLAY_BACKEND=${arg#*=} ;;
        replay_batch_size=*) REPLAY_BATCH_SIZE=${arg#*=} ;;
        replay_dispatch=*) REPLAY_DISPATCH=${arg#*=} ;;
        feeder_source=*) FEEDER_SOURCE=${arg#*=} ;;
        feeder_diagnostics=*) FEEDER_DIAGNOSTICS=${arg#*=} ;;
        host_snapshots=*) HOST_SNAPSHOTS=${arg#*=} ;;
        address_mode=*) ADDRESS_MODE=${arg#*=} ;; block_size=*) BLOCK_SIZE=${arg#*=} ;;
        segment_size=*) SEGMENT_SIZE=${arg#*=} ;; chunk_size=*) CHUNK_SIZE=${arg#*=} ;;
        unknown_policy=*) UNKNOWN_POLICY=${arg#*=} ;; skip_baseline=*) SKIP_BASELINE=${arg#*=} ;;
        skip_policy=*) SKIP_POLICY=${arg#*=} ;;
        dry_run=*) DRY_RUN=${arg#*=} ;; policy_loader=*) POLICY_LOADER=${arg#*=} ;;
        policy_startup_seconds=*) POLICY_STARTUP_SECONDS=${arg#*=} ;;
        cache_ext_cgroup=*) CACHE_EXT_CGROUP=${arg#*=} ;; baseline_cgroup=*) BASELINE_CGROUP=${arg#*=} ;;
        mglru=*) MGLRU_MODE=${arg#*=} ;; backing_seed=*) BACKING_SEED=${arg#*=} ;;
        backing_seed_mode=*) BACKING_SEED_MODE=${arg#*=} ;;
        *) echo "[Error] Unknown option: $arg" >&2; exit 2 ;;
    esac
done
for value in "$PREPARE" "$ALLOCATE" "$FILL_BACKING" "$TEST_MEMORY" "$READ_ONLY" "$REALTIME" "$RANDOM_ADVICE" \
    "$FSYNC_AT_END" "$SKIP_BASELINE" "$SKIP_POLICY" "$DRY_RUN" "$TEST_PERF" "$FEEDER_DIAGNOSTICS" "$HOST_SNAPSHOTS"; do
    case "$value" in true|false) ;; *) echo "[Error] Expected true/false: $value" >&2; exit 2 ;; esac
done
[[ $SKIP_BASELINE == false || $SKIP_POLICY == false ]] || { echo '[Error] Cannot skip both stages' >&2; exit 2; }
if [[ -z $PERF_MODE ]]; then
    if [[ $TEST_PERF == true ]]; then PERF_MODE=both; else PERF_MODE=none; fi
fi
case "$PERF_MODE" in none|record|tracepoint|both) ;; *) echo "Invalid perf_mode" >&2; exit 2 ;; esac
for value in "$MAX_EVENTS" "${SCAN_MAX_EVENTS:-0}" "$MAX_CGROUP_BYTES" "$SWAP_MAX"; do
    [[ $value =~ ^[0-9]+$ ]] || { echo "[Error] Expected nonnegative integer: $value" >&2; exit 2; }
done
for value in "$CPU" "$WORKERS" "$BLOCK_SIZE" "$SEGMENT_SIZE" "$CHUNK_SIZE" "$PERF_FREQUENCY" "$REPLAY_BATCH_SIZE"; do
    [[ $value =~ ^[1-9][0-9]*$ ]] || { echo "[Error] Expected positive integer: $value" >&2; exit 2; }
done
[[ ${#REPLAY_BATCH_SIZE} -le 3 && $REPLAY_BATCH_SIZE -le 256 ]] || { echo '[Error] replay_batch_size must be 1..256' >&2; exit 2; }
if [[ $REPLAY_BACKEND != native && $REPLAY_BATCH_SIZE != 32 ]]; then
    echo '[Error] replay_batch_size requires native replay' >&2; exit 2
fi
case "$REPLAY_DISPATCH" in async|async-single|wave|pull) ;; *) echo '[Error] replay_dispatch must be async, async-single, wave or pull' >&2; exit 2 ;; esac
if [[ $REPLAY_BACKEND != native && $REPLAY_DISPATCH != async ]]; then
    echo '[Error] replay_dispatch requires native replay' >&2; exit 2
fi
if [[ $REPLAY_DISPATCH == pull && $REALTIME == true ]]; then
    echo '[Error] pull dispatch does not support realtime pacing' >&2; exit 2
fi
if [[ $REPLAY_DISPATCH == async-single && ( $WORKERS -ne 1 || $REALTIME == true ) ]]; then
    echo '[Error] async-single requires workers=1 and realtime=false' >&2; exit 2
fi
for value in "$MEMORY_INTERVAL" "$SPEEDUP" "$POLICY_STARTUP_SECONDS"; do
    "$PYTHON" -c 'import math,sys; x=float(sys.argv[1]); sys.exit(0 if math.isfinite(x) and x>0 else 2)' "$value"
done
for value in "$BASELINE_CGROUP" "$CACHE_EXT_CGROUP"; do
    [[ $value =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || { echo "[Error] Invalid cgroup: $value" >&2; exit 2; }
done
[[ $CACHE_EXT_CGROUP == cache_ext* ]] || { echo "[Error] cache_ext_cgroup must start with cache_ext" >&2; exit 2; }
case "$MGLRU_MODE" in off|keep) ;; *) echo "[Error] mglru must be off or keep" >&2; exit 2 ;; esac
case "$BACKING_SEED_MODE" in create|restore|refill) ;; *) echo "[Error] backing_seed_mode must be create, restore or refill" >&2; exit 2 ;; esac
case "$CACHE_CLEANUP" in backing|cgroup|none) ;; *) echo "Invalid cache_cleanup" >&2; exit 2 ;; esac
case "$FEEDER_SOURCE" in binary|raw) ;; *) echo "Invalid feeder_source" >&2; exit 2 ;; esac
if [[ $FEEDER_DIAGNOSTICS == true && ( $FEEDER_SOURCE != binary || $REPLAY_BACKEND == legacy ) ]]; then
    echo '[Error] feeder diagnostics require current native/python binary feeder' >&2; exit 2
fi
if [[ $FEEDER_SOURCE == raw && $REPLAY_BACKEND != legacy ]]; then
    echo "[Error] feeder_source=raw requires replay_backend=legacy" >&2; exit 2
fi
case "$ADDRESS_MODE" in raw|compact-block|compact-segment) ;; *) echo "Invalid address_mode" >&2; exit 2 ;; esac
case "$UNKNOWN_POLICY" in skip|read|write) ;; *) echo "Invalid unknown_policy" >&2; exit 2 ;; esac
[[ -n $DATA_DIR && -n $BACKING && -n $POLICY_LOADER && -n $PERF_BINARY && -n $PERF_EVENT ]] || { echo "Empty required path/event" >&2; exit 2; }
if [[ $DATASET == baleen && $READ_ONLY == true ]] || \
   [[ $DATASET == fiu && ( $RANDOM_ADVICE == true || $FSYNC_AT_END == true ) ]]; then
    echo "[Error] Requested option is not supported by this replayer" >&2; exit 2
fi
if [[ $ALLOCATE == true && $PREPARE != true ]]; then echo "allocate requires prepare" >&2; exit 2; fi
if [[ $FILL_BACKING == true && $PREPARE != true ]]; then echo "fill_backing requires prepare" >&2; exit 2; fi
if [[ $BACKING_SEED_MODE == refill && ( $PREPARE != true || $FILL_BACKING != true ) ]]; then
    echo '[Error] backing_seed_mode=refill requires prepare=true fill_backing=true' >&2; exit 2
fi
if [[ $PREPARE != true && ! -s $BACKING ]]; then echo "Prepared backing file required: $BACKING" >&2; exit 2; fi

RESOLVE=("$PYTHON" "$SCRIPT_DIR/blocks_config.py" resolve "$DATASET" --trace "$TRACE"
    --data-dir "$DATA_DIR" --pct "$CGROUP_PCT" --max-bytes "$MAX_CGROUP_BYTES"
    --trace-column "$WSS_TRACE_COLUMN" --bytes-column "$WSS_BYTES_COLUMN")
[[ -z $WSS_CSV ]] || RESOLVE+=(--wss-csv "$WSS_CSV")
[[ -z $TRACE_DIR ]] || RESOLVE+=(--trace-dir "$TRACE_DIR")
[[ -z $TRACE_GLOB ]] || RESOLVE+=(--trace-glob "$TRACE_GLOB")
PLAN=$("${RESOLVE[@]}")
mapfile -t FIELDS < <("$PYTHON" -c 'import json,sys; d=json.load(sys.stdin); print("\n".join(str(d[k]) for k in ("status","trace_dir","trace_glob","wss_bytes","cgroup_size")))' <<< "$PLAN")
if [[ ${FIELDS[0]} != RUN ]]; then
    echo "[${FIELDS[0]}] $DATASET/$TRACE: cgroup=${FIELDS[4]} trace_dir=${FIELDS[1]}" >&2
    [[ ${FIELDS[0]} == SKIP_CAP ]] && exit 0
    exit 2
fi
TRACE_DIR=${FIELDS[1]} TRACE_GLOB=${FIELDS[2]} WSS_BYTES=${FIELDS[3]} CGROUP_SIZE=${FIELDS[4]}
BACKING=$(realpath -m -- "$BACKING")
POLICY_LOADER=$(realpath -m -- "$POLICY_LOADER")
if [[ ! -x $POLICY_LOADER ]]; then echo "[Error] Missing policy loader: $POLICY_LOADER" >&2; exit 2; fi
if [[ -z $RESULTS_DIR ]]; then
    RESULTS_DIR="$BASE_DIR/results/blocks/${DATASET}_${TRACE}_${POLICY}_$(date +%Y%m%d-%H%M%S)_$$"
fi
RESULTS_DIR=$(realpath -m -- "$RESULTS_DIR")
if [[ -e $RESULTS_DIR ]]; then echo "[Error] Results directory already exists: $RESULTS_DIR" >&2; exit 2; fi
BACKING_SEED=$(realpath -m -- "${BACKING_SEED:-$RESULTS_DIR/backing_seed.img}")
BACKING_DIR=$(dirname -- "$BACKING")
[[ $BACKING_SEED != "$BACKING" && $BACKING_SEED != "$BACKING_DIR/"* ]] || {
    echo "[Error] backing_seed must be outside the backing watch directory" >&2; exit 2;
}

BASE_CMD=("$PYTHON" "$BASE_DIR/bench/a_bench_blocks.py" "$DATASET"
    --trace-dir "$TRACE_DIR" --trace-glob "$TRACE_GLOB" --backing "$BACKING"
    --cgroup-sizes "$CGROUP_SIZE" --swap-max "$SWAP_MAX" --cpu "$CPU" --workers "$WORKERS" --replay-backend "$REPLAY_BACKEND" --replay-batch-size "$REPLAY_BATCH_SIZE" --replay-dispatch "$REPLAY_DISPATCH" --feeder-source "$FEEDER_SOURCE" --iterations 1
    --max-events "$MAX_EVENTS" --sample-interval "$MEMORY_INTERVAL" --speedup "$SPEEDUP"
    --perf-mode "$PERF_MODE" --perf-event "$PERF_EVENT" --perf-frequency "$PERF_FREQUENCY" --perf-binary "$PERF_BINARY"
    --cache-cleanup "$CACHE_CLEANUP" --address-mode "$ADDRESS_MODE" --block-size "$BLOCK_SIZE"
    --segment-size "$SEGMENT_SIZE" --chunk-size "$CHUNK_SIZE" --unknown-policy "$UNKNOWN_POLICY"
    --baseline-cgroup "$BASELINE_CGROUP" --cache-ext-cgroup "$CACHE_EXT_CGROUP"
    --policy-startup-seconds "$POLICY_STARTUP_SECONDS" --results-file "$RESULTS_DIR/results.json")
[[ $BACKING_SEED_MODE == refill ]] || BASE_CMD+=(--backing-seed "$BACKING_SEED")
# Optional out-of-tree monitor wrapper. Empty preserves the historical command exactly.
if [[ -n ${BLOCKS_REPLAY_MONITOR_WRAPPER:-} ]]; then
    MONITOR_WRAPPER=$(realpath -m -- "$BLOCKS_REPLAY_MONITOR_WRAPPER")
    [[ -r $MONITOR_WRAPPER ]] || { echo '[Error] Missing replay monitor wrapper' >&2; exit 2; }
    BASE_CMD=("$PYTHON" "$MONITOR_WRAPPER" --arm "${BASE_CMD[@]:2}")
fi
[[ -z $SCAN_MAX_EVENTS ]] || BASE_CMD+=(--scan-max-events "$SCAN_MAX_EVENTS")
[[ -z $TRACE_CACHE_DIR ]] || BASE_CMD+=(--trace-cache-dir "$TRACE_CACHE_DIR")
[[ -z $PERF_TRACEPOINTS ]] || BASE_CMD+=(--perf-tracepoints "$PERF_TRACEPOINTS")
[[ $PREPARE != true ]] || BASE_CMD+=(--prepare)
[[ $ALLOCATE != true ]] || BASE_CMD+=(--allocate)
[[ $FILL_BACKING != true ]] || BASE_CMD+=(--fill-backing)
[[ $TEST_MEMORY == true ]] || BASE_CMD+=(--no-sampling)
[[ $READ_ONLY != true ]] || BASE_CMD+=(--read-only)
[[ $REALTIME != true ]] || BASE_CMD+=(--realtime)
[[ $RANDOM_ADVICE != true ]] || BASE_CMD+=(--random-advice)
[[ $FSYNC_AT_END != true ]] || BASE_CMD+=(--fsync-at-end)
[[ $FEEDER_DIAGNOSTICS != true ]] || BASE_CMD+=(--feeder-diagnostics)
[[ $HOST_SNAPSHOTS != true ]] || BASE_CMD+=(--host-snapshots)
echo "[Info] feeder_diagnostics=$FEEDER_DIAGNOSTICS; binary input uses prewarm only"

echo "[Info] $DATASET/$TRACE policy=$POLICY WSS=$WSS_BYTES bytes ${CGROUP_PCT}% -> $CGROUP_SIZE"
echo "[Info] max_events=$MAX_EVENTS prepare=$PREPARE fill_backing=$FILL_BACKING sampling=$TEST_MEMORY perf_mode=$PERF_MODE cpu=$CPU workers=$WORKERS replay_backend=$REPLAY_BACKEND replay_dispatch=$REPLAY_DISPATCH replay_batch_size=$REPLAY_BATCH_SIZE feeder_source=$FEEDER_SOURCE results=$RESULTS_DIR"
if [[ $REPLAY_BACKEND == native && $REPLAY_DISPATCH == pull ]]; then
    echo '[Note] Native pull: workers claim logical tasks under shared iterator lock; I/O outside lock; NO cross-worker read/write ordering; batch_size ignored.'
elif [[ $REPLAY_BACKEND == native && $REALTIME == false && ( $REPLAY_DISPATCH == async-single || ( $WORKERS -gt 1 && $REPLAY_DISPATCH == async ) ) ]]; then
    echo '[Note] Native bounded async dispatch: outstanding<=workers*batch_size; only capacity/dependencies block, no wave or input-batch barrier.'
elif [[ $REPLAY_BACKEND == native && $WORKERS -gt 1 && $REALTIME == false && $REPLAY_BATCH_SIZE -gt 1 ]]; then
    echo '[Note] Native bounded-wave dispatch: batch notifications, unchanged individual I/O, page-conflict ordering preserved.'
else
    echo '[Note] No native batch dispatch: inline, realtime, batch_size=1 or non-native backend.'
fi
echo "[Note] WSS is the full-trace footprint; memory.max includes worker runtime and backing cache, not trace input."
if [[ $FEEDER_SOURCE == binary ]]; then
    echo "[Note] Binary conversion is a separate preflight; every arm prewarms only binary input outside timing/cgroup."
else
    echo "[Note] The external feeder parses the original trace during each arm; there is no binary conversion/prewarm."
fi
if [[ $FILL_BACKING == true ]]; then
    echo "[Note] Full-backing synthetic writes, fsync and extent checks run outside replay timing; no payload readback."
else
    echo "[Note] Preparation may create sparse backing, not populated storage data (fill_backing=false)."
fi
echo "[Info] mglru=$MGLRU_MODE backing_seed=$BACKING_SEED initial_seed_mode=$BACKING_SEED_MODE"
if [[ $BACKING_SEED_MODE == refill ]]; then
    echo '[Note] Each stage rewrites identical nonzero backing content and fsyncs it; no seed copy or payload readback.'
else
    echo "[Note] Each stage restores the same prepared backing content before replay."
fi

ACTIVE_PID=""
MGLRU_CHANGED=false ORIGINAL_MGLRU="" EXPECTED_MGLRU=""
cleanup() {
    if [[ -n $ACTIVE_PID ]]; then
        kill -TERM "$ACTIVE_PID" 2>/dev/null || true
        wait "$ACTIVE_PID" 2>/dev/null || true
    fi
    if [[ $MGLRU_CHANGED == true ]]; then
        if ! printf '%s\n' "$ORIGINAL_MGLRU" > "$MGLRU_PATH"; then
            echo "[Error] Could not restore MGLRU setting at $MGLRU_PATH" >&2
            exit 1
        fi
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_stage() {
    local stage=$1
    shift
    local cmd=("${BASE_CMD[@]}" --output-dir "$RESULTS_DIR/$stage" "$@")
    [[ $BACKING_SEED_MODE == refill ]] || cmd+=(--backing-seed-mode "$BACKING_SEED_MODE")
    printf '[Command:%s] ' "$stage"
    printf '%q ' "${cmd[@]}"
    printf '\n'
    if [[ $DRY_RUN == true ]]; then
        [[ $BACKING_SEED_MODE == refill ]] || BACKING_SEED_MODE=restore
        return 0
    fi
    [[ $(< "$MGLRU_PATH") == "$EXPECTED_MGLRU" ]] || {
        echo "[Error] MGLRU setting changed before $stage" >&2; return 1;
    }
    printf '%q ' "${cmd[@]}" >> "$RESULTS_DIR/commands.sh"
    printf '\n' >> "$RESULTS_DIR/commands.sh"
    "${cmd[@]}" > "$RESULTS_DIR/$stage.console.log" 2>&1 &
    ACTIVE_PID=$!
    local status=0
    wait "$ACTIVE_PID" || status=$?
    ACTIVE_PID=""
    if (( status != 0 )); then
        tail -n 30 "$RESULTS_DIR/$stage.console.log" >&2
        echo "[Error] $stage failed ($status); see $RESULTS_DIR/$stage.console.log" >&2
        return "$status"
    fi
    [[ $(< "$MGLRU_PATH") == "$EXPECTED_MGLRU" ]] || {
        echo "[Error] MGLRU setting changed during $stage" >&2; return 1;
    }
    [[ $BACKING_SEED_MODE == refill ]] || BACKING_SEED_MODE=restore
    return 0
}

if [[ $DRY_RUN != true ]]; then
    (( EUID == 0 )) || { echo "Run with sudo/root (or dry_run=true)" >&2; exit 2; }
    mkdir -p -- "$(dirname -- "$BACKING")" "$(dirname -- "$RESULTS_DIR")"
    # Lock only this backing's comparison. No global pkill, pin deletion or cache flush.
    exec {BACKING_LOCK}>"${BACKING}.compare.lock"
    flock -n "$BACKING_LOCK" || { echo "[Error] Backing is in use: $BACKING" >&2; exit 2; }
    [[ -r $MGLRU_PATH ]] || { echo "[Error] Missing MGLRU setting: $MGLRU_PATH" >&2; exit 2; }
    exec {MGLRU_LOCK}>"$MGLRU_LOCK_PATH"
    flock -n "$MGLRU_LOCK" || { echo "[Error] MGLRU setting is in use" >&2; exit 2; }
    ORIGINAL_MGLRU=$(< "$MGLRU_PATH")
    if [[ $MGLRU_MODE == off && $ORIGINAL_MGLRU != 0x0000 ]]; then
        MGLRU_CHANGED=true
        printf '0x0000\n' > "$MGLRU_PATH"
    fi
    EXPECTED_MGLRU=$(< "$MGLRU_PATH")
    [[ $MGLRU_MODE != off || $EXPECTED_MGLRU == 0x0000 ]] || {
        echo "[Error] Could not disable MGLRU" >&2; exit 2;
    }
    mkdir -- "$RESULTS_DIR"
    printf '%s\n' "$PLAN" > "$RESULTS_DIR/wss.json"
    printf 'dataset=%s\ntrace=%s\npolicy=%s\nskip_baseline=%s\nskip_policy=%s\nperf_mode=%s\nfill_backing=%s\ncpu=%s\nworkers=%s\nreplay_dispatch=%s\nreplay_batch_size=%s\nbacking_seed_mode=%s\n' \
        "$DATASET" "$TRACE" "$POLICY" "$SKIP_BASELINE" "$SKIP_POLICY" "$PERF_MODE" "$FILL_BACKING" \
        "$CPU" "$WORKERS" "$REPLAY_DISPATCH" "$REPLAY_BATCH_SIZE" "$BACKING_SEED_MODE" > "$RESULTS_DIR/comparison.txt"
fi
INPUT_CMD=("${BASE_CMD[@]}" --default-only --prepare-input-only --output-dir "$RESULTS_DIR")
[[ $BACKING_SEED_MODE == refill ]] || INPUT_CMD+=(--backing-seed-mode "$BACKING_SEED_MODE")
printf '[Input preflight] '
printf '%q ' "${INPUT_CMD[@]}"
printf '\n'
if [[ $DRY_RUN != true ]]; then
    "${INPUT_CMD[@]}" > "$RESULTS_DIR/input_prepare.console.log" 2>&1 &
    ACTIVE_PID=$!
    status=0
    wait "$ACTIVE_PID" || status=$?
    ACTIVE_PID=""
    if (( status != 0 )); then
        tail -n 30 "$RESULTS_DIR/input_prepare.console.log" >&2
        echo "[Error] Input preflight failed ($status); no measured arm started" >&2
        exit "$status"
    fi
fi
if [[ $SKIP_BASELINE != true ]]; then run_stage baseline --default-only; fi
if [[ $SKIP_POLICY != true ]]; then run_stage "direct_$POLICY" --policy-loader "$POLICY_LOADER"; fi
if [[ $DRY_RUN == true ]]; then
    echo "[Dry-run] No files, cgroups or workloads created."
else
    echo "[Done] $RESULTS_DIR/results.json"
fi
