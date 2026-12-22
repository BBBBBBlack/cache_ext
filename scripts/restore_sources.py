#!/usr/bin/env python3
"""Prepare a Git checkout for L1s1 or L1s1nf. Never switch an existing checkout."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / 'patches/my_ycsb_cache_ext_v1.patch'
CONFIG = ROOT / 'scripts/configs/f1.config'


def git(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *args]).strip().decode()


def ensure_submodule(parent, name):
    path = parent / name
    entry = git(parent, 'ls-tree', 'HEAD', '--', name).split()
    if entry[:2] != ['160000', 'commit']:
        sys.exit(f'Missing submodule pin in {parent}/HEAD for {name}')
    pin = entry[2]
    if git(parent, 'ls-files', '-s', '--', name).split()[1:2] != [pin]:
        sys.exit(f'Staged submodule change for {path}. Use a fresh clone.')
    if not (path / '.git').exists():
        if path.exists() and any(path.iterdir()):
            sys.exit(f'Will not replace existing directory {path}')
        git(parent, 'submodule', 'update', '--init', '--checkout', '--', name)
    if Path(git(path, 'rev-parse', '--show-toplevel')) != path or git(path, 'rev-parse', 'HEAD') != pin:
        sys.exit(f'{path} must be at {pin}. Existing checkout left unchanged.')
    print(f'{name}  {pin}', flush=True)
    return path


def main():
    sources = json.loads((ROOT / 'results/analysis/reclaim_ref_transfer_f1/validation.json').read_text())['sources']
    data = CONFIG.read_bytes()
    if hashlib.sha256(data).hexdigest() != sources['linux/.config']:
        sys.exit('Saved kernel configuration differs from the F1 manifest.')
    linux = ensure_submodule(ROOT, 'linux')
    # Check the commit itself. Local unstaged edits can otherwise hide a stale gitlink.
    for file, expected in sources.items():
        if not file.startswith('linux/') or file == 'linux/.config':
            continue
        blob = subprocess.check_output(['git', '-C', str(linux), 'show', 'HEAD:' + file[6:]])
        if hashlib.sha256(blob).hexdigest() != expected:
            sys.exit(f'{file} differs from F1 in the pinned Linux commit. Push F1 and update the parent gitlink.')
    dest = linux / '.config'
    if dest.is_symlink() or (dest.exists() and dest.read_bytes() != data):
        sys.exit('Will not replace an existing different linux/.config or symlink.')
    if not dest.exists():
        with dest.open('xb') as out:
            out.write(data)
    subprocess.run([sys.executable, '-B', 'scripts/lruvec_l1s1nf.py', 'check-patch'], cwd=ROOT, check=True)
    leveldb = ensure_submodule(ROOT, 'leveldb')
    for sub in ('third_party/googletest', 'third_party/benchmark'):
        ensure_submodule(leveldb, sub)
    ycsb = ensure_submodule(ROOT, 'My-YCSB')
    if git(ycsb, 'rev-parse', 'HEAD') != 'df9f1a666c5c5ec97d62c6f7773876426c1d88c9':
        sys.exit('My-YCSB commit differs from the base of my_ycsb_cache_ext_v1.patch.')
    if not git(ycsb, 'status', '--porcelain', '-uall'):
        git(ycsb, 'apply', '--check', str(PATCH))
        git(ycsb, 'apply', str(PATCH))
    # A repeat invocation must never reapply the patch or discard local edits.
    git(ycsb, 'apply', '--reverse', '--check', str(PATCH))
    (ROOT / 'backups').mkdir(exist_ok=True)
    print('F1 and patch stack verified. My-YCSB patch present. Next run kernel syncconfig.')


if __name__ == '__main__':
    main()
