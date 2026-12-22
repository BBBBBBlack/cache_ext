#!/usr/bin/env bash
# L1 same-boot A/B on the -l1 performance kernel: plan scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md
# §7.5 (FIFO node vs lruvec equivalence) and §7.6 (performance A/B), one run for both.
# Arms; every policy loader comes from one scripts/lruvec_l1.py build-policies directory:
#   base           - native reclaim, no policy;
#   fifo_node      - FIFO, cache_ext.backend=0 (node backend);
#   fifo_lruvec    - the same FIFO object, cache_ext.backend=1 (lruvec backend);
#   s3fifo_node    - S3FIFO, C1 shadow build with the L1 accessor port (s3fifo_shadow_l1), backend 0;
#   s3fifo_lruvec  - the same S3FIFO object, backend 1;
#   s3fifo_c1_node - the C1 shadow build without the port (s3fifo_shadow_c1), backend 0: the accessor
#                    control.
# Reclaim-shortfall arms (scripts/L1_SHORTFALL_PROPOSAL.en.md), only on the -l1s1 kernel with a
# scripts/lruvec_l1s1.py build-policies directory (its s3fifo_shadow_l1 sets the forced-walk list
# order, small first, in init):
#   s3fifo_lruvec_cap         - s3fifo_shadow_l1, backend 1, vmscan.cache_ext_shortfall_mode=1
#                               (forced walk capped at the shortfall, lists in the policy's order);
#   s3fifo_lruvec_retry       - the same, mode 2 (ask the policy once more, then the capped walk);
#   s3fifo_lruvec_cap_idorder - s3fifo_shadow_l1_idorder (no order call: main first), backend 1,
#                               mode 1: what the order adds over the cap alone;
#   fifo_lruvec_cap           - the FIFO object, backend 1, mode 1 (FIFO's capped walk; the
#                               reference for l1s1nf, scripts/L1_NODE_FREE_PROPOSAL.en.md §8).
# Every other arm runs in mode 0. On -l1s1 the helper is scripts/lruvec_l1s1.py, else lruvec_l1.py.
# On the -l1s1nf kernel (scripts/L1_NODE_FREE_PROPOSAL.en.md; no node backend, no mode 0) with a
# scripts/lruvec_l1s1nf.py build-policies directory, the arms are base, fifo_lruvec, s3fifo_lruvec,
# s3fifo_lruvec_retry and s3fifo_lruvec_cap_idorder; all run in mode 1 except s3fifo_lruvec_retry
# (mode 2), so s3fifo_lruvec there is what s3fifo_lruvec_cap is on -l1s1. There is no backend to
# set (every cgroup uses the lruvec lists); the helper is scripts/lruvec_l1s1nf.py.
# Both S3FIFO objects must have the same ghost window (the build's, 4M; plan Q9, §12.3).
# Order per trace: one untimed baseline warm-up arm (not analysed), then per cycle the arm list
# forward and backward, so every arm has the same mean position; even cycles start the list
# half-way round (for two arms: ABBA, then BAAB). Every timed arm waits the same settle delay
# after the backing rewrite (scripts/settle_monitor.py, as scripts/run_settle_ab.sh), default 15 s.
# Same replay settings as run_settle_ab.sh. No perf, no tracing.
# Backend: set with lruvec_l1.py backend --set before each arm (the kernel reads it at attach),
# checked with lruvec_l1.py verify, and reset to 0 when the run ends. On -l1s1 the shortfall mode is
# set, checked and reset the same way (lruvec_l1s1.py shortfall --set); on -l1s1nf only the mode,
# reset to 1. After each arm the kernel log
# lines it produced are saved (dmesg, lines after the last one before the arm) for the analyser.
# Memory limit as run_settle_ab.sh: --pct of each trace's working set, capped at --max-cgroup-mib.
# Dry-run unless --execute. No reboot and no kernel change. With --execute the only sysfs writes are
# verify --configure (MGLRU off, budget mode 1), cache_ext.backend (not on -l1s1nf) and, on -l1s1
# and -l1s1nf, vmscan.cache_ext_shortfall_mode.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
TRACES=src2_1,hm_0,prxy_0,prn_0,proj_3,src2_0,web_0
ALL_ARMS=(base fifo_node fifo_lruvec s3fifo_node s3fifo_lruvec s3fifo_c1_node)
ARM_ARG=$(IFS=,; echo "${ALL_ARMS[*]}")
CYCLES=2
DELAY=15
PCT=50
MAX_CGROUP_MIB=12288
WARMUP=true
PRINT_ORDER=false
BUILD=results/analysis/lruvec_l1/policies_r2_w4000000
# Policy arms reach the start gate ~10.8 s after the rewrite (10 s loader wait + input warm-up).
MIN_DELAY=12
declare -A ARM_POLICY=([base]=fifo [fifo_node]=fifo [fifo_lruvec]=fifo
                       [s3fifo_node]=s3fifo [s3fifo_lruvec]=s3fifo [s3fifo_c1_node]=s3fifo)
