#!/bin/bash
set -euo pipefail

SCRIPT_DIR=$(dirname "$(realpath -- "$0")")
BASE_DIR=$(realpath -- "$SCRIPT_DIR/../..")
PYTHON="${PYTHON:-python3}"

# Override with environment variables or key=value arguments below.
DATASET="${DATASET:-msr}"
POLICIES="${POLICIES:-s3fifo}"       # Comma-separated standalone loaders.
TRACES="${TRACES:-src2_2}"             # WSS rows with locally available traces.
REPETITIONS="${REPETITIONS:-1}"
DATA_DIR="${DATA_DIR:-}"
WSS_CSV="${WSS_CSV:-}"
CGROUP_PCT="${CGROUP_PCT:-50}"
MAX_CGROUP_BYTES="${MAX_CGROUP_BYTES:-0}"
RESULTS_DIR="${RESULTS_DIR:-}"
APPEND_RESULTS="${APPEND_RESULTS:-false}"
BACKING_ROOT="${BACKING_ROOT:-/root/data/blocks_backing}"
BACKING_SEED_MODE="${BACKING_SEED_MODE:-auto}"
TEST_MEMORY="${TEST_MEMORY:-true}"
TEST_PERF="${TEST_PERF:-false}"     # Comma-separated: true,false for both rounds.
PERF_MODE="${PERF_MODE:-record}"    # Only applies to test_perf=true.
SKIP_BASELINE="${SKIP_BASELINE:-false}"
MEMORY_INTERVAL="${MEMORY_INTERVAL:-1}"
MAX_EVENTS="${MAX_EVENTS:-0}"
DRY_RUN=false
COMMON_ARGS=()

usage() {
    cat <<'EOF'
Usage: a_total_single_policy_compare.sh [key=value ...]
  dataset=msr|fiu|baleen          policies=s3fifo,fifo,lfu
  traces=all|src2_2,hm_0         repetitions=1
  data_dir=/root/data/<dataset>  wss_csv=<data_dir>/<dataset>_wss.csv
  cgroup_pct=50                  max_cgroup_bytes=0
  results_dir=NEW_DIRECTORY      backing_root=/root/data/blocks_backing
  append_results=false           true: append explicitly named, unstarted traces to an existing directory
  test_memory=true               memory_interval=1       max_events=0
  test_perf=false|true|true,false perf_mode=record|tracepoint|both
  skip_baseline=false
  prepare=true fill_backing=false  # true: write/fsync full nonzero backing, check extents; no payload readback
  backing_seed_mode=auto|refill    refill: no seed copy; requires prepare=true fill_backing=true
  host_snapshots=false           host checkpoints + 1Hz for first 45s
  cache_cleanup=backing          managed-file startup and post-arm cache hygiene
  cpu=1 workers=1 replay_backend=native|python|legacy feeder_source=binary|raw
  replay_dispatch=async|wave|pull replay_batch_size=32 (ignored in pull)
  mglru=off|keep                  # off is the default in the single runner
  dry_run=false
Other replay options from a_single_policy_compare.sh are forwarded unchanged.
Order: trace -> policy -> iteration -> test_perf (default false, like Twitter).
perf_mode applies ONLY to true/perf; false/no_perf always uses none.
skip_baseline=true skips all baselines.
With false, each trace/iteration/test_perf has ONE baseline shared across policies.
Missing traces/loaders are skipped; no trace is fetched or deleted automatically.
append_results=true requires traces=NAME,...; any selected existing trace or seed is an error.
EOF
}
for arg in "$@"; do
    case "$arg" in
        -h|--help) usage; exit 0 ;;
        dataset=*) DATASET=${arg#*=} ;; policies=*) POLICIES=${arg#*=} ;; traces=*) TRACES=${arg#*=} ;;
        repetitions=*) REPETITIONS=${arg#*=} ;; data_dir=*) DATA_DIR=${arg#*=} ;; wss_csv=*) WSS_CSV=${arg#*=} ;;
        cgroup_pct=*) CGROUP_PCT=${arg#*=} ;; max_cgroup_bytes=*) MAX_CGROUP_BYTES=${arg#*=} ;;
        results_dir=*) RESULTS_DIR=${arg#*=} ;; backing_root=*) BACKING_ROOT=${arg#*=} ;;
        backing_seed_mode=*) BACKING_SEED_MODE=${arg#*=} ;;
        append_results=*) APPEND_RESULTS=${arg#*=} ;;
        test_memory=*) TEST_MEMORY=${arg#*=} ;; memory_interval=*) MEMORY_INTERVAL=${arg#*=} ;;
        test_perf=*) TEST_PERF=${arg#*=} ;; perf_mode=*) PERF_MODE=${arg#*=} ;;
        skip_baseline=*) SKIP_BASELINE=${arg#*=} ;;
        perf_event=*|perf_frequency=*|perf_binary=*|perf_tracepoints=*) COMMON_ARGS+=("$arg") ;;
        max_events=*) MAX_EVENTS=${arg#*=} ;; dry_run=*) DRY_RUN=${arg#*=} ;;
        trace_cache_dir=*) COMMON_ARGS+=("$arg") ;;
        feeder_diagnostics=*|host_snapshots=*) COMMON_ARGS+=("$arg") ;;
        prepare=*|allocate=*|fill_backing=*|scan_max_events=*|read_only=*|realtime=*|speedup=*|random_advice=*|fsync_at_end=*|cache_cleanup=*|cpu=*|workers=*|replay_backend=*|replay_batch_size=*|replay_dispatch=*|feeder_source=*|swap_max=*|address_mode=*|block_size=*|segment_size=*|chunk_size=*|unknown_policy=*|policy_startup_seconds=*|cache_ext_cgroup=*|baseline_cgroup=*|wss_trace_column=*|wss_bytes_column=*|mglru=*) COMMON_ARGS+=("$arg") ;;
        *) echo "[Error] Unknown total option: $arg" >&2; exit 2 ;;
    esac
