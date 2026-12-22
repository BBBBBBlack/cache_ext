#!/usr/bin/env bash
# MSR performance of l1s1nf against l1s1 mode 1, across boots (scripts/L1_NODE_FREE_PROPOSAL.en.md
# §8 step 4). One A/B run per boot with scripts/run_l1_ab.sh, then scripts/compare_l1s1nf_msr.py.
# Arms per tested pair (--pairs, default fifo,s3fifo), always with base (the boot-drift control):
#   pair     on -l1s1 (reference)    on -l1s1nf (candidate)
#   fifo     fifo_lruvec_cap         fifo_lruvec
#   s3fifo   s3fifo_lruvec_cap       s3fifo_lruvec
# with results/analysis/lruvec_l1s1/policies_r2_w4000000 on -l1s1 and
# results/analysis/lruvec_l1s1nf/policies_w4000000 on -l1s1nf. All of these arms run in shortfall
# mode 1. On -l1s1nf, --ref (repeatable) names the -l1s1 runs to compare with; together they must
# have base and the reference arm of at least one pair. The run keeps the arms of every pair; the
# comparison at its end tests the pairs the references cover and prints the command to compare
# again once the rest have a reference (FIFO in mode 1 never ran on -l1s1). An earlier -l1s1 A/B
# can serve:
# results/blocks/l1_ab_l1s1_ab1 has s3fifo_lruvec_cap and base on all seven MSR traces (6 runs each,
# same -l1s1 build, policy build and harness), but no FIFO in mode 1.
# Traces: all seven MSR traces of the L1 A/Bs by default (src2_1, hm_0, prxy_0, prn_0, proj_3,
# src2_0, web_0). The pass test covers --test-traces (default the proposal's hm_0, web_0, src2_1;
# 'all' for every trace); the other traces are reported as extended, where a difference counts only
# when it is beyond 1% and resolved. --traces narrows the run (about 1 h on l1s1nf for the three
# test traces with both pairs, about 2.2 h for all seven, from l1_ab_l1s1_ab1's timing).
# 2 cycles by default, which gives 4 timed runs per arm, the minimum for this check. Otherwise the
# runner's defaults: 15 s settle, cgroup at 50% of the working set capped at 12 GiB, one untimed
# warm-up arm per trace.
# --also ARM,... adds arms the running kernel has, e.g. fifo_lruvec on -l1s1 (FIFO mode 0: §8 step 1,
# fifo_cap in the run's own summary) or s3fifo_lruvec_retry,s3fifo_lruvec_cap_idorder on both kernels
# (§8 step 5; reported by the comparison when both sides have them).
# Dry-run unless --execute. Every host action is the runner's; this script only picks its arguments.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
RUN_ID=
REFS=()
PAIRS=fifo,s3fifo
CYCLES=2
TRACES=src2_1,hm_0,prxy_0,prn_0,proj_3,src2_0,web_0
TEST_TRACES=hm_0,web_0,src2_1
ALSO=
PASS=()
EXECUTE=false
usage() {
    echo 'Usage: bash scripts/run_l1s1nf_msr_perf.sh --run-id ID [--pairs fifo,s3fifo] [--ref results/blocks/l1_ab_<id>]...'
    echo '       [--cycles 2] [--traces TRACE,...] [--test-traces TRACE,...|all] [--also ARM,...] [--print-order] [--execute]'
    echo "Default traces: $TRACES; tested: $TEST_TRACES."
    echo 'On -l1s1: a reference run (no --ref). On -l1s1nf: the candidate run; with --ref, the comparison.'
}
while (( $# )); do
    case "$1" in
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --ref) REFS+=("${2:?missing reference run directory}"); shift 2 ;;
        --pairs) PAIRS=${2:?missing pair list}; shift 2 ;;
        --cycles) CYCLES=${2:?missing cycle count}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --test-traces) TEST_TRACES=${2:?missing trace list}; shift 2 ;;
        --also) ALSO=${2:?missing arm list}; shift 2 ;;
        --print-order) PASS+=(--print-order); shift ;;
        --execute) EXECUTE=true; PASS+=(--execute); shift ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
