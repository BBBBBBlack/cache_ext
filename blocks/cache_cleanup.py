"""File-scoped experiment cache hygiene; never drop global caches or delete data.

All calls belong outside the measured interval. DONTNEED is advisory, not a
promise of eviction or identical zone watermarks. The lock coordinates updated
benchmark managers, not arbitrary external readers or older benchmark scripts.
"""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import time


@contextmanager
def experiment_lock(path=Path('/run/cache_ext_blocks_cache.lock')):
    with Path(path).open('a') as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('another blocks experiment/preflight owns the cache cleanup lock') from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def own_files(config):
    files = {Path(config['backing']): True}
    if config.get('backing_seed'):
        files[Path(config['backing_seed'])] = True
    if config.get('binary_trace'):
        files[Path(config['binary_trace'])] = True
    # Raw sources are immutable inputs: advise clean pages, do not flush them.
    if config.get('feeder_source') == 'raw':
        for source in config['traces']:
            files[Path(source['path'])] = False
    return files


def startup_files(config, data_root=Path('/root/data')):
    """Legacy leftovers in the conventional managed roots, plus current files.

    No scan of result logs, databases, arbitrary .img files, or raw trace trees
    for eviction. Custom paths outside these roots are cleaned for the current
    arm only; historical custom paths need explicit operator cleanup.
    """
    root = Path(data_root)
    files = {p: True for p in (root / 'blocks_backing').glob('*/*/backing.img')}
    for dataset in ('msr', 'fiu', 'metastorage', 'baleen'):
        for p in (root / dataset).glob('**/.cache_ext_binary/*/*.bin'):
            files[p] = True
    cache = config.get('trace_cache_dir')
    if cache:
        for p in Path(cache).glob('*/*.bin'):
            files[p] = True
    files.update(own_files(config))
    # Do not follow directory symlinks into unowned trees.
    return {p: sync for p, sync in files.items()
            if not any(parent.is_symlink() for parent in p.parents)}


def discard(files, output, phase):
    """Flush selected writable artifacts, then advise their cache away.

    Missing paths are valid before initial preparation; other failures are
    recorded and fatal so a partially cleaned arm is not silently measured.
    """
    started = time.monotonic_ns()
    rows, errors, seen = [], [], set()
    for path, sync in sorted(files.items(), key=lambda item: str(item[0])):
        entry = dict(path=str(path), fsync=sync)
        fd = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('refusing non-regular cache cleanup target')
            identity = (info.st_dev, info.st_ino)
            entry.update(device=info.st_dev, inode=info.st_ino, bytes=info.st_size)
            if identity in seen:
                entry['status'] = 'duplicate_inode'
            else:
                if sync:
                    os.fsync(fd)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                seen.add(identity)
                entry['status'] = 'advised'
        except FileNotFoundError:
            entry['status'] = 'missing'
        except Exception as exc:
            entry.update(status='error', error=str(exc))
            errors.append(f'{path}: {exc}')
        finally:
            if fd is not None:
                os.close(fd)
        rows.append(entry)
    record = dict(phase=phase, files=rows, duration_ns=time.monotonic_ns()-started,
                  status='error' if errors else 'advised',
                  note='fsync + per-file DONTNEED; advisory, not verified eviction')
    with Path(output).open('a') as stream:
        stream.write(json.dumps(record) + '\n')
    if errors:
        raise RuntimeError('cache cleanup failed: ' + '; '.join(errors))
    return record
