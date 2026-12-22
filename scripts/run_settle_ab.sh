#!/usr/bin/env bash
# Baseline vs C1 shadow on the -c1 kernel with the same drive idle time before every replay.
# Why: before every arm the harness rewrites the whole backing file (hm_0: 15 GB); policy arms
# then wait 10 s for the loader (policy_startup_seconds) and baseline arms do not, so baseline
# arms start ~0.5 s and policy arms ~10.8 s after the rewrite. In c1_readlat_diag_20261128T153255Z
# the drive served lone 4 KiB reads in ~80-90 us instead of ~68 us for the first ~13 s of every
# policy arm, from the first second on. Here scripts/settle_monitor.py holds every arm at the start
# gate until D seconds have passed since the rewrite, for each D in --delays (default 12 and 60:
# 12 is just above what policy arms get today, 60 lets the drive settle much longer).
# Arms, same replay settings as scripts/run_c1_baseline_ab.sh and the read-latency diagnostic:
#   base_dD   - native reclaim, no policy;
#   shadow_dD - S3FIFO with the C1 native-shadow ghost.
# Order: odd cycles go through the delays in the given order with base shadow shadow base per
# delay; even cycles reverse the delays and use shadow base base shadow. One untimed baseline
# warm-up arm (no wrapper) runs first per trace and is not analysed. No tracing, no perf.
# Memory limit: --pct P sets each trace's cgroup to P% of its working set (msr_wss.csv), default
# 50; one run uses one P, so run once per size. P is recorded in settings.txt.
# Cap: --max-cgroup-mib M (default 12288 = 12 GiB; 0 = no cap) limits every cgroup to M MiB. A limit
# the host cannot give never binds: in settle_ab_msr26_p50_20261201T171635Z (16 GB RAM) cgroups limited
# to 33-62 GiB peaked at 14.1-14.5 GiB and were reclaimed by kswapd only, so the evicted pages' shadow
# entries carry the root memcg and the C1 ghost counted every refault as foreign (0 hits on prn_1,
# proj_4, stg_1, web_2), while cgroups up to 10.2 GiB were reclaimed only at their own limit. 12 GiB
# leaves room for up to ~1.4 GiB of prewarmed trace input outside the cgroup (src1_1, usr_1).
# scripts/settle_cgroup_plan.py turns the cap into the fractional cgroup_pct the harness takes and
# checks the size with blocks_config.py; the per-trace sizes go to cgroups.tsv.
# Dry-run unless --execute. No reboot and no kernel, sysfs or sysctl change.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
EXECUTE=false
RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
TRACES=hm_0
DELAYS=12,60
CYCLES=2
PCT=50
MAX_CGROUP_MIB=12288
WARMUP=true
PRINT_ORDER=false
BUILD=results/analysis/native_shadow_ghost_c1/policies_r2_ab_w4000000
# Policy arms reach the start gate ~10.8 s after the rewrite (10 s loader wait + input warm-up);
# a delay must leave room for that.
MIN_DELAY=12
while (( $# )); do
    case "$1" in
        --execute) EXECUTE=true; shift ;;
        --run-id) RUN_ID=${2:?missing run id}; shift 2 ;;
        --traces) TRACES=${2:?missing trace list}; shift 2 ;;
        --delays) DELAYS=${2:?missing delay list}; shift 2 ;;
        --cycles) CYCLES=${2:?missing cycle count}; shift 2 ;;
        --pct) PCT=${2:?missing cgroup percent}; shift 2 ;;
        --max-cgroup-mib) MAX_CGROUP_MIB=${2:?missing cgroup cap}; shift 2 ;;
        --no-warmup) WARMUP=false; shift ;;
        --print-order) PRINT_ORDER=true; shift ;;
        --policy-build) BUILD=${2:?missing build directory}; shift 2 ;;
        -h|--help)
            echo 'Usage: bash scripts/run_settle_ab.sh [--run-id ID] [--traces NAME,...] [--delays 12,60]'
            echo '       [--cycles 2] [--pct 50] [--max-cgroup-mib 12288] [--no-warmup] [--policy-build DIR]'
            echo '       [--print-order] [--execute]'
            echo "Default: traces $TRACES, delays $DELAYS s, $CYCLES cycles (4 arms per delay per cycle) plus one warm-up arm per trace."
            echo "--pct: cgroup memory limit as a whole percent (1-100) of each trace's working set; default $PCT."
            echo "--max-cgroup-mib: cap on that limit in MiB, so it stays below what the host can give the cgroup"
            echo "    (64 or more; 0 = no cap); default $MAX_CGROUP_MIB."
            echo 'Without --execute: dry-run only (prints the per-arm commands). --print-order: print the arm order and exit.'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done
