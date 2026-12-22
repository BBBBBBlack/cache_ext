#!/usr/bin/env bash
set -Eeuo pipefail

ROOT=$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")
OUT="$ROOT/scripts"
BPF_C="$OUT/replay_io_diag.bpf.c"
BPF_O="$OUT/replay_io_diag.bpf.o"
SKEL="$OUT/replay_io_diag.skel.h"
LOADER_C="$OUT/replay_io_diag.c"
FILEMAP_OUTPUT_C="$OUT/filemap_spin_output.c"
LOADER="$OUT/replay_io_diag"

command -v clang >/dev/null
command -v bpftool >/dev/null
command -v cc >/dev/null
[[ -r /sys/kernel/btf/vmlinux ]]
[[ -r $ROOT/policies/vmlinux.h ]]
[[ -r /usr/local/include/bpf/libbpf.h ]]
[[ -r $ROOT/linux/tools/lib/bpf/libbpf.a ]]

clang -g -O2 -target bpf -D__TARGET_ARCH_x86 \
    -I"$ROOT/policies" -I/usr/local/include -I/usr/include/x86_64-linux-gnu \
    -Wall -Wno-unused-value -Wno-pointer-sign \
    -c "$BPF_C" -o "$BPF_O"
bpftool gen skeleton "$BPF_O" > "$SKEL.tmp"
mv "$SKEL.tmp" "$SKEL"
cc -g -O2 -Wall -Wextra -I"$OUT" -I/usr/local/include \
    "$LOADER_C" "$FILEMAP_OUTPUT_C" "$ROOT/linux/tools/lib/bpf/libbpf.a" \
    -o "$LOADER" -lelf -lz
[[ -x $LOADER ]]
printf 'Built %s\n' "$LOADER"
