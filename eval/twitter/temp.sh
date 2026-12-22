#!/bin/bash
# Twitter variant of the ghost experiment; follows the total runner's cluster/WSS loops.
set -euo pipefail
SCRIPT_DIR=$(dirname -- "$(realpath -- "$0")")
BASE_DIR=$(realpath -- "$SCRIPT_DIR/../..")
if [[ ${1:-} == --help ]]; then
    echo "Usage: $0 [dry_run=true] [results_dir=NEW_PATH]"
    echo 'Environment: CLUSTERS="17 20 24" CGROUP_PCT=60 RUNTIME=1200 WARMUP=45'
    echo "             REPETITIONS=1 TEST_MEMORY=true MEMORY_INTERVAL=5 MEMORY_POLL=auto"
    echo "             WSS_CSV=PATH MAX_CGROUP_BYTES=12884901888 PAUSE_SECONDS=10"
    echo "Each cluster/block: L F F L F L L F; no_perf, policy-only, generation B."
    echo "Fetches missing traces from REMOTE_HOST like the a_total runner: one cluster at a"
    echo "time; the previous cluster's traces are deleted before fetching the next."
    echo "             REMOTE_HOST=root@10.26.43.163 REMOTE_TRACE_DIR=/data/czf_test/cache_ext/caches/twitter"
    exit 0