done
case "$DATASET" in msr|fiu|baleen) ;; *) echo "Invalid dataset" >&2; exit 2 ;; esac
[[ $REPETITIONS =~ ^[1-9][0-9]*$ ]] || { echo "Invalid repetitions" >&2; exit 2; }
case "$DRY_RUN" in true|false) ;; *) echo "Invalid dry_run" >&2; exit 2 ;; esac
case "$APPEND_RESULTS" in true|false) ;; *) echo "Invalid append_results" >&2; exit 2 ;; esac
case "$BACKING_SEED_MODE" in auto|refill) ;; *) echo "Invalid backing_seed_mode; expected auto or refill" >&2; exit 2 ;; esac
case "$TEST_PERF" in true|false|true,false|false,true) ;; *) echo "Invalid test_perf list" >&2; exit 2 ;; esac
IFS=',' read -r -a TEST_PERF_MODES <<< "$TEST_PERF"
case "$PERF_MODE" in record|tracepoint|both) ;; *) echo "Invalid perf_mode; no_perf always uses none" >&2; exit 2 ;; esac
case "$SKIP_BASELINE" in true|false) ;; *) echo "Invalid skip_baseline" >&2; exit 2 ;; esac
DATA_DIR="${DATA_DIR:-/root/data/$DATASET}"
WSS_CSV="${WSS_CSV:-$DATA_DIR/${DATASET}_wss.csv}"
RESULTS_DIR="${RESULTS_DIR:-$BASE_DIR/results/blocks/total_${DATASET}_$(date +%Y%m%d-%H%M%S)_$$}"
RESULTS_DIR=$(realpath -m -- "$RESULTS_DIR")
if [[ $APPEND_RESULTS == true ]]; then
    [[ -d $RESULTS_DIR && $TRACES != all ]] || {
        echo "[Error] append_results=true requires an existing results directory and explicit traces=NAME,..." >&2
        exit 2
    }
else
    [[ ! -e $RESULTS_DIR ]] || { echo "[Error] Results directory already exists: $RESULTS_DIR" >&2; exit 2; }
fi
[[ -n $BACKING_ROOT ]] || { echo "Empty backing_root" >&2; exit 2; }

RESOLVE=("$PYTHON" "$SCRIPT_DIR/blocks_config.py" list "$DATASET" --data-dir "$DATA_DIR"
    --wss-csv "$WSS_CSV" --traces "$TRACES" --pct "$CGROUP_PCT" --max-bytes "$MAX_CGROUP_BYTES")
for arg in "${COMMON_ARGS[@]}"; do
    case "$arg" in
        wss_trace_column=*) RESOLVE+=(--trace-column "${arg#*=}") ;;
        wss_bytes_column=*) RESOLVE+=(--bytes-column "${arg#*=}") ;;
    esac
done
TRACE_LIST=$("${RESOLVE[@]}")
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
if [[ $APPEND_RESULTS == true ]]; then
    # Preflight the whole selection before starting any arm. Partial traces and
    # orphaned seeds must not be silently reused or overwritten.
    for trace in "${TRACE_NAMES[@]}"; do
        for existing_path in "$RESULTS_DIR/$trace" \
            "$RESULTS_DIR/.backing_seeds/$trace.img" \
            "$RESULTS_DIR/.backing_seeds/$trace.img.fill_backing.json"; do
            if [[ -e $existing_path || -L $existing_path ]]; then
                echo "[Error] Cannot append an already started trace: $existing_path" >&2
                exit 2
            fi
        done
    done
