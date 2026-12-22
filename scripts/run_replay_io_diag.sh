#!/usr/bin/env bash
# Parameterized same-window replay diagnostics. No kernel or policy source is changed.
set -Eeuo pipefail

ROOT=/root/cache_ext
EXP=${EXP:-$ROOT/results/analysis/budget_mode_20261107T112718Z}
STAGE=paired
RUN_ID=
TRACES=mds_1
DATASET=msr
PAIR_TYPE=baseline-s3fifo
POLICY=s3fifo
MODE_A=0
MODE_B=1
SEED_MODE=restore
SEED_PROTOCOL=create-only
FILL_BACKING=false
CPU=2
WORKERS=2
DISPATCH=async
BATCH_SIZE=32
OUTSTANDING=64
DIAG_MAJOR=253
DIAG_MINOR=1
DRY_RUN=false

usage() {
    cat <<'EOF'
Usage: scripts/run_replay_io_diag.sh [OPTIONS] [RUN_ID]

Defaults implement one mds_1 w2c2/async/outstanding=64 baseline-vs-S3FIFO diagnostic.
  --integration                 Run one policy arm only; never use it for throughput comparison
  --traces LIST                 Comma-separated traces (default: mds_1)
  --dataset NAME                msr, fiu or baleen (default: msr)
  --pair-type TYPE              baseline-s3fifo or mode (default: baseline-s3fifo)
  --policy NAME                 fifo, s3fifo or lfu (default: s3fifo)
  --mode-a N --mode-b N         Budget modes for --pair-type mode (defaults: 0 and 1)
  --seed-mode MODE              restore or create (default: restore)
  --seed-protocol NAME          create-only or full-block-hash (default: create-only)
  --fill-backing BOOL           false or true (default: false)
  --cpu N --workers N           Replay CPU and worker counts (default: 2 and 2)
  --dispatch NAME               async, async-single, wave or pull (default: async)
  --batch-size N                Per-worker batch/queue depth (default: 32)
  --outstanding N               Required actual total outstanding (default: 64)
  --diag-major N --diag-minor N Selected logical block device (default: 253:1)
  --run-id ID                   Run identifier; a UTC identifier is generated if omitted
  --dry-run                     Validate and print the plan without creating files or running replay
  -h, --help                    Show this help

Outstanding is workers*batch_size for multi-worker async/wave and explicit async-single.
It remains workers for pull and legacy single-worker replay. async-single requires
workers=1 and uses the same AsyncEngine without changing the legacy default.
EOF
}

while (($#)); do
    case $1 in
        --integration) STAGE=integration; shift ;;
        --paired) STAGE=paired; shift ;;
        --traces) TRACES=$2; shift 2 ;;
        --dataset) DATASET=$2; shift 2 ;;
        --pair-type) PAIR_TYPE=$2; shift 2 ;;
        --policy) POLICY=$2; shift 2 ;;
        --mode-a) MODE_A=$2; shift 2 ;;
        --mode-b) MODE_B=$2; shift 2 ;;
        --seed-mode) SEED_MODE=$2; shift 2 ;;
        --seed-protocol) SEED_PROTOCOL=$2; shift 2 ;;
        --fill-backing) FILL_BACKING=$2; shift 2 ;;
        --cpu) CPU=$2; shift 2 ;;
        --workers) WORKERS=$2; shift 2 ;;
        --dispatch) DISPATCH=$2; shift 2 ;;
        --batch-size) BATCH_SIZE=$2; shift 2 ;;
        --outstanding) OUTSTANDING=$2; shift 2 ;;
        --diag-major) DIAG_MAJOR=$2; shift 2 ;;
        --diag-minor) DIAG_MINOR=$2; shift 2 ;;
        --run-id) RUN_ID=$2; shift 2 ;;
        --dry-run) DRY_RUN=true; shift ;;
        -h|--help) usage; exit 0 ;;
        --*) printf 'Unknown option: %s\n' "$1" >&2; usage >&2; exit 2 ;;
        *) [[ -z $RUN_ID ]] || { printf 'Unexpected extra argument: %s\n' "$1" >&2; exit 2; }; RUN_ID=$1; shift ;;
    esac
