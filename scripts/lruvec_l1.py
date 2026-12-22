#!/usr/bin/env python3
"""L1 (policy lists in struct lruvec) on F1 + C1.

Plan: scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md; code: scripts/OPTION_A_L1_PROPOSAL.en.md.
The L1 kernel patch applies on top of the C1 kernel patch, the L1 policy patch on top of the
C1 policy patch. Patch checks, apply/revert on linux/ (F1 <-> F1+C1+L1), isolated policy
builds, kernel identity and the per-attach backend switch. Nothing here builds or installs a
kernel, reboots, or runs a workload; scripts/build_install_lruvec_l1.sh builds the kernel.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import native_shadow_c1 as c1

ROOT = c1.ROOT
f1 = c1.f1
read, write, digest = c1.read, c1.write, c1.digest
apply, check_hashes = c1.apply, c1.check_hashes

RECORD = ROOT/'results/analysis/lruvec_l1/record.json'
RELEASE = c1.RELEASE+'-l1'
RELEASE_DEBUG = RELEASE+'dbg'
ARCHIVE = ROOT/'backups'/RELEASE
ARCHIVE_DEBUG = ROOT/'backups'/RELEASE_DEBUG
KERNEL_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1.patch'
POLICY_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1_policy.patch'
# Existing files the L1 kernel patch changes (repo-relative).
KERNEL_FILES = ['linux/include/linux/cache_ext.h', 'linux/include/linux/memcontrol.h',
                'linux/include/linux/mm_inline.h', 'linux/include/linux/mm_types.h',
                'linux/include/linux/mmzone.h', 'linux/mm/Makefile', 'linux/mm/cache_ext.c',
                'linux/mm/cache_ext_ds.c', 'linux/mm/filemap.c', 'linux/mm/huge_memory.c',
                'linux/mm/internal.h', 'linux/mm/memcontrol.c', 'linux/mm/migrate.c',
                'linux/mm/mmzone.c', 'linux/mm/page_alloc.c', 'linux/mm/swap.c',
                'linux/mm/vmscan.c']
# Files the L1 kernel patch creates.
KERNEL_NEW_FILES = ['linux/include/linux/cache_ext_state.h', 'linux/mm/cache_ext_internal.h',
                    'linux/mm/cache_ext_lruvec.c']
POLICY_FILES = ['policies/cache_ext_lib.bpf.h', 'policies/cache_ext_s3fifo.bpf.c']
# Every file C1 or L1 touches, so both patches apply on one copy of F1.
STACK_KERNEL_FILES = sorted(set(c1.KERNEL_FILES) | set(KERNEL_FILES))
STACK_POLICY_FILES = sorted(set(c1.POLICY_FILES) | set(POLICY_FILES))
BACKEND_PARAM = Path('/sys/module/cache_ext/parameters/backend')
# Isolated policy builds. Each variant: (patches applied after C1's policy patch, make
# arguments, make target, extra source files copied in).
POLICY_VARIANTS = {
    # A/B object for both backends: C1 shadow build with the L1 accessor port.
    's3fifo_shadow_l1': (True, ['S3FIFO_GHOST_BACKEND=shadow'], 'cache_ext_s3fifo.out', []),
    # Accessor control arm (node backend only): the same build without the port.
    's3fifo_shadow_c1': (False, ['S3FIFO_GHOST_BACKEND=shadow'], 'cache_ext_s3fifo.out', []),
    # Window recalibration on L1 (plan §12.3): C1 audit build with the port.
    's3fifo_audit_l1': (True, ['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio',
                               'S3FIFO_SHADOW_AUDIT=1'], 'cache_ext_s3fifo.out', []),
    # FIFO: unchanged by C1 and L1; same object on both backends.
    'fifo': (False, [], 'cache_ext_fifo.out',
             ['policies/cache_ext_fifo.bpf.c', 'policies/cache_ext_fifo.c']),
    # Torture policy (plan §7.4); test-only.
    'torture': (False, [], 'cache_ext_l1_torture.out',
                ['policies/cache_ext_l1_torture.bpf.c', 'policies/cache_ext_l1_torture.c']),
}
TORTURE_WRAPPERS = {
    'torture_never': ['--mode', 'never'],
    'torture_partial8': ['--mode', 'partial', '--partial', '8'],
}


def _copy(files, dest, base=ROOT):
    for f in files:
        (dest/f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(Path(base)/f, dest/f)


def _absent(files, base):
    for f in files:
        if (Path(base)/f).exists():
            raise RuntimeError('File left behind after reverse: '+f)


def stack_hashes():
    """Hashes of F1+C1 and F1+C1+L1, computed on copies of F1. Used by write-record."""
    f1.check_sources()
    check_hashes(read(c1.RECORD)['patches'])
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        _copy(STACK_KERNEL_FILES, tmp)
        apply(tmp/'linux', c1.KERNEL_PATCH)
        out['base_sources'] = {f: digest(tmp/f) for f in KERNEL_FILES}
        apply(tmp/'linux', KERNEL_PATCH)
        out['l1_sources'] = {f: digest(tmp/f) for f in KERNEL_FILES+KERNEL_NEW_FILES}
        _copy(STACK_POLICY_FILES, tmp)
        apply(tmp, c1.POLICY_PATCH)
        out['base_sources'].update({f: digest(tmp/f) for f in POLICY_FILES})
        apply(tmp, POLICY_PATCH)
        out['l1_sources'].update({f: digest(tmp/f) for f in POLICY_FILES})
    return out


def write_record():
    """Create the L1 record once; refuses to overwrite (start a new revision by hand)."""
    if RECORD.exists():
        raise RuntimeError('Record exists; refusing overwrite: '+str(RECORD))
    h = stack_hashes()
    c1_rec = read(c1.RECORD)
    identity = dict(c1_rec['identity_sources'])
    identity.update({f: v for f, v in h['l1_sources'].items() if f.startswith('linux/')})
    rec = {
        'candidate': 'L1: policy lists in struct lruvec (lruvec backend, cache_ext.backend=1)',
        'base': 'F1 + C1 (Split v2 + G2 + G3 + F1 + C1)',
        'base_record': {str(c1.RECORD.relative_to(ROOT)): digest(c1.RECORD)},
        'candidate_release': RELEASE,
        'debug_release': RELEASE_DEBUG,
        'plan': 'scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md',
        'proposal': 'scripts/OPTION_A_L1_PROPOSAL.en.md',
        'patches': {KERNEL_PATCH: digest(ROOT/KERNEL_PATCH),
                    POLICY_PATCH: digest(ROOT/POLICY_PATCH)},
        'base_sources': h['base_sources'],
        'l1_sources': h['l1_sources'],
        # linux/ at F1+C1+L1: C1's identity set with the L1 versions, plus L1's files.
        'identity_sources': identity,
        'validation': {
            'patch_forward_reverse_exact': 'NOT_RUN (run check-patch)',
            'kernel_objects': 'NOT_RUN',
            'bpf_build_and_verifier_load': 'NOT_RUN',
            'smoke': 'NOT_RUN',
            'torture': 'NOT_RUN',
        },
        'revisions': [],
    }
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    write(RECORD, rec)
    return {'record': str(RECORD.relative_to(ROOT)), 'patches': list(rec['patches'])}


def check_patch():
    """F1 baseline and C1 patches unchanged, then C1+L1 exact forward and reverse on copies."""
    f1.check_sources()
    check_hashes(read(c1.RECORD)['patches'])
    rec = read(RECORD)
    check_hashes(rec['patches'])
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        _copy(STACK_KERNEL_FILES, tmp)
        apply(tmp/'linux', c1.KERNEL_PATCH)
        check_hashes({f: rec['base_sources'][f] for f in KERNEL_FILES}, tmp)
        apply(tmp/'linux', KERNEL_PATCH, dry_run=True)
        apply(tmp/'linux', KERNEL_PATCH)
        check_hashes({f: rec['l1_sources'][f] for f in KERNEL_FILES+KERNEL_NEW_FILES}, tmp)
        apply(tmp/'linux', KERNEL_PATCH, reverse=True)
        check_hashes({f: rec['base_sources'][f] for f in KERNEL_FILES}, tmp)
        _absent(KERNEL_NEW_FILES, tmp)

        _copy(STACK_POLICY_FILES, tmp)
        apply(tmp, c1.POLICY_PATCH)
        check_hashes({f: rec['base_sources'][f] for f in POLICY_FILES}, tmp)
        apply(tmp, POLICY_PATCH, dry_run=True)
        apply(tmp, POLICY_PATCH)
        check_hashes({f: rec['l1_sources'][f] for f in POLICY_FILES}, tmp)
        apply(tmp, POLICY_PATCH, reverse=True)
        check_hashes({f: rec['base_sources'][f] for f in POLICY_FILES}, tmp)
    return {'patches': list(rec['patches']), 'stack': 'F1 + C1 + L1',
            'forward_reverse_exact': 'PASS'}


def identity_sources(debug=False):
    """The debug build has its own .config (DEBUG_VM, lockdep, ...); it is hashed separately."""
    ident = dict(read(RECORD)['identity_sources'])
    if debug:
        ident.pop('linux/.config', None)
    return ident


def check_source(base=ROOT, debug=False):
    """The linux tree under @base is F1 + C1 + L1, nothing else."""
    check_hashes(identity_sources(debug), base)
    return {'source': 'F1 + C1 + L1'+' kernel patches', 'status': 'matched',
            'config_checked': not debug}


def apply_kernel():
    """linux/ from F1 to F1 + C1 + L1. On an L1 failure C1 is reverted again."""
    check_patch()
    applied = []
    try:
        for patch in [c1.KERNEL_PATCH, KERNEL_PATCH]:
            apply(ROOT/'linux', patch)
            applied.append(patch)
        return check_source()
    except Exception:
        for patch in reversed(applied):
            apply(ROOT/'linux', patch, reverse=True)
        raise


def revert_kernel():
    """linux/ from F1 + C1 + L1 back to F1."""
    check_source()
    apply(ROOT/'linux', KERNEL_PATCH, reverse=True)
    apply(ROOT/'linux', c1.KERNEL_PATCH, reverse=True)
    f1.check_sources()
    _absent(KERNEL_NEW_FILES, ROOT)
    return {'source': 'F1', 'status': 'restored'}


def write_identity(output, debug=False, source_root=ROOT):
    """@source_root holds the built linux/ tree (a separate copy for the debug build)."""
    output, source_root = Path(output), Path(source_root)
    if (output/'identity.json').exists():
        raise RuntimeError('Identity exists; refusing overwrite: '+str(output))
    check_source(source_root, debug)
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes',
                                     str(output/'vmlinux')], text=True)
    rec = read(RECORD)
    ident = dict(variant='Split_v2_G2_G3_F1_C1_L1'+('_debug' if debug else ''),
                 kernel_release=RELEASE_DEBUG if debug else RELEASE,
                 build_id=re.search(r'Build ID: ([0-9a-f]+)', notes)[1],
                 kernel_patch=rec['patches'],
                 sources=identity_sources(debug), debug=debug)
    if debug:
        ident['debug_config'] = digest(source_root/'linux/.config')
    write(output/'identity.json', ident)
    return ident


def build_policies(output, window):
    """Isolated builds of every variant; policies/*.out and policies/ sources stay as they are."""
    if not re.fullmatch(r'[1-9][0-9]{0,11}', str(window)):
        raise ValueError('window must be a positive integer (pages)')
    rec = read(RECORD)
    check_hashes(rec['patches'])
    check_hashes(read(c1.RECORD)['patches'])
    check_hashes({f: read(c1.RECORD)['base_sources'][f] for f in c1.POLICY_FILES})
    out = Path(output).resolve()
    out.mkdir(parents=True, exist_ok=False)
    extra = sorted({f for v in POLICY_VARIANTS.values() for f in v[3]})
    manifest = {'policy_patches': {p: digest(ROOT/p) for p in (c1.POLICY_PATCH, POLICY_PATCH)},
                'window_pages': int(window),
                'inputs': {f: digest(ROOT/f)
                           for f in c1.POLICY_FILES+c1.POLICY_INPUTS+extra},
                'variants': {}}
    for name, (port, args, target, files) in POLICY_VARIANTS.items():
        dest = out/name
        _copy(c1.POLICY_FILES+c1.POLICY_INPUTS+files, dest)
        apply(dest, c1.POLICY_PATCH)
        if port:
            apply(dest, POLICY_PATCH)
            check_hashes({f: rec['l1_sources'][f] for f in POLICY_FILES}, dest)
        make_args = args+(['S3FIFO_GHOST_WINDOW='+str(window)] if 's3fifo' in target else [])
        cmd = ['make', '-C', str(dest/'policies'), 'CLANG=clang-17', *make_args, target]
        with (dest/'build.log').open('w') as log:
            subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
        obj = target.replace('.out', '.bpf.o')
        manifest['variants'][name] = {
            'l1_policy_patch': port, 'make_args': make_args,
            'loader': str(dest/'policies'/target),
            'artifacts': {f: digest(dest/'policies'/f) for f in [obj, target]}}
    for name, argv in TORTURE_WRAPPERS.items():
        loader = out/'torture'/'policies'/'cache_ext_l1_torture.out'
        script = out/name/'policies'/'cache_ext_l1_torture.sh'
        script.parent.mkdir(parents=True, exist_ok=False)
        script.write_text('#!/bin/sh\n# Harness-compatible wrapper: fixed torture mode.\n'
                          'exec %s %s "$@"\n' % (loader, ' '.join(argv)))
        script.chmod(0o755)
        manifest['variants'][name] = {'wrapper': str(script), 'args': argv,
                                      'artifacts': {script.name: digest(script)}}
    write(out/'manifest.json', manifest)
    return {'manifest': str(out/'manifest.json'), 'variants': list(manifest['variants'])}


def backend(value=None):
    """Read or set cache_ext.backend for later attaches (0 node, 1 lruvec)."""
    if value is not None:
        if value not in ('0', '1'):
            raise ValueError('backend must be 0 or 1')
        BACKEND_PARAM.write_text(value+'\n')
    return {'backend': int(BACKEND_PARAM.read_text(), 0)}


def verify(configure=False):
    """Running kernel is an archived L1 build; MGLRU off and budget mode 1 as F1/C1."""
    release = os.uname().release
    if release not in (RELEASE, RELEASE_DEBUG):
        raise RuntimeError('Not an L1 kernel: '+release)
    debug = release == RELEASE_DEBUG
    archive = ARCHIVE_DEBUG if debug else ARCHIVE
    ident = read(archive/'identity.json')
    build = c1.note_build_id(Path('/sys/kernel/notes').read_bytes())
    if ident['kernel_release'] != release or ident['build_id'] != build:
        raise RuntimeError('L1 runtime/archive identity mismatch: '+build)
    expected = read(RECORD)['patches']
    check_hashes(expected)
    if ident['kernel_patch'] != expected or ident['sources'] != identity_sources(debug):
        raise RuntimeError(f'{release} build {build} differs from current L1 '
                           f'(expected patch SHA256 {expected[KERNEL_PATCH]}). '
                           'The release name is shared by pre-merge and merged builds.')
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes',
                                     str(archive/'vmlinux')], text=True)
    if re.search(r'Build ID: ([0-9a-f]+)', notes)[1] != build:
        raise RuntimeError('L1 symbol mismatch')
    m = Path('/sys/kernel/mm/lru_gen/enabled')
    b = Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        m.write_text('0\n')
        b.write_text('1\n')
    if int(m.read_text(), 0) != 0 or b.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU0/budget1; verify --configure')
    return dict(variant='L1', kernel_release=release, debug=debug,
                kernel_patch_sha256=expected[KERNEL_PATCH],
                build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0, budget_mode=1, backend=backend()['backend'],
                symbols=str(archive/'vmlinux'))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action', required=True)
    sub.add_parser('write-record', help='create results/analysis/lruvec_l1/record.json once')
    sub.add_parser('check-patch', help='F1 baseline + C1/L1 exact forward/reverse on copies')
    p = sub.add_parser('check-source', help='linux/ is F1 + C1 + L1')
    p.add_argument('--source-root', default=str(ROOT))
    p.add_argument('--debug', action='store_true', help='skip linux/.config (debug build)')
    for name in ['apply-kernel', 'revert-kernel']:
        sub.add_parser(name, help='modify linux/ in place').add_argument('--execute', action='store_true')
    p = sub.add_parser('write-identity')
    p.add_argument('--output', required=True)
    p.add_argument('--debug', action='store_true')
    p.add_argument('--source-root', default=str(ROOT),
                   help='directory holding the built linux/ (default: the repository)')
    p = sub.add_parser('build-policies')
    p.add_argument('--output', required=True)
    p.add_argument('--window', default='4000000', help='ghost_window in pages (default 4000000)')
    p = sub.add_parser('backend', help='read, or with --set write, cache_ext.backend')
    p.add_argument('--set', choices=['0', '1'])
    sub.add_parser('verify').add_argument('--configure', action='store_true')
    a = ap.parse_args()
    if a.action == 'write-record':
        result = write_record()
    elif a.action == 'check-patch':
        result = check_patch()
    elif a.action == 'check-source':
        result = check_source(Path(a.source_root), a.debug)
    elif a.action in ('apply-kernel', 'revert-kernel'):
        if not a.execute:
            result = {'action': a.action, 'execute': False}
        else:
            result = apply_kernel() if a.action == 'apply-kernel' else revert_kernel()
    elif a.action == 'write-identity':
        result = write_identity(a.output, a.debug, a.source_root)
    elif a.action == 'build-policies':
        result = build_policies(a.output, a.window)
    elif a.action == 'backend':
        result = backend(a.set)
    else:
        try:
            result = verify(a.configure)
        except RuntimeError as exc:
            ap.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
