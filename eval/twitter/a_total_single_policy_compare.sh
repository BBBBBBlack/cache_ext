#!/bin/bash
set -eu -o pipefail

SCRIPT_DIR=$(dirname "$(realpath "$0")")

ROOT=$(realpath "$SCRIPT_DIR/../..")
case "$(uname -r)" in
    *-l1s1nf) KERNEL=l1s1nf; DEFAULT_BUILD=policies_w4000000 ;;
    *) KERNEL=l1s1; DEFAULT_BUILD=policies_r2_w4000000 ;;
esac
L1=(python3 -B "$ROOT/scripts/lruvec_$KERNEL.py")
BUILD="${POLICY_BUILD:-$ROOT/results/analysis/lruvec_$KERNEL/$DEFAULT_BUILD}"
CLUSTERS="${CLUSTERS:-17,18,20,24,25}"
ARMS="${ARMS:-base,s3fifo_lruvec_cap}"
CPU="${CPU:-$(nproc)}"
DRY_RUN=true
FETCH="${FETCH:-auto}"
REPETITIONS="${REPETITIONS:-}"
CYCLES="${CYCLES:-}"
HOST_SNAPSHOTS="${HOST_SNAPSHOTS:-auto}"
TEST_MEMORY="${TEST_MEMORY:-true}"
MEMORY_INTERVAL="${MEMORY_INTERVAL:-5}"
CACHE_EXT_CGROUP="${CACHE_EXT_CGROUP:-cache_ext_ctest}"
BASELINE_CGROUP="${BASELINE_CGROUP:-btest}"
WORKERS="${WORKERS:-2}"
RUNTIME="${RUNTIME:-1800}"
WARMUP="${WARMUP:-45}"
TRACE_NR_OP_MODE="${TRACE_NR_OP_MODE:-ignore-nr-op}"
RESULTS_DIR="${RESULTS_DIR:-$ROOT/results/twitter/${KERNEL}_$(date -u +%Y%m%dT%H%M%SZ)}"
export LOCAL_TRACES_DIR="${LOCAL_TRACES_DIR:-/root/data/twitter/traces}"
WSS_CSV="${WSS_CSV:-$LOCAL_TRACES_DIR/twitter_wss.csv}"
CGROUP_PCT="${CGROUP_PCT:-50}"
MAX_CGROUP_BYTES="${MAX_CGROUP_BYTES:-$((12 * 1024 * 1024 * 1024))}"
REMOTE_HOST="${REMOTE_HOST:-root@10.26.43.163}"
REMOTE_TRACE_DIR="${REMOTE_TRACE_DIR:-/data/czf_test/cache_ext/caches/twitter}"
REMOTE_COMPLETE_TRACE_DIR="${REMOTE_COMPLETE_TRACE_DIR:-/mnt/data/TwitterCacheTrace/czf_test/cache_ext}"
RSYNC_RSH="${RSYNC_RSH:-ssh -p 12138 -o Compression=no -o ControlMaster=auto -o ControlPersist=10m -o ControlPath=/tmp/cache_ext_rsync_%r@%h:%p}"
RSYNC_OPTS=(-a --partial --inplace --whole-file --info=progress2 -s -e "$RSYNC_RSH")

