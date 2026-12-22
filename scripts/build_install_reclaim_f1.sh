#!/usr/bin/env bash
# Explicit build/install only; no boot selection or reboot.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
if [[ $# != 1 || ${1:-} != --execute ]]; then
    echo 'Usage: JOBS=4 bash scripts/build_install_reclaim_f1.sh --execute'
    exit 0
fi
[[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 1; }
RELEASE=6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1
OUT=$ROOT/backups/$RELEASE
[[ ! -e $OUT && ! -e /boot/vmlinuz-$RELEASE && ! -e /lib/modules/$RELEASE ]] || {
    echo "Existing archive/install; refusing overwrite: $RELEASE" >&2; exit 1;
}
python3 -B scripts/reclaim_f1_ab.py check-source
ARGS=(LLVM=1 CC=clang-17 LOCALVERSION=-budgetmode1-b1-delsplit2-g2-g3-f1)
[[ $(make -s -C linux "${ARGS[@]}" kernelrelease) == "$RELEASE" ]]
mkdir "$OUT"
cp linux/.config "$OUT/config.before"
git -C linux diff > "$OUT/source.diff"
make -C linux -j"${JOBS:-4}" "${ARGS[@]}" all 2>&1 | tee "$OUT/build.log"
cmp linux/.config "$OUT/config.before"
python3 -B scripts/reclaim_f1_ab.py check-source
cp linux/vmlinux linux/System.map "$OUT/"
python3 -B - "$OUT" <<'PY'
from pathlib import Path
import re,subprocess,sys
sys.path.insert(0,str(Path('scripts').resolve()))
from reclaim_f1_ab import sources,write,RELEASES
RELEASE=RELEASES['B']
out=Path(sys.argv[1])
notes=subprocess.check_output(['readelf','--debug-dump=no-follow-links','--notes',str(out/'vmlinux')],text=True)
write(out/'identity.json',dict(variant='Split_v2_G2_G3_F1',kernel_release=RELEASE,
      build_id=re.search(r'Build ID: ([0-9a-f]+)',notes)[1],sources=sources()))
PY
make -C linux "${ARGS[@]}" modules_install 2>&1 | tee "$OUT/modules_install.log"
make -C linux "${ARGS[@]}" install 2>&1 | tee "$OUT/install.log"
[[ -s /boot/vmlinuz-$RELEASE ]]
if [[ ! -s /boot/initrd.img-$RELEASE ]]; then update-initramfs -c -k "$RELEASE"; fi
update-grub
sha256sum /boot/vmlinuz-"$RELEASE" > "$OUT/installed-image.sha256"
date -u +%Y-%m-%dT%H:%M:%SZ > "$OUT/installed.txt"
printf 'Installed %s; archive %s. No reboot performed.\n' "$RELEASE" "$OUT"