declare -A ARM_VARIANT=([base]=fifo [fifo_node]=fifo [fifo_lruvec]=fifo [s3fifo_node]=s3fifo_shadow_l1
                        [s3fifo_lruvec]=s3fifo_shadow_l1 [s3fifo_c1_node]=s3fifo_shadow_c1)
declare -A ARM_BACKEND=([base]=0 [fifo_node]=0 [fifo_lruvec]=1 [s3fifo_node]=0 [s3fifo_lruvec]=1
                        [s3fifo_c1_node]=0)
# vmscan.cache_ext_shortfall_mode per arm (-l1s1 kernel only; 0 everywhere else).
declare -A ARM_MODE=([base]=0 [fifo_node]=0 [fifo_lruvec]=0 [s3fifo_node]=0 [s3fifo_lruvec]=0
                     [s3fifo_c1_node]=0)
ARM_POLICY+=([s3fifo_lruvec_cap]=s3fifo [s3fifo_lruvec_retry]=s3fifo [s3fifo_lruvec_cap_idorder]=s3fifo)
ARM_VARIANT+=([s3fifo_lruvec_cap]=s3fifo_shadow_l1 [s3fifo_lruvec_retry]=s3fifo_shadow_l1
              [s3fifo_lruvec_cap_idorder]=s3fifo_shadow_l1_idorder)
ARM_BACKEND+=([s3fifo_lruvec_cap]=1 [s3fifo_lruvec_retry]=1 [s3fifo_lruvec_cap_idorder]=1)
ARM_MODE+=([s3fifo_lruvec_cap]=1 [s3fifo_lruvec_retry]=2 [s3fifo_lruvec_cap_idorder]=1)
ARM_POLICY+=([fifo_lruvec_cap]=fifo)
ARM_VARIANT+=([fifo_lruvec_cap]=fifo)
ARM_BACKEND+=([fifo_lruvec_cap]=1)
ARM_MODE+=([fifo_lruvec_cap]=1)
# Kernel helper for the running kernel.
L1PY=scripts/lruvec_l1.py
KERNEL_L1S1=0
KERNEL_L1S1NF=0
if [[ $(uname -r) == *-l1s1 ]]; then
    L1PY=scripts/lruvec_l1s1.py
    KERNEL_L1S1=1
elif [[ $(uname -r) == *-l1s1nf ]]; then
    # l1s1nf: lruvec lists only, mode 1 by default (mode 0 is gone), 2 for the retry arm.
    L1PY=scripts/lruvec_l1s1nf.py
    KERNEL_L1S1NF=1
    NF_ARMS=(base fifo_lruvec s3fifo_lruvec s3fifo_lruvec_retry s3fifo_lruvec_cap_idorder)
    ALL_ARMS=("${NF_ARMS[@]}")
    ARM_ARG=$(IFS=,; echo "${ALL_ARMS[*]}")
    ARM_MODE+=([base]=1 [fifo_lruvec]=1 [s3fifo_lruvec]=1)
