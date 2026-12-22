#!/usr/bin/env python3
"""C1 (native shadow entries as the S3FIFO ghost) on the F1 kernel.

Patch checks, F1-tree apply/revert, isolated S3FIFO policy builds and kernel
identity. Nothing here builds or installs a kernel, reboots, or runs a
workload; scripts/build_install_native_shadow_c1.sh does the kernel build.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import ghost_g2_ab as common
import reclaim_f1_ab as f1
from audit_filemap_lock_coverage import note_build_id

ROOT = common.ROOT
RECORD = ROOT/'results/analysis/native_shadow_ghost_c1/record.json'
RELEASE = f1.RELEASES['B']+'-c1'
ARCHIVE = ROOT/'backups'/RELEASE
KERNEL_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch'
POLICY_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1_policy.patch'
KERNEL_FILES = ['linux/include/linux/mm_types.h', 'linux/include/linux/swap.h',
                'linux/mm/workingset.c', 'linux/mm/filemap.c']
POLICY_FILES = ['policies/cache_ext_lib.bpf.h', 'policies/cache_ext_s3fifo.bpf.c',
                'policies/cache_ext_s3fifo.c', 'policies/Makefile']
# (patch, directory it applies in with -p1, repo-relative files it touches)
PATCHES = [(KERNEL_PATCH, 'linux', KERNEL_FILES), (POLICY_PATCH, '.', POLICY_FILES)]
# Unpatched inputs copied next to the patched policy files for a build.
POLICY_INPUTS = ['policies/vmlinux.h', 'policies/dir_watcher.h',
                 'policies/dir_watcher.bpf.h', 'policies/a_uapi.h']
VARIANTS = {
    # C1: native shadows decide; no ghost store, no ghost record.
    'shadow': ['S3FIFO_GHOST_BACKEND=shadow'],
    # Kernel FIFO ghost decides as in F1; the shadow rule is only counted.
    'audit': ['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio', 'S3FIFO_SHADOW_AUDIT=1'],
    # A/B control: F1's kernel FIFO ghost, built from the same patched sources and compiler as
    # 'shadow'. Same preprocessor result as an F1 build (1-argument folio_added, no audit).
    'fifo': ['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio'],
}
read, write, digest = common.read, common.write, common.digest


def check_hashes(expected, base=ROOT):
    for f, h in expected.items():
        if digest(Path(base)/f) != h:
            raise RuntimeError('Hash mismatch: '+f)


def apply(directory, patch_file, reverse=False, dry_run=False):
    """Exact application only: no fuzz, no offsets, no reversed-patch guess."""
    cmd = ['patch', '-p1', '--fuzz=0', '--no-backup-if-mismatch', '--batch',
           '-d', str(directory), '-i', str(ROOT/patch_file), '-R' if reverse else '--forward']
    if dry_run:
        cmd.append('--dry-run')
    out = subprocess.run(cmd, text=True, capture_output=True)
    text = out.stdout+out.stderr
    if out.returncode or re.search(r'offset|fuzz|reversed|\.rej', text, re.I):
        raise RuntimeError('Patch did not apply exactly: '+patch_file+'\n'+text)


def check_patch():
    """F1 baseline unchanged, then exact forward and reverse on copies."""
    f1.check_sources()
    rec = read(RECORD)
    check_hashes(rec['patches'])
    check_hashes(rec['base_sources'])
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for patch_file, where, files in PATCHES:
            for f in files:
                (tmp/f).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT/f, tmp/f)
            apply(tmp/where, patch_file, dry_run=True)
            apply(tmp/where, patch_file)
            check_hashes({f: rec['c1_sources'][f] for f in files}, tmp)
            apply(tmp/where, patch_file, reverse=True)
            check_hashes({f: rec['base_sources'][f] for f in files}, tmp)
    return {'patches': list(rec['patches']), 'forward_reverse_exact': 'PASS'}


def check_source():
    """The linux tree is F1 plus the C1 kernel patch, nothing else."""
    check_hashes(read(RECORD)['identity_sources'])
    return {'source': 'F1 + C1 kernel patch', 'status': 'matched'}


def apply_kernel():
    check_patch()
    apply(ROOT/'linux', KERNEL_PATCH)
    return check_source()


def revert_kernel():
    check_source()
    apply(ROOT/'linux', KERNEL_PATCH, reverse=True)
    f1.check_sources()
    rec = read(RECORD)
    check_hashes({f: rec['base_sources'][f] for f in KERNEL_FILES})
    return {'source': 'F1', 'status': 'restored'}


def write_identity(output):
    output = Path(output)
    if (output/'identity.json').exists():
        raise RuntimeError('Identity exists; refusing overwrite: '+str(output))
    check_source()
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes',
                                     str(output/'vmlinux')], text=True)
    rec = read(RECORD)
    ident = dict(variant='Split_v2_G2_G3_F1_C1', kernel_release=RELEASE,
                 build_id=re.search(r'Build ID: ([0-9a-f]+)', notes)[1],
                 kernel_patch=rec['patches'], sources=rec['identity_sources'])
    write(output/'identity.json', ident)
    return ident


def build_policies(output, window):
    """Isolated S3FIFO C1 builds; policies/*.out and policies/ sources stay as in F1."""
    if not re.fullmatch(r'[1-9][0-9]{0,11}', str(window)):
        raise ValueError('window must be a positive integer (pages)')
    rec = read(RECORD)
    check_hashes(rec['patches'])
    check_hashes({f: rec['base_sources'][f] for f in POLICY_FILES})
    out = Path(output).resolve()
    out.mkdir(parents=True, exist_ok=False)
    manifest = {'policy_patch': {POLICY_PATCH: digest(ROOT/POLICY_PATCH)}, 'window_pages': int(window),
                'inputs': {f: digest(ROOT/f) for f in POLICY_FILES+POLICY_INPUTS},
                'variants': {}}
    for name, args in VARIANTS.items():
        dest = out/name
        for f in POLICY_FILES+POLICY_INPUTS:
            (dest/f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT/f, dest/f)
        apply(dest, POLICY_PATCH)
        check_hashes({f: rec['c1_sources'][f] for f in POLICY_FILES}, dest)
        cmd = ['make', '-C', str(dest/'policies'), 'CLANG=clang-17', *args,
               'S3FIFO_GHOST_WINDOW='+str(window), 'cache_ext_s3fifo.out']
        with (dest/'build.log').open('w') as log:
            subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
        obj = dest/'policies/cache_ext_s3fifo.bpf.o'
        if shutil.which('llvm-objdump-17'):
            dis = subprocess.check_output(['llvm-objdump-17', '-dr', str(obj)], text=True)
            (dest/'bpf.disasm.txt').write_text(dis)
        manifest['variants'][name] = {
            'make_args': args+['S3FIFO_GHOST_WINDOW='+str(window)],
            'loader': str(dest/'policies/cache_ext_s3fifo.out'),
            'artifacts': {f: digest(dest/'policies'/f)
                          for f in ['cache_ext_s3fifo.bpf.o', 'cache_ext_s3fifo.out']}}
    write(out/'manifest.json', manifest)
    return {'manifest': str(out/'manifest.json'), 'variants': list(VARIANTS)}


def verify(configure=False):
    """Running kernel is the archived C1 build; MGLRU off and budget mode 1 as F1."""
    ident = read(ARCHIVE/'identity.json')
    build = note_build_id(Path('/sys/kernel/notes').read_bytes())
    if (os.uname().release != RELEASE or ident['kernel_release'] != RELEASE or
            ident['build_id'] != build or ident['sources'] != read(RECORD)['identity_sources']):
        raise RuntimeError('C1 runtime/archive identity mismatch')
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes',
                                     str(ARCHIVE/'vmlinux')], text=True)
    if re.search(r'Build ID: ([0-9a-f]+)', notes)[1] != build:
        raise RuntimeError('C1 symbol mismatch')
    m, b = Path('/sys/kernel/mm/lru_gen/enabled'), Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        m.write_text('0\n')
        b.write_text('1\n')
    if int(m.read_text(), 0) != 0 or b.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU0/budget1; verify --configure')
    return dict(variant='C1', kernel_release=RELEASE, build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0, budget_mode=1, symbols=str(ARCHIVE/'vmlinux'))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action', required=True)
    sub.add_parser('check-patch', help='F1 baseline + exact forward/reverse on copies')
    sub.add_parser('check-source', help='linux/ is F1 + the C1 kernel patch')
    for name in ['apply-kernel', 'revert-kernel']:
        sub.add_parser(name, help='modify linux/ in place').add_argument('--execute', action='store_true')
    p = sub.add_parser('write-identity')
    p.add_argument('--output', required=True)
    p = sub.add_parser('build-policies')
    p.add_argument('--output', required=True)
    p.add_argument('--window', default='4000000', help='ghost_window in pages (default 4000000)')
    sub.add_parser('verify').add_argument('--configure', action='store_true')
    a = ap.parse_args()
    if a.action == 'check-patch':
        result = check_patch()
    elif a.action == 'check-source':
        result = check_source()
    elif a.action in ('apply-kernel', 'revert-kernel'):
        if not a.execute:
            result = {'action': a.action, 'execute': False}
        else:
            result = apply_kernel() if a.action == 'apply-kernel' else revert_kernel()
    elif a.action == 'write-identity':
        result = write_identity(a.output)
    elif a.action == 'build-policies':
        result = build_policies(a.output, a.window)
    else:
        result = verify(a.configure)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
