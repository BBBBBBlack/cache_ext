"""Read-only input residency/host pressure snapshots. Never fault in input data."""
import ctypes
import os
from pathlib import Path
import re
import time


def input_residency(path):
    started = time.monotonic_ns()
    result = dict(path=str(path), monotonic_ns=started)
    address = None
    size = 0
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_longlong]
    libc.mmap.restype = ctypes.c_void_p
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    libc.mincore.restype = ctypes.c_int
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.munmap.restype = ctypes.c_int
    try:
        with Path(path).open('rb', buffering=0) as f:
            st = os.fstat(f.fileno())
            # Linux can return an all-resident vector for an unauthorized
            # caller. Do not mistake this privacy fallback for a measurement.
            if os.geteuid() not in (0, st.st_uid):
                raise PermissionError('residency check requires file owner or root')
            size = st.st_size
            page_size = os.sysconf('SC_PAGE_SIZE')
            pages = (size + page_size - 1) // page_size
            result.update(size_bytes=size, page_size=page_size, pages=pages,
                          file_identity=[st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns])
            if not size:
                result.update(resident_pages=0, resident_fraction=None, quarter_pages=[])
                return result
            address = libc.mmap(None, size, 1, 2, f.fileno(), 0)  # READ, PRIVATE; no populate
            if address == ctypes.c_void_p(-1).value:
                address = None
                raise OSError(ctypes.get_errno(), 'mmap input')
            vector = (ctypes.c_ubyte * pages)()
            if libc.mincore(address, size, vector):
                raise OSError(ctypes.get_errno(), 'mincore input')
            bits = bytes(vector).translate(bytes(i & 1 for i in range(256)))
            resident = bits.count(b'\x01')
            result.update(resident_pages=resident, resident_fraction=resident/pages,
                          quarter_pages=[dict(start_page=pages*i//4, end_page=pages*(i+1)//4,
                              resident_pages=bits[pages*i//4:pages*(i+1)//4].count(b'\x01'))
                              for i in range(4)])
    except (OSError, ValueError) as exc:
        result['error'] = str(exc)
    finally:
        if address is not None:
            libc.munmap(address, size)
        result['duration_ns'] = time.monotonic_ns() - started
    return result


def parse_zones(raw):
    zones = []
    current = None
    for line in raw.splitlines():
        match = re.match(r'Node\s+(\d+),\s+zone\s+(\S+)', line)
        if match:
            current = dict(node=int(match[1]), zone=match[2])
            zones.append(current)
        elif current is not None:
            parts = line.split()
            if parts[:2] == ['pages', 'free']:
                current['free_pages'] = int(parts[2])
            elif len(parts) == 2 and parts[0] in ('min', 'low', 'high', 'boost', 'managed', 'present'):
                current[parts[0] + '_pages'] = int(parts[1])
    return zones


def memory_environment():
    started = time.monotonic_ns()
    result = dict(monotonic_ns=started, errors={})
    def read(path):
        try:
            return Path(path).read_text()
        except OSError as exc:
            result['errors'][str(path)] = str(exc)
            return None
    raw = read('/proc/meminfo')
    result['meminfo_kb'] = ({k: int(v.split()[0]) for k, v in
        (line.split(':', 1) for line in raw.splitlines()) if k in
        ('MemTotal', 'MemFree', 'MemAvailable', 'Cached', 'Dirty', 'Writeback',
         'AnonPages', 'Slab', 'SReclaimable', 'SUnreclaim', 'Unevictable', 'Mlocked')}
        if raw is not None else None)
    raw = read('/proc/vmstat')
    result['vmstat'] = ({k: int(v) for k, v in (line.split() for line in raw.splitlines())
        if k.startswith(('pgscan', 'pgsteal', 'allocstall', 'compact_', 'workingset_refault'))
        or k in ('nr_dirty', 'nr_writeback', 'nr_free_pages', 'pgmajfault', 'pgpgin', 'pgpgout')}
        if raw is not None else None)
    raw = read('/proc/zoneinfo')
    result['zones'] = parse_zones(raw) if raw is not None else None
    result['memory_pressure'] = read('/proc/pressure/memory')
    result['sched_schedstats'] = read('/proc/sys/kernel/sched_schedstats')
    raw = read('/proc/self/cgroup')
    membership = next((line[3:] for line in (raw or '').splitlines() if line.startswith('0::')), None)
    result['feeder_cgroup'] = membership
    result['cgroup_ancestors'] = []
    if membership is not None:
        root = Path('/sys/fs/cgroup')
        group = root / membership.lstrip('/')
        while group == root or root in group.parents:
            values = {}
            for name in ('memory.current', 'memory.max', 'memory.high', 'memory.low',
                         'memory.min', 'memory.events', 'memory.stat', 'memory.pressure'):
                # Root lacks some memory controller files; that is expected.
                path = group/name
                if path.exists():
                    values[name] = read(path)
            result['cgroup_ancestors'].append(dict(path=str(group), values=values))
            if group == root:
                break
            group = group.parent
    result['duration_ns'] = time.monotonic_ns() - started
    return result


def checkpoint(binary, kind):
    return dict(kind=kind, monotonic_ns=time.monotonic_ns(),
                residency=input_residency(binary), environment=memory_environment())
