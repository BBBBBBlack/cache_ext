#!/usr/bin/env python3
"""L1 smoke (plan §7.3) and torture (plan §7.4) checks on an L1 kernel.

Plan: scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md. Run as root on the experiment host:

  python3 -B scripts/l1_checks.py smoke   --policy-build DIR [--run-id ID] [--execute]
  python3 -B scripts/l1_checks.py torture --policy-build DIR [--run-id ID] [--execute]

DIR is the output of `scripts/lruvec_l1.py build-policies`. Without --execute nothing runs:
the cases and commands are printed. With --execute each run writes a new directory
results/l1_checks/<suite>_<run_id>/ (an existing one is never reused) with one JSON per
case and summary.json. Smoke runs on the performance kernel (-l1), torture on the debug
kernel (-l1dbg); both refuse other kernels. Workloads are self-contained: files written
with O_DIRECT under a new data directory, read inside a cache_ext* cgroup with a memory
limit; before each case the files are written back and evicted from the page cache.
Nothing here builds, installs, reboots, or changes linux/ or policies/.

Reclaim-shortfall kernels (-l1s1, -l1s1dbg; scripts/L1_SHORTFALL_PROPOSAL.en.md): DIR is a
`scripts/lruvec_l1s1.py build-policies` output, and --shortfall-mode N (0, 1 or 2; default 0)
sets vmscan.cache_ext_shortfall_mode for the whole suite. The torture cases then also check the
set_forced_order probes (0 from init, -EALREADY for a second call, -EPERM from evict_folios), and
with mode 1 or 2 an S3FIFO case on the lruvec backend whose forced walk ran must have taken from
the policy's first list.

l1s1nf kernels (-l1s1nf, -l1s1nfdbg; scripts/L1_NODE_FREE_PROPOSAL.en.md): DIR is a
`scripts/lruvec_l1s1nf.py build-policies` output. There is no backend switch (every case runs on
the lruvec lists, so the smoke suite has no b0 cases) and no mode 0: --shortfall-mode is 1
(default) or 2. The smoke suite also loads the reject object (its list callback writes
folio->flags; the verifier must refuse it) and checks that the kernel refuses mode 0 and 3. An
S3FIFO case must end with cb_meta_missing 0 on its accounting lines.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
CG_ROOT = Path('/sys/fs/cgroup')
BACKEND_PARAM = Path('/sys/module/cache_ext/parameters/backend')
RELEASE = '6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1'
RELEASE_DEBUG = RELEASE+'dbg'
# Reclaim-shortfall increment (scripts/lruvec_l1s1.py).
RELEASE_L1S1 = RELEASE+'s1'
RELEASE_L1S1_DEBUG = RELEASE_L1S1+'dbg'
# l1s1 without the node backend (scripts/lruvec_l1s1nf.py).
RELEASE_L1S1NF = RELEASE+'s1nf'
RELEASE_L1S1NF_DEBUG = RELEASE_L1S1NF+'dbg'
REJECT_LINE = re.compile(r'^\[l1s1nf reject\] load=(-?\d+) verdict=(\w+)$', re.M)
EINVAL = 22
SHORTFALL_PARAM = Path('/sys/module/vmscan/parameters/cache_ext_shortfall_mode')
EALREADY, EPERM = 114, 1
# S3FIFO builds that set the forced-walk list order in init (l1s1 policy patch).
ORDER_VARIANTS = ('s3fifo_shadow_l1', 's3fifo_audit_l1')
ATTACH_MARKERS = ('Press Ctrl-C', '[L1 torture] attach=')
REGISTER_LINE = 'cache_ext: Registering struct ops'
# Kernel log lines that fail any case.
BAD_DMESG = re.compile(r'WARNING:|BUG:|KASAN|kernel BUG|Oops|general protection|'
                       r'list_(add|del) corruption|possible circular locking|'
                       r'inconsistent lock state|possible recursive locking|'
                       r'sleeping function called from invalid context|'
                       r'cache_ext L1 drain check FAILED|Out of memory|oom-kill')
DRAIN_LINE = re.compile(r'cache_ext L1 drain: memcg=\S+ nid=(\d+) moved=(\d+)(?: tagged_left=(\d+))?')


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested in scripts/tests/test_l1_checks.py)
# ---------------------------------------------------------------------------

def parse_kv(text):
    """'name value' lines -> {name: int}; other lines are ignored."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and re.fullmatch(r'-?\d+', parts[1]):
            out[parts[0]] = int(parts[1])
    return out