[[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || { echo 'Invalid run id' >&2; exit 2; }
[[ $CYCLES =~ ^[1-9]$ ]] || { echo 'Invalid cycles (1-9)' >&2; exit 2; }
[[ $PCT =~ ^([1-9][0-9]?|100)$ ]] || { echo "Invalid --pct '$PCT': whole percent in [1, 100]" >&2; exit 2; }
[[ $MAX_CGROUP_MIB =~ ^(0|[1-9][0-9]{0,6})$ ]] && (( MAX_CGROUP_MIB == 0 || MAX_CGROUP_MIB >= 64 )) || {
    echo "Invalid --max-cgroup-mib '$MAX_CGROUP_MIB': 0 (no cap) or whole MiB in [64, 9999999]" >&2; exit 2;
}
IFS=, read -r -a DELAY_LIST <<< "$DELAYS"
(( ${#DELAY_LIST[@]} >= 1 )) || { echo 'No delays given' >&2; exit 2; }
for d in "${DELAY_LIST[@]}"; do
    [[ $d =~ ^[1-9][0-9]{0,2}$ ]] && (( d >= MIN_DELAY && d <= 600 )) || {
        echo "Invalid delay '$d': whole seconds in [$MIN_DELAY, 600]" >&2; exit 2;
    }
done
[[ $(printf '%s\n' "${DELAY_LIST[@]}" | sort -u | wc -l) == "${#DELAY_LIST[@]}" ]] || {
    echo 'Delays must be distinct' >&2; exit 2;
}
ARMS=()
[[ $WARMUP == true ]] && ARMS+=(warmup)
for ((c = 1; c <= CYCLES; c++)); do
    if (( c % 2 )); then
        for d in "${DELAY_LIST[@]}"; do ARMS+=("base_d$d" "shadow_d$d" "shadow_d$d" "base_d$d"); done
    else
        for ((k = ${#DELAY_LIST[@]} - 1; k >= 0; k--)); do
            d=${DELAY_LIST[k]}
            ARMS+=("shadow_d$d" "base_d$d" "base_d$d" "shadow_d$d")
        done
    fi
done
if [[ $PRINT_ORDER == true ]]; then printf '%s\n' "${ARMS[@]}"; exit 0; fi
OUT="$ROOT/results/blocks/settle_ab_$RUN_ID"
WORK="/root/data/blocks_backing_filled/settle_$RUN_ID"
[[ ! -e $OUT && ! -L $OUT && ! -e $WORK && ! -L $WORK ]] || {
    echo 'Run output/work directory already exists; choose a new run id.' >&2; exit 2;
}
LOADER="$ROOT/$BUILD/shadow/policies/cache_ext_s3fifo.out"
# The shadow loader must be the one recorded by build-policies, with the expected variant.
python3 -B - "$ROOT/$BUILD/manifest.json" <<'EOF'
import hashlib, json, sys
from pathlib import Path
man = Path(sys.argv[1])
m = json.loads(man.read_text())
v = m['variants'].get('shadow') or sys.exit('manifest has no variant: shadow')
if [a for a in v['make_args'] if not a.startswith('S3FIFO_GHOST_WINDOW=')] != ['S3FIFO_GHOST_BACKEND=shadow']:
    sys.exit(f'unexpected make args for shadow: {v["make_args"]}')
for f, h in v['artifacts'].items():
    path = man.parent/'shadow'/'policies'/f
    if hashlib.sha256(path.read_bytes()).hexdigest() != h:
        sys.exit('artifact differs from manifest: '+str(path))
EOF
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
DRY_RUN=true
if [[ $EXECUTE == true ]]; then
    [[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 2; }
    # Kernel check first, so a wrong boot leaves no run directory behind.
    BEFORE=$(python3 -B scripts/native_shadow_c1.py verify --configure)
    if pgrep -x mutagen-agent > /dev/null; then
        echo '[Warning] mutagen-agent is running on this host; in earlier runs it used 30-50% of'
        echo '          each of CPUs 1-3 during replays. Pausing the sync for the run gives cleaner numbers.'
    fi
    mkdir -p -- "$OUT" "$WORK"
    printf '%s\n' "$BEFORE" > "$OUT/kernel.before.json"
    printf '%s\n' "$TRACE_LIST" > "$OUT/traces.txt"
    printf '%s\n' "${ARMS[@]}" > "$OUT/arm_order.txt"
    printf '%s\n' "$CGROUP_PLAN" > "$OUT/cgroups.tsv"
    printf 'cgroup_pct=%s\nmax_cgroup_mib=%s\ndelays=%s\ncycles=%s\nwarmup=%s\npolicy_build=%s\n' \
        "$PCT" "$MAX_CGROUP_MIB" "$DELAYS" "$CYCLES" "$WARMUP" "$BUILD" > "$OUT/settings.txt"
    printf 'trace\tarm\tname\tdelay_s\texit_status\n' > "$OUT/status.tsv"
    sha256sum "$LOADER" "${LOADER%.out}.bpf.o" "$ROOT/$BUILD/manifest.json" \
        bench/a_bench_blocks.py bench/perf_monitor.py blocks/host_snapshots.py \
        blocks/native_replay.cpp blocks/native_replay.py eval/blocks/a_single_policy_compare.sh \
        eval/blocks/blocks_config.py scripts/run_settle_ab.sh scripts/settle_cgroup_plan.py \
        scripts/settle_monitor.py scripts/analyze_settle_ab.py > "$OUT/inputs.sha256"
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
        echo "[Arm] $trace/$name; results=$OUT/$trace/$name"
        delay=-
        monitor=()
        case $arm in
            warmup) kind=base ;;
            base_d*|shadow_d*)
                kind=${arm%_d*}
                delay=${arm##*_d}
                monitor=(env "BLOCKS_REPLAY_MONITOR_WRAPPER=$ROOT/scripts/settle_monitor.py"
                    "BLOCKS_SETTLE_SECONDS=$delay") ;;
        esac
        if [[ $kind == base ]]; then
            # Baseline stage only. The harness still requires an executable loader path; it is
            # not run when skip_policy=true.
            stage=(skip_baseline=false skip_policy=true "policy_loader=$LOADER")
        else
            stage=(skip_baseline=true skip_policy=false "policy_loader=$LOADER")
        fi
        cmd=("${monitor[@]}" bash eval/blocks/a_single_policy_compare.sh msr "$trace" s3fifo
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
        # Same boot, same C1 kernel, MGLRU still off, before every arm.
        mkdir -p -- "$OUT/$trace"
        python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace/$name.kernel.before.json"
        cmp -s "$OUT/kernel.before.json" "$OUT/$trace/$name.kernel.before.json" || {
            echo 'Kernel/boot changed during the run' >&2; exit 1;
        }
        status=0
        "${cmd[@]}" > "$OUT/$trace/$name.console.log" 2>&1 || status=$?
        tail -n 2 "$OUT/$trace/$name.console.log"
        printf '%s\t%s\t%s\t%s\t%s\n' "$trace" "$arm" "$name" "$delay" "$status" >> "$OUT/status.tsv"
        [[ $status != 130 && $status != 143 ]] || { rm -f -- "$WORK/msr/$trace/backing.img"; exit "$status"; }
        if (( status != 0 )); then FAILED=$((FAILED + 1)); fi
    done
    # WORK was required to be absent at entry; only this run's working backing is removed.
    # A dry run creates no backing, so there is nothing to remove.
    [[ $EXECUTE != true ]] || rm -f -- "$WORK/msr/$trace/backing.img"
    [[ $EXECUTE != true ]] || python3 -B scripts/native_shadow_c1.py verify > "$OUT/$trace/kernel.after.json"
    echo "[Trace done] $trace; working backing removed"
done
if [[ $EXECUTE == true ]]; then
    python3 -B scripts/analyze_settle_ab.py "$OUT" --output "$OUT/settle_summary.json" || FAILED=$((FAILED + 1))
fi
echo "[Done] results=$OUT; failures=$FAILED"
(( FAILED == 0 ))
