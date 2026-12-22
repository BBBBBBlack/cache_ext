#!/usr/bin/env bash
# C1 kernel decode cost, across boots. The same S3FIFO loader (kernel FIFO ghost, 1-argument
# folio_added; the "fifo" arm of the C1 A/B) runs on F1 and on -c1. On -c1 the kernel decodes
# the replaced shadow (workingset_shadow_info) before every folio_added call; on F1 it does not.
# For this loader nothing else differs, so -c1 minus F1 is the decode cost plus boot-to-boot drift.
#
# One invocation = one boot ("session"). Run each session on a fresh boot, in the order
# c1, f1, f1, c1 (sessions 1-4), with the same --experiment id, then:
#   python3 -B scripts/analyze_c1_decode_cost.py results/blocks/c1_decode_<experiment>
# --profile (c1 only): after the timed arms, one extra arm under perf record, so that the share of
# cycles in workingset_shadow_info gives the decode cost directly, without boot-to-boot drift.
# Same replay settings as scripts/run_c1_shadow_ab.sh. Dry-run unless --execute. Never reboots.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
KERNEL=
EXPERIMENT=
SESSION=
TRACES=src2_1,web_0,hm_0
REPETITIONS=4
PROFILE=false
PROFILE_TRACE=src2_1
PERF_FREQUENCY=1999
BUILD=results/analysis/native_shadow_ghost_c1/policies_r2_ab_w4000000
usage() {
    echo 'Usage: bash scripts/run_c1_decode_cost.sh --kernel f1|c1 --experiment ID --session N'
    echo '           [--traces NAME,...] [--repetitions 4] [--profile [--profile-trace src2_1]'
    echo '           [--perf-frequency 1999]] [--policy-build DIR] [--execute]'
    echo "Defaults: traces $TRACES, $REPETITIONS repetitions per trace, loader $BUILD/fifo."
    echo 'Sessions: one per fresh boot, numbered 1-9; recommended order c1, f1, f1, c1.'
    echo 'Without --execute: dry-run only (checks the running kernel, prints the per-arm commands).'
}
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --kernel) KERNEL=${2:?missing kernel}; shift 2 ;;
        --experiment) EXPERIMENT=${2:?missing experiment id}; shift 2 ;;
        --session) SESSION=${2:?missing session number}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --repetitions) REPETITIONS=${2:?missing repetition count}; shift 2 ;;
        --profile) PROFILE=true; shift ;;
        --profile-trace) PROFILE_TRACE=${2:?missing trace}; shift 2 ;;
        --perf-frequency) PERF_FREQUENCY=${2:?missing frequency}; shift 2 ;;
        --policy-build) BUILD=${2:?missing build directory}; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $KERNEL == f1 || $KERNEL == c1 ]] || { usage >&2; echo '--kernel must be f1 or c1' >&2; exit 2; }