def delta(after, before, key):
    return after.get(key, 0) - before.get(key, 0)


def bad_lines(dmesg_lines):
    return [l for l in dmesg_lines if BAD_DMESG.search(l)]


def drain_lines(dmesg_lines):
    out = []
    for l in dmesg_lines:
        m = DRAIN_LINE.search(l)
        if m:
            out.append({'nid': int(m[1]), 'moved': int(m[2]),
                        'tagged_left': None if m[3] is None else int(m[3])})
    return out


def evaluate(case, r):
    """Checks for one case result @r (see run_case); returns {name: bool}."""
    c = {}
    st0, st1, st2 = r['stat_before'], r['stat_mid'], r['stat_after']
    ev0, ev2 = r['events_before'], r['events_after']
    c['no_bad_dmesg'] = not r['bad_dmesg']
    c['no_oom_kill'] = delta(ev2, ev0, 'oom_kill') == 0
    if 'data_cached_pages_before' in r:
        c['cold_start'] = r['data_cached_pages_before'] == 0
    expect = case.get('expect_attach', True)
    c['attach_as_expected'] = r['attached'] == expect
    if case.get('expect_first_failed') is not None:
        c['first_failed_list'] = r.get('first_failed_list') == case['expect_first_failed']
    if not expect:
        c['loader_exit_3'] = r.get('loader_exit') == 3
        return c
    c['loader_exit_0'] = all(code == 0 for code in r['loader_exits'])
    if case.get('cycles', 1) > 1:
        # One register line per real attach: catches cycles that never attached.
        c['all_cycles_attached'] = sum(REGISTER_LINE in l for l in r['dmesg']) == case['cycles']
    c['node_api_calls_0'] = delta(st2, st0, 'node_api_calls') == 0
    if case.get('workload') and case['backend'] == 1:
        c['managed_during_run'] = st1.get('l1_managed_pages', 0) > 0
    # After rmdir no stats remain, and whether detach still finds the memcg (and drains)
    # depends on offline_css timing (t1: it did). Check a drain only if one ran.
    if case['backend'] == 1 and case.get('action') == 'rmdir':
        drains = drain_lines(r['dmesg'])
        if drains:
            c['drain_no_tagged_left'] = all(d['tagged_left'] in (None, 0) for d in drains)
    if case['backend'] == 1 and case.get('action') != 'rmdir':
        c['managed_0_after_detach'] = st2.get('l1_managed_pages', 0) == 0
        drains = drain_lines(r['dmesg'])
        c['drain_logged'] = len(drains) > 0
        c['drain_no_tagged_left'] = all(d['tagged_left'] in (None, 0) for d in drains)
    if case.get('expect_policy_reclaim'):
        c['policy_reclaimed'] = delta(st2, st0, 'reclaimed_pages') > 0
    if case.get('expect_forced'):
        c['forced_pages_gt_0'] = delta(st2, st0, 'forced_pages') > 0
    if case.get('expect_short'):
        c['short_returns'] = delta(st2, st0, 'short_return_calls') > 0
    # Reclaim-shortfall kernels (-l1s1) only.
    mode = case.get('shortfall_mode')
    if mode is not None and mode != 2:
        c['no_retry_calls'] = delta(st2, st0, 'retry_calls') == 0
    if mode == 0:
        c['no_forced_first_scanned'] = delta(st2, st0, 'forced_first_scanned') == 0
    if case.get('expect_forced_order') and delta(st2, st0, 'forced_scanned') > 0:
        c['forced_from_first_list'] = delta(st2, st0, 'forced_first_scanned') > 0
    if r.get('cb_meta_missing') is not None:
        c['no_cb_meta_missing'] = r['cb_meta_missing'] == 0
    if case.get('expect_order_probes'):
        o, t = r.get('order') or {}, r.get('torture_stats') or {}
        c['order_init_0'] = o.get('order_init') == 0
        c['order_again_ealready'] = o.get('order_again') == -EALREADY
        # The late probe runs in the first evict_folios call, if there was one.
        c['order_late_eperm'] = o.get('order_late') == (-EPERM if t.get('evict_calls', 0) else 1)
    return c