fi
IFS=',' read -r -a POLICY_NAMES <<< "$POLICIES"
[[ ",$POLICIES," != *,,* ]] || { echo "Empty policy name" >&2; exit 2; }
AVAILABLE=()
declare -A SEEN=()
for policy in "${POLICY_NAMES[@]}"; do
    [[ $policy =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ && -z ${SEEN[$policy]:-} ]] || {
        echo "[Error] Invalid/duplicate policy: $policy" >&2; exit 2;
    }
    SEEN[$policy]=1
    if [[ -x $BASE_DIR/policies/cache_ext_${policy}.out ]]; then
        AVAILABLE+=("$policy")
    else
        echo "[Skip] Missing standalone loader: cache_ext_${policy}.out" >&2
    fi
done
(( ${#AVAILABLE[@]} > 0 )) || { echo "No available policy loaders" >&2; exit 2; }

echo "[Info] dataset=$DATASET policies=${AVAILABLE[*]} repetitions=$REPETITIONS WSS_pct=$CGROUP_PCT"
echo "[Info] test_perf=$TEST_PERF perf=$PERF_MODE no_perf=none skip_baseline=$SKIP_BASELINE"
ACTIVE_PID=""
cleanup() {
    if [[ -n $ACTIVE_PID ]]; then
        kill -TERM "$ACTIVE_PID" 2>/dev/null || true
        wait "$ACTIVE_PID" 2>/dev/null || true
    fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
declare -A BASELINE_SOURCES=()
declare -A BACKING_SEEDS=()
for trace in "${TRACE_NAMES[@]}"; do
    for policy in "${AVAILABLE[@]}"; do
        for ((iteration=1; iteration<=REPETITIONS; iteration++)); do
            for test_perf in "${TEST_PERF_MODES[@]}"; do
                mode_label=no_perf effective_perf_mode=none
                if [[ $test_perf == true ]]; then
                    mode_label=perf effective_perf_mode=$PERF_MODE
                fi
                run_dir="$RESULTS_DIR/$trace/$policy/repeat$iteration/$mode_label"
                baseline_key="${trace}_${iteration}_${test_perf}"
                baseline_source="${BASELINE_SOURCES[$baseline_key]:-}"
                seed_mode=create
                [[ -z ${BACKING_SEEDS[$trace]:-} ]] || seed_mode=restore
                [[ $BACKING_SEED_MODE != refill ]] || seed_mode=refill
                skip_baseline=$SKIP_BASELINE
                [[ -z $baseline_source ]] || skip_baseline=true
                cmd=("$SCRIPT_DIR/a_single_policy_compare.sh" "$DATASET" "$trace" "$policy"
                    "data_dir=$DATA_DIR" "wss_csv=$WSS_CSV" "cgroup_pct=$CGROUP_PCT"
                    "max_cgroup_bytes=$MAX_CGROUP_BYTES" "results_dir=$run_dir"
                    "backing=$BACKING_ROOT/$DATASET/$trace/backing.img"
                    "backing_seed=$RESULTS_DIR/.backing_seeds/$trace.img" "backing_seed_mode=$seed_mode"
                    "test_memory=$TEST_MEMORY" "memory_interval=$MEMORY_INTERVAL" "max_events=$MAX_EVENTS"
                    "test_perf=$test_perf" "perf_mode=$effective_perf_mode"
                    "skip_baseline=$skip_baseline" "dry_run=$DRY_RUN" "${COMMON_ARGS[@]}")
                echo "[Run] trace=$trace policy=$policy iteration=$iteration test_perf=$test_perf skip_baseline=$skip_baseline"
                if [[ $DRY_RUN == true ]]; then
                    "${cmd[@]}"
                else
                    "${cmd[@]}" &
                    ACTIVE_PID=$!
                    status=0
                    wait "$ACTIVE_PID" || status=$?
                    ACTIVE_PID=""
                    (( status == 0 )) || exit "$status"
                    printf '%q ' "${cmd[@]}" > "$run_dir/command.sh"
                    printf '\n' >> "$run_dir/command.sh"
                fi
                BACKING_SEEDS[$trace]=1
                if [[ $skip_baseline == false ]]; then
                    baseline_source="$run_dir/results.json"
                    BASELINE_SOURCES[$baseline_key]=$baseline_source
                fi
                if [[ -n $baseline_source ]]; then
                    echo "[Baseline] $trace/repeat$iteration/$mode_label -> $baseline_source"
                    if [[ $DRY_RUN != true ]]; then
                        printf '%s\n' "$baseline_source" > "$run_dir/baseline_source.txt"
                    fi
                fi
            done
        done
    done
done
if [[ $DRY_RUN == true ]]; then
    echo "[Dry-run] No files, cgroups or workloads created."
else
    echo "[Done] Blocks comparisons: $RESULTS_DIR"
fi
