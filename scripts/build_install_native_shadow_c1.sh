#!/usr/bin/env bash
# C1 on F1: apply patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch to linux/, build,
# archive and install 6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1,
# then restore the F1 tree so F1 scripts (check-source) keep working.
# Explicit build/install only; no boot selection or reboot.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
KEEP_APPLIED=false
case "${1:-}" in
    --execute) ;;
    --execute-keep-applied) KEEP_APPLIED=true ;;
    *) echo 'Usage: JOBS=4 bash scripts/build_install_native_shadow_c1.sh --execute'
       echo '       (--execute-keep-applied leaves linux/ at F1+C1 afterwards)'
       exit 0 ;;
esac
[[ $# == 1 ]] || { echo 'One argument only' >&2; exit 2; }
[[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 1; }
RELEASE=6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1
OUT=$ROOT/backups/$RELEASE
[[ ! -e $OUT && ! -e /boot/vmlinuz-$RELEASE && ! -e /lib/modules/$RELEASE ]] || {
    echo "Existing archive/install; refusing overwrite: $RELEASE" >&2; exit 1;
}
# The blocks runner holds this lock for a whole comparison. Holding it here
# means no run is in progress, and none can start while the build loads the CPUs.
exec {RUN_LOCK}>/run/cache_ext_blocks_mglru.lock
flock -n "$RUN_LOCK" || { echo 'A blocks comparison is running; refusing to build' >&2; exit 1; }

C1=(python3 -B scripts/native_shadow_c1.py)
"${C1[@]}" check-patch
APPLIED=false
restore_f1() {
    local status=$?
    if [[ $APPLIED == true && $KEEP_APPLIED != true ]]; then
        "${C1[@]}" revert-kernel --execute ||
            { echo 'ERROR: could not restore the F1 tree; linux/ is still F1+C1' >&2; status=1; }
    fi
    exit "$status"
}
trap restore_f1 EXIT
"${C1[@]}" apply-kernel --execute
APPLIED=true

ARGS=(LLVM=1 CC=clang-17 LOCALVERSION=-budgetmode1-b1-delsplit2-g2-g3-f1-c1)
[[ $(make -s -C linux "${ARGS[@]}" kernelrelease) == "$RELEASE" ]]
mkdir "$OUT"
cp linux/.config "$OUT/config.before"
cp patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch results/analysis/native_shadow_ghost_c1/record.json "$OUT/"
git -C linux diff > "$OUT/source.diff"
make -C linux -j"${JOBS:-4}" "${ARGS[@]}" all 2>&1 | tee "$OUT/build.log"
cmp linux/.config "$OUT/config.before"
"${C1[@]}" check-source
cp linux/vmlinux linux/System.map "$OUT/"
"${C1[@]}" write-identity --output "$OUT"
make -C linux "${ARGS[@]}" modules_install 2>&1 | tee "$OUT/modules_install.log"
make -C linux "${ARGS[@]}" install 2>&1 | tee "$OUT/install.log"
[[ -s /boot/vmlinuz-$RELEASE ]]
if [[ ! -s /boot/initrd.img-$RELEASE ]]; then update-initramfs -c -k "$RELEASE"; fi
update-grub
sha256sum /boot/vmlinuz-"$RELEASE" > "$OUT/installed-image.sha256"
date -u +%Y-%m-%dT%H:%M:%SZ > "$OUT/installed.txt"
printf 'Installed %s; archive %s. No reboot performed.\n' "$RELEASE" "$OUT"
