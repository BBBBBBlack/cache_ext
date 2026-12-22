#!/usr/bin/env bash
# C1 audit run on the -c1 kernel. S3FIFO runs with the kernel FIFO ghost deciding, exactly as
# in F1, while the native-shadow rule is evaluated on the same adds and only counted. The
# distance histograms it prints calibrate ghost_window for the C1 shadow build.
# Same replay settings as scripts/run_msr_filled_f1.sh, policy arm only, one run per trace.
# Dry-run unless --execute. No reboot, no kernel or source changes, no baseline arm.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
# memcg-limit traces where the F1 S3FIFO ghost mattered, plus prn_1 (global-reclaim regime,
# the only clear S3FIFO win), to measure how many FIFO-ghost hits have a usable shadow.
TRACES=hm_0,usr_0,prxy_0,web_0,proj_0,src2_1,prn_1
BUILD=results/analysis/native_shadow_ghost_c1/policies_r2_w4000000
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --policy-build) BUILD=${2:?missing build directory}; shift 2 ;;
        -h|--help)
            echo 'Usage: bash scripts/run_c1_shadow_audit.sh [--run-id ID] [--traces NAME,...] [--policy-build DIR] [--execute]'
            echo "Default traces: $TRACES"
            echo 'Without --execute: dry-run only (prints the per-trace commands).'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid run id' >&2; exit 2; }
OUT="$ROOT/results/blocks/c1_shadow_audit_$RUN_ID"
WORK="/root/data/blocks_backing_filled/c1_audit_$RUN_ID"
[[ ! -e $OUT && ! -L $OUT && ! -e $WORK && ! -L $WORK ]] || {
    echo 'Run output/work directory already exists; choose a new run id.' >&2; exit 2;
}
LOADER="$ROOT/$BUILD/audit/policies/cache_ext_s3fifo.out"
# The audit loader must be the one recorded by native_shadow_c1.py build-policies.
python3 -B - "$ROOT/$BUILD/manifest.json" "$LOADER" <<'EOF'
import hashlib, json, sys
m = json.load(open(sys.argv[1]))
v = m['variants']['audit']
if 'S3FIFO_SHADOW_AUDIT=1' not in v['make_args']:
    sys.exit('manifest audit variant is not an audit build')
for name, want in v['artifacts'].items():
    path = sys.argv[2].rsplit('/', 1)[0]+'/'+name
    if hashlib.sha256(open(path, 'rb').read()).hexdigest() != want:
        sys.exit('audit artifact differs from manifest: '+path)
EOF
TRACE_LIST=$(python3 -B eval/blocks/blocks_config.py list msr --data-dir /root/data/msr \
    --traces "$TRACES" --pct 50 --max-bytes 0)
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE
DRY_RUN=true
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    mkdir -p -- "$OUT" "$WORK"
    python3 -B scripts/native_shadow_c1.py verify --configure > "$OUT/kernel.before.json"
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf 'trace\texit_status\taudit_lines\n' > "$OUT/status.tsv"
    sha256sum "$LOADER" "${LOADER%.out}.bpf.o" "$ROOT/$BUILD/manifest.json" \
        bench/a_bench_blocks.py blocks/native_replay.cpp blocks/native_replay.py \
        eval/blocks/a_single_policy_compare.sh scripts/run_c1_shadow_audit.sh \
        scripts/analyze_c1_shadow_audit.py scripts/native_shadow_c1.py \
        results/analysis/native_shadow_ghost_c1/record.json > "$OUT/inputs.sha256"
    DRY_RUN=false
fi
FAILED=0
for trace in "${TRACE_NAMES[@]}"; do
    echo "[Trace] $trace; results=$OUT/$trace"
    cmd=(bash eval/blocks/a_single_policy_compare.sh msr "$trace" s3fifo
        data_dir=/root/data/msr wss_csv=/root/data/msr/msr_wss.csv
        cgroup_pct=50 max_cgroup_bytes=0 "results_dir=$OUT/$trace"
        "backing=$WORK/msr/$trace/backing.img" backing_seed_mode=refill
        test_memory=true memory_interval=1 max_events=0 test_perf=false perf_mode=none
        skip_baseline=true "policy_loader=$LOADER" "dry_run=$DRY_RUN"
        cpu=1 workers=1 replay_backend=native feeder_source=binary
        replay_dispatch=async-single replay_batch_size=64 host_snapshots=true
        cache_cleanup=backing mglru=off swap_max=0 prepare=true allocate=false fill_backing=true)
    if [[ $EXECUTE != true ]]; then
        "${cmd[@]}"
        continue
    fi
    # Same boot, same C1 kernel, MGLRU still off, before every trace.
    python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace.kernel.before.json"
    cmp -s "$OUT/kernel.before.json" "$OUT/$trace.kernel.before.json" || {
        echo 'Kernel/boot changed during the audit run' >&2; exit 1;
    }
    status=0
    "${cmd[@]}" 2>&1 | tee "$OUT/$trace.console.log" || status=$?
    # Policy log must show the audit build and its final counters (written at detach).
    audit=0
    for log in "$OUT/$trace"/direct_s3fifo/*/policy.log; do
        [[ -f $log ]] || continue
        if grep -q 'ghost_backend=kernel_fifo capacity=4000000 (effective records) shadow_audit=1' "$log" &&
           grep -q '^\[S3FIFO shadow_audit\] phase=final' "$log" &&
           grep -q '^\[S3FIFO shadow_hist\] phase=final fifo=miss' "$log"; then
            audit=1
        fi
    done
    printf '%s\t%s\t%s\n' "$trace" "$status" "$audit" >> "$OUT/status.tsv"
    # WORK was required to be absent at entry; only this run's working backing is removed.
    rm -f -- "$WORK/msr/$trace/backing.img"
    echo "[Trace done] $trace status=$status audit=$audit; working backing removed"
    [[ $status != 130 && $status != 143 ]] || exit "$status"
    python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace.kernel.after.json"
    if (( status != 0 || audit != 1 )); then FAILED=$((FAILED + 1)); fi
done
if [[ $EXECUTE == true ]]; then
    python3 -B scripts/analyze_c1_shadow_audit.py "$OUT" --output "$OUT/audit_summary.json" || FAILED=$((FAILED + 1))
fi
echo "[Done] results=$OUT; failed traces=$FAILED"
(( FAILED == 0 ))