fi
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --arms) ARM_ARG=${2:?missing arm list}; shift 2 ;;
        --cycles) CYCLES=${2:?missing cycle count}; shift 2 ;;
        --delay) DELAY=${2:?missing delay}; shift 2 ;;
        --pct) PCT=${2:?missing cgroup percent}; shift 2 ;;
        --max-cgroup-mib) MAX_CGROUP_MIB=${2:?missing cgroup cap}; shift 2 ;;
        --no-warmup) WARMUP=false; shift ;;
        --print-order) PRINT_ORDER=true; shift ;;
        --policy-build) BUILD=${2:?missing build directory}; shift 2 ;;
        -h|--help)
            echo 'Usage: bash scripts/run_l1_ab.sh [--run-id ID] [--traces NAME,...] [--arms ARM,...] [--cycles 2]'
            echo '       [--delay 15] [--pct 50] [--max-cgroup-mib 12288] [--no-warmup] [--policy-build DIR]'
            echo '       [--print-order] [--execute]'
            echo "Default traces: $TRACES."
            echo "Arms (default all): $(IFS=,; echo "${ALL_ARMS[*]}")."
            echo 'On the -l1s1 kernel also: s3fifo_lruvec_cap, s3fifo_lruvec_retry, s3fifo_lruvec_cap_idorder, fifo_lruvec_cap.'
            echo 'On the -l1s1nf kernel only: base, fifo_lruvec, s3fifo_lruvec (mode 1), s3fifo_lruvec_retry (mode 2),'
            echo '                            s3fifo_lruvec_cap_idorder (mode 1).'
            echo "Each cycle runs the arm list forward and backward; default $CYCLES cycles, plus one warm-up arm per trace."
            echo "--delay: settle seconds between the backing rewrite and the replay, same for every arm ($MIN_DELAY-600); default $DELAY."
            echo "--pct: cgroup memory limit as a whole percent (1-100) of each trace's working set; default $PCT."
            echo "--max-cgroup-mib: cap on that limit in MiB (64 or more; 0 = no cap); default $MAX_CGROUP_MIB."
            echo "--policy-build: lruvec_l1.py build-policies output; default $BUILD."
            echo '                (on -l1s1: a lruvec_l1s1.py build-policies output; on -l1s1nf: lruvec_l1s1nf.py)'
            echo 'Plan §7.5 alone: --traces hm_0,web_0,src2_1 --arms fifo_node,fifo_lruvec'
            echo 'Without --execute: dry-run only (prints the per-arm commands). --print-order: print the arm order and exit.'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid run id' >&2; exit 2; }
