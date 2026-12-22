#!/usr/bin/env bash
set -Eeuo pipefail
ROOT=$(realpath "$(dirname "${BASH_SOURCE[0]}")/..")
cd "$ROOT"
clang -g -O2 -target bpf -D__TARGET_ARCH_x86 -Ipolicies -I/usr/local/include \
  -I/usr/include/x86_64-linux-gnu -Wall -Werror -c scripts/filemap_holder.bpf.c -o scripts/filemap_holder.bpf.o
bpftool gen skeleton scripts/filemap_holder.bpf.o > scripts/filemap_holder.skel.h
cc -g -O2 -Wall -Wextra -Werror -I/usr/local/include scripts/filemap_holder.c \
  linux/tools/lib/bpf/libbpf.a -o scripts/filemap_holder -lelf -lz