def meta_missing(text):
    """Largest cb_meta_missing on the S3FIFO accounting lines of a loader log; None without one
    (FIFO, torture, or a pre-l1s1nf build)."""
    vals = [int(m[1]) for m in re.finditer(r'^\[S3FIFO accounting\].*\bcb_meta_missing=(\d+)', text, re.M)]
    return max(vals) if vals else None


def reject_result(exit_code, text):
    """Checks for the l1s1nf reject loader: exit 0 and a 'verdict=rejected' line with -EACCES."""
    m = None
    for m in REJECT_LINE.finditer(text):
        pass
    return {'reject_loader_exit_0': exit_code == 0,
            'verifier_rejected': bool(m) and m[2] == 'rejected' and int(m[1]) == -13}


def loader_attached(text):
    """True if one loader run's output shows a successful attach."""
    return any(m in text for m in ATTACH_MARKERS) and '[L1 torture] attach=fail' not in text


def torture_line(text):
    """Last '[L1 torture]' stats line of a loader log -> {key: int}."""
    out = {}
    for line in text.splitlines():
        if line.startswith('[L1 torture]') and 'init_calls=' in line:
            out = {k: int(v) for k, v in re.findall(r'(\w+)=(\d+)', line)}
    return out


def order_line(text):
    """Last '[L1 torture] ... order_init=' line of an l1s1 torture loader log -> {key: int}."""
    out = {}
    for line in text.splitlines():
        if line.startswith('[L1 torture]') and 'order_init=' in line:
            out = {k: int(v) for k, v in re.findall(r'(\w+)=(-?\d+)', line)}
    return out


def annotate_l1s1(cases, build, mode):
    """Per-case expectations on the -l1s1 kernels, from the policy build and the shortfall mode."""
    for case in cases:
        variant = build['variants'][case['variant']]
        case['shortfall_mode'] = mode
        if case['variant'].startswith('torture') and variant.get('l1s1_policy_patch'):
            case['expect_order_probes'] = True
        if (case['variant'] in ORDER_VARIANTS and variant.get('l1s1_policy_patch') and
                case['backend'] == 1 and mode in (1, 2)):
            case['expect_forced_order'] = True
    return cases


def loader_args(case, loader, limit_mb):
    """Loader arguments after --watch_dir/--cgroup_path. The S3FIFO loader refuses to start
    without --cgroup_size (bytes); pass memory.max, as bench/a_bench_blocks.py does."""
    args = list(case.get('loader_args', []))
    if Path(loader).name == 'cache_ext_s3fifo.out':
        args += ['--cgroup_size', str(limit_mb * 1024 * 1024)]
    return args


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

def smoke_cases(node=True):
    """@node: the kernel has the node backend (not on -l1s1nf): also the b0 cases."""
    cases = []
    for variant in ('fifo', 's3fifo_shadow_l1'):
        for backend in ((0, 1) if node else (1,)):
            cases.append(dict(name=f'{variant}_b{backend}', variant=variant, backend=backend,
                              workload='read2+dirty', expect_policy_reclaim=True))
    # The window recalibration needs the ported audit build on the lruvec backend (§7.3).
    cases.append(dict(name='s3fifo_audit_l1_b1', variant='s3fifo_audit_l1', backend=1,
                      workload='read1', expect_policy_reclaim=True))
    return cases