done
RUN_ID=${RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]
[[ $STAGE =~ ^(integration|paired)$ ]]
[[ $DATASET =~ ^(msr|fiu|baleen)$ ]]
[[ $PAIR_TYPE =~ ^(baseline-s3fifo|mode)$ ]]
[[ $POLICY =~ ^(fifo|s3fifo|lfu)$ ]]
[[ $MODE_A =~ ^[012]$ && $MODE_B =~ ^[012]$ && $MODE_A != "$MODE_B" ]]
[[ $SEED_MODE =~ ^(create|restore)$ && $SEED_PROTOCOL =~ ^(create-only|full-block-hash)$ ]]
[[ $FILL_BACKING =~ ^(true|false)$ && $CPU =~ ^[1-9][0-9]*$ && $WORKERS =~ ^[1-9][0-9]*$ ]]
[[ $DISPATCH =~ ^(async|async-single|wave|pull)$ ]]
[[ $DISPATCH != async-single || $WORKERS -eq 1 ]] || { echo 'async-single requires --workers 1' >&2; exit 2; }
[[ $BATCH_SIZE =~ ^[1-9][0-9]*$ && $BATCH_SIZE -le 256 ]]
[[ $OUTSTANDING =~ ^[1-9][0-9]*$ && $DIAG_MAJOR =~ ^[0-9]+$ && $DIAG_MINOR =~ ^[0-9]+$ ]]
[[ $DRY_RUN =~ ^(true|false)$ ]]
RUN_LIB=$EXP/run_lib_seed_create_only.sh
[[ $SEED_PROTOCOL == create-only ]] || RUN_LIB=$EXP/run_lib.sh
if { (( WORKERS == 1 )) && [[ $DISPATCH != async-single ]]; } || [[ $DISPATCH == pull ]]; then
    EXPECTED_OUTSTANDING=$WORKERS
else
    EXPECTED_OUTSTANDING=$((WORKERS * BATCH_SIZE))
fi
if (( OUTSTANDING != EXPECTED_OUTSTANDING )); then
    printf 'Unsupported outstanding: requested=%s actual=%s (workers=%s dispatch=%s batch=%s).\n' \
        "$OUTSTANDING" "$EXPECTED_OUTSTANDING" "$WORKERS" "$DISPATCH" "$BATCH_SIZE" >&2
    printf 'Set --batch-size consistently, or choose a supported workers/outstanding combination.\n' >&2
    exit 2
fi
[[ $PAIR_TYPE != baseline-s3fifo || $POLICY == s3fifo ]] || {
    echo '--pair-type baseline-s3fifo requires --policy s3fifo' >&2; exit 2;
}
[[ $PAIR_TYPE != baseline-s3fifo || $MODE_A == 0 ]] || {
    echo 'baseline-s3fifo currently requires --mode-a 0' >&2; exit 2;
}