done
[[ -n $RUN_ID ]] || { echo 'Give --run-id' >&2; exit 2; }
[[ $CYCLES =~ ^[2-9]$ ]] || { echo 'Invalid --cycles: 2-9 (4 or more runs per arm per boot)' >&2; exit 2; }
[[ $PAIRS =~ ^(fifo|s3fifo)(,(fifo|s3fifo))?$ && $PAIRS != fifo,fifo && $PAIRS != s3fifo,s3fifo ]] || {
    echo "Invalid --pairs '$PAIRS': fifo, s3fifo or both" >&2; exit 2;
}
RELEASE=$(uname -r)
case $RELEASE in
    *-l1s1)
        BUILD=results/analysis/lruvec_l1s1/policies_r2_w4000000
        SUFFIX=_cap
        (( ${#REFS[@]} == 0 )) || { echo '--ref belongs to the -l1s1nf run; this is the reference kernel' >&2; exit 2; } ;;
    *-l1s1nf)
        BUILD=results/analysis/lruvec_l1s1nf/policies_w4000000
        SUFFIX= ;;
    *)
        echo "Needs the -l1s1 or -l1s1nf performance kernel (running $RELEASE)" >&2; exit 2 ;;
esac
ARMS=base
IFS=, read -r -a PAIR_LIST <<< "$PAIRS"
for p in "${PAIR_LIST[@]}"; do ARMS+=",${p}_lruvec$SUFFIX"; done
[[ -z $ALSO ]] || ARMS+=",$ALSO"
# Check the references before a run of an hour or more, not after it. Prints the pairs they cover.
COVERED=
if (( ${#REFS[@]} )); then
    COVERED=$(python3 -B - "$PAIRS" "${REFS[@]}" <<'EOF'
import json, sys
from pathlib import Path
pairs = sys.argv[1].split(',')
have = set()
for ref in map(Path, sys.argv[2:]):
    try:
        k = json.loads((ref / 'kernel.before.json').read_text())
        settings = dict(l.split('=', 1) for l in (ref / 'settings.txt').read_text().splitlines() if '=' in l)
    except (OSError, ValueError) as e:
        sys.exit(f'--ref {ref}: not a run_l1_ab.sh run directory ({e})')
    if k.get('variant') != 'L1S1' or k.get('debug') is not False:
        sys.exit(f"--ref {ref}: run on variant {k.get('variant')} (debug {k.get('debug')}), "
                 f"not the -l1s1 performance kernel")
    have |= set(settings.get('arms', '').split(','))
if 'base' not in have:
    sys.exit('--ref: no base arm in the reference runs (the boot-drift control)')
covered = [p for p in pairs if f'{p}_lruvec_cap' in have]
if not covered:
    sys.exit(f"--ref: no {', '.join(p + '_lruvec_cap' for p in pairs)} arm in the reference runs")
for p in pairs:
    if p not in covered:
        print(f'[Note] no {p}_lruvec_cap in the reference runs: the {p} arms run, but only '
              f"{','.join(covered)} is compared at the end", file=sys.stderr)
print(','.join(covered))
EOF
) || exit 2
fi
OUT=results/blocks/l1_ab_$RUN_ID
cmd=(bash scripts/run_l1_ab.sh --run-id "$RUN_ID" --policy-build "$BUILD" --traces "$TRACES" --arms "$ARMS"
     --cycles "$CYCLES" "${PASS[@]}")
echo "[Run] ${cmd[*]}"
status=0
"${cmd[@]}" || status=$?
if (( ${#REFS[@]} )); then
    cmp=(python3 -B scripts/compare_l1s1nf_msr.py)
    for r in "${REFS[@]}"; do cmp+=(--ref "$r"); done
    cmp+=(--nf "$OUT" --pairs "$COVERED" --test-traces "$TEST_TRACES" --output "$OUT/l1s1nf_vs_l1s1.json")
    if [[ $EXECUTE == true && -d $OUT ]]; then
        # Also after a failed arm: the comparison reports it as invalid and names it.
        echo "[Compare] ${cmp[*]}"
        # pipefail: the comparison's own exit status counts, not tee's.
        "${cmp[@]}" | tee "$OUT/l1s1nf_vs_l1s1.txt" || status=1
    else
        echo "[Compare, after --execute] ${cmp[*]}"
    fi
    if [[ $COVERED != "$PAIRS" ]]; then
        later=(python3 -B scripts/compare_l1s1nf_msr.py)
        for r in "${REFS[@]}"; do later+=(--ref "$r"); done
        echo "[Later] once the other pairs have a -l1s1 run (bash scripts/run_l1s1nf_msr_perf.sh --run-id ID" \
             "--pairs <pair> on -l1s1): ${later[*]} --ref results/blocks/l1_ab_ID --nf $OUT --pairs $PAIRS" \
             "--test-traces $TEST_TRACES --output $OUT/l1s1nf_vs_l1s1.json"
    fi
fi
exit "$status"
