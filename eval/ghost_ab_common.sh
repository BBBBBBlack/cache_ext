#!/bin/bash
# Shared by the blocks and Twitter temporary ghost experiments. Source only.
# L/F describe the ghost backend; BOTH use generation mode G.
ORDER=(L F F L F L L F)
DRY_RUN=${DRY_RUN:-false}
REPETITIONS=${REPETITIONS:-1}  # Each repetition is a complete eight-arm block.
PAUSE_SECONDS=${PAUSE_SECONDS:-10}

ghost_parse_args() {
    local arg
    for arg in "$@"; do
        case "$arg" in
            dry_run=true|dry_run=false) DRY_RUN=${arg#*=} ;;
            results_dir=*) RESULTS_DIR=${arg#*=}; test -n "$RESULTS_DIR" ;;
            *) echo "[Error] Unknown option: $arg (use --help)" >&2; return 2 ;;
        esac
    done
    [[ $DRY_RUN == true || $DRY_RUN == false ]]
    [[ $REPETITIONS =~ ^[1-9][0-9]*$ ]]
    [[ $PAUSE_SECONDS =~ ^[0-9]+$ ]]
    RESULTS_DIR=$(realpath -m -- "$RESULTS_DIR")
    [[ ! -e $RESULTS_DIR ]] || { echo "[Error] Refusing existing results: $RESULTS_DIR" >&2; return 2; }
}

ghost_prepare() {
    echo "[Info] L=BPF LRU ghost; F=kernel FIFO ghost; both generation G"
    echo "[Info] Sequence: ${ORDER[*]}; eight-arm blocks: $REPETITIONS; results: $RESULTS_DIR"
    if [[ $DRY_RUN == true ]]; then
        echo "[Dry-run] No builds, directory creation, data preparation or benchmarks."
        return
    fi
    (( EUID == 0 )) || { echo "[Error] Run as root" >&2; return 2; }
    # Prevent these two wrappers from rebuilding/running concurrently.
    # Other benchmark scripts do not take this lock: stop them beforehand.
    exec {GHOST_LOCK}>/tmp/cache_ext_ghost_ab.lock
    flock -n "$GHOST_LOCK" || { echo "[Error] Another ghost A/B experiment is active" >&2; return 2; }
    mkdir -p -- "$(dirname -- "$RESULTS_DIR")"
    mkdir -- "$RESULTS_DIR"
    mkdir -p "$RESULTS_DIR/bin/L" "$RESULTS_DIR/bin/F"
    uname -a > "$RESULTS_DIR/kernel.txt"
    cat /proc/sys/kernel/random/boot_id > "$RESULTS_DIR/boot_id.txt"
    git -C "$BASE_DIR" rev-parse HEAD > "$RESULTS_DIR/revision.txt"
    git -C "$BASE_DIR" diff -- policies > "$RESULTS_DIR/policies.patch"
    cp "$BASE_DIR/policies/cache_ext_s3fifo.bpf.c" "$RESULTS_DIR/"
    local arm backend
    for arm in L F; do
        backend=lru
        [[ $arm != F ]] || backend=fifo
        # Explicit G in both binaries. Make expands $(ARCH), not the shell.
        make -C "$BASE_DIR/policies" "S3FIFO_GHOST_BACKEND=$backend" \
            'CFLAGS=-O2 -target bpf -mcpu=v3 -D__TARGET_ARCH_$(ARCH) -c -g -Wall -DS3FIFO_GENERATION_MODE_B=0' \
            cache_ext_s3fifo.out > "$RESULTS_DIR/build_$arm.log" 2>&1 || {
                tail -n 30 "$RESULTS_DIR/build_$arm.log" >&2; return 1;
            }
        cp "$BASE_DIR/policies/cache_ext_s3fifo.out" "$RESULTS_DIR/bin/$arm/"
    done
    # Production loader is FIFO after the last build; runs use archived copies.
    sha256sum "$RESULTS_DIR"/bin/*/cache_ext_s3fifo.out > "$RESULTS_DIR/binaries.sha256"
    printf 'target\tblock\tposition\tarm\tresult_dir\n' > "$RESULTS_DIR/sequence.tsv"
}

ghost_run() {
    local target=$1 block=$2 position=$3 arm=$4 run_dir=$5
    shift 5
    echo "[Run] $target block=$block position=$position arm=$arm"
    printf '%q ' "$@"; printf '\n'
    [[ $DRY_RUN != true ]] || return 0
    sha256sum -c "$RESULTS_DIR/binaries.sha256"
    [[ $(</proc/sys/kernel/random/boot_id) == $(<"$RESULTS_DIR/boot_id.txt") ]] || {
        echo "[Error] Kernel boot changed" >&2; return 1;
    }
    [[ ! -e $run_dir ]] || { echo "[Error] Existing arm directory: $run_dir" >&2; return 2; }
    mkdir -p -- "$(dirname -- "$run_dir")"
    printf '%s\t%s\t%s\t%s\t%s\n' "$target" "$block" "$position" "$arm" "$run_dir" >> "$RESULTS_DIR/sequence.tsv"
    printf '%q ' "$@" > "$run_dir.command.sh"
    printf '\n' >> "$run_dir.command.sh"
    "$@" 2>&1 | tee "$run_dir.console.log"
    # With pipefail, any failed arm stops the sequence (no fabricated results).
    sleep "$PAUSE_SECONDS"
}