IFS=, read -r -a TRACE_LIST <<< "$TRACES"
((${#TRACE_LIST[@]})) || { echo 'empty trace list' >&2; exit 2; }
declare -A SEEN_TRACES=()
for trace in "${TRACE_LIST[@]}"; do
    [[ $trace =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ && $trace != *..* ]]
    [[ -z ${SEEN_TRACES[$trace]+x} ]] || { echo "duplicate trace: $trace" >&2; exit 2; }
    SEEN_TRACES[$trace]=1
done

if [[ $STAGE == integration ]]; then
    RUN_LABEL=io_diag_integration_$RUN_ID
else
    RUN_LABEL=io_diag_${PAIR_TYPE}_$RUN_ID
fi
MANIFEST=$EXP/meta/$RUN_LABEL.env

plan_arm() {
    local label=$1 mode=$2 with_baseline=$3 skip_policy=$4 seed_mode=$5
    if [[ $DRY_RUN == true ]]; then
        printf 'BLOCKS_SKIP_POLICY=%s run_blocks_arm %q %q %q %q %s %s %s %s\n' \
            "$skip_policy" "$label" "$DATASET" "$trace" "$POLICY" "$mode" "$seed_mode" \
            "$with_baseline" "$FILL_BACKING"
        return
    fi
    BLOCKS_SKIP_POLICY=$skip_policy run_blocks_arm \
        "$label" "$DATASET" "$trace" "$POLICY" "$mode" "$seed_mode" "$with_baseline" "$FILL_BACKING"
}

run_trace() {
    local trace=$1 label arms initial_seed
    label=$RUN_LABEL/${trace}_${POLICY}
    if [[ $DRY_RUN == true ]]; then
        printf 'begin_blocks_seed_block %q %q %q %s %s\n' \
            "$label" "$DATASET" "$trace" "$SEED_MODE" "$FILL_BACKING"
    else
        begin_blocks_seed_block "$label" "$DATASET" "$trace" "$SEED_MODE" "$FILL_BACKING"
    fi
    if [[ $STAGE == integration ]]; then
        if [[ $PAIR_TYPE == baseline-s3fifo ]]; then
            arms=p
            plan_arm "$label/p" 0 false false "$SEED_MODE"
        else
            arms=m$MODE_A
            plan_arm "$label/m$MODE_A" "$MODE_A" false false "$SEED_MODE"
        fi
    elif [[ $PAIR_TYPE == baseline-s3fifo ]]; then
        arms=ba,pa,pb,bb
        plan_arm "$label/ba" 0 true true "$SEED_MODE"
        plan_arm "$label/pa" 0 false false restore
        plan_arm "$label/pb" 0 false false restore
        plan_arm "$label/bb" 0 true true restore
    else
        arms=m${MODE_A}a,m${MODE_B}a,m${MODE_B}b,m${MODE_A}b
        plan_arm "$label/m${MODE_A}a" "$MODE_A" false false "$SEED_MODE"
        plan_arm "$label/m${MODE_B}a" "$MODE_B" false false restore
        plan_arm "$label/m${MODE_B}b" "$MODE_B" false false restore
        plan_arm "$label/m${MODE_A}b" "$MODE_A" false false restore
    fi
    if [[ $DRY_RUN == true ]]; then
        printf 'end_blocks_seed_block\n'
    else
        end_blocks_seed_block
    fi
    ARM_LIST+=("$arms")
}

if [[ $DRY_RUN == true ]]; then
    printf 'DRY_RUN=true\nRUN_LABEL=%s\nDATASET=%s\nTRACES=%s\nPAIR_TYPE=%s\nPOLICY=%s\n' \
        "$RUN_LABEL" "$DATASET" "$TRACES" "$PAIR_TYPE" "$POLICY"
    printf 'CPU=%s\nWORKERS=%s\nDISPATCH=%s\nBATCH_SIZE=%s\nOUTSTANDING=%s\n' \
        "$CPU" "$WORKERS" "$DISPATCH" "$BATCH_SIZE" "$OUTSTANDING"
    printf 'SEED_MODE=%s\nSEED_PROTOCOL=%s\nFILL_BACKING=%s\nDIAG_DEVICE=%s:%s\n' \
        "$SEED_MODE" "$SEED_PROTOCOL" "$FILL_BACKING" "$DIAG_MAJOR" "$DIAG_MINOR"
fi

if [[ $DRY_RUN == true ]]; then
    ARM_LIST=()
    for trace in "${TRACE_LIST[@]}"; do
        run_trace "$trace"
    done
    printf 'analysis arms by trace: %s\n' "${ARM_LIST[*]}"
    exit 0
fi

cd "$ROOT"
source "$EXP/meta/environment.sh"
source "$RUN_LIB"
[[ $(uname -r) == "$EXPECTED_KERNEL" ]]
[[ ! -e $EXP/arms/blocks/$RUN_LABEL && ! -e $EXP/meta/blocks/$RUN_LABEL ]]
[[ ! -e $EXP/meta/seed_blocks/$RUN_LABEL && ! -e $MANIFEST ]]
[[ ! -e $EXP/analysis/$RUN_LABEL ]]

python3 - <<'PY'
import os
from pathlib import Path
needles = ("run_leveldb", "run_twitter", "eval/twitter/", "a_bench_blocks.py",
           "native_replay", "a_single_policy_compare.sh")
active = []
for path in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        pid = int(path.parent.name)
        if pid == os.getpid():
            continue
        command = path.read_bytes().replace(b'\0', b' ').decode(errors='replace')
    except (OSError, ValueError):
        continue
    if any(needle in command for needle in needles):
        active.append((pid, command))
if active:
    for pid, command in active:
        print(f'active benchmark pid={pid}: {command}')
    raise SystemExit('refusing to start replay diagnostics while another benchmark is active')
PY
exec {DIAG_LOCK}> "$EXP/meta/replay_io_diag.lock"
flock -n "$DIAG_LOCK" || { echo '另一个 replay 诊断实例正在运行' >&2; exit 1; }

python3 - "$DIAG_MAJOR" "$DIAG_MINOR" "$EXP/meta/$RUN_LABEL.preflight.json" <<'PY'
import json
from pathlib import Path
import os
import sys
major, minor, output = int(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3])
trace_root = Path('/sys/kernel/tracing')
if not (trace_root / 'available_events').exists():
    trace_root = Path('/sys/kernel/debug/tracing')
events = set((trace_root / 'available_events').read_text().splitlines())
if 'sched:sched_switch' not in events:
    raise SystemExit('required tracepoint unavailable: sched:sched_switch')
kallsyms = Path('/proc/kallsyms').read_text()
kprobes = ['submit_bio', 'bio_endio']
missing = [name for name in kprobes
           if not any(line.split()[2] == name for line in kallsyms.splitlines() if len(line.split()) >= 3)]
if missing:
    raise SystemExit(f'required kprobe symbols unavailable: {missing}')
fentry_fexit = ['__filemap_add_folio', 'native_queued_spin_lock_slowpath',
                'page_cache_sync_ra', 'page_cache_async_ra']
filter_path = trace_root / 'available_filter_functions'
available = set(filter_path.read_text().splitlines())
missing = [name for name in fentry_fexit if name not in available]
if missing:
    raise SystemExit(f'required fentry/fexit functions unavailable: {missing}')
device = Path(f'/sys/dev/block/{major}:{minor}')
if not device.exists():
    raise SystemExit(f'diagnostic block device unavailable: {major}:{minor}')
report = {'sched:sched_switch': True, 'kprobes': kprobes, 'fentry_fexit': fentry_fexit,
          'available_filter_functions': str(filter_path),
          'device': f'{major}:{minor}', 'device_path': str(device.resolve()),
          'perf_event': 'cycles',
          'filemap_cycle_event': 'per-CPU PERF_TYPE_HARDWARE/PERF_COUNT_HW_CPU_CYCLES',
          'status': 'passed'}
output.write_text(json.dumps(report, indent=2) + '\n')
PY

bash scripts/build_replay_io_diag.sh
export BLOCKS_REPLAY_MONITOR_WRAPPER="$ROOT/scripts/replay_io_monitor.py"
export BLOCKS_REPLAY_PERF_MODE=record
export BLOCKS_REPLAY_PERF_FREQUENCY=49
export BLOCKS_DIAG_MAJOR=$DIAG_MAJOR
export BLOCKS_DIAG_MINOR=$DIAG_MINOR
export BLOCKS_CPU=$CPU
export BLOCKS_WORKERS=$WORKERS
export BLOCKS_REPLAY_DISPATCH=$DISPATCH
export BLOCKS_REPLAY_BATCH_SIZE=$BATCH_SIZE
export BLOCKS_MAX_OUTSTANDING=$OUTSTANDING
unset BLOCKS_SKIP_POLICY

{
    printf 'RUN_ID=%s\nRUN_LABEL=%s\nSTARTED_UTC=%s\nKERNEL=%s\nSTAGE=%s\n' \
        "$RUN_ID" "$RUN_LABEL" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$(uname -r)" "$STAGE"
    printf 'DATASET=%s\nTRACES=%s\nPAIR_TYPE=%s\nPOLICY=%s\nMODE_A=%s\nMODE_B=%s\n' \
        "$DATASET" "$TRACES" "$PAIR_TYPE" "$POLICY" "$MODE_A" "$MODE_B"
    printf 'CPU=%s\nWORKERS=%s\nREPLAY_DISPATCH=%s\nREPLAY_BATCH_SIZE=%s\nMAX_OUTSTANDING=%s\n' \
        "$CPU" "$WORKERS" "$DISPATCH" "$BATCH_SIZE" "$OUTSTANDING"
    printf 'SEED_MODE=%s\nSEED_PROTOCOL=%s\nFILL_BACKING=%s\nPERF_MODE=record\nPERF_FREQUENCY=49\nDIAG_DEVICE=%s:%s\n' \
        "$SEED_MODE" "$SEED_PROTOCOL" "$FILL_BACKING" "$DIAG_MAJOR" "$DIAG_MINOR"
} > "$MANIFEST"
sha256sum scripts/run_replay_io_diag.sh scripts/replay_io_monitor.py scripts/analyze_replay_io_diag.py \
    scripts/replay_io_diag.bpf.c scripts/replay_io_diag.c scripts/filemap_spin_output.c \
    scripts/filemap_spin_validate.py scripts/build_replay_io_diag.sh \
    eval/blocks/a_single_policy_compare.sh "$RUN_LIB" policies/cache_ext_${POLICY}.out \
    bench/a_bench_blocks.py blocks/native_replay.cpp blocks/trace_stream.py blocks/host_snapshots.py \
    > "$MANIFEST.inputs.sha256"
git -C linux rev-parse HEAD > "$MANIFEST.linux_head"
git -C linux status --short > "$MANIFEST.linux_status"

ARM_LIST=()
for trace in "${TRACE_LIST[@]}"; do
    run_trace "$trace"
done
python3 scripts/analyze_replay_io_diag.py --arms "${ARM_LIST[0]}" --require-thread-coverage \
    --blocks-root "$EXP/arms/blocks/$RUN_LABEL" --output "$EXP/analysis/$RUN_LABEL"
printf 'COMPLETED_UTC=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$MANIFEST"
printf 'Diagnostic complete: %s\n' "$EXP/analysis/$RUN_LABEL"