die() { echo "[Error] $*" >&2; exit 2; }
PERF_RUN_MODE=${PERF_MODE:-none}
MEMORY_POLL="${MEMORY_POLL:-auto}"
usage() {
    cat <<EOF
Usage: $0 [clusters=17,18,20,24,25] [arms=LIST] [--execute]
Default arms: $ARMS
Default order: ABBA, shortfall mode 1. Detected target: $KERNEL
Optional: fifo_lruvec_cap,fifo_lruvec_retry,s3fifo_lruvec_retry,s3fifo_lruvec_cap_idorder
Node arms and mode 0 require L1s1.
Options: cycles=N (default 1, forward + reverse) OR repetitions=N (total passes)
         runtime=SECONDS (1800) warmup=SECONDS workers=N (2) cpu=N cgroup_pct=N host_snapshots=auto|true|false
         policy_build=DIR results_dir=NEW_DIR fetch=auto|local
         test_memory=true|false memory_poll=auto|true|false perf_mode=none|record|tracepoint|both
Preview by default. --execute runs the selected arms and analyses the completed matrix.
EOF
}
for arg in "$@"; do
    case "$arg" in
        --execute|dry_run=false) DRY_RUN=false ;;
        --dry-run|dry_run=true) DRY_RUN=true ;;
        clusters=*) CLUSTERS="${arg#*=}" ;;
        arms=*) ARMS="${arg#*=}" ;;
        policy_build=*) BUILD="${arg#*=}" ;;
        fetch=*) FETCH="${arg#*=}" ;;
        workers=*) WORKERS="${arg#*=}" ;;
        cpu=*) CPU="${arg#*=}" ;;
        repetitions=*) REPETITIONS="${arg#*=}" ;;
        cycles=*) CYCLES="${arg#*=}" ;;
        host_snapshots=*) HOST_SNAPSHOTS="${arg#*=}" ;;
        runtime=*) RUNTIME="${arg#*=}" ;;
        warmup=*) WARMUP="${arg#*=}" ;;
        cgroup_pct=*) CGROUP_PCT="${arg#*=}" ;;
        test_memory=*) TEST_MEMORY="${arg#*=}" ;;
        perf_mode=*) PERF_RUN_MODE="${arg#*=}" ;;
        test_leveldb_io=*|sst_sample_every=*|diagnostic_*=*)
            echo "[Error] Retired diagnostics option: $arg; cgroup snapshots now follow TEST_MEMORY" >&2; exit 2 ;;
        memory_poll=*) MEMORY_POLL="${arg#*=}" ;;
        results_dir=*)
            RESULTS_DIR="${arg#*=}"
            if [ -z "$RESULTS_DIR" ]; then
                echo "[Error] results_dir must not be empty" >&2
                exit 2
            fi
            ;;
        -h|--help) usage; exit 0 ;;
        *) echo "[Error] Unknown argument: $arg" >&2; usage >&2; exit 2 ;;
    esac
done
case "$PERF_RUN_MODE" in
    none) mode_label=no_perf ;;
    record|tracepoint|both) mode_label=perf ;;
    *) die "Invalid perf_mode: $PERF_RUN_MODE" ;;
esac
[[ $FETCH == auto || $FETCH == local ]] || die "Invalid fetch: $FETCH"
[[ $WORKERS =~ ^[1-9][0-9]*$ ]] || die "Invalid worker count: $WORKERS"
[[ $CPU =~ ^[1-9][0-9]*$ && $CPU -le $(nproc) ]] || die "Invalid cpu count: $CPU"
[[ $CGROUP_PCT =~ ^[0-9]+([.][0-9]+)?$ && $MAX_CGROUP_BYTES =~ ^[1-9][0-9]*$ ]] || die "Invalid WSS limits"
[[ $CACHE_EXT_CGROUP != "$BASELINE_CGROUP" ]] || die "Use distinct cgroup names"
for name in "$CACHE_EXT_CGROUP" "$BASELINE_CGROUP"; do
    [[ $name =~ ^[a-zA-Z0-9_-]+$ ]] || die "Invalid cgroup name: $name"
done
case "$MEMORY_POLL" in auto|true|false) ;; *) echo "[Error] memory_poll must be auto, true or false" >&2; exit 2 ;; esac
if [[ -z $REPETITIONS ]]; then
    CYCLES=${CYCLES:-1}
    [[ $CYCLES =~ ^[1-9][0-9]*$ ]] || die "cycles must be a positive integer"
    REPETITIONS=$((2 * CYCLES))
elif [[ -n $CYCLES ]]; then
    die "Use cycles or repetitions, not both"
fi
if ! [[ "$REPETITIONS" =~ ^[1-9][0-9]*$ ]]; then
    echo "[Error] REPETITIONS must be a positive integer" >&2
    exit 1
fi
case "$TEST_MEMORY" in
    true|false) ;;
    *) echo "[Error] TEST_MEMORY must be true or false" >&2; exit 1 ;;
esac
case "$HOST_SNAPSHOTS" in
    auto) HOST_SNAPSHOTS=$TEST_MEMORY ;;
    true) [[ $TEST_MEMORY == true ]] || die "host_snapshots=true requires test_memory=true" ;;
    false) ;;
    *) die "Invalid host_snapshots setting" ;;
