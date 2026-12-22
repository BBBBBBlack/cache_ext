#!/usr/bin/env python3
"""Export the current F1 working trees and L1s1 build inputs without Git history."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ['.gitignore', '.tours', ':(top,glob)*.md', ':(top,glob)*.sh',
           'bench', 'blocks', 'eval', 'patches', 'policies', 'scripts', 'utils',
           'results/analysis', 'backups/source_snapshots']
REPOS = ['linux', 'My-YCSB', 'leveldb', 'leveldb/third_party/benchmark',
         'leveldb/third_party/googletest', 'fio']


def working_files(repo, paths=()):
    # A missing submodule must not silently resolve to its parent's repository.
    git = ['git', '-C', str(ROOT / repo)]
    top = subprocess.check_output(git + ['rev-parse', '--show-toplevel'], text=True)
    if Path(top.strip()) != ROOT / repo:
        raise SystemExit(f'Not an initialized repository: {repo}')
    names = subprocess.check_output(git + ['ls-files', '-z', '--cached', '--others',
                                           '--exclude-standard', '--', *paths])
    for name in names.split(b'\0'):
        if name:
            path = Path(repo) / os.fsdecode(name)
            # Skip gitlink directories and locally deleted files. Keep symlinks intact.
            if (ROOT / path).is_symlink() or (ROOT / path).is_file():
                yield str(path)


def main():
    subprocess.run([sys.executable, '-B', 'scripts/lruvec_l1s1.py', 'check-patch'],
                   cwd=ROOT, check=True)
    files = set(working_files('.', PROJECT))
    for repo in REPOS:
        files.update(working_files(repo))
    # This input is ignored inside the separate kernel repository.
    files.add('linux/.config')
    required = {'policies/vmlinux.h', 'results/analysis/reclaim_ref_transfer_f1/validation.json',
                'results/analysis/native_shadow_ghost_c1/record.json',
                'results/analysis/lruvec_l1/record.json', 'results/analysis/lruvec_l1s1/record.json'}
    if required - files:
        raise SystemExit(f'Missing build inputs: {sorted(required - files)}')
    dist = ROOT / 'dist'
    dist.mkdir(exist_ok=True)
    archive = dist / 'cache_ext.tar.zst'
    with tempfile.TemporaryDirectory(dir=dist) as tmp:
        output = Path(tmp) / archive.name
        subprocess.run(['tar', '--zstd', '-cf', str(output), '--no-recursion',
                        '--transform=flags=rh;s,^,cache_ext/,', '--null', '-T', '-'],
                       cwd=ROOT, input=b'\0'.join(map(os.fsencode, sorted(files))) + b'\0', check=True)
        output.replace(archive)
    checksum = subprocess.check_output(['sha256sum', archive.name], cwd=dist)
    (dist / (archive.name + '.sha256')).write_bytes(checksum)
    print(f'{archive} ({len(files)} files)\n{checksum.decode().strip()}')


if __name__ == '__main__':
    main()