[[ $EXPERIMENT =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid or missing --experiment' >&2; exit 2; }
[[ $SESSION =~ ^[1-9]$ ]] || { echo 'Invalid or missing --session (1-9)' >&2; exit 2; }
[[ $REPETITIONS =~ ^[1-9]$ ]] || { echo 'Invalid repetitions (1-9)' >&2; exit 2; }
[[ $PERF_FREQUENCY =~ ^[1-9][0-9]{0,4}$ ]] || { echo 'Invalid perf frequency' >&2; exit 2; }
[[ $PROFILE == false || $KERNEL == c1 ]] || {
    echo '--profile needs -c1: workingset_shadow_info does not exist on F1' >&2; exit 2;
}
BASE="$ROOT/results/blocks/c1_decode_$EXPERIMENT"
OUT="$BASE/s${SESSION}_$KERNEL"
WORK="/root/data/blocks_backing_filled/c1_decode_${EXPERIMENT}_s$SESSION"
# A session number is used once per experiment, whatever the kernel.
if compgen -G "$BASE/s${SESSION}_*" > /dev/null || [[ -e $WORK || -L $WORK ]]; then
    echo "Session $SESSION of experiment $EXPERIMENT already exists; use the next session number." >&2
    exit 2
fi
LOADER="$ROOT/$BUILD/fifo/policies/cache_ext_s3fifo.out"
# The loader must be the one recorded by build-policies, and the fifo variant.
python3 -B - "$ROOT/$BUILD/manifest.json" <<'EOF'
import hashlib, json, sys
from pathlib import Path
man = Path(sys.argv[1])
v = json.loads(man.read_text())['variants'].get('fifo') or sys.exit('manifest has no fifo variant')
if [a for a in v['make_args'] if not a.startswith('S3FIFO_GHOST_WINDOW=')] != \
        ['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio']:
    sys.exit(f'unexpected make args for fifo: {v["make_args"]}')
for f, h in v['artifacts'].items():
    path = man.parent/'fifo'/'policies'/f
    if hashlib.sha256(path.read_bytes()).hexdigest() != h:
        sys.exit('artifact differs from manifest: '+str(path))
EOF
if [[ $KERNEL == c1 ]]; then
    VERIFY=(python3 -B scripts/native_shadow_c1.py verify)
else
    VERIFY=(python3 -B scripts/reclaim_f1_ab.py verify --variant B)
fi
list_traces() {
    python3 -B eval/blocks/blocks_config.py list msr --data-dir /root/data/msr \
        --traces "$1" --pct 50 --max-bytes 0
}
TRACE_LIST=$(list_traces "$TRACES")
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE
DRY_RUN=true
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    if [[ $PROFILE == true ]]; then
        [[ $(list_traces "$PROFILE_TRACE") == "$PROFILE_TRACE" ]] || { echo 'Invalid profile trace' >&2; exit 2; }
        command -v perf > /dev/null || { echo 'perf not found' >&2; exit 2; }
    fi
    # Kernel check first, so a wrong boot leaves no session directory behind.
    BEFORE=$("${VERIFY[@]}" --configure)
    mkdir -p -- "$OUT" "$WORK"
    printf '%s\n' "$BEFORE" > "$OUT/kernel.before.json"
    python3 -B - "$OUT/session.json" "$KERNEL" "$SESSION" "$REPETITIONS" "$PROFILE" \
        "$PROFILE_TRACE" "$PERF_FREQUENCY" <<'EOF'
import json, sys, time
from pathlib import Path
out, kernel, session, reps, profile, ptrace, freq = sys.argv[1:]
Path(out).write_text(json.dumps(dict(
    kernel=kernel, session=int(session), repetitions=int(reps),
    profile=dict(trace=ptrace, perf_frequency=int(freq)) if profile == 'true' else None,
    started_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    uptime_s=float(Path('/proc/uptime').read_text().split()[0])), indent=2)+'\n')
EOF
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf 'trace\tname\texit_status\n' > "$OUT/status.tsv"
    # Must be identical in every session; the analysis compares this file across sessions.
    sha256sum "$LOADER" "${LOADER%.out}.bpf.o" "$ROOT/$BUILD/manifest.json" \
        bench/a_bench_blocks.py bench/perf_monitor.py blocks/native_replay.cpp blocks/native_replay.py \
        eval/blocks/a_single_policy_compare.sh scripts/run_c1_decode_cost.sh > "$OUT/inputs.sha256"
    DRY_RUN=false
else
    if "${VERIFY[@]}" > /dev/null 2>&1; then
        echo "[Kernel] the running kernel is the archived $KERNEL build"
    else
        echo "[Kernel] the running kernel is NOT the archived $KERNEL build (or MGLRU/budget mode differ); --execute would stop"
    fi
fi
arm_command() {   # results_dir trace [extra args]
    local dir=$1 trace=$2; shift 2
    cmd=(bash eval/blocks/a_single_policy_compare.sh msr "$trace" s3fifo
        data_dir=/root/data/msr wss_csv=/root/data/msr/msr_wss.csv
        cgroup_pct=50 max_cgroup_bytes=0 "results_dir=$dir"
        "backing=$WORK/msr/$trace/backing.img" backing_seed_mode=refill
        test_memory=true memory_interval=1 max_events=0 test_perf=false
        skip_baseline=true "policy_loader=$LOADER" "dry_run=$DRY_RUN"
        cpu=1 workers=1 replay_backend=native feeder_source=binary
        replay_dispatch=async-single replay_batch_size=64 host_snapshots=true
        cache_cleanup=backing mglru=off swap_max=0 prepare=true allocate=false fill_backing=true "$@")
}
# Runs one arm after checking the kernel and boot; sets status.
run_arm() {   # trace name results_dir log
    local trace=$1 name=$2 dir=$3 log=$4
    echo "[Arm] $trace/$name; results=$dir"
    if [[ $EXECUTE != true ]]; then
        "${cmd[@]}"
        status=0
        return
    fi
    mkdir -p -- "$(dirname -- "$log")"
    "${VERIFY[@]}" > "$log.kernel.before.json"
    cmp -s "$OUT/kernel.before.json" "$log.kernel.before.json" || {
        echo 'Kernel/boot changed during the session' >&2; exit 1;
    }
    status=0
    "${cmd[@]}" > "$log" 2>&1 || status=$?
    tail -n 2 "$log"
    printf '%s\t%s\t%s\n' "$trace" "$name" "$status" >> "$OUT/status.tsv"
    [[ $status != 130 && $status != 143 ]] || { rm -f -- "$WORK/msr/$trace/backing.img"; exit "$status"; }
}
FAILED=0
for trace in "${TRACE_NAMES[@]}"; do
    for ((i = 1; i <= REPETITIONS; i++)); do
        name=$(printf '%02d_fifo' "$i")
        arm_command "$OUT/$trace/$name" "$trace" perf_mode=none
        run_arm "$trace" "$name" "$OUT/$trace/$name" "$OUT/$trace/$name.console.log"
        if (( status != 0 )); then FAILED=$((FAILED + 1)); fi
    done
    # WORK was required to be absent at entry; only this session's working backing is removed.
    rm -f -- "$WORK/msr/$trace/backing.img"
    [[ $EXECUTE != true ]] || "${VERIFY[@]}" > "$OUT/$trace/kernel.after.json"
    echo "[Trace done] $trace; working backing removed"
done
if [[ $PROFILE == true ]]; then
    # Profiled arm: after the timed arms, so perf cannot disturb them. Its rates are not used.
    trace=$PROFILE_TRACE
    arm_command "$OUT/profile/$trace" "$trace" perf_mode=record perf_event=cycles \
        "perf_frequency=$PERF_FREQUENCY" perf_binary=perf
    run_arm "$trace" profile "$OUT/profile/$trace" "$OUT/profile/$trace.console.log"
    rm -f -- "$WORK/msr/$trace/backing.img"
    report=(perf report -i "$OUT/profile/$trace/direct_s3fifo/<artifact>/perf.data" -k "<archived vmlinux>"
            --stdio --children --sort symbol -g none --percent-limit 0)
    if [[ $EXECUTE != true ]]; then
        echo "[Profile report] ${report[*]}"
    elif (( status != 0 )); then
        FAILED=$((FAILED + 1))
    else
        data=$(compgen -G "$OUT/profile/$trace/direct_s3fifo/*/perf.data")
        symbols=$(python3 -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["symbols"])' \
            "$OUT/kernel.before.json")
        # Symbols from the archived vmlinux whose build ID verify checked, not the build tree.
        perf report -i "$data" -k "$symbols" --stdio --children --sort symbol -g none \
            --percent-limit 0 > "$OUT/profile/$trace.perf_report.txt" \
            2> "$OUT/profile/$trace.perf_report.stderr" || FAILED=$((FAILED + 1))
        grep -E 'workingset_shadow_info|^# (Samples|Event count)' "$OUT/profile/$trace.perf_report.txt" || true
    fi
fi
if [[ $EXECUTE == true ]]; then
    "${VERIFY[@]}" > "$OUT/kernel.after.json"
    cmp -s "$OUT/kernel.before.json" "$OUT/kernel.after.json" || { echo 'Kernel/boot changed' >&2; FAILED=$((FAILED + 1)); }
    python3 -B scripts/analyze_c1_decode_cost.py "$BASE" --output "$BASE/decode_summary.s$SESSION.json" \
        || FAILED=$((FAILED + 1))
fi
echo "[Done] results=$OUT; failures=$FAILED"
(( FAILED == 0 ))