esac
for value in "$RUNTIME" "$MEMORY_INTERVAL"; do
    if ! [[ "$value" =~ ^[1-9][0-9]*$ ]]; then
        echo "[Error] RUNTIME and MEMORY_INTERVAL must be positive integers" >&2
        exit 1
    fi
done
if ! [[ "$WARMUP" =~ ^[0-9]+$ ]]; then
    echo "[Error] WARMUP must be a nonnegative integer" >&2
    exit 1
fi
case "$TRACE_NR_OP_MODE" in
    ignore-nr-op|limit-nr-op) ;;
    *) echo "[Error] Invalid TRACE_NR_OP_MODE: $TRACE_NR_OP_MODE" >&2; exit 1 ;;
esac

RESULTS_DIR=$(realpath -m -- "$RESULTS_DIR")
BUILD=$(realpath -m -- "$BUILD")
LOCAL_TRACES_DIR=$(realpath -m -- "$LOCAL_TRACES_DIR")
echo "[Info] results=$RESULTS_DIR perf=$PERF_RUN_MODE passes=$REPETITIONS host_snapshots=$HOST_SNAPSHOTS preview=$DRY_RUN"

resolve_cgroup_size() {
    local cluster="$1"
    python3 - "$WSS_CSV" "$cluster" "$CGROUP_PCT" "$MAX_CGROUP_BYTES" <<'PY'
import csv
import math
import sys

path, cluster, pct_s, max_s = sys.argv[1:]
pct = float(pct_s)
if not 0 < pct <= 100: sys.exit("cgroup_pct must be in (0, 100]")
max_bytes = int(max_s)
mib = 1024 * 1024

with open(path, newline="") as f:
    for row in csv.DictReader(f):
        if row.get("cluster") == str(cluster):
            leveldb_kv_bytes = int(row["leveldb_kv_bytes"])
            if leveldb_kv_bytes <= 0: sys.exit("Invalid WSS for " + cluster)
            requested_bytes = math.ceil(leveldb_kv_bytes * pct / 100.0)
            cgroup_mib = math.ceil(requested_bytes / mib)
            cgroup_bytes = cgroup_mib * mib
            cgroup_size = f"{cgroup_mib}M"
            if cgroup_bytes > max_bytes:
                print(f"SKIP {leveldb_kv_bytes} {cgroup_bytes} {cgroup_size}")
            else:
                print(f"RUN {leveldb_kv_bytes} {cgroup_bytes} {cgroup_size}")
            sys.exit(0)

print(f"[Error] Missing cluster={cluster} in {path}", file=sys.stderr)
sys.exit(2)
PY
}

# The names match scripts/run_l1_ab.sh. Only the two explicit S3FIFO controls
# change the object. The node and lruvec arms of each policy share a loader.
declare -A policy variant backend mode loader digest sizes
read -r -a arm_list <<< "${ARMS//,/ }"
read -r -a cluster_list <<< "${CLUSTERS//,/ }"
(( ${#arm_list[@]} && ${#cluster_list[@]} )) || die "Select clusters and arms"
for arm in "${arm_list[@]}"; do
    [[ $arm =~ ^[a-z0-9_]+$ ]] || die "Invalid arm: $arm"
    [[ ! -v policy[$arm] ]] || die "Duplicate arm: $arm"
    policy[$arm]=${arm%%_*}
    backend[$arm]=1
    mode[$arm]=0
    case "$arm" in
        base) mode[$arm]=1 ;;
        fifo_node|s3fifo_node|s3fifo_c1_node)
            [[ $KERNEL == l1s1 ]] || die "Node arm unavailable on L1s1nf: $arm"
            backend[$arm]=0 ;;
        fifo_lruvec|s3fifo_lruvec)
            if [[ $KERNEL == l1s1nf ]]; then mode[$arm]=1; fi ;;
        fifo_lruvec_cap|s3fifo_lruvec_cap|s3fifo_lruvec_cap_idorder) mode[$arm]=1 ;;
        fifo_lruvec_retry|s3fifo_lruvec_retry) mode[$arm]=2 ;;
        *) die "Unknown arm: $arm" ;;
    esac
    case "$arm" in
        base) variant[$arm]=none ;;
        fifo_*) variant[$arm]=fifo ;;
        s3fifo_c1_node) variant[$arm]=s3fifo_shadow_c1 ;;
        s3fifo_lruvec_cap_idorder) variant[$arm]=s3fifo_shadow_l1_idorder ;;
        *) variant[$arm]=s3fifo_shadow_l1 ;;
    esac
