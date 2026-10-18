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
  wss_trace_column=trace          wss_bytes_column=wss_bytes
  backing=PATH                   results_dir=NEW_DIRECTORY
  prepare=true                   allocate=false
  max_events=0                   scan_max_events=N (defaults to max_events)
  test_memory=true                memory_interval=1
  test_perf=false                 perf_mode=none|record|tracepoint|both
  perf_event=cycles               perf_frequency=99     perf_binary=perf
  perf_tracepoints=SYSTEM:EVENT,SYSTEM:EVENT
  read_only=false                 realtime=false       speedup=1
  random_advice=false             fsync_at_end=false    cache_cleanup=backing
  cpu=1                          swap_max=0            skip_baseline=false
  address_mode=compact-segment    block_size=8388608    segment_size=131072
  chunk_size=1048576              unknown_policy=skip
  policy_loader=PATH              policy_startup_seconds=10
  cache_ext_cgroup=NAME           baseline_cgroup=NAME  dry_run=false
  mglru=off|keep                  backing_seed=PATH      backing_seed_mode=create|restore
Policy defaults to policies/cache_ext_<policy>.out; missing loaders are errors.
MGLRU defaults to off for both stages and is restored on exit; keep preserves its current value.
No global cache, swap, SMT, or device readahead changes are made.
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
WSS_CSV="" TRACE_DIR="" TRACE_GLOB="" RESULTS_DIR=""
WSS_TRACE_COLUMN=trace WSS_BYTES_COLUMN=wss_bytes
CGROUP_PCT=70 MAX_CGROUP_BYTES=0
BACKING="/root/data/blocks_backing/$DATASET/$TRACE/backing.img"
PREPARE=true ALLOCATE=false MAX_EVENTS=0 SCAN_MAX_EVENTS=""
TEST_MEMORY=true MEMORY_INTERVAL=1 READ_ONLY=false REALTIME=false SPEEDUP=1
TEST_PERF=false PERF_MODE="" PERF_EVENT=cycles PERF_FREQUENCY=99 PERF_BINARY=perf PERF_TRACEPOINTS=""
RANDOM_ADVICE=false FSYNC_AT_END=false CACHE_CLEANUP=backing CPU=1 SWAP_MAX=0
ADDRESS_MODE=compact-segment BLOCK_SIZE=8388608 SEGMENT_SIZE=131072 CHUNK_SIZE=1048576 UNKNOWN_POLICY=skip
SKIP_BASELINE=false DRY_RUN=false POLICY_STARTUP_SECONDS=10
MGLRU_MODE=off BACKING_SEED="" BACKING_SEED_MODE=create
MGLRU_PATH=${BLOCKS_MGLRU_PATH:-/sys/kernel/mm/lru_gen/enabled}
MGLRU_LOCK_PATH=${BLOCKS_MGLRU_LOCK:-/run/cache_ext_blocks_mglru.lock}
POLICY_LOADER="$BASE_DIR/policies/cache_ext_${POLICY}.out"
BASELINE_CGROUP="blocks_base_$$" CACHE_EXT_CGROUP="cache_ext_blocks_policy_$$"
for arg in "$@"; do
    case "$arg" in
        data_dir=*) DATA_DIR=${arg#*=} ;; wss_csv=*) WSS_CSV=${arg#*=} ;;
        trace_dir=*) TRACE_DIR=${arg#*=} ;; trace_glob=*) TRACE_GLOB=${arg#*=} ;;
        wss_trace_column=*) WSS_TRACE_COLUMN=${arg#*=} ;; wss_bytes_column=*) WSS_BYTES_COLUMN=${arg#*=} ;;
        cgroup_pct=*) CGROUP_PCT=${arg#*=} ;; max_cgroup_bytes=*) MAX_CGROUP_BYTES=${arg#*=} ;;
        backing=*) BACKING=${arg#*=} ;; results_dir=*) RESULTS_DIR=${arg#*=} ;;
        prepare=*) PREPARE=${arg#*=} ;; allocate=*) ALLOCATE=${arg#*=} ;;
        max_events=*) MAX_EVENTS=${arg#*=} ;; scan_max_events=*) SCAN_MAX_EVENTS=${arg#*=} ;;
        test_memory=*) TEST_MEMORY=${arg#*=} ;; memory_interval=*) MEMORY_INTERVAL=${arg#*=} ;;
        test_perf=*) TEST_PERF=${arg#*=} ;; perf_mode=*) PERF_MODE=${arg#*=} ;;
        perf_event=*) PERF_EVENT=${arg#*=} ;; perf_frequency=*) PERF_FREQUENCY=${arg#*=} ;;
        perf_binary=*) PERF_BINARY=${arg#*=} ;; perf_tracepoints=*) PERF_TRACEPOINTS=${arg#*=} ;;
        read_only=*) READ_ONLY=${arg#*=} ;; realtime=*) REALTIME=${arg#*=} ;; speedup=*) SPEEDUP=${arg#*=} ;;
        random_advice=*) RANDOM_ADVICE=${arg#*=} ;; fsync_at_end=*) FSYNC_AT_END=${arg#*=} ;;
        cache_cleanup=*) CACHE_CLEANUP=${arg#*=} ;; cpu=*) CPU=${arg#*=} ;; swap_max=*) SWAP_MAX=${arg#*=} ;;
        address_mode=*) ADDRESS_MODE=${arg#*=} ;; block_size=*) BLOCK_SIZE=${arg#*=} ;;
        segment_size=*) SEGMENT_SIZE=${arg#*=} ;; chunk_size=*) CHUNK_SIZE=${arg#*=} ;;
        unknown_policy=*) UNKNOWN_POLICY=${arg#*=} ;; skip_baseline=*) SKIP_BASELINE=${arg#*=} ;;
        dry_run=*) DRY_RUN=${arg#*=} ;; policy_loader=*) POLICY_LOADER=${arg#*=} ;;
        policy_startup_seconds=*) POLICY_STARTUP_SECONDS=${arg#*=} ;;
        cache_ext_cgroup=*) CACHE_EXT_CGROUP=${arg#*=} ;; baseline_cgroup=*) BASELINE_CGROUP=${arg#*=} ;;
        mglru=*) MGLRU_MODE=${arg#*=} ;; backing_seed=*) BACKING_SEED=${arg#*=} ;;
        backing_seed_mode=*) BACKING_SEED_MODE=${arg#*=} ;;
        *) echo "[Error] Unknown option: $arg" >&2; exit 2 ;;
    esac
