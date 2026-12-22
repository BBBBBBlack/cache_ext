#!/usr/bin/env python3
"""Build isolated scalar/G3 controls without replacing existing policy binaries."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--output', type=Path, required=True)
    args = ap.parse_args()
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    files = ['Makefile', 'cache_ext_s3fifo.bpf.c', 'cache_ext_s3fifo.c',
             'cache_ext_lib.bpf.h', 'vmlinux.h', 'dir_watcher.h',
             'dir_watcher.bpf.h', 'a_uapi.h']
    manifest = {'sources': {}, 'variants': {}}
    for f in files:
        manifest['sources'][f] = hashlib.sha256((ROOT/'policies'/f).read_bytes()).hexdigest()
    for mode in ['scalar', 'folio']:
        dest = out/mode
        dest.mkdir()
        for f in files:
            shutil.copy2(ROOT/'policies'/f, dest/f)
        cmd = ['make', '-C', str(dest), 'CLANG=clang-17', 'S3FIFO_GHOST_BACKEND=fifo',
               'S3FIFO_GHOST_KEY='+mode, 'cache_ext_s3fifo.out']
        with (dest/'build.log').open('w') as log:
            subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
        obj = dest/'cache_ext_s3fifo.bpf.o'
        dis = subprocess.check_output(['llvm-objdump-17', '-dr', str(obj)], text=True)
        (dest/'bpf.disasm.txt').write_text(dis)
        manifest['variants'][mode] = {
            f: hashlib.sha256((dest/f).read_bytes()).hexdigest()
            for f in ['cache_ext_s3fifo.bpf.o', 'cache_ext_s3fifo.out']}
    (out/'manifest.json').write_text(json.dumps(manifest, indent=2)+'\n')
    print(out/'manifest.json')

if __name__ == '__main__':
    main()