done

# Verify the selected build against the same variant definitions used by build-policies.
# Use paths relative to this manifest so a copied build cannot use a stale absolute path.
check_build() {
    python3 -B - "$ROOT" "$BUILD" "$KERNEL" "$@" <<'PY'
import json, os, sys
from pathlib import Path
root, build = map(Path, sys.argv[1:3])
sys.path.insert(0, str(root / 'scripts'))
kernel = sys.argv[3]
if kernel == 'l1s1nf':
    import lruvec_l1s1nf as l1
else:
    import lruvec_l1s1 as l1
names = set(sys.argv[4:]) - {'none'}
if not names:
    sys.exit(0)
manifest = build / 'manifest.json'
m = json.loads(manifest.read_text())
if m['kernel_increment'] != kernel:
    sys.exit(f'Expected {kernel} build-policies manifest')
patches = [l1.c1.POLICY_PATCH, l1.l1.POLICY_PATCH, l1.POLICY_PATCH]
if kernel == 'l1s1nf':
    patches.append(l1.s1.POLICY_PATCH)
for key in patches:
    if m['policy_patches'].get(key) != l1.digest(root/key):
        sys.exit('Policy patch mismatch: ' + key)
for name in sorted(names):
    entry = m['variants'][name]
    if kernel == 'l1s1nf':
        args, target = l1.POLICY_VARIANTS[name]
        port = s1 = True
    else:
        port, s1, args, target, _ = l1.POLICY_VARIANTS[name]
    if entry.get('l1s1nf_policy_patch', False) != (kernel == 'l1s1nf'):
        sys.exit('Wrong folio callback variant: ' + name)
    if name != 'fifo':
        args = args + ['S3FIFO_GHOST_WINDOW=' + str(m['window_pages'])]
    if (entry['l1_policy_patch'], entry['l1s1_policy_patch'], entry['make_args']) != (port, s1, args):
        sys.exit('Wrong policy variant or ghost window: ' + name)
    path = build/name/'policies'/target
    for artifact in (path, path.with_suffix('.bpf.o')):
        if l1.digest(artifact) != entry['artifacts'][artifact.name]:
            sys.exit('Artifact differs from manifest: ' + str(artifact))
    if not os.access(path, os.X_OK):
        sys.exit('Loader is not executable: ' + str(path))
    print(name, entry['artifacts'][target])
PY
}
verified=$(check_build "${variant[@]}")
while read -r name sha; do
    if [[ -n $name ]]; then digest[$name]=$sha; fi
done <<< "$verified"
for arm in "${arm_list[@]}"; do
    if [[ $arm != base ]]; then
        loader[$arm]="$BUILD/${variant[$arm]}/policies/cache_ext_${policy[$arm]}.out"
        echo "[Loader] $arm sha256=${digest[${variant[$arm]}]} ${loader[$arm]}"
    fi
done

# Resolve all WSS rows before fetching anything. A missing database needs a
# complete initialization trace, since the old local generator may be absent.
DATA_ROOT=$(realpath "$ROOT/..")/data
selected=()
for cluster in "${cluster_list[@]}"; do
    [[ $cluster =~ ^[1-9][0-9]*$ ]] || die "Invalid cluster: $cluster"
    [[ ! -v sizes[$cluster] ]] || die "Duplicate cluster: $cluster"
    info=$(resolve_cgroup_size "$cluster")
    read -r action kv_bytes cgroup_bytes size <<< "$info"
    sizes[$cluster]=$size
    if [[ $action == SKIP ]]; then
        echo "[Skip] cluster=$cluster size=$size exceeds $MAX_CGROUP_BYTES bytes"
        continue
    fi
    [[ -s "$ROOT/My-YCSB/leveldb/config/twitter_cluster${cluster}_bench.yaml" ]] || die "Missing bench YAML for $cluster"
    selected+=("$cluster")
