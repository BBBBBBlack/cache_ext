#!/usr/bin/env python3
"""Existing replay start gate + perf reference + optional sampled holder helper."""
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'bench'), str(ROOT/'blocks')]
from perf_monitor import PerfMonitor
from analyze_filemap_holder import analyze, read_events


class HolderMonitor(PerfMonitor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.helper = None; self.helper_log = None
        self.metadata['holder_diagnostic'] = os.environ['BLOCKS_HOLDER_PROFILE']
        self.metadata['holder_active_us'] = 1000
        self.metadata['holder_period_us'] = 100000
        self.metadata['holder_version'] = 'v2-preallocated-array-no-nested-spin-probes'

    def ack(self, expected):
        if not select.select([self.helper.stdout], [], [], 30)[0]:
            raise RuntimeError('holder helper acknowledgement timed out: '+expected)
        got = self.helper.stdout.readline().decode().strip()
        if got != expected:
            raise RuntimeError(f'holder helper {got!r}, expected {expected}; see holder.log')

    def start(self, pid):
        super().start(pid)
        if self.metadata['holder_diagnostic'] == 'reference':
            return
        backing = Path(sys.argv[sys.argv.index('--backing')+1])
        st = backing.stat()
        self.metadata['holder_backing'] = dict(path=str(backing), ino=st.st_ino, dev=st.st_dev)
        self.metadata['holder_scope'] = 'same backing xa_lock, all holders, replay TGID slowpath waits'
        (self.output/'holder.kallsyms').write_text(Path('/proc/kallsyms').read_text())
        command = [str(ROOT/'scripts/filemap_holder'), str(pid), str(backing), str(self.output), '1000', '100000']
        self.helper_log = (self.output/'holder.log').open('x')
        self.helper = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=self.helper_log)
        self.ack('ready'); self.metadata['holder_command'] = command; self.save()

    def enable(self):
        super().enable()
        if self.helper:
            self.helper.stdin.write(b'enable\n'); self.helper.stdin.flush(); self.ack('enabled')
            self.metadata['holder_enabled_ns'] = time.monotonic_ns(); self.save()

    def check(self, target):
        super().check(target)
        if self.helper and self.helper.poll() is not None:
            raise RuntimeError('holder helper exited during replay')

    def close(self, strict=False):
        if self.closed:
            return
        errors = []
        try:
            if self.helper:
                if self.helper.poll() is None:
                    self.helper.stdin.write(b'disable\n'); self.helper.stdin.flush(); self.ack('disabled')
                    self.helper.stdin.close(); self.helper.wait(timeout=15)
                if self.helper.returncode:
                    raise RuntimeError(f'holder helper exit {self.helper.returncode}')
                d = self.output
                report = analyze(read_events(d/'holder.events'), json.loads((d/'holder.counts.json').read_text()),
                                 json.loads((d/'holder.stacks.json').read_text()), (d/'holder.kallsyms').read_text())
                self.save_json(d/'holder.summary.json', report)
                if strict and (not report['counts']['released'] or not report['counts']['waits']):
                    raise RuntimeError('no sampled hold or wait intervals')
        except Exception as exc:
            errors.append(str(exc))
        finally:
            if self.helper and self.helper.poll() is None:
                self.helper.kill(); self.helper.wait()
            if self.helper_log:
                self.helper_log.close()
            super().close(strict=False)
        self.metadata['errors'].extend(errors)
        if strict and (not (self.output/'perf.data').is_file() or not (self.output/'perf.data').stat().st_size):
            self.metadata['errors'].append('missing/empty perf.data')
        self.metadata['status'] = 'failed' if self.metadata['errors'] else ('complete' if strict else 'aborted')
        self.save()
        if strict and self.metadata['errors']:
            raise RuntimeError('; '.join(self.metadata['errors']))


if __name__ == '__main__':
    if len(sys.argv) < 2 or sys.argv[1] != '--arm':
        raise SystemExit('internal wrapper; invoke through run_filemap_holder_minimal.py')
    import a_bench_blocks
    a_bench_blocks.PerfMonitor = HolderMonitor
    sys.argv = [str(ROOT/'bench/a_bench_blocks.py'), *sys.argv[2:]]
    if os.environ.get('BLOCKS_HOLDER_MAX_EVENTS'):
        sys.argv[sys.argv.index('--max-events')+1] = os.environ['BLOCKS_HOLDER_MAX_EVENTS']
    a_bench_blocks.main()
