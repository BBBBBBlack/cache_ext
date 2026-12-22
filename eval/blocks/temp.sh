#!/bin/bash
# Blocks: interleave old BPF LRU ghost and kernel FIFO ghost on one kernel.
set -euo pipefail
SCRIPT_DIR=$(dirname -- "$(realpath -- "$0")")
BASE_DIR=$(realpath -- "$SCRIPT_DIR/../..")
if [[ ${1:-} == --help ]]; then
    echo "Usage: $0 [dry_run=true] [results_dir=NEW_PATH]"
    echo "Environment: TRACE=src2_2 CGROUP_PCT=30 CPU=1 REPETITIONS=1 PAUSE_SECONDS=10"
    echo "             BACKING=PATH SEED=PATH TEST_MEMORY=true MEMORY_INTERVAL=1"
    echo "Each repetition: L F F L F L L F; no_perf, policy-only, full trace, generation B."
    exit 0
fi
TRACE=${TRACE:-src2_2}
CGROUP_PCT=${CGROUP_PCT:-30}
CPU=${CPU:-1}
TEST_MEMORY=${TEST_MEMORY:-true}
MEMORY_INTERVAL=${MEMORY_INTERVAL:-1}
BACKING=${BACKING:-/root/data/blocks_backing/msr/$TRACE/backing.img}
# Only this trace's historical seed is known; another trace needs an explicit seed.
if [[ $TRACE != src2_2 && -z ${SEED:-} ]]; then
    echo "[Error] Specify SEED for trace $TRACE" >&2; exit 2
fi
SEED=${SEED:-$BASE_DIR/results/blocks/total_msr_20261016-125158_4691/.backing_seeds/src2_2.img}
RESULTS_DIR=${RESULTS_DIR:-$BASE_DIR/results/blocks/ghost_ab_$(date +%Y%m%d-%H%M%S)_$$}
source "$BASE_DIR/eval/ghost_ab_common.sh"
ghost_parse_args "$@"
[[ -f $SEED ]] || { echo "[Error] Missing immutable backing seed: $SEED" >&2; exit 2; }
ghost_prepare
for ((block=1; block<=REPETITIONS; block++)); do
    for i in "${!ORDER[@]}"; do
        arm=${ORDER[$i]}
        label=$(printf '%02d_%s' "$((i+1))" "$arm")
        run_dir="$RESULTS_DIR/$TRACE/s3fifo/repeat$block/$label/no_perf"
        ghost_run "$TRACE" "$block" "$((i+1))" "$arm" "$run_dir" \
            "$BASE_DIR/eval/blocks/a_single_policy_compare.sh" msr "$TRACE" s3fifo \
            "cgroup_pct=$CGROUP_PCT" "cpu=$CPU" max_events=0 \
            test_perf=false perf_mode=none "test_memory=$TEST_MEMORY" "memory_interval=$MEMORY_INTERVAL" \
            skip_baseline=true mglru=off cache_cleanup=backing prepare=true \
            "backing=$BACKING" "backing_seed=$SEED" backing_seed_mode=restore \
            "policy_loader=$RESULTS_DIR/bin/$arm/cache_ext_s3fifo.out" "results_dir=$run_dir"
    done
done
echo "[Done] $RESULTS_DIR"
