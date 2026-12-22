#!/usr/bin/env python3
"""Short disposable two-thread page-cache smoke test; no policy claims."""
import argparse
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
import threading
import time
from analyze_filemap_holder import analyze, read_events


def run(output):
    output.mkdir(parents=True, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryFile(dir='/tmp') as backing, (output/'helper.log').open('x') as log:
        backing.truncate(32*1024*1024)
        # /proc/self/fd is resolved by the parent stat and by the child as
        # /proc/PARENT/fd, retaining the disposable file throughout the capture.
        path = f'/proc/{os.getpid()}/fd/{backing.fileno()}'
        (output/'holder.kallsyms').write_text(Path('/proc/kallsyms').read_text())
        p = subprocess.Popen([str(root/'scripts/filemap_holder'), str(os.getpid()), path,
                              str(output), '1000', '100000'], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=log)
        def ack(want):
            if not select.select([p.stdout], [], [], 30)[0] or p.stdout.readline().strip() != want:
                raise RuntimeError('integration helper not ready; see '+str(output/'helper.log'))
        try:
            ack(b'ready'); p.stdin.write(b'enable\n'); p.stdin.flush(); ack(b'enabled')
            deadline = time.monotonic()+3; errors = []
            def worker(offset):
                try:
                    fd = backing.fileno(); i = offset
                    while time.monotonic() < deadline:
                        pos = (i % 256)*131072
                        os.pread(fd, 131072, pos)
                        os.posix_fadvise(fd, pos, 131072, os.POSIX_FADV_DONTNEED)
                        i += 17
                except Exception as exc: errors.append(str(exc))
            threads = [threading.Thread(target=worker, args=(i,)) for i in (0, 7)]
            for t in threads: t.start()
            for t in threads: t.join()
            if errors: raise RuntimeError(str(errors))
            p.stdin.write(b'disable\n'); p.stdin.flush(); ack(b'disabled'); p.stdin.close()
            if p.wait(timeout=15): raise RuntimeError('integration helper failed')
        finally:
            if p.poll() is None: p.kill(); p.wait()
    report = analyze(read_events(output/'holder.events'), json.loads((output/'holder.counts.json').read_text()),
                     json.loads((output/'holder.stacks.json').read_text()), (output/'holder.kallsyms').read_text())
    if not report['counts']['released'] or not report['counts']['waits']:
        raise RuntimeError('integration produced no hold/wait samples')
    (output/'holder.summary.json').write_text(json.dumps(report, indent=2)+'\n')
    return report


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__); ap.add_argument('output', type=Path)
    args = ap.parse_args(); print(json.dumps(run(args.output)['counts']))