done
for value in "$PREPARE" "$ALLOCATE" "$TEST_MEMORY" "$READ_ONLY" "$REALTIME" "$RANDOM_ADVICE" \
    "$FSYNC_AT_END" "$SKIP_BASELINE" "$DRY_RUN" "$TEST_PERF"; do
    case "$value" in true|false) ;; *) echo "[Error] Expected true/false: $value" >&2; exit 2 ;; esac
done
if [[ -z $PERF_MODE ]]; then
    if [[ $TEST_PERF == true ]]; then PERF_MODE=both; else PERF_MODE=none; fi
fi
case "$PERF_MODE" in none|record|tracepoint|both) ;; *) echo "Invalid perf_mode" >&2; exit 2 ;; esac
for value in "$MAX_EVENTS" "${SCAN_MAX_EVENTS:-0}" "$MAX_CGROUP_BYTES" "$SWAP_MAX"; do
    [[ $value =~ ^[0-9]+$ ]] || { echo "[Error] Expected nonnegative integer: $value" >&2; exit 2; }
done
for value in "$CPU" "$BLOCK_SIZE" "$SEGMENT_SIZE" "$CHUNK_SIZE" "$PERF_FREQUENCY"; do
    [[ $value =~ ^[1-9][0-9]*$ ]] || { echo "[Error] Expected positive integer: $value" >&2; exit 2; }
done
for value in "$MEMORY_INTERVAL" "$SPEEDUP" "$POLICY_STARTUP_SECONDS"; do
    "$PYTHON" -c 'import math,sys; x=float(sys.argv[1]); sys.exit(0 if math.isfinite(x) and x>0 else 2)' "$value"
done
for value in "$BASELINE_CGROUP" "$CACHE_EXT_CGROUP"; do
    [[ $value =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || { echo "[Error] Invalid cgroup: $value" >&2; exit 2; }
done
[[ $CACHE_EXT_CGROUP == cache_ext* ]] || { echo "[Error] cache_ext_cgroup must start with cache_ext" >&2; exit 2; }
case "$MGLRU_MODE" in off|keep) ;; *) echo "[Error] mglru must be off or keep" >&2; exit 2 ;; esac
case "$BACKING_SEED_MODE" in create|restore) ;; *) echo "[Error] backing_seed_mode must be create or restore" >&2; exit 2 ;; esac
case "$CACHE_CLEANUP" in backing|cgroup|none) ;; *) echo "Invalid cache_cleanup" >&2; exit 2 ;; esac
case "$ADDRESS_MODE" in raw|compact-block|compact-segment) ;; *) echo "Invalid address_mode" >&2; exit 2 ;; esac
case "$UNKNOWN_POLICY" in skip|read|write) ;; *) echo "Invalid unknown_policy" >&2; exit 2 ;; esac
[[ -n $DATA_DIR && -n $BACKING && -n $POLICY_LOADER && -n $PERF_BINARY && -n $PERF_EVENT ]] || { echo "Empty required path/event" >&2; exit 2; }
if [[ $DATASET == baleen && $READ_ONLY == true ]] || \
   [[ $DATASET == fiu && ( $RANDOM_ADVICE == true || $FSYNC_AT_END == true ) ]]; then
    echo "[Error] Requested option is not supported by this replayer" >&2; exit 2