def torture_cases():
    return [
        dict(name='never_evict', variant='torture_never', backend=1, workload='read2',
             expect_forced=True),
        dict(name='partial_8_of_32', variant='torture_partial8', backend=1, workload='read2',
             expect_short=True, expect_policy_reclaim=True),
        dict(name='lists_8_fails', variant='torture', backend=1, workload=None,
             loader_args=['--mode', 'lists', '--lists', '8', '--seconds', '1'],
             expect_attach=False, expect_first_failed=8),
        dict(name='lists_7_cycles', variant='torture', backend=1, workload=None,
             loader_args=['--mode', 'lists', '--lists', '7', '--seconds', '1'], cycles=10),
        dict(name='truncate_fadvise', variant='fifo', backend=1, workload='read_bg',
             action='truncate_fadvise', expect_policy_reclaim=True),
        dict(name='compaction', variant='fifo', backend=1, workload='read_bg',
             action='compact'),
        dict(name='mlock_munlock', variant='fifo', backend=1, workload='read1',
             action='mlock'),
        dict(name='dirty_writeback', variant='fifo', backend=1, workload='dirty3',
             expect_policy_reclaim=True),
        dict(name='attach_detach_loop', variant='fifo', backend=1, workload='read_bg',
             cycles=20, cycle_seconds=2),
        dict(name='rmdir_resident', variant='fifo', backend=1, workload='read1',
             action='rmdir'),
    ]


# ---------------------------------------------------------------------------
# Host operations (only with --execute)
# ---------------------------------------------------------------------------

class Kmsg:
    """Kernel log records written after construction."""

    def __init__(self):
        self.fd = os.open('/dev/kmsg', os.O_RDONLY | os.O_NONBLOCK)
        os.lseek(self.fd, 0, os.SEEK_END)

    def read(self):
        lines = []
        while True:
            try:
                rec = os.read(self.fd, 8192)
            except BlockingIOError:
                break
            except OSError:          # EPIPE: records overwritten; keep reading
                continue
            if not rec:
                break
            text = rec.decode(errors='replace')
            lines.append(text.split(';', 1)[-1].rstrip('\n'))
        return lines

    def close(self):
        os.close(self.fd)


def read_text(p, default=''):
    try:
        return Path(p).read_text()
    except OSError:
        return default


def cg_stats(cg):
    return (parse_kv(read_text(cg/'memory.cache_ext_reclaim_stat')),
            parse_kv(read_text(cg/'memory.events')))


def make_cgroup(name, limit_mb):
    cg = CG_ROOT/name
    if cg.exists():
        raise RuntimeError('cgroup exists; refusing to reuse: '+str(cg))
    cg.mkdir()
    (cg/'memory.max').write_text(f'{limit_mb * 1024 * 1024}\n')
    if (cg/'memory.swap.max').exists():
        (cg/'memory.swap.max').write_text('0\n')
    return cg


def remove_cgroup(cg):
    for _ in range(50):
        try:
            cg.rmdir()
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.2)
    return False


def in_cgroup(cg, argv):
    """argv run as a process inside cgroup @cg."""
    return ['bash', '-c', 'echo $$ > "$1/cgroup.procs" && shift && exec "$@"', 'l1', str(cg),
            *argv]


def workload_argv(kind, data):
    files = sorted(str(p) for p in (data/'files').iterdir())
    dirty = str(data/'dirty.img')
    if kind == 'read1':
        return [['sh', '-c', 'cat "$@" > /dev/null', 'r', *files]]
    if kind == 'read2':
        return [['sh', '-c', 'cat "$@" > /dev/null; cat "$@" > /dev/null', 'r', *files]]
    if kind == 'read2+dirty':
        return [['sh', '-c', 'cat "$@" > /dev/null; cat "$@" > /dev/null', 'r', *files],
                ['dd', 'if=/dev/urandom', 'of='+dirty, 'bs=1M',
                 f'count={dirty_mb(data)}', 'conv=notrunc', 'status=none'],
                ['sync']]
    if kind == 'dirty3':
        dd = ['dd', 'if=/dev/urandom', 'of='+dirty, 'bs=1M', f'count={dirty_mb(data)}',
              'conv=notrunc', 'status=none']
        return [dd, dd, dd, ['sync']]
    if kind == 'read_bg':
        return [['sh', '-c', 'while :; do cat "$@" > /dev/null; done', 'r', *files]]
    raise ValueError(kind)


def data_files(data):
    return sorted((data/'files').iterdir()) + [data/'dirty.img']


