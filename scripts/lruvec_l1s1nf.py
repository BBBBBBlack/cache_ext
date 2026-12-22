#!/usr/bin/env python3
"""L1s1nf: l1s1 without the node backend, folio list callbacks, shortfall mode 1 by default.

Proposal: scripts/L1_NODE_FREE_PROPOSAL.en.md. The l1s1nf kernel patch applies on top of the
l1s1 kernel patch, the l1s1nf policy patch on top of the l1s1 policy patch. Same commands as
scripts/lruvec_l1s1.py for the F1 + C1 + L1 + L1s1 + L1s1nf stack, without `backend` (the
cache_ext.backend parameter is gone; every cgroup uses the lruvec lists). `shortfall` accepts
1 (default: capped forced walk in the policy's list order) and 2 (ask the policy once more
first); the kernel refuses 0. Nothing here builds or installs a kernel, reboots, or runs a
workload; scripts/build_install_lruvec_l1s1nf.sh builds the kernel.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

import lruvec_l1s1 as s1

l1 = s1.l1
c1 = s1.c1
f1 = s1.f1
ROOT = s1.ROOT
read, write, digest = s1.read, s1.write, s1.digest
apply, check_hashes = s1.apply, s1.check_hashes

RECORD = ROOT/'results/analysis/lruvec_l1s1nf/record.json'
RELEASE = c1.RELEASE+'-l1s1nf'
RELEASE_DEBUG = RELEASE+'dbg'
ARCHIVE = ROOT/'backups'/RELEASE
ARCHIVE_DEBUG = ROOT/'backups'/RELEASE_DEBUG
KERNEL_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf.patch'
POLICY_PATCH = 'patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf_policy.patch'
# Files the l1s1nf kernel patch changes that C1, L1 and L1s1 leave at F1.
KERNEL_EXTRA_FILES = ['linux/include/linux/btf_ids.h', 'linux/include/linux/pagemap.h',
                      'linux/kernel/bpf/verifier.c']
# Every file the l1s1nf kernel patch changes (all exist at F1 + C1 + L1 + L1s1).
KERNEL_FILES = sorted(KERNEL_EXTRA_FILES+[
    'linux/include/linux/cache_ext.h', 'linux/include/linux/cache_ext_state.h',
    'linux/include/linux/memcontrol.h', 'linux/include/linux/mm_types.h',
    'linux/mm/cache_ext.c', 'linux/mm/cache_ext_ds.c', 'linux/mm/cache_ext_internal.h',
    'linux/mm/cache_ext_lruvec.c', 'linux/mm/filemap.c', 'linux/mm/memcontrol.c',
    'linux/mm/migrate.c', 'linux/mm/page_alloc.c', 'linux/mm/vmscan.c'])
FIFO_FILES = ['policies/cache_ext_fifo.bpf.c', 'policies/cache_ext_fifo.c']
TORTURE_FILES = s1.TORTURE_FILES
# Existing files the l1s1nf policy patch changes, and the files it creates.
POLICY_FILES = ['policies/cache_ext_fifo.bpf.c', 'policies/cache_ext_l1_torture.bpf.c',
                'policies/cache_ext_lib.bpf.h', 'policies/cache_ext_s3fifo.bpf.c',
                'policies/cache_ext_s3fifo.c']
POLICY_NEW_FILES = ['policies/cache_ext_l1s1nf_reject.bpf.c', 'policies/cache_ext_l1s1nf_reject.c']
# Policy files copied for one isolated build: every file a policy patch of the stack touches.
BUILD_POLICY_FILES = sorted(set(c1.POLICY_FILES) | set(s1.STACK_POLICY_FILES) | set(FIFO_FILES) |
                            set(TORTURE_FILES))
SHORTFALL_PARAM = s1.SHORTFALL_PARAM
BACKEND_PARAM = l1.BACKEND_PARAM
# Isolated policy builds, every one with the C1, L1, L1s1 and L1s1nf policy patches (the list
# callbacks take the folio, so FIFO needs the ported header too): (make arguments, target).
# Variant names the A/B runner already knows are kept.
POLICY_VARIANTS = {
    # A/B object; init sets the forced-walk order (small, then main).
    's3fifo_shadow_l1': (['S3FIFO_GHOST_BACKEND=shadow'], 'cache_ext_s3fifo.out'),
    # Same build without the order call: the forced walk splits by list size.
    's3fifo_shadow_l1_idorder': (['S3FIFO_GHOST_BACKEND=shadow', 'S3FIFO_FORCED_ORDER=0'],
                                 'cache_ext_s3fifo.out'),
    # Window recalibration build, with the order call.
    's3fifo_audit_l1': (['S3FIFO_GHOST_BACKEND=fifo', 'S3FIFO_GHOST_KEY=folio',
                         'S3FIFO_SHADOW_AUDIT=1'], 'cache_ext_s3fifo.out'),
    # FIFO: one list, no order call; only the callback signature changed.
    'fifo': ([], 'cache_ext_fifo.out'),
    # Torture policy with the set_forced_order probes.
    'torture': ([], 'cache_ext_l1_torture.out'),
    # Negative test: its callback writes folio->flags; the verifier must refuse it (§8).
    'reject': ([], 'cache_ext_l1s1nf_reject.out'),
}
TORTURE_WRAPPERS = s1.TORTURE_WRAPPERS


def _l1s1_stack(tmp):
    """F1 + C1 + L1 + L1s1 kernel and policy files under @tmp, plus the F1 files and FIFO
    sources that only l1s1nf changes, checked against the l1s1 record."""
    rec = read(s1.RECORD)
    s1._l1_stack(tmp)
    apply(tmp/'linux', s1.KERNEL_PATCH)
    apply(tmp, s1.POLICY_PATCH)
    check_hashes({f: rec['l1s1_sources'][f] for f in s1.KERNEL_FILES+s1.POLICY_FILES}, tmp)
    # cache_ext_s3fifo.c is a C1 policy file, already copied and patched above.
    l1._copy(KERNEL_EXTRA_FILES+FIFO_FILES, tmp)


def stack_hashes():
    """Hashes of the files l1s1nf changes, at F1+C1+L1+L1s1 and with L1s1nf. For write-record."""
    s1.check_patch()
    out = {}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        _l1s1_stack(tmp)
        l1._absent(POLICY_NEW_FILES, tmp)
        out['base_sources'] = {f: digest(tmp/f) for f in KERNEL_FILES+POLICY_FILES}
        apply(tmp/'linux', KERNEL_PATCH)
        apply(tmp, POLICY_PATCH)
        out['l1s1nf_sources'] = {f: digest(tmp/f) for f in KERNEL_FILES+POLICY_FILES+POLICY_NEW_FILES}
    return out


def write_record():
    """Create the l1s1nf record once; refuses to overwrite (start a new revision by hand)."""
    if RECORD.exists():
        raise RuntimeError('Record exists; refusing overwrite: '+str(RECORD))
    h = stack_hashes()
    s1_rec = read(s1.RECORD)
    identity = dict(s1_rec['identity_sources'])
    identity.update({f: v for f, v in h['l1s1nf_sources'].items() if f.startswith('linux/')})
    rec = {
        'candidate': 'L1s1nf: l1s1 without the node backend (folio list callbacks, '
                     'bpf_cache_ext_folio_meta_add_return), shortfall mode 0 removed',
        'base': 'F1 + C1 + L1 + L1s1',
        'base_record': {str(s1.RECORD.relative_to(ROOT)): digest(s1.RECORD)},
        'base_patches': {**s1_rec['base_patches'], **s1_rec['patches']},
        'candidate_release': RELEASE,
        'debug_release': RELEASE_DEBUG,
        'proposal': 'scripts/L1_NODE_FREE_PROPOSAL.en.md',
        'patches': {KERNEL_PATCH: digest(ROOT/KERNEL_PATCH),
                    POLICY_PATCH: digest(ROOT/POLICY_PATCH)},
        'base_sources': h['base_sources'],
        'l1s1nf_sources': h['l1s1nf_sources'],
        # linux/ at F1+C1+L1+L1s1+L1s1nf: l1s1's identity set with the l1s1nf versions,
        # plus verifier.c and btf_ids.h.
        'identity_sources': identity,
        'validation': {
            'patch_forward_reverse_exact': 'NOT_RUN (run check-patch)',
            'kernel_objects': 'NOT_RUN',
            'unit_tests': 'NOT_RUN (scripts/tests/test_l1s1nf_reclaim.py needs cc)',
            'bpf_build_and_verifier_load': 'NOT_RUN',
            'verifier_reject_object': 'NOT_RUN',
            'smoke': 'NOT_RUN',
            'torture': 'NOT_RUN',
        },
        'revisions': [],
    }
    RECORD.parent.mkdir(parents=True, exist_ok=True)
    write(RECORD, rec)
    return {'record': str(RECORD.relative_to(ROOT)), 'patches': list(rec['patches'])}


def check_patch():
    """The l1s1 stack checks, then the l1s1nf increments exact forward and reverse on copies."""
    s1.check_patch()
    rec = read(RECORD)
    s1_rec = read(s1.RECORD)
    check_hashes(rec['patches'])
    check_hashes(s1_rec['patches'])
    if rec['base_patches'] != {**s1_rec['base_patches'], **s1_rec['patches']}:
        raise RuntimeError('l1s1nf record was written against other l1s1 or L1 patches')
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        _l1s1_stack(tmp)
        check_hashes(rec['base_sources'], tmp)
        for directory, patch, files, new in [(tmp/'linux', KERNEL_PATCH, KERNEL_FILES, []),
                                             (tmp, POLICY_PATCH, POLICY_FILES, POLICY_NEW_FILES)]:
            l1._absent(new, tmp)
            apply(directory, patch, dry_run=True)
            apply(directory, patch)
            check_hashes({f: rec['l1s1nf_sources'][f] for f in files+new}, tmp)
            apply(directory, patch, reverse=True)
            check_hashes({f: rec['base_sources'][f] for f in files}, tmp)
            l1._absent(new, tmp)
    return {'patches': list(rec['base_patches'])+list(rec['patches']),
            'stack': 'F1 + C1 + L1 + L1s1 + L1s1nf', 'forward_reverse_exact': 'PASS'}


def identity_sources(debug=False):
    """The debug build has its own .config; it is hashed separately."""
    ident = dict(read(RECORD)['identity_sources'])
    if debug:
        ident.pop('linux/.config', None)
    return ident


def check_source(base=ROOT, debug=False):
    """The linux tree under @base is F1 + C1 + L1 + L1s1 + L1s1nf, nothing else."""
    check_hashes(identity_sources(debug), base)
    return {'source': 'F1 + C1 + L1 + L1s1 + L1s1nf kernel patches', 'status': 'matched',
            'config_checked': not debug}


STACK = s1.STACK+[KERNEL_PATCH]


def apply_kernel():
    """linux/ from F1 to F1 + C1 + L1 + L1s1 + L1s1nf. On a failure the applied patches are
    reverted."""
    check_patch()
    applied = []
    try:
        for patch in STACK:
            apply(ROOT/'linux', patch)
            applied.append(patch)
        return check_source()
    except Exception:
        for patch in reversed(applied):
            apply(ROOT/'linux', patch, reverse=True)
        raise


def revert_kernel():
    """linux/ from F1 + C1 + L1 + L1s1 + L1s1nf back to F1."""
    check_source()
    for patch in reversed(STACK):
        apply(ROOT/'linux', patch, reverse=True)
    f1.check_sources()
    l1._absent(l1.KERNEL_NEW_FILES, ROOT)
    # The files only l1s1nf changes are back at their F1 state.
    check_hashes({f: read(RECORD)['base_sources'][f] for f in KERNEL_EXTRA_FILES})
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
    ident = dict(variant='Split_v2_G2_G3_F1_C1_L1_L1s1_L1s1nf'+('_debug' if debug else ''),
                 kernel_release=RELEASE_DEBUG if debug else RELEASE,
                 build_id=re.search(r'Build ID: ([0-9a-f]+)', notes)[1],
                 kernel_patch=rec['patches'], base_kernel_patch=rec['base_patches'],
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
    check_hashes(read(s1.RECORD)['patches'])
    check_hashes(read(l1.RECORD)['patches'])
    check_hashes(read(c1.RECORD)['patches'])
    check_hashes({f: read(c1.RECORD)['base_sources'][f] for f in c1.POLICY_FILES})
    out = Path(output).resolve()
    out.mkdir(parents=True, exist_ok=False)
    patches = (c1.POLICY_PATCH, l1.POLICY_PATCH, s1.POLICY_PATCH, POLICY_PATCH)
    manifest = {'policy_patches': {p: digest(ROOT/p) for p in patches},
                'kernel_increment': 'l1s1nf',
                'window_pages': int(window),
                'inputs': {f: digest(ROOT/f) for f in BUILD_POLICY_FILES+c1.POLICY_INPUTS},
                'variants': {}}
    for name, (args, target) in POLICY_VARIANTS.items():
        dest = out/name
        l1._copy(BUILD_POLICY_FILES+c1.POLICY_INPUTS, dest)
        for p in patches:
            apply(dest, p)
        check_hashes({f: rec['l1s1nf_sources'][f] for f in POLICY_FILES+POLICY_NEW_FILES}, dest)
        make_args = args+(['S3FIFO_GHOST_WINDOW='+str(window)] if 's3fifo' in target else [])
        cmd = ['make', '-C', str(dest/'policies'), 'CLANG=clang-17', *make_args, target]
        with (dest/'build.log').open('w') as log:
            subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
        obj = target.replace('.out', '.bpf.o')
        manifest['variants'][name] = {
            'l1_policy_patch': True, 'l1s1_policy_patch': True, 'l1s1nf_policy_patch': True,
            'make_args': make_args, 'loader': str(dest/'policies'/target),
            'artifacts': {f: digest(dest/'policies'/f) for f in [obj, target]}}
    for name, argv in TORTURE_WRAPPERS.items():
        loader = out/'torture'/'policies'/'cache_ext_l1_torture.out'
        script = out/name/'policies'/'cache_ext_l1_torture.sh'
        script.parent.mkdir(parents=True, exist_ok=False)
        script.write_text('#!/bin/sh\n# Harness-compatible wrapper: fixed torture mode.\n'
                          'exec %s %s "$@"\n' % (loader, ' '.join(argv)))
        script.chmod(0o755)
        manifest['variants'][name] = {'wrapper': str(script), 'args': argv, 'l1s1_policy_patch': True,
                                      'l1s1nf_policy_patch': True,
                                      'artifacts': {script.name: digest(script)}}
    write(out/'manifest.json', manifest)
    return {'manifest': str(out/'manifest.json'), 'variants': list(manifest['variants'])}


def shortfall(value=None):
    """Read or set vmscan.cache_ext_shortfall_mode (1 capped ordered walk, 2 retry first)."""
    if value is not None:
        if value not in ('1', '2'):
            raise ValueError('shortfall mode must be 1 or 2 (mode 0 is gone on l1s1nf)')
        SHORTFALL_PARAM.write_text(value+'\n')
    return {'shortfall_mode': int(SHORTFALL_PARAM.read_text(), 0)}


def verify(configure=False):
    """Running kernel is an archived l1s1nf build; MGLRU off and budget mode 1 as F1/C1/L1."""
    release = os.uname().release
    if release not in (RELEASE, RELEASE_DEBUG):
        raise RuntimeError('Not an L1s1nf kernel: '+release)
    debug = release == RELEASE_DEBUG
    archive = ARCHIVE_DEBUG if debug else ARCHIVE
    ident = read(archive/'identity.json')
    build = c1.note_build_id(Path('/sys/kernel/notes').read_bytes())
    if ident['kernel_release'] != release or ident['build_id'] != build:
        raise RuntimeError('L1s1nf runtime/archive identity mismatch: '+build)
    rec = read(RECORD)
    check_hashes(rec['patches'])
    check_hashes(rec['base_patches'])
    if (ident['kernel_patch'] != rec['patches'] or ident.get('base_kernel_patch') != rec['base_patches'] or
            ident['sources'] != identity_sources(debug)):
        raise RuntimeError(f'{release} build {build} differs from the current l1s1nf record '
                           f'(expected patch SHA256 {rec["patches"][KERNEL_PATCH]}).')
    notes = subprocess.check_output(['readelf', '--debug-dump=no-follow-links', '--notes',
                                     str(archive/'vmlinux')], text=True)
    if re.search(r'Build ID: ([0-9a-f]+)', notes)[1] != build:
        raise RuntimeError('L1s1nf symbol mismatch')
    if BACKEND_PARAM.exists():
        raise RuntimeError('cache_ext.backend exists; the running kernel still has the node backend')
    m = Path('/sys/kernel/mm/lru_gen/enabled')
    b = Path('/sys/module/vmscan/parameters/cache_ext_budget_mode')
    if configure:
        m.write_text('0\n')
        b.write_text('1\n')
    if int(m.read_text(), 0) != 0 or b.read_text().strip() != '1':
        raise RuntimeError('Requires MGLRU0/budget1; verify --configure')
    return dict(variant='L1S1NF', kernel_release=release, debug=debug,
                kernel_patch_sha256=rec['patches'][KERNEL_PATCH],
                base_kernel_patch_sha256=rec['base_patches'][s1.KERNEL_PATCH],
                build_id=build,
                boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                mglru=0, budget_mode=1,
                shortfall_mode=shortfall()['shortfall_mode'],
                symbols=str(archive/'vmlinux'))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest='action', required=True)
    sub.add_parser('write-record', help='create results/analysis/lruvec_l1s1nf/record.json once')
    sub.add_parser('check-patch', help='l1s1 stack checks + l1s1nf exact forward/reverse on copies')
    p = sub.add_parser('check-source', help='linux/ is F1 + C1 + L1 + L1s1 + L1s1nf')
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
    p = sub.add_parser('shortfall', help='read, or with --set write, vmscan.cache_ext_shortfall_mode')
    p.add_argument('--set', choices=['1', '2'])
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
    elif a.action == 'shortfall':
        result = shortfall(a.set)
    else:
        try:
            result = verify(a.configure)
        except RuntimeError as exc:
            ap.error(str(exc))
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
