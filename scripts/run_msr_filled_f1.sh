#!/usr/bin/env bash
# Sequential MSR comparisons with one populated working backing and no seed copies.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)_$$
TRACES=all
REPETITIONS=3
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --repetitions) REPETITIONS=${2:?missing repetition count}; shift 2 ;;
        -h|--help)
            echo 'Usage: bash scripts/run_msr_filled_f1.sh [--run-id ID] [--traces all|NAME,...] [--repetitions 3] [--execute]'
            echo 'Without --execute: shell dry-run only. Each completed/failed trace loses only its new working backing; results are retained.'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid run id' >&2; exit 2; }
[[ $REPETITIONS =~ ^[1-9][0-9]*$ ]] || { echo 'Invalid repetitions' >&2; exit 2; }
OUT="$ROOT/results/blocks/msr_filled_f1_w1c1_$RUN_ID"
WORK="/root/data/blocks_backing_filled/$RUN_ID"
[[ ! -e $OUT && ! -L $OUT && ! -e $WORK && ! -L $WORK ]] || {
    echo 'Run output/work directory already exists; choose a new run id.' >&2; exit 2;
}
for policy in fifo s3fifo; do
    [[ -x $ROOT/policies/cache_ext_$policy.out ]] || { echo "Missing loader: $policy" >&2; exit 2; }
done
TRACE_LIST=$(python3 -B eval/blocks/blocks_config.py list msr --data-dir /root/data/msr \
    --traces "$TRACES" --pct 50 --max-bytes 0)
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE
DRY_RUN=true
APPEND=false
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    python3 -B scripts/reclaim_f1_ab.py check-source
    python3 -B scripts/reclaim_f1_ab.py verify --variant B --configure
    mkdir -p -- "$OUT" "$WORK"
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf 'trace\texit_status\n' > "$OUT/status.tsv"
    sha256sum policies/cache_ext_fifo.out policies/cache_ext_s3fifo.out \
        bench/a_bench_blocks.py blocks/native_replay.cpp blocks/native_replay.py \
        eval/blocks/a_total_single_policy_compare.sh eval/blocks/a_single_policy_compare.sh \
        scripts/run_msr_filled_f1.sh > "$OUT/inputs.sha256"
    DRY_RUN=false
    APPEND=true
fi
FAILED=0
for trace in "${TRACE_NAMES[@]}"; do
    echo "[Trace] $trace; results=$OUT"
    cmd=(bash eval/blocks/a_total_single_policy_compare.sh
        dataset=msr "traces=$trace" policies=fifo,s3fifo "repetitions=$REPETITIONS"
        cgroup_pct=50 max_cgroup_bytes=0 cpu=1 workers=1
        replay_backend=native feeder_source=binary replay_dispatch=async-single replay_batch_size=64
        test_perf=false test_memory=true host_snapshots=true cache_cleanup=backing
        mglru=off swap_max=0 skip_baseline=false prepare=true allocate=false
        fill_backing=true backing_seed_mode=refill
        "backing_root=$WORK" "results_dir=$OUT" "append_results=$APPEND" "dry_run=$DRY_RUN")
    if [[ $EXECUTE != true ]]; then
        "${cmd[@]}"
        continue
    fi
    python3 -B scripts/reclaim_f1_ab.py verify --variant B > "$OUT/$trace.kernel.before.json"
    status=0
    "${cmd[@]}" 2>&1 | tee "$OUT/$trace.console.log" || status=$?
    printf '%s\t%s\n' "$trace" "$status" >> "$OUT/status.tsv"
    # WORK was required to be absent at entry. Never delete historical backings/seeds.
    rm -f -- "$WORK/msr/$trace/backing.img"
    echo "[Trace done] $trace status=$status; working backing removed"
    [[ $status != 130 && $status != 143 ]] || exit "$status"
    python3 -B scripts/reclaim_f1_ab.py verify --variant B > "$OUT/$trace.kernel.after.json"
    if (( status != 0 )); then FAILED=$((FAILED + 1)); fi
done
echo "[Done] results=$OUT; failed traces=$FAILED"
(( FAILED == 0 ))