def file_cache_pages(path):
    """Page-cache pages of @path that are resident (mincore over a shared read-only map;
    root may query any file). Mapping the file faults nothing in."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                          ctypes.c_int, ctypes.c_long]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    libc.mincore.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p]
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        if size == 0:
            return 0
        npages = -(-size // os.sysconf('SC_PAGE_SIZE'))
        addr = libc.mmap(None, size, 1, 1, fd, 0)  # PROT_READ, MAP_SHARED
        if addr in (None, ctypes.c_void_p(-1).value):
            raise OSError(ctypes.get_errno(), 'mmap '+str(path))
        try:
            vec = (ctypes.c_ubyte * npages)()
            if libc.mincore(addr, size, vec) != 0:
                raise OSError(ctypes.get_errno(), 'mincore '+str(path))
            return sum(b & 1 for b in vec)
        finally:
            libc.munmap(addr, size)
    finally:
        os.close(fd)


def drop_file_cache(data):
    """Write back and evict the data files' page cache; return the pages still resident.
    Every case reads the same files, and a removed cgroup's page cache outlives it
    (charged to the offline memcg), so without this later cases start warm and insert,
    and reclaim, less (smoke s2)."""
    paths = data_files(data)
    for path in paths:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    return sum(file_cache_pages(path) for path in paths)


def dirty_mb(data):
    return (data/'dirty.img').stat().st_size // (1024 * 1024)


def prepare_data(data, file_mb, nfiles=4):
    if data.exists():
        raise RuntimeError('data directory exists; choose a new run id: '+str(data))
    (data/'files').mkdir(parents=True)
    each = max(1, file_mb // nfiles)
    for i in range(nfiles):
        subprocess.run(['dd', 'if=/dev/urandom', f'of={data}/files/f{i}.img', 'bs=1M',
                        f'count={each}', 'oflag=direct', 'status=none'], check=True)
    subprocess.run(['dd', 'if=/dev/urandom', f'of={data}/dirty.img', 'bs=1M',
                    f'count={each}', 'oflag=direct', 'status=none'], check=True)


def read_from(path, offset):
    try:
        with open(path, 'rb') as f:
            f.seek(offset)
            return f.read().decode(errors='replace')
    except OSError:
        return ''


def start_loader(loader, args, cg, data, log_path):
    """Start a loader and wait until its own output shows the attach. All cycles of a case
    share one log, so only output written after this start counts: in torture t1 the
    cycle-1 marker made cycles 2-10 look attached at once, and they were interrupted
    before installing their SIGINT handler (exit -2, one attach instead of ten)."""
    start = log_path.stat().st_size if log_path.exists() else 0
    with open(log_path, 'ab') as log:
        p = subprocess.Popen([loader, '--watch_dir', str(data), '--cgroup_path', str(cg),
                              *args], stdout=log, stderr=subprocess.STDOUT,
                             start_new_session=True)
    deadline = time.time()+60
    while time.time() < deadline:
        if any(m in read_from(log_path, start) for m in ATTACH_MARKERS) or \
                p.poll() is not None:
            break
        time.sleep(0.2)
    return p, loader_attached(read_from(log_path, start))


def stop_loader(p):
    if p.poll() is None:
        p.send_signal(signal.SIGINT)
        try:
            p.wait(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
    return p.returncode


def action(kind, cg, data):
    files = sorted((data/'files').iterdir())
    if kind == 'truncate_fadvise':
        victim, other = files[-1], files[0]
        size_mb = victim.stat().st_size // (1024 * 1024)
        for _ in range(10):
            subprocess.run(in_cgroup(cg, ['truncate', '-s', '0', str(victim)]), check=True)
            subprocess.run(in_cgroup(cg, ['dd', 'if=/dev/urandom', f'of={victim}', 'bs=1M',
                                          f'count={size_mb}', 'conv=notrunc',
                                          'status=none']), check=True)
            fd = os.open(other, os.O_RDONLY)
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            os.close(fd)
            time.sleep(0.5)
    elif kind == 'compact':
        for _ in range(10):
            Path('/proc/sys/vm/compact_memory').write_text('1\n')
            time.sleep(1)
    elif kind == 'mlock':
        subprocess.run(in_cgroup(cg, [sys.executable, '-c', MLOCK_SNIPPET, str(files[0])]),
                       check=True)


# mlock 64 MiB of a managed file, touch it, munlock, touch again (torture: mlock_munlock).
MLOCK_SNIPPET = """
import ctypes, os, sys, time
libc = ctypes.CDLL(None, use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int,
                      ctypes.c_int, ctypes.c_long]
