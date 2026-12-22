#!/usr/bin/env bash
# L1s1nf (l1s1 without the node backend, scripts/L1_NODE_FREE_PROPOSAL.en.md) on F1 + C1 + L1 +
# L1s1: apply the C1, L1, L1s1 and L1s1nf kernel patches to linux/, build, archive and install
# 6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf, then restore the F1 tree so the
# F1/C1/L1/L1s1 scripts (check-source) keep working. The -l1 and -l1s1 kernels and their archives
# are not touched. Same steps as scripts/build_install_lruvec_l1s1.sh, with
# scripts/lruvec_l1s1nf.py.
#
# --execute-debug builds the torture kernel ...-c1-l1s1nfdbg instead (DEBUG_VM, PROVE_LOCKING,
# DEBUG_LIST, KASAN; never benchmarked). It copies the patched sources (git ls-files, tracked
# plus untracked non-ignored) to DEBUG_SRC (default /root/build/lruvec_l1s1nf_debug) and builds
# there with its own .config, so linux/ and its in-tree performance build are not touched. That
# directory must not exist.
#
# Explicit build/install only; no boot selection or reboot.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
KEEP_APPLIED=false
DEBUG=false
case "${1:-}" in
    --execute) ;;
    --execute-keep-applied) KEEP_APPLIED=true ;;
    --execute-debug) DEBUG=true ;;
    *) echo 'Usage: JOBS=4 bash scripts/build_install_lruvec_l1s1nf.sh --execute'
       echo '       (--execute-keep-applied leaves linux/ at F1+C1+L1+L1s1+L1s1nf afterwards)'
       echo '       JOBS=4 [DEBUG_SRC=/root/build/lruvec_l1s1nf_debug] bash scripts/build_install_lruvec_l1s1nf.sh --execute-debug'
       exit 0 ;;