fi
read -r -a CLUSTER_IDS <<< "${CLUSTERS:-17}"
RUNTIME=${RUNTIME:-1200}
WARMUP=${WARMUP:-45}
CGROUP_PCT=${CGROUP_PCT:-60}
MAX_CGROUP_BYTES=${MAX_CGROUP_BYTES:-12884901888}
WSS_CSV=${WSS_CSV:-/root/data/twitter/traces/twitter_wss.csv}
TEST_MEMORY=${TEST_MEMORY:-true}
MEMORY_INTERVAL=${MEMORY_INTERVAL:-5}
MEMORY_POLL=${MEMORY_POLL:-auto}
CACHE_EXT_CGROUP=${CACHE_EXT_CGROUP:-cache_ext_ctest}
BASELINE_CGROUP=${BASELINE_CGROUP:-btest}
# Trace fetching (same sources, conventions and cleanup behavior as
# a_total_single_policy_compare.sh): only one cluster's traces live on disk at a
# time; the previous cluster's files are deleted before fetching the next.
LOCAL_TRACES_DIR=${LOCAL_TRACES_DIR:-/root/data/twitter/traces}
REMOTE_HOST=${REMOTE_HOST:-root@10.26.43.163}
REMOTE_TRACE_DIR=${REMOTE_TRACE_DIR:-/data/czf_test/cache_ext/caches/twitter}
REMOTE_COMPLETE_TRACE_DIR=${REMOTE_COMPLETE_TRACE_DIR:-/mnt/data/TwitterCacheTrace/czf_test/cache_ext}
RSYNC_RSH=${RSYNC_RSH:-"ssh -p 12138 -o Compression=no -o ControlMaster=auto -o ControlPersist=10m -o ControlPath=/tmp/cache_ext_rsync_%r@%h:%p"}
RSYNC_OPTS=(-a --partial --inplace --whole-file --info=progress2 -s -e "$RSYNC_RSH")
RESULTS_DIR=${RESULTS_DIR:-$BASE_DIR/results/twitter_ghost_ab_$(date +%Y%m%d-%H%M%S)_$$}
source "$BASE_DIR/eval/ghost_ab_common.sh"
ghost_parse_args "$@"
[[ $RUNTIME =~ ^[1-9][0-9]*$ && $WARMUP =~ ^[0-9]+$ ]]
(( ${#CLUSTER_IDS[@]} > 0 ))
declare -A SIZES=()

# Cleanup helpers ported from a_total_single_policy_compare.sh: delete the given
# cluster's trace files (used for the previously processed cluster), and delete
# every cluster's trace files except the one about to be used.
cleanup_cluster_traces() {
    local cluster="$1"
    if [ -z "$cluster" ]; then
        return 0
    fi

    echo "[Cleanup] Removing local trace files for previous cluster=$cluster"
    rm -f \
        "$LOCAL_TRACES_DIR/cluster${cluster}_init.txt" \
        "$LOCAL_TRACES_DIR/cluster${cluster}_bench.txt" \
        "$LOCAL_TRACES_DIR/cluster${cluster}_init_complete.txt" \
        "$LOCAL_TRACES_DIR/.cluster${cluster}_bench.rsync_complete"
}

cleanup_other_cluster_traces() {
    local keep_cluster="$1"
    mkdir -p "$LOCAL_TRACES_DIR"
    find "$LOCAL_TRACES_DIR" -maxdepth 1 -type f \
        \( -name 'cluster*_init.txt' -o \
           -name 'cluster*_bench.txt' -o \
           -name 'cluster*_init_complete.txt' -o \
           -name '.cluster*_bench.rsync_complete' \) \
        ! -name "cluster${keep_cluster}_init.txt" \
        ! -name "cluster${keep_cluster}_bench.txt" \
        ! -name "cluster${keep_cluster}_init_complete.txt" \
        ! -name ".cluster${keep_cluster}_bench.rsync_complete" \
        -delete
}

# Fetch trace files for one cluster from the remote host (ported from
# a_total_single_policy_compare.sh, including the cleanup/deletion of other
# clusters' traces). Post-conditions on success:
#   - DB initialized (CURRENT + marker): bench trace present and non-empty
#   - DB not initialized: init + bench traces present and non-empty
#     (a_single_policy_compare.sh will initialize the DB from the init trace)
fetch_cluster_traces() {
    local cluster="$1"
    local init_file="cluster${cluster}_init.txt"
    local bench_file="cluster${cluster}_bench.txt"
    local complete_file="cluster${cluster}_init_complete.txt"
    local db_path="/root/data/leveldb_twitter_cluster${cluster}_db"
    local init_done_marker="$db_path/.twitter_init_complete_with_bench_keys"
    local bench_done_marker="$LOCAL_TRACES_DIR/.cluster${cluster}_bench.rsync_complete"

    mkdir -p "$LOCAL_TRACES_DIR"
    cleanup_other_cluster_traces "$cluster"

    if [ -f "$db_path/CURRENT" ] && [ -f "$init_done_marker" ]; then
        if [ -s "$LOCAL_TRACES_DIR/$bench_file" ] && [ -f "$bench_done_marker" ]; then
            echo "[Fetch] Local DB+marker and completed bench trace exist for cluster=$cluster; skip remote copy"
            return 0
        fi

        echo "[Fetch] Local DB+marker exists for cluster=$cluster; syncing bench trace only"
        rm -f "$bench_done_marker"
        rsync "${RSYNC_OPTS[@]}" "$REMOTE_HOST:$REMOTE_TRACE_DIR/$bench_file" "$LOCAL_TRACES_DIR/"
        if [ ! -s "$LOCAL_TRACES_DIR/$bench_file" ]; then
            echo "[Error] Missing or empty copied bench trace file: $LOCAL_TRACES_DIR/$bench_file" >&2
            return 1
        fi
        touch "$bench_done_marker"
        return 0
    fi

    if [ -s "$LOCAL_TRACES_DIR/$init_file" ] && [ -s "$LOCAL_TRACES_DIR/$bench_file" ] && [ -f "$bench_done_marker" ]; then
        echo "[Fetch] Local init and completed bench trace files already exist for cluster=$cluster; skip remote copy"
        return 0
    fi

    echo "[Fetch] Copying cluster=$cluster trace files from $REMOTE_HOST"
    rsync "${RSYNC_OPTS[@]}" "$REMOTE_HOST:$REMOTE_TRACE_DIR/$init_file" "$LOCAL_TRACES_DIR/"
    rm -f "$bench_done_marker"
    rsync "${RSYNC_OPTS[@]}" "$REMOTE_HOST:$REMOTE_TRACE_DIR/$bench_file" "$LOCAL_TRACES_DIR/"
    touch "$bench_done_marker"
    if ! rsync "${RSYNC_OPTS[@]}" "$REMOTE_HOST:$REMOTE_COMPLETE_TRACE_DIR/$complete_file" "$LOCAL_TRACES_DIR/"; then
        echo "[Warn] Could not copy $complete_file; a_single_policy_compare.sh can regenerate it from init+bench if needed"
    fi

    for f in "$init_file" "$bench_file"; do
        if [ ! -s "$LOCAL_TRACES_DIR/$f" ]; then
            echo "[Error] Missing or empty copied trace file: $LOCAL_TRACES_DIR/$f" >&2
            return 1
        fi
    done
}

# Resolve WSS/cgroup sizes for all clusters upfront (CSV lookup only, no trace
# I/O). Traces are fetched one cluster at a time in the run loop below.
for cluster in "${CLUSTER_IDS[@]}"; do
    [[ $cluster =~ ^[0-9]+$ ]] || { echo "Invalid cluster: $cluster" >&2; exit 2; }
    resolved=$(python3 - "$WSS_CSV" "$cluster" "$CGROUP_PCT" "$MAX_CGROUP_BYTES" <<'PY'
import csv, math, sys
path, cluster, pct, cap = sys.argv[1:]
pct, cap = float(pct), int(cap)
if not math.isfinite(pct) or not 0 < pct <= 100 or cap <= 0:
    sys.exit('Invalid CGROUP_PCT or MAX_CGROUP_BYTES')
with open(path, newline='') as f:
    rows = [r for r in csv.DictReader(f) if r['cluster'] == cluster]
if len(rows) != 1:
    sys.exit(f'Expected one WSS row for cluster {cluster}')
wss = int(rows[0]['leveldb_kv_bytes'])
if wss <= 0:
    sys.exit('Invalid leveldb_kv_bytes')
mib = math.ceil(math.ceil(wss * pct / 100) / (1024 * 1024))
print('SKIP' if mib * 1024 * 1024 > cap else f'{mib}M')
PY
)
    if [[ $resolved == SKIP ]]; then echo "[Skip] cluster$cluster exceeds capacity cap"; continue; fi
    SIZES[$cluster]=$resolved
done
if (( ${#SIZES[@]} == 0 )); then echo "[Info] No eligible clusters"; exit 0; fi
ghost_prepare
previous_cluster=""
for cluster in "${CLUSTER_IDS[@]}"; do
    [[ -n ${SIZES[$cluster]:-} ]] || continue
    if [[ $DRY_RUN != true ]]; then
        # One cluster at a time (same as the a_total runner): drop the previous
        # cluster's traces, fetch this one, verify inputs, then run.
        cleanup_cluster_traces "$previous_cluster"
        fetch_cluster_traces "$cluster"
        previous_cluster="$cluster"
        db="/root/data/leveldb_twitter_cluster${cluster}_db"
        [[ -s "/root/data/twitter/traces/cluster${cluster}_bench.txt" ]] || {
            echo "[Error] bench trace still missing after fetch: cluster=$cluster" >&2; exit 2; }
        if [[ ! -f "$db/CURRENT" || ! -f "$db/.twitter_init_complete_with_bench_keys" ]]; then
            # DB not initialized yet; the worker will build it from the init trace.
            [[ -s "/root/data/twitter/traces/cluster${cluster}_init.txt" ]] || {
                echo "[Error] init trace still missing after fetch: cluster=$cluster" >&2; exit 2; }
            echo "[Info] cluster=$cluster DB not initialized; first arm will build it from init trace"
        fi
    fi
    for ((block=1; block<=REPETITIONS; block++)); do
        for i in "${!ORDER[@]}"; do
            arm=${ORDER[$i]}
            label=$(printf '%02d_%s' "$((i+1))" "$arm")
            run_dir="$RESULTS_DIR/cluster$cluster/s3fifo/repeat$block/$label/no_perf"
            ghost_run "cluster$cluster" "$block" "$((i+1))" "$arm" "$run_dir" \
                "$SCRIPT_DIR/a_single_policy_compare.sh" "$cluster" s3fifo "${SIZES[$cluster]}" \
                ignore-nr-op test_perf=false perf_mode=none skip_baseline=true \
                "test_memory=$TEST_MEMORY" "memory_interval=$MEMORY_INTERVAL" "memory_poll=$MEMORY_POLL" \
                "cache_ext_cgroup=$CACHE_EXT_CGROUP" "baseline_cgroup=$BASELINE_CGROUP" \
                "runtime=$RUNTIME" "warmup=$WARMUP" readahead_kb=default \
                "policy_loader=$RESULTS_DIR/bin/$arm/cache_ext_s3fifo.out" "results_dir=$run_dir"
        done
    done
done
echo "[Done] $RESULTS_DIR"