[[ $CYCLES =~ ^[1-9]$ ]] || { echo 'Invalid cycles (1-9)' >&2; exit 2; }
[[ $DELAY =~ ^[1-9][0-9]{0,2}$ ]] && (( DELAY >= MIN_DELAY && DELAY <= 600 )) || {
    echo "Invalid --delay '$DELAY': whole seconds in [$MIN_DELAY, 600]" >&2; exit 2;
}
[[ $PCT =~ ^([1-9][0-9]?|100)$ ]] || { echo "Invalid --pct '$PCT': whole percent in [1, 100]" >&2; exit 2; }
[[ $MAX_CGROUP_MIB =~ ^(0|[1-9][0-9]{0,6})$ ]] && (( MAX_CGROUP_MIB == 0 || MAX_CGROUP_MIB >= 64 )) || {
    echo "Invalid --max-cgroup-mib '$MAX_CGROUP_MIB': 0 (no cap) or whole MiB in [64, 9999999]" >&2; exit 2;
}
IFS=, read -r -a ARM_LIST <<< "$ARM_ARG"
(( ${#ARM_LIST[@]} >= 2 )) || { echo 'Give at least two arms' >&2; exit 2; }
for arm in "${ARM_LIST[@]}"; do
    [[ -n ${ARM_POLICY[$arm]:-} ]] || { echo "Unknown arm '$arm'" >&2; exit 2; }
    if [[ $KERNEL_L1S1NF == 1 ]]; then
        [[ " ${NF_ARMS[*]} " == *" $arm "* ]] || {
            echo "Arm '$arm' does not exist on the -l1s1nf kernel (no node backend, no mode 0;" \
                 "s3fifo_lruvec runs in mode 1 there)" >&2; exit 2;
        }
        continue
    fi
    [[ ${ARM_MODE[$arm]} == 0 && ${ARM_VARIANT[$arm]} != *_idorder ]] || [[ $KERNEL_L1S1 == 1 ]] || {
        echo "Arm '$arm' needs the -l1s1 kernel (running $(uname -r))" >&2; exit 2;
    }
done
[[ $(printf '%s\n' "${ARM_LIST[@]}" | sort -u | wc -l) == "${#ARM_LIST[@]}" ]] || {
    echo 'Arms must be distinct' >&2; exit 2;
}
K=${#ARM_LIST[@]}
ARMS=()
[[ $WARMUP == true ]] && ARMS+=(warmup)
for ((c = 1; c <= CYCLES; c++)); do
    shift_by=$(( c % 2 ? 0 : K / 2 ))
    pass=()
    for ((j = 0; j < K; j++)); do pass+=("${ARM_LIST[(j + shift_by) % K]}"); done
    ARMS+=("${pass[@]}")
    for ((j = K - 1; j >= 0; j--)); do ARMS+=("${pass[j]}"); done
done
(( 2 * K * CYCLES <= 99 )) || { echo 'Too many arms per trace (at most 99 timed arms): fewer cycles' >&2; exit 2; }
if [[ $PRINT_ORDER == true ]]; then printf '%s\n' "${ARMS[@]}"; exit 0; fi
OUT="$ROOT/results/blocks/l1_ab_$RUN_ID"
WORK="/root/data/blocks_backing_filled/l1_ab_$RUN_ID"
[[ ! -e $OUT && ! -L $OUT && ! -e $WORK && ! -L $WORK ]] || {
    echo 'Run output/work directory already exists; choose a new run id.' >&2; exit 2;
}
loader_of() { echo "$ROOT/$BUILD/${ARM_VARIANT[$1]}/policies/cache_ext_${ARM_POLICY[$1]}.out"; }
# The base arm needs an executable loader path too (the harness checks it; it is not run).
VARIANTS=(fifo)
for arm in "${ARM_LIST[@]}"; do
    v=${ARM_VARIANT[$arm]}
    [[ " ${VARIANTS[*]} " == *" $v "* ]] || VARIANTS+=("$v")
done
# Every loader must be the one recorded by build-policies, with the expected variant; both S3FIFO
# builds must share one ghost window. Prints that window ('-' without S3FIFO arms).
WINDOW=$(L1S1_KERNEL=$KERNEL_L1S1 L1S1NF_KERNEL=$KERNEL_L1S1NF python3 -B - "$ROOT/$BUILD/manifest.json" "${VARIANTS[@]}" <<'EOF'
import hashlib, json, os, sys
from pathlib import Path
man = Path(sys.argv[1])
m = json.loads(man.read_text())
l1s1 = os.environ.get('L1S1_KERNEL') == '1'
nf = os.environ.get('L1S1NF_KERNEL') == '1'
want = {'fifo': (False, []),
        's3fifo_shadow_l1': (True, ['S3FIFO_GHOST_BACKEND=shadow']),
        's3fifo_shadow_l1_idorder': (True, ['S3FIFO_GHOST_BACKEND=shadow', 'S3FIFO_FORCED_ORDER=0']),
        's3fifo_shadow_c1': (False, ['S3FIFO_GHOST_BACKEND=shadow'])}
windows = set()
for name in sys.argv[2:]:
    v = m['variants'].get(name) or sys.exit('manifest has no variant: ' + name)
    port, args = want[name]
    # l1s1nf: every object, FIFO too, carries the whole policy stack (folio callbacks); such an
    # object loads only on the -l1s1nf kernel, and that kernel loads nothing else.
    if bool(v.get('l1s1nf_policy_patch')) != nf:
        sys.exit(f'{name}: l1s1nf policy patch {"missing" if nf else "applied"}; '
                 f'the policy build does not match the kernel')
    if nf:
        port = l1s1 = True
    if bool(v.get('l1_policy_patch')) != port:
        sys.exit(f'{name}: L1 policy patch {"missing" if port else "applied"}')
    # An l1s1 S3FIFO build calls a kfunc only the -l1s1 kernel has; the -l1s1 kernel runs the
    # l1s1 builds, so the node and lruvec arms keep sharing one object.
    if bool(v.get('l1s1_policy_patch')) != (port and l1s1):
        sys.exit(f'{name}: l1s1 policy patch {"missing" if port and l1s1 else "applied"}; '
                 f'the policy build does not match the kernel')
    if [a for a in v['make_args'] if not a.startswith('S3FIFO_GHOST_WINDOW=')] != args:
        sys.exit(f'unexpected make args for {name}: {v["make_args"]}')
    windows |= {a.split('=', 1)[1] for a in v['make_args'] if a.startswith('S3FIFO_GHOST_WINDOW=')}
    for f, h in v['artifacts'].items():
        path = man.parent / name / 'policies' / f
        if hashlib.sha256(path.read_bytes()).hexdigest() != h:
            sys.exit('artifact differs from manifest: ' + str(path))
if len(windows) > 1:
    sys.exit('S3FIFO variants differ in ghost window: ' + ', '.join(sorted(windows)))
print(windows.pop() if windows else '-')
EOF
)
TRACE_LIST=$(python3 -B eval/blocks/blocks_config.py list msr --data-dir /root/data/msr \
    --traces "$TRACES" --pct "$PCT" --max-bytes 0)
mapfile -t TRACE_NAMES <<< "$TRACE_LIST"
# Per-trace cgroup_pct: P, or the fractional percent that gives exactly the cap.
CGROUP_PLAN=$(python3 -B scripts/settle_cgroup_plan.py --data-dir /root/data/msr \
    --wss-csv /root/data/msr/msr_wss.csv --pct "$PCT" --max-mib "$MAX_CGROUP_MIB" \
    --traces "$(IFS=,; echo "${TRACE_NAMES[*]}")")
declare -A TRACE_PCT=()
while IFS=$'\t' read -r p_trace _ _ p_pct p_uncapped p_mib p_capped; do
    [[ $p_trace == trace ]] && continue
    TRACE_PCT[$p_trace]=$p_pct
    if [[ $p_capped == yes ]]; then
        echo "[Cap] $p_trace: $PCT% of WSS = $p_uncapped MiB > $MAX_CGROUP_MIB MiB; cgroup_pct=$p_pct -> $p_mib MiB"
    fi
done <<< "$CGROUP_PLAN"
for trace in "${TRACE_NAMES[@]}"; do
    [[ -n ${TRACE_PCT[$trace]:-} ]] || { echo "No cgroup size planned for $trace" >&2; exit 2; }
done
unset BLOCKS_REPLAY_MONITOR_WRAPPER BLOCKS_DIAG_PROFILE BLOCKS_SETTLE_SECONDS BLOCKS_SETTLE_PROC \
    BLOCKS_SETTLE_HWMON BLOCKS_READLAT_PREFIX BLOCKS_READLAT_IDLE_QOS

# Kernel-log helpers: the timestamp of the newest line, and the lines after a timestamp.
kmsg_mark() {
    dmesg | awk 'match($0, /^\[ *[0-9]+\.[0-9]+\]/) { t = substr($0, 2, RLENGTH - 2) + 0 }
                 END { printf "%.6f\n", t + 0 }'
}
kmsg_since() {
    dmesg | awk -v m="$1" 'match($0, /^\[ *[0-9]+\.[0-9]+\]/) { keep = (substr($0, 2, RLENGTH - 2) + 0 > m + 0) }
                           keep'
}
# Same kernel, boot, MGLRU and budget mode as at the start of the run, and the backend and
# shortfall mode wanted (the -l1 kernel has no shortfall mode: 0; backend '-': the -l1s1nf kernel
# has no backend switch, and its verify record no backend field).
same_kernel() {
    python3 -B - "$@" <<'EOF'
import json, sys
a, b = (json.loads(open(p).read()) for p in sys.argv[1:3])
strip = lambda d: {k: v for k, v in d.items() if k not in ('backend', 'shortfall_mode')}
backend_ok = 'backend' not in b if sys.argv[3] == '-' else b.get('backend') == int(sys.argv[3])
sys.exit(0 if strip(a) == strip(b) and backend_ok and
         b.get('shortfall_mode', 0) == int(sys.argv[4]) else 1)
EOF
}
reset_backend() {
    if [[ $KERNEL_L1S1NF == 1 ]]; then
        python3 -B "$L1PY" shortfall --set 1 > /dev/null 2>&1 || true
        return
    fi
    python3 -B "$L1PY" backend --set 0 > /dev/null 2>&1 || true
    [[ $KERNEL_L1S1 != 1 ]] || python3 -B "$L1PY" shortfall --set 0 > /dev/null 2>&1 || true
}

DRY_RUN=true
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    # Kernel check first, so a wrong boot leaves no run directory behind.
    BEFORE=$(python3 -B "$L1PY" verify --configure)
    python3 -B -c 'import json, sys; d = json.loads(sys.argv[1]); sys.exit(0 if d["variant"] in ("L1", "L1S1", "L1S1NF") and d["debug"] is False else 1)' \
        "$BEFORE" || { echo 'The A/B runs on a performance kernel (-l1, -l1s1 or -l1s1nf), not a debug build' >&2; exit 2; }
    if pgrep -x mutagen-agent > /dev/null; then
        echo '[Warning] mutagen-agent is running on this host; in earlier runs it used 30-50% of'
        echo '          each of CPUs 1-3 during replays. Pausing the sync for the run gives cleaner numbers.'
    fi
    trap reset_backend EXIT
    mkdir -p -- "$OUT" "$WORK"
    printf '%s\n' "$BEFORE" > "$OUT/kernel.before.json"
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf '%s\n' "${ARMS[@]}" > "$OUT/arm_order.txt"
    printf '%s\n' "$CGROUP_PLAN" > "$OUT/cgroups.tsv"
    printf 'cgroup_pct=%s\nmax_cgroup_mib=%s\ndelay=%s\ncycles=%s\nwarmup=%s\narms=%s\npolicy_build=%s\nwindow=%s\nkernel_helper=%s\n' \
        "$PCT" "$MAX_CGROUP_MIB" "$DELAY" "$CYCLES" "$WARMUP" "$(IFS=,; echo "${ARM_LIST[*]}")" "$BUILD" \
        "$WINDOW" "$L1PY" > "$OUT/settings.txt"
    printf 'trace\tarm\tname\tbackend\tdelay_s\texit_status\n' > "$OUT/status.tsv"
    LOADERS=()
    for v in "${VARIANTS[@]}"; do
        f="$ROOT/$BUILD/$v/policies/cache_ext_$([[ $v == fifo ]] && echo fifo || echo s3fifo).out"
        LOADERS+=("$f" "${f%.out}.bpf.o")
    done
    sha256sum "${LOADERS[@]}" "$ROOT/$BUILD/manifest.json" \
        bench/a_bench_blocks.py bench/perf_monitor.py blocks/host_snapshots.py \
        blocks/native_replay.cpp blocks/native_replay.py eval/blocks/a_single_policy_compare.sh \
        eval/blocks/blocks_config.py scripts/run_l1_ab.sh scripts/analyze_l1_ab.py scripts/lruvec_l1.py \
        scripts/lruvec_l1s1.py scripts/lruvec_l1s1nf.py \
        scripts/l1_checks.py scripts/settle_cgroup_plan.py scripts/settle_monitor.py \
        scripts/analyze_settle_ab.py scripts/analyze_c1_shadow_ab.py scripts/analyze_c1_baseline_ab.py \
        results/analysis/lruvec_l1/record.json > "$OUT/inputs.sha256"
    sha256sum patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1.patch >> "$OUT/inputs.sha256"
    if [[ $KERNEL_L1S1 == 1 ]]; then
        sha256sum results/analysis/lruvec_l1s1/record.json \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1.patch \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1_policy.patch >> "$OUT/inputs.sha256"
    fi
    if [[ $KERNEL_L1S1NF == 1 ]]; then
        sha256sum results/analysis/lruvec_l1s1/record.json results/analysis/lruvec_l1s1nf/record.json \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1.patch \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1_policy.patch \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf.patch \
            patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf_policy.patch >> "$OUT/inputs.sha256"
    fi
    {
        echo "# $(date -u +%FT%TZ) host state at run start (read-only)"
        echo "mutagen_agent_running=$(pgrep -x mutagen-agent > /dev/null && echo yes || echo no)"
        grep -H . /sys/devices/system/cpu/cpuidle/current_driver /sys/devices/system/cpu/cpuidle/current_governor 2>/dev/null || true
        grep -H . /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || true
        for h in /sys/class/hwmon/hwmon*; do
            [[ $(cat "$h/name" 2>/dev/null) == nvme ]] || continue
            for t in "$h"/temp*_input; do echo "$t=$(cat "$t" 2>/dev/null)"; done
        done
    } > "$OUT/host_state.txt" 2>&1
    DRY_RUN=false
fi
FAILED=0
for trace in "${TRACE_NAMES[@]}"; do
    i=-1
    [[ $WARMUP == true ]] || i=0
    for arm in "${ARMS[@]}"; do
        i=$((i + 1))
        name=$(printf '%02d_%s' "$i" "$arm")
        kind=${arm/warmup/base}
        backend=${ARM_BACKEND[$kind]}
        mode=${ARM_MODE[$kind]}
        loader=$(loader_of "$kind")
        echo "[Arm] $trace/$name backend=$backend shortfall_mode=$mode loader=${loader#"$ROOT/"}; results=$OUT/$trace/$name"
        delay=-
        monitor=()
        if [[ $arm != warmup ]]; then
            delay=$DELAY
            monitor=(env "BLOCKS_REPLAY_MONITOR_WRAPPER=$ROOT/scripts/settle_monitor.py"
                "BLOCKS_SETTLE_SECONDS=$delay")
        fi
        if [[ $kind == base ]]; then
            # Baseline stage only; the loader path is checked by the harness but not run.
            stage=(skip_baseline=false skip_policy=true "policy_loader=$loader")
        else
            stage=(skip_baseline=true skip_policy=false "policy_loader=$loader")
        fi
        cmd=("${monitor[@]}" bash eval/blocks/a_single_policy_compare.sh msr "$trace" "${ARM_POLICY[$kind]}"
            data_dir=/root/data/msr wss_csv=/root/data/msr/msr_wss.csv
            "cgroup_pct=${TRACE_PCT[$trace]}" max_cgroup_bytes=0 "results_dir=$OUT/$trace/$name"
            "backing=$WORK/msr/$trace/backing.img" backing_seed_mode=refill
            test_memory=true memory_interval=1 max_events=0 test_perf=false perf_mode=none
            "${stage[@]}" "dry_run=$DRY_RUN"
            cpu=1 workers=1 replay_backend=native feeder_source=binary
            replay_dispatch=async-single replay_batch_size=64 host_snapshots=true
            cache_cleanup=backing mglru=off swap_max=0 prepare=true allocate=false fill_backing=true)
        if [[ $EXECUTE != true ]]; then
            "${cmd[@]}"
            continue
        fi
        # Backend (and on -l1s1 the shortfall mode; on -l1s1nf the mode only) for this arm, then:
        # same boot, same kernel, MGLRU still off, backend and mode set.
        mkdir -p -- "$OUT/$trace"
        want_backend=$backend
        if [[ $KERNEL_L1S1NF == 1 ]]; then
            want_backend=-
        else
            python3 -B "$L1PY" backend --set "$backend" > /dev/null
        fi
        [[ $KERNEL_L1S1 != 1 && $KERNEL_L1S1NF != 1 ]] || python3 -B "$L1PY" shortfall --set "$mode" > /dev/null
        python3 -B "$L1PY" verify > "$OUT/$trace/$name.kernel.before.json"
        same_kernel "$OUT/kernel.before.json" "$OUT/$trace/$name.kernel.before.json" "$want_backend" "$mode" || {
            echo 'Kernel/boot changed during the run, or the backend or shortfall mode did not stick' >&2; exit 1;
        }
        mark=$(kmsg_mark)
        status=0
        "${cmd[@]}" > "$OUT/$trace/$name.console.log" 2>&1 || status=$?
        kmsg_since "$mark" > "$OUT/$trace/$name.kmsg.txt" || true
        tail -n 2 "$OUT/$trace/$name.console.log"
        printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$trace" "$arm" "$name" "$backend" "$delay" "$status" >> "$OUT/status.tsv"
        [[ $status != 130 && $status != 143 ]] || { rm -f -- "$WORK/msr/$trace/backing.img"; exit "$status"; }
        if (( status != 0 )); then FAILED=$((FAILED + 1)); fi
    done
    # WORK was required to be absent at entry; only this run's working backing is removed.
    # A dry run creates no backing, so there is nothing to remove.
    [[ $EXECUTE != true ]] || rm -f -- "$WORK/msr/$trace/backing.img"
    [[ $EXECUTE != true ]] || python3 -B "$L1PY" verify > "$OUT/$trace/kernel.after.json"
    echo "[Trace done] $trace; working backing removed"
done
if [[ $EXECUTE == true ]]; then
    python3 -B scripts/analyze_l1_ab.py "$OUT" --output "$OUT/l1_ab_summary.json" || FAILED=$((FAILED + 1))
fi
echo "[Done] results=$OUT; failures=$FAILED"
(( FAILED == 0 ))