fi
if [[ $ALLOCATE == true && $PREPARE != true ]]; then echo "allocate requires prepare" >&2; exit 2; fi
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
    --cgroup-sizes "$CGROUP_SIZE" --swap-max "$SWAP_MAX" --cpu "$CPU" --iterations 1
    --max-events "$MAX_EVENTS" --sample-interval "$MEMORY_INTERVAL" --speedup "$SPEEDUP"
    --perf-mode "$PERF_MODE" --perf-event "$PERF_EVENT" --perf-frequency "$PERF_FREQUENCY" --perf-binary "$PERF_BINARY"
    --cache-cleanup "$CACHE_CLEANUP" --address-mode "$ADDRESS_MODE" --block-size "$BLOCK_SIZE"
    --segment-size "$SEGMENT_SIZE" --chunk-size "$CHUNK_SIZE" --unknown-policy "$UNKNOWN_POLICY"
    --baseline-cgroup "$BASELINE_CGROUP" --cache-ext-cgroup "$CACHE_EXT_CGROUP"
    --backing-seed "$BACKING_SEED"
    --policy-startup-seconds "$POLICY_STARTUP_SECONDS" --results-file "$RESULTS_DIR/results.json")
[[ -z $SCAN_MAX_EVENTS ]] || BASE_CMD+=(--scan-max-events "$SCAN_MAX_EVENTS")
[[ -z $PERF_TRACEPOINTS ]] || BASE_CMD+=(--perf-tracepoints "$PERF_TRACEPOINTS")
[[ $PREPARE != true ]] || BASE_CMD+=(--prepare)
[[ $ALLOCATE != true ]] || BASE_CMD+=(--allocate)
[[ $TEST_MEMORY == true ]] || BASE_CMD+=(--no-sampling)
[[ $READ_ONLY != true ]] || BASE_CMD+=(--read-only)
[[ $REALTIME != true ]] || BASE_CMD+=(--realtime)
[[ $RANDOM_ADVICE != true ]] || BASE_CMD+=(--random-advice)
[[ $FSYNC_AT_END != true ]] || BASE_CMD+=(--fsync-at-end)

echo "[Info] $DATASET/$TRACE policy=$POLICY WSS=$WSS_BYTES bytes ${CGROUP_PCT}% -> $CGROUP_SIZE"
echo "[Info] max_events=$MAX_EVENTS prepare=$PREPARE sampling=$TEST_MEMORY perf_mode=$PERF_MODE results=$RESULTS_DIR"
echo "[Note] WSS is the CSV's full-trace footprint; memory.max includes Python/trace/anonymous memory."
echo "[Note] Preparation may create sparse backing, not populated storage data."
echo "[Info] mglru=$MGLRU_MODE backing_seed=$BACKING_SEED initial_seed_mode=$BACKING_SEED_MODE"
echo "[Note] Each stage restores the same prepared backing content before replay."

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
    local cmd=("${BASE_CMD[@]}" --backing-seed-mode "$BACKING_SEED_MODE"
        --output-dir "$RESULTS_DIR/$stage" "$@")
    printf '[Command:%s] ' "$stage"
    printf '%q ' "${cmd[@]}"
    printf '\n'
    if [[ $DRY_RUN == true ]]; then BACKING_SEED_MODE=restore; return 0; fi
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
    BACKING_SEED_MODE=restore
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
    printf 'dataset=%s\ntrace=%s\npolicy=%s\nskip_baseline=%s\nperf_mode=%s\n' "$DATASET" "$TRACE" "$POLICY" "$SKIP_BASELINE" "$PERF_MODE" > "$RESULTS_DIR/comparison.txt"
fi
if [[ $SKIP_BASELINE != true ]]; then run_stage baseline --default-only; fi
run_stage "direct_$POLICY" --policy-loader "$POLICY_LOADER"
if [[ $DRY_RUN == true ]]; then
    echo "[Dry-run] No files, cgroups or workloads created."
else
    echo "[Done] $RESULTS_DIR/results.json"
fi