esac
[[ $# == 1 ]] || { echo 'One argument only' >&2; exit 2; }
[[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 1; }
BASE_LV=-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf
if [[ $DEBUG == true ]]; then
    LV=${BASE_LV}dbg
else
    LV=$BASE_LV
fi
RELEASE=6.6.8-cache-ext$LV
OUT=$ROOT/backups/$RELEASE
DEBUG_SRC=${DEBUG_SRC:-/root/build/lruvec_l1s1nf_debug}
[[ ! -e $OUT && ! -e /boot/vmlinuz-$RELEASE && ! -e /lib/modules/$RELEASE ]] || {
    echo "Existing archive/install; refusing overwrite: $RELEASE" >&2; exit 1;
}
if [[ $DEBUG == true ]]; then
    [[ ! -e $DEBUG_SRC ]] || { echo "DEBUG_SRC exists; refusing overwrite: $DEBUG_SRC" >&2; exit 1; }
    git -C linux rev-parse --git-dir > /dev/null ||
        { echo 'linux/ is not a git tree; cannot list its sources' >&2; exit 1; }
fi
# The blocks runner holds this lock for a whole comparison. Holding it here
# means no run is in progress, and none can start while the build loads the CPUs.
exec {RUN_LOCK}>/run/cache_ext_blocks_mglru.lock
flock -n "$RUN_LOCK" || { echo 'A blocks comparison is running; refusing to build' >&2; exit 1; }

L1=(python3 -B scripts/lruvec_l1s1nf.py)
"${L1[@]}" check-patch
APPLIED=false
restore_f1() {
    local status=$?
    if [[ $APPLIED == true && $KEEP_APPLIED != true ]]; then
        "${L1[@]}" revert-kernel --execute ||
            { echo 'ERROR: could not restore the F1 tree; linux/ is still F1+C1+L1+L1s1+L1s1nf' >&2; status=1; }
    fi
    exit "$status"
}
trap restore_f1 EXIT
"${L1[@]}" apply-kernel --execute
APPLIED=true

ARGS=(LLVM=1 CC=clang-17 LOCALVERSION=$LV)
mkdir "$OUT"
cp patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch \
   patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1.patch \
   patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1.patch \
   patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf.patch \
   results/analysis/native_shadow_ghost_c1/record.json "$OUT/"
cp results/analysis/lruvec_l1/record.json "$OUT/record_l1.json"
cp results/analysis/lruvec_l1s1/record.json "$OUT/record_l1s1.json"
cp results/analysis/lruvec_l1s1nf/record.json "$OUT/record_l1s1nf.json"
git -C linux diff > "$OUT/source.diff"

if [[ $DEBUG != true ]]; then
    SRC=$ROOT
    [[ $(make -s -C linux "${ARGS[@]}" kernelrelease) == "$RELEASE" ]]
    cp linux/.config "$OUT/config.before"
    make -C linux -j"${JOBS:-4}" "${ARGS[@]}" all 2>&1 | tee "$OUT/build.log"
    cmp linux/.config "$OUT/config.before"
    "${L1[@]}" check-source
    cp linux/vmlinux linux/System.map "$OUT/"
    "${L1[@]}" write-identity --output "$OUT"
    BUILD_DIR=linux
else
    # Copy the patched sources only (no build products), then restore linux/ at once.
    SRC=$DEBUG_SRC
    mkdir -p "$SRC/linux"
    git -C linux ls-files -z --cached --others --exclude-standard |
        rsync -a --from0 --ignore-missing-args --files-from=- linux/ "$SRC/linux/"
    "${L1[@]}" check-source --source-root "$SRC" --debug
    "${L1[@]}" revert-kernel --execute
    APPLIED=false
    cp linux/.config "$SRC/linux/.config"
    cp linux/.config "$OUT/config.base"
    "$SRC/linux/scripts/config" --file "$SRC/linux/.config" \
        --enable DEBUG_VM --enable DEBUG_LIST --enable PROVE_LOCKING \
        --enable DEBUG_ATOMIC_SLEEP --enable KASAN --enable KASAN_GENERIC \
        --enable KASAN_INLINE
    make -C "$SRC/linux" "${ARGS[@]}" olddefconfig 2>&1 | tee "$OUT/olddefconfig.log"
    for opt in DEBUG_VM DEBUG_LIST PROVE_LOCKING KASAN; do
        grep -qx "CONFIG_$opt=y" "$SRC/linux/.config" ||
            { echo "CONFIG_$opt did not stick in the debug config" >&2; exit 1; }
    done
    cp "$SRC/linux/.config" "$OUT/config.debug"
    [[ $(make -s -C "$SRC/linux" "${ARGS[@]}" kernelrelease) == "$RELEASE" ]]
    make -C "$SRC/linux" -j"${JOBS:-4}" "${ARGS[@]}" all 2>&1 | tee "$OUT/build.log"
    cmp "$SRC/linux/.config" "$OUT/config.debug"
    "${L1[@]}" check-source --source-root "$SRC" --debug
    cp "$SRC/linux/vmlinux" "$SRC/linux/System.map" "$OUT/"
    "${L1[@]}" write-identity --output "$OUT" --debug --source-root "$SRC"
    BUILD_DIR=$SRC/linux
fi
make -C "$BUILD_DIR" "${ARGS[@]}" modules_install 2>&1 | tee "$OUT/modules_install.log"
make -C "$BUILD_DIR" "${ARGS[@]}" install 2>&1 | tee "$OUT/install.log"
[[ -s /boot/vmlinuz-$RELEASE ]]
if [[ ! -s /boot/initrd.img-$RELEASE ]]; then update-initramfs -c -k "$RELEASE"; fi
update-grub
sha256sum /boot/vmlinuz-"$RELEASE" > "$OUT/installed-image.sha256"
date -u +%Y-%m-%dT%H:%M:%SZ > "$OUT/installed.txt"
printf 'Installed %s; archive %s. No reboot performed.\n' "$RELEASE" "$OUT"