done
(( ${#selected[@]} )) || die "No clusters within the memory limit"

# Same order as run_l1_ab.sh. A repeat number identifies one pass (one run per arm).
schedule() {
    local c pass cycle direction shift_by j idx arm count=${#arm_list[@]}
    for c in "${selected[@]}"; do
        for ((pass=1; pass<=REPETITIONS; pass++)); do
            cycle=$(((pass+1)/2))
            shift_by=$((cycle % 2 ? 0 : count/2))
            for ((j=0; j<count; j++)); do
                if ((pass % 2)); then direction=forward; idx=$j
                else direction=reverse; idx=$((count-1-j)); fi
                arm=${arm_list[(idx+shift_by)%count]}
                printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
                    "$c" "$cycle" "$pass" "$direction" "$((j+1))" "$arm" "${backend[$arm]}" \
                    "${mode[$arm]}" "${sizes[$c]}" "$PERF_RUN_MODE" "${digest[${variant[$arm]}]:--}" "$WORKERS" "$RUNTIME"
            done
        done
    done
}
plan=$(schedule)

# Never remove unrelated clusters or overwrite local inputs during a transfer.
# Only files fetched by this batch are eligible for cleanup between clusters.
downloaded=()
ensure_trace() {
    local remote=$1 file=$2 path="$LOCAL_TRACES_DIR/$2"
    if [[ -s $path ]]; then
        # Legacy rsync used --inplace. An interrupted copy may be non-empty.
        if [[ $FETCH == auto && $file == *_bench.txt && ! -f $LOCAL_TRACES_DIR/.${file%.txt}.rsync_complete ]]; then
            die "Unmarked bench trace: $path. Use fetch=local if you verified it."
        fi
        return 0
    fi
    [[ $FETCH == auto ]] || die "Missing local trace: $path"
    [[ ! -e $path && ! -L $path ]] || die "Empty or invalid local trace: $path"
    echo "[Fetch] $file"
    mkdir -p "$LOCAL_TRACES_DIR"
    rsync "${RSYNC_OPTS[@]}" "$REMOTE_HOST:$remote/$file" "$path.partial"
    [[ -s $path.partial ]] || die "Empty trace: $file"
    mv -- "$path.partial" "$path"
    downloaded+=("$path")
    if [[ $file == *_bench.txt ]]; then
        local marker="$LOCAL_TRACES_DIR/.${file%.txt}.rsync_complete"
        touch "$marker"
        downloaded+=("$marker")
    fi
}

prepare_cluster() {
    local c=$1 db="$DATA_ROOT/leveldb_twitter_cluster${1}_db"
    if [[ ! -f $db/CURRENT || ! -f $db/.twitter_init_complete_with_bench_keys ]]; then
        [[ ! -e $db && ! -L $db ]] || die "Refusing to replace incomplete DB: $db"
        [[ -s $ROOT/My-YCSB/leveldb/config/twitter_cluster${c}_init.yaml && -x $ROOT/My-YCSB/build/init_leveldb ]] ||
            die "Missing init YAML or init_leveldb for cluster $c"
        ensure_trace "$REMOTE_TRACE_DIR" "cluster${c}_init.txt"
        ensure_trace "$REMOTE_TRACE_DIR" "cluster${c}_bench.txt"
        ensure_trace "$REMOTE_COMPLETE_TRACE_DIR" "cluster${c}_init_complete.txt"
        local full="$LOCAL_TRACES_DIR/cluster${c}_init_complete.txt"
        if [[ $LOCAL_TRACES_DIR/cluster${c}_init.txt -nt $full || $LOCAL_TRACES_DIR/cluster${c}_bench.txt -nt $full ]]; then
            die "Stale complete init trace: $full"
        fi
    else
        ensure_trace "$REMOTE_TRACE_DIR" "cluster${c}_bench.txt"
    fi
}

# verify checks build ID against archived symbols, budget=1 and MGLRU=0.
# Record and restore the caller's mode, including after an interrupted arm.
restore_modes() {
    local status=$?
    trap - EXIT
    "${L1[@]}" shortfall --set "$old_mode" >/dev/null || status=1
    if [[ $KERNEL == l1s1 ]]; then
        "${L1[@]}" backend --set "$old_backend" >/dev/null || status=1
    fi
    exit "$status"
}

verify_arm() {
    local state=$1
    "${L1[@]}" verify > "$state"
    python3 -B - "$RESULTS_DIR/kernel.initial.json" "$state" "$2" "$3" <<'PY'
import json, sys
initial, actual = (json.load(open(p)) for p in sys.argv[1:3])
if initial['variant'] == 'L1S1':
    initial['backend'] = int(sys.argv[3])
initial['shortfall_mode'] = int(sys.argv[4])
if actual != initial:
    sys.exit('Kernel identity or mode changed: ' + sys.argv[2])
PY
}

if [[ $DRY_RUN == false ]]; then
    [[ $EUID == 0 ]] || die "Run as root"
    [[ ! -e $RESULTS_DIR && ! -L $RESULTS_DIR ]] || die "Choose a new results_dir: $RESULTS_DIR"
    exec {lock}>>"${BLOCKS_MGLRU_LOCK:-/run/cache_ext_blocks_mglru.lock}"
    flock -n "$lock" || die "Another comparison or build is running"
    initial=$("${L1[@]}" verify)
    original=$(python3 -B -c '
import json, sys
d = json.load(sys.stdin)
if d["variant"] != sys.argv[1].upper() or d["debug"]: sys.exit("Requires the matching performance kernel")
nf = d["variant"] == "L1S1NF"
if nf and ("backend" in d or d["shortfall_mode"] not in (1, 2)): sys.exit("Invalid L1s1nf state")
print(1 if nf else d["backend"], d["shortfall_mode"])' "$KERNEL" <<< "$initial")
    read -r old_backend old_mode <<< "$original"
    [[ -x "$ROOT/My-YCSB/build/run_leveldb" ]] || die "Build My-YCSB first"
    if [[ $TEST_MEMORY == true ]]; then
        [[ $("$ROOT/My-YCSB/build/run_leveldb" --diagnostics-version) == benchmark-snapshots-v1 ]] ||
            die "Rebuild My-YCSB with snapshot support"
    fi
    mkdir -p -- "$(dirname "$RESULTS_DIR")"
    mkdir -- "$RESULTS_DIR"
    printf '%s\n' "$initial" > "$RESULTS_DIR/kernel.initial.json"
    if [[ -n $verified ]]; then cp "$BUILD/manifest.json" "$RESULTS_DIR/policy-manifest.json"; fi
    sha256sum "$ROOT/My-YCSB/build/run_leveldb" "$WSS_CSV" "$SCRIPT_DIR/a_total_single_policy_compare.sh" \
        "$SCRIPT_DIR/a_single_policy_compare.sh" "$ROOT/eval/leveldb_io_monitor.sh" "$ROOT/bench/a_bench_twitter_trace.py" \
        "$ROOT/bench/twitter_host.py" "$ROOT/blocks/host_snapshots.py" "$ROOT/scripts/leveldb_io_windows.py" \
        "$ROOT/scripts/analyze_c1_baseline_ab.py" "$ROOT/scripts/analyze_c1_shadow_ab.py" \
        "$ROOT/scripts/analyze_twitter_l1_ab.py" > "$RESULTS_DIR/inputs.sha256"
    printf 'cluster\tcycle\trepeat\tdirection\tposition\tarm\tbackend\tshortfall_mode\tsize\tperf_mode\tloader_sha256\tworkers\truntime_seconds\n%s\n' \
        "$plan" > "$RESULTS_DIR/plan.tsv"
    trap restore_modes EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
fi

run_arm() {
    local c=$1 iteration=$2 arm=$3 cycle=$4 direction=$5 position=$6
    local be=${backend[$arm]} sf=${mode[$arm]} policy_name=${policy[$arm]} sha=-
    local run_dir="$RESULTS_DIR/cluster$c/$arm/repeat$iteration/$mode_label"
    local cmd=("$SCRIPT_DIR/a_single_policy_compare.sh" "$c" "$policy_name" "${sizes[$c]}"
        "$TRACE_NR_OP_MODE" "cpu=$CPU" "workers=$WORKERS" "perf_mode=$PERF_RUN_MODE" "test_memory=$TEST_MEMORY"
        "memory_interval=$MEMORY_INTERVAL" "memory_poll=$MEMORY_POLL" "host_snapshots=$HOST_SNAPSHOTS"
        "cache_ext_cgroup=$CACHE_EXT_CGROUP" "baseline_cgroup=$BASELINE_CGROUP"
        "runtime=$RUNTIME" "warmup=$WARMUP" "results_dir=$run_dir")
    if [[ $arm != base ]]; then
        sha=${digest[${variant[$arm]}]}
        cmd+=("skip_baseline=true" "policy_loader=${loader[$arm]}")
    fi
    echo "[Arm] cluster=$c cycle=$cycle repeat=$iteration direction=$direction position=$position arm=$arm backend=$be shortfall_mode=$sf size=${sizes[$c]} cpu=$CPU workers=$WORKERS runtime=$RUNTIME warmup=$WARMUP"
    [[ $DRY_RUN == false ]] || return 0
    mkdir -p -- "$run_dir"
    if [[ $arm != base ]]; then
        printf '%s  %s\n' "$sha" "${loader[$arm]}" > "$run_dir/loader.sha256"
        sha256sum -c "$run_dir/loader.sha256"
    fi
    {
        if [[ $KERNEL == l1s1 ]]; then printf '%q ' "${L1[@]}" backend --set "$be"; echo; fi
        printf '%q ' "${L1[@]}" shortfall --set "$sf"; echo
        printf '%q ' "${cmd[@]}"; echo
    } > "$run_dir/command.sh"
    if [[ $KERNEL == l1s1 ]]; then "${L1[@]}" backend --set "$be" >/dev/null; fi
    "${L1[@]}" shortfall --set "$sf" >/dev/null
    verify_arm "$run_dir/kernel.before.json" "$be" "$sf"
    "${cmd[@]}" 2>&1 | tee "$run_dir/console.log"
    verify_arm "$run_dir/kernel.after.json" "$be" "$sf"
    if [[ $arm != base ]]; then sha256sum -c "$run_dir/loader.sha256"; fi

    local prefix="$run_dir/twitter_spc_${policy_name}_cluster${c}_${sizes[$c]}"
    python3 -B - "${prefix}_${PERF_RUN_MODE}.json" "$arm" "$sha" "$iteration" "${loader[$arm]:-}" "$cycle" "$direction" "$position" <<'PY'
import json, sys
from pathlib import Path
p = Path(sys.argv[1])
arm, sha, repeat, loader, cycle, direction, position = sys.argv[2:]
runs = json.loads(p.read_text())
if len(runs) != 1 or runs[0]['config'].get('policy_loader', '') != Path(loader).name:
    sys.exit('Expected exactly one matching stage: ' + str(p))
state = json.loads((p.parent/'kernel.before.json').read_text())
runs[0]['config'].update(arm=arm, repetition=int(repeat), loader_path=loader or None,
                         cycle=int(cycle), direction=direction, position=int(position),
                         loader_sha256=None if arm == 'base' else sha,
                         backend=state.get('backend', 1),
                         **{k: state[k] for k in ('shortfall_mode','build_id','boot_id',
                                                  'kernel_release','mglru','budget_mode')})
p.write_text(json.dumps(runs, indent=4) + '\n')
PY
    cp -- "${prefix}_${PERF_RUN_MODE}.json" "$prefix.json"
}

previous=
while IFS=$'\t' read -r cluster cycle iteration direction position arm rest; do
    if [[ $cluster != "$previous" ]]; then
        if [[ $DRY_RUN == false ]]; then
            if (( ${#downloaded[@]} )); then rm -f -- "${downloaded[@]}"; downloaded=(); fi
            prepare_cluster "$cluster" </dev/null
        else
            echo "[Preview] cluster=$cluster fetch=$FETCH trace=$LOCAL_TRACES_DIR/cluster${cluster}_bench.txt"
        fi
        previous=$cluster
    fi
    run_arm "$cluster" "$iteration" "$arm" "$cycle" "$direction" "$position" </dev/null
done <<< "$plan"
if [[ $DRY_RUN == true ]]; then
    echo "Preview only. Add --execute to run."
else
    python3 -B "$ROOT/scripts/analyze_twitter_l1_ab.py" "$RESULTS_DIR"
    echo "Completed: $RESULTS_DIR"
fi
