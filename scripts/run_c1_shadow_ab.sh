#!/usr/bin/env bash
# C1 same-boot A/B on the -c1 kernel: S3FIFO with F1's kernel FIFO ghost (arm "fifo") vs
# S3FIFO with native shadows as the ghost (arm "shadow"). Both loaders come from one
# native_shadow_c1.py build-policies directory, so they differ only in the ghost backend.
# Per trace the arms run ABBA, then BAAB for the next cycle (balanced positions).
# Same replay settings as scripts/run_msr_filled_f1.sh, policy arms only (no baseline).
# Kernel decode cost (C1 vs F1 kernel) is NOT measured here: both arms run on -c1.
# Dry-run unless --execute. No reboot, no kernel or source changes.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
TRACES=hm_0,usr_0,prxy_0,web_0,proj_0,src2_1,prn_1
CYCLES=2
BUILD=results/analysis/native_shadow_ghost_c1/policies_r2_ab_w4000000
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --cycles) CYCLES=${2:?missing cycle count}; shift 2 ;;
        --policy-build) BUILD=${2:?missing build directory}; shift 2 ;;
        -h|--help)
            echo 'Usage: bash scripts/run_c1_shadow_ab.sh [--run-id ID] [--traces NAME,...] [--cycles 2] [--policy-build DIR] [--execute]'
            echo "Default traces: $TRACES; each cycle is 4 arms (ABBA, then BAAB)."
            echo 'Without --execute: dry-run only (prints the per-arm commands).'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid run id' >&2; exit 2; }
[[ $CYCLES =~ ^[1-9]$ ]] || { echo 'Invalid cycles (1-9)' >&2; exit 2; }
OUT="$ROOT/results/blocks/c1_shadow_ab_$RUN_ID"
WORK="/root/data/blocks_backing_filled/c1_ab_$RUN_ID"
[[ ! -e $OUT && ! -L $OUT && ! -e $WORK && ! -L $WORK ]] || {
    echo 'Run output/work directory already exists; choose a new run id.' >&2; exit 2;
}
declare -A LOADER=([fifo]="$ROOT/$BUILD/fifo/policies/cache_ext_s3fifo.out"
                   [shadow]="$ROOT/$BUILD/shadow/policies/cache_ext_s3fifo.out")
# Both loaders must be the ones recorded by build-policies, with the expected variants.
python3 -B - "$ROOT/$BUILD/manifest.json" <<'EOF'
import hashlib, json, sys
from pathlib import Path
man = Path(sys.argv[1])
m = json.loads(man.read_text())
want = {'fifo': ['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio'],
        'shadow': ['S3FIFO_GHOST_BACKEND=shadow']}
for name, args in want.items():
    v = m['variants'].get(name) or sys.exit('manifest has no variant: '+name)
    if [a for a in v['make_args'] if not a.startswith('S3FIFO_GHOST_WINDOW=')] != args:
        sys.exit(f'unexpected make args for {name}: {v["make_args"]}')
    for f, h in v['artifacts'].items():
        path = man.parent/name/'policies'/f
        if hashlib.sha256(path.read_bytes()).hexdigest() != h:
            sys.exit('artifact differs from manifest: '+str(path))
EOF
TRACE_LIST=$(python3 -B eval/blocks/blocks_config.py list msr --data-dir /root/data/msr \
    --traces "$TRACES" --pct 50 --max-bytes 0)
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
ORDER=()
for ((c = 1; c <= CYCLES; c++)); do
    if (( c % 2 )); then ORDER+=(fifo shadow shadow fifo); else ORDER+=(shadow fifo fifo shadow); fi
done
unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE
DRY_RUN=true
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    mkdir -p -- "$OUT" "$WORK"
    python3 -B scripts/native_shadow_c1.py verify --configure > "$OUT/kernel.before.json"
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf '%s\n' "${ORDER[@]}" > "$OUT/arm_order.txt"
    printf 'trace\tarm\tname\texit_status\n' > "$OUT/status.tsv"
    sha256sum "${LOADER[fifo]}" "${LOADER[fifo]%.out}.bpf.o" "${LOADER[shadow]}" \
        "${LOADER[shadow]%.out}.bpf.o" "$ROOT/$BUILD/manifest.json" \
        bench/a_bench_blocks.py blocks/native_replay.cpp blocks/native_replay.py \
        eval/blocks/a_single_policy_compare.sh scripts/run_c1_shadow_ab.sh \
        scripts/analyze_c1_shadow_ab.py scripts/native_shadow_c1.py \
        results/analysis/native_shadow_ghost_c1/record.json > "$OUT/inputs.sha256"
    DRY_RUN=false
fi
FAILED=0
for trace in "${TRACE_NAMES[@]}"; do
    i=0
    for arm in "${ORDER[@]}"; do
        i=$((i + 1))
        name=$(printf '%02d_%s' "$i" "$arm")
        echo "[Arm] $trace/$name; results=$OUT/$trace/$name"
        cmd=(bash eval/blocks/a_single_policy_compare.sh msr "$trace" s3fifo
            data_dir=/root/data/msr wss_csv=/root/data/msr/msr_wss.csv
            cgroup_pct=50 max_cgroup_bytes=0 "results_dir=$OUT/$trace/$name"
            "backing=$WORK/msr/$trace/backing.img" backing_seed_mode=refill
            test_memory=true memory_interval=1 max_events=0 test_perf=false perf_mode=none
            skip_baseline=true "policy_loader=${LOADER[$arm]}" "dry_run=$DRY_RUN"
            cpu=1 workers=1 replay_backend=native feeder_source=binary
            replay_dispatch=async-single replay_batch_size=64 host_snapshots=true
            cache_cleanup=backing mglru=off swap_max=0 prepare=true allocate=false fill_backing=true)
        if [[ $EXECUTE != true ]]; then
            "${cmd[@]}"
            continue
        fi
        # Same boot, same C1 kernel, MGLRU still off, before every arm.
        mkdir -p -- "$OUT/$trace"
        python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace/$name.kernel.before.json"
        cmp -s "$OUT/kernel.before.json" "$OUT/$trace/$name.kernel.before.json" || {
            echo 'Kernel/boot changed during the A/B run' >&2; exit 1;
        }
        status=0
        "${cmd[@]}" > "$OUT/$trace/$name.console.log" 2>&1 || status=$?
        tail -n 2 "$OUT/$trace/$name.console.log"
        printf '%s\t%s\t%s\t%s\n' "$trace" "$arm" "$name" "$status" >> "$OUT/status.tsv"
        [[ $status != 130 && $status != 143 ]] || { rm -f -- "$WORK/msr/$trace/backing.img"; exit "$status"; }
        if (( status != 0 )); then FAILED=$((FAILED + 1)); fi
    done
    # WORK was required to be absent at entry; only this run's working backing is removed.
    # Refill mode rewrites it before every arm, so one file serves all arms of a trace.
    rm -f -- "$WORK/msr/$trace/backing.img"
    [[ $EXECUTE != true ]] || python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace/kernel.after.json"
    echo "[Trace done] $trace; working backing removed"
done
if [[ $EXECUTE == true ]]; then
    python3 -B scripts/analyze_c1_shadow_ab.py "$OUT" --output "$OUT/ab_summary.json" || FAILED=$((FAILED + 1))
fi
echo "[Done] results=$OUT; failures=$FAILED"
(( FAILED == 0 ))
