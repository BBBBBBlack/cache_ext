#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=/root/cache_ext
EXP=${EXP:-$ROOT/results/analysis/budget_mode_20261107T112718Z}
STAGE=paired
if [[ ${1:-} == --integration ]]; then
    STAGE=integration
    shift
fi
RUN_ID=${1:-$(date -u +%Y%m%dT%H%M%SZ)}
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]]
cd "$ROOT"
source "$EXP/meta/environment.sh"
source "$EXP/run_lib.sh"

# Do not perturb another performance run, including Twitter on the same device.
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

bash scripts/build_replay_io_diag.sh
export BLOCKS_REPLAY_MONITOR_WRAPPER="$ROOT/scripts/replay_io_monitor.py"
export BLOCKS_REPLAY_PERF_MODE=record
export BLOCKS_REPLAY_PERF_FREQUENCY=49
export BLOCKS_DIAG_MAJOR=253
export BLOCKS_DIAG_MINOR=1

run_diag_abba() {
    local trace=$1
    local label="io_diag_$RUN_ID/${trace}_s3fifo"
    begin_blocks_seed_block "$label" msr "$trace" restore false
    # No baseline: these four arms isolate the instrumented mode-0/mode-1 comparison.
    run_blocks_arm "$label/m0a" msr "$trace" s3fifo 0 restore false false
    run_blocks_arm "$label/m1a" msr "$trace" s3fifo 1 restore false false
    run_blocks_arm "$label/m1b" msr "$trace" s3fifo 1 restore false false
    run_blocks_arm "$label/m0b" msr "$trace" s3fifo 0 restore false false
    end_blocks_seed_block
}

if [[ $STAGE == integration ]]; then
    label="io_diag_integration_$RUN_ID/prxy_0_s3fifo"
    begin_blocks_seed_block "$label" msr prxy_0 restore false
    run_blocks_arm "$label/m0" msr prxy_0 s3fifo 0 restore false false
    end_blocks_seed_block
    python3 scripts/analyze_replay_io_diag.py --arms m0 \
        --blocks-root "$EXP/arms/blocks/io_diag_integration_$RUN_ID" \
        --output "$EXP/analysis/io_diag_integration_$RUN_ID"
    printf 'Integration complete; inspect before paired runs: %s\n' \
        "$EXP/analysis/io_diag_integration_$RUN_ID"
    exit 0
fi

run_diag_abba prxy_0
run_diag_abba stg_1
python3 scripts/analyze_replay_io_diag.py \
    --blocks-root "$EXP/arms/blocks/io_diag_$RUN_ID" \
    --output "$EXP/analysis/io_diag_$RUN_ID"
printf 'Diagnostic complete: %s\n' "$EXP/analysis/io_diag_$RUN_ID"
