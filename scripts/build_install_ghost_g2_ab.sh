#!/usr/bin/env bash
# Build both variants before rebooting; no automatic boot selection or reboot.
set -Eeuo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$ROOT"
if [[ $# != 2 || ${2:-} != --execute || ! ${1:-} =~ ^[AB]$ ]]; then
    echo 'Usage: bash scripts/build_install_ghost_g2_ab.sh A|B --execute'
    exit 0
fi
[[ $EUID == 0 ]] || { echo 'Run as root' >&2; exit 1; }
VARIANT=$1
SUFFIX=-budgetmode1-b1-delsplit2
[[ $VARIANT != B ]] || SUFFIX+=-g2
RELEASE=6.6.8-cache-ext${SUFFIX}
OUT=$ROOT/backups/$RELEASE
[[ ! -e $OUT && ! -e /boot/vmlinuz-$RELEASE && ! -e /lib/modules/$RELEASE ]] || {
    echo "Archive/install exists; refusing overwrite: $RELEASE" >&2; exit 1;
}
python3 -B scripts/ghost_g2_ab.py source --variant "$VARIANT" --execute
ARGS=(LLVM=1 CC=clang-17 LOCALVERSION="$SUFFIX")
[[ $(make -s -C linux "${ARGS[@]}" kernelrelease) == "$RELEASE" ]]
mkdir "$OUT"
cp linux/.config "$OUT/config.before"
git -C linux diff > "$OUT/source.diff"
make -C linux -j"${JOBS:-$(nproc)}" "${ARGS[@]}" all 2>&1 | tee "$OUT/build.log"
cmp linux/.config "$OUT/config.before"
python3 -B scripts/ghost_g2_ab.py check-source --variant "$VARIANT"
cp linux/vmlinux linux/System.map "$OUT/"
python3 -B - "$VARIANT" "$RELEASE" "$OUT" <<'PY'
import json,re,subprocess,sys
from pathlib import Path
sys.path.insert(0,str(Path('scripts').resolve()))
from ghost_g2_ab import sources, RELEASES
v,release,out=sys.argv[1:];out=Path(out)
notes=subprocess.check_output(['readelf','--debug-dump=no-follow-links','--notes',str(out/'vmlinux')],text=True)
build=re.search(r'Build ID: ([0-9a-f]+)',notes)[1]
other=out.parent/RELEASES['B' if v=='A' else 'A']/'identity.json'
if other.exists():assert build != json.loads(other.read_text())['build_id']
(out/'identity.json').write_text(json.dumps(dict(variant=f'Split_v2_ghost_G2_{v}',
    kernel_release=release,build_id=build,sources=sources(v)),indent=2)+'\n')
PY
make -C linux "${ARGS[@]}" modules_install 2>&1 | tee "$OUT/modules_install.log"
make -C linux "${ARGS[@]}" install 2>&1 | tee "$OUT/install.log"
[[ -s /boot/vmlinuz-$RELEASE ]]
if [[ ! -s /boot/initrd.img-$RELEASE ]]; then update-initramfs -c -k "$RELEASE"; fi
update-grub
sha256sum /boot/vmlinuz-"$RELEASE" > "$OUT/installed-image.sha256"
date -u +%Y-%m-%dT%H:%M:%SZ > "$OUT/installed.txt"
printf 'Installed %s; archive %s. No reboot performed.\n' "$RELEASE" "$OUT"