fd = os.open(sys.argv[1], os.O_RDONLY)
n = min(os.fstat(fd).st_size, 64 << 20)
addr = libc.mmap(None, n, 1, 1, fd, 0)  # PROT_READ, MAP_SHARED
if addr in (None, ctypes.c_void_p(-1).value):
    raise SystemExit('mmap failed %d' % ctypes.get_errno())
if libc.mlock(ctypes.c_void_p(addr), ctypes.c_size_t(n)) != 0:
    raise SystemExit('mlock failed %d' % ctypes.get_errno())
s = sum(ctypes.string_at(addr + i, 1)[0] for i in range(0, n, 4096))
time.sleep(2)
if libc.munlock(ctypes.c_void_p(addr), ctypes.c_size_t(n)) != 0:
    raise SystemExit('munlock failed %d' % ctypes.get_errno())
s += sum(ctypes.string_at(addr + i, 1)[0] for i in range(0, n, 4096))
libc.munmap(ctypes.c_void_p(addr), ctypes.c_size_t(n))
print('mlock ok', s)
"""


def run_case(case, build, data, out, limit_mb, kernel_debug, set_backend=True):
    """@set_backend: write cache_ext.backend for the case (the -l1s1nf kernel has no switch)."""
    variant = build['variants'][case['variant']]
    loader = variant.get('wrapper') or variant['loader']
    name = case['name']
    cached_before = drop_file_cache(data)
    if set_backend:
        BACKEND_PARAM.write_text(f"{case['backend']}\n")
    kmsg = Kmsg()
    cg = make_cgroup(f'cache_ext_l1_{name}', limit_mb)
    log_path = out/f'{name}.loader.log'
    args = loader_args(case, loader, limit_mb)
    r = {'case': case, 'loader': loader, 'loader_args': args, 'loader_exits': [],
         'attached': False, 'data_cached_pages_before': cached_before}
    r['stat_before'], r['events_before'] = cg_stats(cg)
    bg = None
    try:
        cycles = case.get('cycles', 1)
        if case.get('workload') == 'read_bg':
            bg = subprocess.Popen(in_cgroup(cg, workload_argv('read_bg', data)[0]),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        for i in range(cycles):
            p, attached = start_loader(loader, args, cg, data, log_path)
            r['attached'] = attached if i == 0 else (r['attached'] and attached)
            if not attached:
                r['loader_exit'] = p.wait(timeout=60)
                r['loader_exits'].append(r['loader_exit'])
                break
            if case.get('workload') and case['workload'] != 'read_bg':
                for argv in workload_argv(case['workload'], data):
                    subprocess.run(in_cgroup(cg, argv), check=True)
            if case.get('action') in ('truncate_fadvise', 'compact', 'mlock'):
                action(case['action'], cg, data)
            if case.get('cycle_seconds'):
                time.sleep(case['cycle_seconds'])
            elif case.get('workload') == 'read_bg' and not case.get('action'):
                time.sleep(20)
            if i == cycles-1:
                r['stat_mid'], _ = cg_stats(cg)
            if case.get('action') == 'rmdir':
                # The loader stays attached while the (now empty) cgroup is removed.
                r['rmdir_ok'] = remove_cgroup(cg)
            code = stop_loader(p)
            r['loader_exits'].append(code)
            r['loader_exit'] = code
        r.setdefault('stat_mid', {})
    finally:
        if bg is not None:
            os.killpg(bg.pid, signal.SIGTERM)
            bg.wait()
        if case.get('action') != 'rmdir':
            r['stat_after'], r['events_after'] = cg_stats(cg)
            r['rmdir_ok'] = remove_cgroup(cg)
        else:
            r['stat_after'], r['events_after'] = {}, {}
        time.sleep(1)
        r['dmesg'] = kmsg.read()
        kmsg.close()
    r['bad_dmesg'] = bad_lines(r['dmesg'])
    r['torture_stats'] = torture_line(read_text(log_path))
    r['first_failed_list'] = r['torture_stats'].get('first_failed_list')
    r['order'] = order_line(read_text(log_path))
    r['cb_meta_missing'] = meta_missing(read_text(log_path))
    if case.get('action') == 'rmdir':
        # Stats of a removed cgroup are gone; keep the attach/dmesg checks only.
        r['stat_after'] = {'l1_managed_pages': 0}
        r['events_after'] = dict(r['events_before'])
    r['checks'] = evaluate(case, r)
    if case.get('action') == 'rmdir':
        r['checks']['rmdir_ok'] = bool(r.get('rmdir_ok'))
    r['verdict'] = 'PASS' if all(r['checks'].values()) else 'FAIL'
    (out/f'{name}.json').write_text(json.dumps(r, indent=2)+'\n')
    return r


def run_reject(build, out):
    """l1s1nf: load the reject object (never attached); the verifier must refuse it."""
    loader = build['variants']['reject']['loader']
    p = subprocess.run([loader], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       timeout=120)
    (out/'reject.loader.log').write_text(p.stdout)
    checks = reject_result(p.returncode, p.stdout)
    r = {'case': 'verifier_rejects_folio_write', 'loader': loader, 'loader_exit': p.returncode,
         'checks': checks, 'verdict': 'PASS' if all(checks.values()) else 'FAIL'}
    (out/'verifier_rejects_folio_write.json').write_text(json.dumps(r, indent=2)+'\n')
    return r


def run_switch_check(out, mode):
    """l1s1nf: the kernel refuses shortfall modes 0 and 3 and keeps @mode."""
    checks = {}
    for bad in ('0', '3'):
        try:
            SHORTFALL_PARAM.write_text(bad+'\n')
            refused = False
        except OSError as e:
            refused = e.errno == EINVAL
        checks[f'mode_{bad}_refused'] = refused
    checks['mode_kept'] = read_text(SHORTFALL_PARAM).strip() == str(mode)
    r = {'case': 'switch_refuses_0', 'checks': checks,
         'verdict': 'PASS' if all(checks.values()) else 'FAIL'}
    (out/'switch_refuses_0.json').write_text(json.dumps(r, indent=2)+'\n')
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('suite', choices=['smoke', 'torture'])
    ap.add_argument('--policy-build', required=True, help='lruvec_l1.py build-policies output')
    ap.add_argument('--run-id', default=time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
    ap.add_argument('--data-dir', help='default /root/data/l1_checks/<suite>_<run_id>')
    ap.add_argument('--file-mb', type=int, default=1024, help='total size of the read files')
    ap.add_argument('--limit-mb', type=int, default=256, help='memory.max of each cgroup')
    ap.add_argument('--cases', help='comma-separated subset of case names')
    ap.add_argument('--shortfall-mode', type=int, choices=[0, 1, 2],
                    help='-l1s1 kernels: vmscan.cache_ext_shortfall_mode for the suite (default 0); '
                         '-l1s1nf kernels: 1 (default) or 2')
    ap.add_argument('--execute', action='store_true')
    a = ap.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*', a.run_id):
        sys.exit('Invalid run id')
    build_dir = Path(a.policy_build).resolve()
    out = ROOT/'results/l1_checks'/f'{a.suite}_{a.run_id}'
    data = Path(a.data_dir or f'/root/data/l1_checks/{a.suite}_{a.run_id}')
    manifest = build_dir/'manifest.json'
    build = json.loads(manifest.read_text()) if manifest.exists() else None
    nf = bool(build and build.get('kernel_increment') == 'l1s1nf')
    l1s1 = nf or bool(build and build.get('kernel_increment') == 'l1s1')
    cases = smoke_cases(node=not nf) if a.suite == 'smoke' else torture_cases()
    if a.cases:
        want = set(a.cases.split(','))
        cases = [c for c in cases if c['name'] in want]
        if len(cases) != len(want):
            sys.exit('Unknown case in --cases')
    if a.shortfall_mode is not None and not l1s1:
        sys.exit('--shortfall-mode needs a lruvec_l1s1.py or lruvec_l1s1nf.py build-policies output')
    if nf and a.shortfall_mode == 0:
        sys.exit('--shortfall-mode 0 does not exist on -l1s1nf (1 or 2)')
    mode = a.shortfall_mode if a.shortfall_mode is not None else (1 if nf else 0)
    if l1s1:
        cases = annotate_l1s1(cases, build, mode)
    if not a.execute:
        print(json.dumps({'suite': a.suite, 'output': str(out), 'data': str(data),
                          'policy_build': str(build_dir), 'limit_mb': a.limit_mb,
                          'file_mb': a.file_mb, 'cases': cases, 'execute': False}, indent=2))
        return
    if os.geteuid() != 0:
        sys.exit('Run as root')
    if nf:
        want_release = RELEASE_L1S1NF if a.suite == 'smoke' else RELEASE_L1S1NF_DEBUG
    elif l1s1:
        want_release = RELEASE_L1S1 if a.suite == 'smoke' else RELEASE_L1S1_DEBUG
    else:
        want_release = RELEASE if a.suite == 'smoke' else RELEASE_DEBUG
    if os.uname().release != want_release:
        sys.exit(f'{a.suite} with this policy build needs kernel {want_release}, '
                 f'running {os.uname().release}')
    if out.exists():
        sys.exit('Output directory exists; choose a new run id: '+str(out))
    if build is None:
        sys.exit('No manifest.json in '+str(build_dir))
    helper = ('scripts/lruvec_l1s1nf.py' if nf else 'scripts/lruvec_l1s1.py' if l1s1 else
              'scripts/lruvec_l1.py')
    old_mode = read_text(SHORTFALL_PARAM).strip() if l1s1 else ''
    if l1s1:
        SHORTFALL_PARAM.write_text(f'{mode}\n')
    kernel = subprocess.run([sys.executable, '-B', str(ROOT/helper), 'verify',
                             '--configure'], stdout=subprocess.PIPE, text=True)
    if kernel.returncode:
        if old_mode:
            SHORTFALL_PARAM.write_text(old_mode+'\n')
        sys.exit(kernel.returncode)
    out.mkdir(parents=True)
    (out/'kernel.json').write_text(kernel.stdout)
    prepare_data(data, a.file_mb)
    old_backend = read_text(BACKEND_PARAM).strip()
    results = []
    try:
        if nf and a.suite == 'smoke' and not a.cases:
            for r in (run_switch_check(out, mode), run_reject(build, out)):
                print(f"[case] {r['case']} {r['verdict']} "
                      f"{[k for k, v in r['checks'].items() if not v]}", flush=True)
                results.append({'case': r['case'], 'verdict': r['verdict'],
                                'failed_checks': [k for k, v in r['checks'].items() if not v]})
        for case in cases:
            print(f"[case] {case['name']}", flush=True)
            r = run_case(case, build, data, out, a.limit_mb, a.suite == 'torture', set_backend=not nf)
            print(f"[case] {case['name']} {r['verdict']} "
                  f"{[k for k, v in r['checks'].items() if not v]}", flush=True)
            results.append({'case': case['name'], 'verdict': r['verdict'],
                            'failed_checks': [k for k, v in r['checks'].items() if not v]})
    finally:
        if old_backend:
            BACKEND_PARAM.write_text(old_backend+'\n')
        if old_mode:
            SHORTFALL_PARAM.write_text(old_mode+'\n')
    summary = {'suite': a.suite, 'run_id': a.run_id, 'kernel': os.uname().release,
               'boot_id': read_text('/proc/sys/kernel/random/boot_id').strip(),
               'policy_build': str(build_dir), 'limit_mb': a.limit_mb, 'file_mb': a.file_mb,
               **({'shortfall_mode': mode} if l1s1 else {}),
               'results': results,
               'verdict': 'PASS' if all(x['verdict'] == 'PASS' for x in results) else 'FAIL'}
    (out/'summary.json').write_text(json.dumps(summary, indent=2)+'\n')
    print(json.dumps(summary, indent=2))
    sys.exit(0 if summary['verdict'] == 'PASS' else 1)


if __name__ == '__main__':
    main()
