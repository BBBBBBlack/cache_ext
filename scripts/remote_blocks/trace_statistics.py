#!/usr/bin/env python3
"""Offline replay-equivalent access plots and locality windows (stdlib only).

Install beside run_cachesim.py/run_replay.py on the trace server. By default
this NEVER replays, creates cgroups, modifies traces or touches backing files.
50%/5% whole-trace footprints are reference capacities, NOT measured cache WSS.
"""

import argparse
from collections import Counter
import csv
from contextlib import contextmanager
import fcntl
from fractions import Fraction
import hashlib
import html
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace

PAGE = 4096
BASE = Path(__file__).resolve().parent
DATA_DIRS = {"fiu": "FIU", "msr": "MSR", "metastorage": "metaStorage"}
PATTERNS = {"fiu": "*.blkparse", "msr": "*.csv", "metastorage": "*.csv"}


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


@contextmanager
def result_root(root):
    """Serialize writers to shared indexes, without waiting on a long analysis."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.trace_statistics.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('another statistics writer is using ' + str(root))
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def next_output(root, dataset, name, prefix=False):
    if dataset not in DATA_DIRS or name in ('', '.', '..') or Path(name).name != name:
        raise ValueError('invalid dataset/trace output name')
    parent = root / dataset / name
    kind = 'prefix' if prefix else 'full'
    # Keep every previous run (including failures); never overwrite on rerun.
    existing = [int(p.name[len(kind) + 1:]) for p in parent.glob(kind + '_*')
                if p.name[len(kind) + 1:].isdigit()]
    number = max(existing, default=0) + 1
    return parent / f'{kind}_{number:03d}'


def refresh_indexes(root):
    """Rebuild global, dataset and trace indexes from manifests, including failures."""
    summary = []
    for dataset in sorted(DATA_DIRS):
        for manifest in sorted((root / dataset).glob('*/*/manifest.json')):
            m = json.loads(manifest.read_text())
            target = manifest.parent
            summary.append({
                'dataset': dataset, 'trace': target.parent.name, 'run': target.name,
                'output': str(target), 'status': m.get('status', 'unknown'),
                'scope': m.get('scope'), 'window_requests': m.get('arguments', {}).get('window_requests'),
                'requests': m.get('counters', {}).get('accepted_requests'),
                'footprint_bytes': m.get('analyzed_footprint_bytes'),
                'capacity_basis_bytes': m.get('capacity_basis_bytes'),
                'capacities': {p['label']: p['memory_max_bytes'] for p in m.get('replay_plans', [])}})
    groups = {root: summary}
    for s in summary:
        groups.setdefault(root / s['dataset'], []).append(s)
        groups.setdefault(root / s['dataset'] / s['trace'], []).append(s)
    for folder, entries in groups.items():
        links = []
        for s in entries:
            target = Path(s['output'])
            rel = target.relative_to(folder).as_posix()
            label = html.escape(f"{s['dataset']}/{s['trace']}/{s['run']} [{s['status']}; {s['scope']}]")
            link = f'<a href="{html.escape(rel, quote=True)}/manifest.json">manifest</a>'
            if s['status'] == 'complete' and (target / 'access_patterns.svg').is_file():
                link += f' · <a href="{html.escape(rel, quote=True)}/access_patterns.svg">access + window features</a>'
            links.append(f'<li>{label}: {link}</li>')
        parent = '<a href="../index.html">Parent index</a>' if folder != root else ''
        content = '<!doctype html><meta charset="utf-8"><h1>Offline trace statistics</h1>' + parent + '<ul>' + '\n'.join(links) + '</ul>'
        for filename, text in [('index.json', json.dumps(entries, indent=2) + '\n'), ('index.html', content)]:
            tmp = folder / (filename + '.tmp')
            tmp.write_text(text)
            tmp.replace(folder / filename)
    return summary


def load_converter(base):
    source = base / "run_cachesim.py"
    spec = importlib.util.spec_from_file_location("trace_stats_converter", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def file_info(path, digest=False):
    st = path.stat()
    result = {"path": str(path), "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if digest:
        result["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def discover(args, converter):
    jobs = []
    datasets = DATA_DIRS if args.dataset == "all" else [args.dataset]
    for dataset in datasets:
        root = (args.trace_dir or args.base / DATA_DIRS[dataset]).resolve(strict=True)
        pattern = args.trace_glob or PATTERNS[dataset]
        if dataset == "fiu":
            dirs = [root] if list(root.glob("*.blkparse")) else sorted(
                (p for p in root.iterdir() if p.is_dir()), key=converter.natural_key)
            for folder in dirs:
                files = sorted((p for p in folder.glob(pattern) if p.is_file()),
                               key=converter.natural_key)
                if files:
                    jobs.append((dataset, folder.name, files))
        else:
            for path in sorted(root.glob(pattern), key=converter.natural_key):
                if path.is_file():
                    # A volume / MetaStorage CSV is analyzed independently, never
                    # concatenate unrelated volumes into a fake phase transition.
                    jobs.append((dataset, path.stem, [path]))
    if not jobs:
        raise ValueError("no unpacked trace files matched")
    return jobs


def select_fiu_texts(files, verify=True):
    """Exclude disguised tar ONLY if every member has an identical text copy.

    Never extract or overwrite files. --list checks names/sizes only; actual
    analysis streams and hashes both copies before excluding the archive.
    """
    texts, archives = [], []
    for path in files:
        with path.open("rb") as stream:
            head = stream.read(512)
        (archives if head[257:262] == b"ustar" else texts).append(path)
    by_name = {p.name: p for p in texts}
    ignored = []
    for path in archives:
        members = []
        with tarfile.open(path, "r:") as archive:
            for member in archive:
                if member.isdir():
                    continue
                if not member.isfile() or member.name != Path(member.name).name or member.name not in by_name:
                    raise ValueError(f"{path}: archive needs explicit unpacking to a clean directory; missing/special member {member.name}")
                text_path = by_name[member.name]
                if text_path.stat().st_size != member.size:
                    raise ValueError(f"{path}: archive member and text copy differ in size: {member.name}")
                info = {"name": member.name, "size": member.size}
                if verify:
                    print(f"[input-check] verifying duplicate archive member {member.name}", flush=True)
                    def digest(stream):
                        value = hashlib.sha256()
                        for chunk in iter(lambda: stream.read(1024**2), b""):
                            value.update(chunk)
                        return value.hexdigest()
                    with archive.extractfile(member) as stream:
                        member_hash = digest(stream)
                    with text_path.open("rb") as stream:
                        if digest(stream) != member_hash:
                            raise ValueError(f"{path}: archive and extracted trace differ; refusing to guess")
                    info["sha256"] = member_hash
                members.append(info)
        if not members:
            raise ValueError(f"{path}: empty archive masquerading as trace")
        ignored.append({**file_info(path), "reason": "duplicate archive, use extracted text once",
                        "members": members, "content_verified": verify})
    return texts, ignored


class Reservoir:
    def __init__(self, capacity, seed):
        self.capacity, self.seen = capacity, 0
        self.rng = random.Random(seed)
        self.items = []

    def add(self, point):
        self.seen += 1
        if len(self.items) < self.capacity:
            self.items.append(point)
        else:
            index = self.rng.randrange(self.seen)
            if index < self.capacity:
                self.items[index] = point


class Window:
    def __init__(self, number):
        self.number = number
        self.counts = Counter()
        self.read_requests = self.write_requests = 0
        self.read_refs = self.write_refs = 0
        self.first_request = self.last_request = None
        self.first_time = self.last_time = None
        self.start_bytes = None
        self.end_bytes = None

    def add(self, request, timestamp, page, action, before_bytes, after_bytes):
        if self.first_request is None:
            self.first_request, self.first_time = request, timestamp
            self.start_bytes = before_bytes
        if request != self.last_request:
            if action == "read":
                self.read_requests += 1
            else:
                self.write_requests += 1
        self.last_request, self.last_time = request, timestamp
        self.end_bytes = after_bytes
        self.counts[page] += 1
        if action == "read":
            self.read_refs += 1
        else:
            self.write_refs += 1

    def finish(self, previous_pages, previous_hot):
        # Deterministic tie break. Equal-frequency objects make top-set overlap
        # less informative; all-page overlap is reported alongside it.
        ranked = sorted(self.counts, key=lambda p: (-self.counts[p], p))
        pages = set(ranked)
        hot = set(ranked[:max(1, math.ceil(len(ranked) * .1))])
        refs = self.read_refs + self.write_refs
        requests = self.read_requests + self.write_requests
        read_bytes = self.end_bytes[0] - self.start_bytes[0]
        write_bytes = self.end_bytes[1] - self.start_bytes[1]
        row = {
            "window": self.number, "request_start": self.first_request,
            "request_end": self.last_request, "requests": requests,
            "source_time_start_s": self.first_time, "source_time_end_s": self.last_time,
            "page_references": refs, "unique_pages": len(pages),
            "footprint_bytes": len(pages) * PAGE,
            "repeat_reference_ratio": (refs - len(pages)) / refs,
            "top_1pct_reference_share": sum(self.counts[p] for p in ranked[:max(1, math.ceil(len(pages) * .01))]) / refs,
            "top_10pct_reference_share": sum(self.counts[p] for p in hot) / refs,
            "pages_jaccard_previous": (len(pages & previous_pages) / len(pages | previous_pages)) if previous_pages is not None else None,
            "hot10_jaccard_previous": (len(hot & previous_hot) / len(hot | previous_hot)) if previous_hot is not None else None,
            "new_to_previous_window_ratio": (len(pages - previous_pages) / len(pages)) if previous_pages is not None else None,
            "read_requests": self.read_requests, "write_requests": self.write_requests,
            "read_request_ratio": self.read_requests / requests,
            "read_page_reference_ratio": self.read_refs / refs,
            "logical_read_bytes": read_bytes, "logical_write_bytes": write_bytes,
            "read_byte_ratio": read_bytes / (read_bytes + write_bytes),
        }
        return row, pages, hot


def memory_limit(wss, fraction):
    value = Fraction(str(fraction)) * wss / PAGE
    return max(1, (value.numerator + value.denominator - 1) // value.denominator) * PAGE


def fiu_references(args, module, files, stats):
    """Keep the existing parser/page expansion, retaining device identity.

    The single-backing converter drops major/minor. Offline statistics must
    instead use (device, logical_page), so different disks cannot alias.
    """
    devices = set()
    stats["fiu_device_max_page"] = {}
    for path in files:
        with path.open("r", errors="ignore") as stream:
            for line in stream:
                stats["input_lines"] += 1
                parsed = module.parse_fiu_line(line)
                if parsed is None:
                    stats["unparsed_lines"] += 1
                    continue
                timestamp, lba, blocks, is_write = parsed
                if timestamp < 0 or lba < 0:
                    raise ValueError("negative FIU timestamp or LBA")
                parts = line.split()
                major, minor = int(parts[6]), int(parts[7])
                if major < 0 or minor < 0:
                    raise ValueError("negative FIU device number")
                device = f"{major}:{minor}"
                if device not in devices:
                    devices.add(device)
                    stats["fiu_devices"] = sorted(devices)
                action = "write" if is_write else "read"
                stats["accepted_requests"] += 1
                for address in module.expand_to_pages(lba, blocks):
                    offset = address * module.FIU_BLOCK_SIZE
                    if offset % PAGE or module.FIU_PAGE_SIZE != PAGE:
                        raise ValueError("FIU parser must expand to aligned 4 KiB pages")
                    page = offset // PAGE
                    stats["io_calls"] += 1
                    stats["logical_" + action + "_bytes"] += PAGE
                    stats["page_references"] += 1
                    stats[action + "_page_references"] += 1
                    stats["fiu_device_max_page"][device] = max(
                        page, stats["fiu_device_max_page"].get(device, 0))
                    yield timestamp / 1e9, (device, page), action
                    if args.max_events and stats["io_calls"] >= args.max_events:
                        return


def page_identity(page):
    return page if isinstance(page, tuple) else ("", page)


def replay_plan(args, dataset, files, output, wss, fiu_devices=()):
    plans = []
    for fraction in args.fractions:
        label = f"{fraction * 100:g}pct"
        target = output / ("replay_" + label)
        multi_fiu = dataset == "fiu" and len(fiu_devices) > 1
        entry = {"fraction": fraction, "memory_max_bytes": memory_limit(wss, fraction),
                 "label": label, "supported": dataset != "metastorage" and not multi_fiu}
        if not entry["supported"]:
            entry["reason"] = (
                "multi-device FIU offline statistics use (device, page); existing single-backing "
                "run_replay.py cannot preserve device identity; split traces by device before replay"
                if multi_fiu else
                "existing run_replay.py has no MetaStorage replay entry; parser alone is not a replayer")
        else:
            trace_dir = output / "selected_traces" if dataset == "fiu" else files[0].parent
            command = [sys.executable, str(args.base / "run_replay.py"), dataset,
                       "--trace-dir", str(trace_dir), "--backing", str(target / "backing.img"),
                       "--memory-max", str(entry["memory_max_bytes"]), "--swap-max", "0",
                       "--output-dir", str(target / "run"), "--sample-interval", str(args.sample_interval)]
            if dataset == "msr":
                command += ["--trace-glob", files[0].name]
            command += ["--", "--max-events", str(args.max_events)]
            if dataset == "msr":
                command += ["--chunk-size", str(args.chunk_size)]
            entry.update(command=command, shell_command=shlex.join(command),
                         backing=str(target / "backing.img"),
                         note="requires a populated backing seed; no --prepare (no sparse fake disk workload)")
        plans.append(entry)
    return plans


def render_svg(path, samples, rows, total_requests, max_page, capacities, title, address_note,
               device_max_pages=None):
    """Bounded uniform sample for scatter; full exact window metrics for curves."""
    width, left, right, height = 1260, 100, 1210, 1390
    device_max_pages = device_max_pages or {"": max_page}
    shift = 430 * (len(device_max_pages) - 1)
    height += shift
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
           '<rect width="100%" height="100%" fill="white"/>',
           '<style>text{font:13px sans-serif;fill:#253247} .title{font-size:19px;font-weight:bold}</style>']

    def text(x, y, value, cls=""):
        out.append(f'<text x="{x}" y="{y}" class="{cls}">{html.escape(str(value))}</text>')

    def xcoord(n):
        return left + (n - 1) / max(1, total_requests - 1) * (right - left)

    def panel(y, h, label, ymax):
        text(left, y - 12, label)
        for step in range(5):
            yy = y + h - h * step / 4
            out.append(f'<path d="M{left},{yy}H{right}" stroke="#e4e8ed"/>')
            text(8, yy + 4, f"{ymax * step / 4:.3g}")
        out.append(f'<path d="M{left},{y}V{y+h}H{right}" fill="none" stroke="#8190a4"/>')

    def line(y, h, ymax, values, color):
        # Missing first-window overlaps are gaps, not fabricated zeroes.
        points = []
        for request, value in values:
            if value is not None:
                points.append(f"{xcoord(request):.2f},{y+h-h*value/ymax:.2f}")
        out.append(f'<polyline points="{" ".join(points)}" fill="none" stroke="{color}" stroke-width="1.8"/>')

    text(left, 28, title, "title")
    text(left, 51, address_note)
    text(left, 72, f"Uniform page-reference reservoir: {len(samples):,} points. Features use ALL references, not this sample.")
    for i, (device, device_max) in enumerate(sorted(device_max_pages.items())):
        for y, action, color in [(110, "read", "#2166ac"), (325, "write", "#b35806")]:
            y += i * 430
            label = f"Device {device}: " if device else ""
            panel(y, 155, label + f"{action.upper()} access: logical page address vs accepted request sequence",
                  max(1, device_max))
            # Separate panels preserve logical offsets without mixing devices.
            dots = [f"M{xcoord(r):.2f},{y+155-155*page_identity(p)[1]/max(1,device_max):.2f}h0.5"
                    for r, _, p, a in samples if a == action and page_identity(p)[0] == device]
            out.append(f'<path d="{" ".join(dots)}" stroke="{color}" stroke-width="1.5" opacity="0.45"/>')
    out.append(f'<g transform="translate(0,{shift})">')
    footprint_max = max([r["footprint_bytes"] / 1024**2 for r in rows] +
                        [v / 1024**2 for v in capacities.values()] + [1]) * 1.05
    panel(540, 150, "Window footprint (MiB); capacity references are NOT measured resident cache", footprint_max)
    line(540, 150, footprint_max, [(r["request_end"], r["footprint_bytes"] / 1024**2) for r in rows], "#222222")
    for i, (label, value) in enumerate(capacities.items()):
        color = ["#d73027", "#4575b4", "#66a61e"][i % 3]
        yy = 690 - 150 * (value / 1024**2) / footprint_max
        out.append(f'<path d="M{left},{yy}H{right}" stroke="{color}" stroke-dasharray="6 4"/>')
        text(left + 20 + 300 * i, 710, f"{label}: {value / 1024**2:.2f} MiB")
    groups = [
        (770, "Locality: top 1% (blue), top 10% (orange), repeated references (green)",
         ["top_1pct_reference_share", "top_10pct_reference_share", "repeat_reference_ratio"]),
        (975, "Adjacent-window Jaccard: all pages (blue), hottest 10% pages (orange)",
         ["pages_jaccard_previous", "hot10_jaccard_previous"]),
        (1180, "Read share: requests (blue), replay bytes (orange); write share = 1 - read share",
         ["read_request_ratio", "read_byte_ratio"])]
    for y, label, keys in groups:
        panel(y, 135, label, 1)
        for key, color in zip(keys, ["#2166ac", "#b35806", "#1b7837"]):
            line(y, 135, 1, [(r["request_end"], r[key]) for r in rows], color)
    for step in range(6):
        request = 1 + (total_requests - 1) * step / 5
        text(xcoord(request) - 15, 1342, f"{request:.3g}")
    text(left, 1370, "Accepted request sequence (not elapsed replay time); fixed request-count windows, final window may be shorter.")
    out.append("</g>")
    out.append("</svg>")
    path.write_text("\n".join(out))


def analyze(args, converter, dataset, name, files, output):
    ignored_archives = []
    if dataset == "fiu":
        files, ignored_archives = select_fiu_texts(files)
    module, source = converter.load_replayer(dataset, args.base)
    for file in files:
        converter.verify_text(file)
    output.mkdir(parents=True, exist_ok=False)
    metadata = {"status": "running", "dataset": dataset, "name": name,
                "traces": [file_info(p) for p in files],
                "excluded_duplicate_archives": ignored_archives,
                "sources": [file_info(p, True) for p in [Path(__file__).resolve(), args.base / "run_cachesim.py", source]],
                "arguments": {k: str(v) if isinstance(v, Path) else v for k, v in vars(args).items()},
                "scope": "selected prefix" if args.max_events else "whole selected trace",
                "page_size_bytes": PAGE,
                "notes": ["offline statistics are independent of cgroup size",
                          "WSS here means unique mapped pages * 4096, NOT instantaneous required cache",
                          "memory.max includes anonymous memory and trace-reader memory, not just backing page cache",
                          "window footprint and repeat ratio are NOT cache miss rate or reuse distance",
                          "top sets use descending frequency then ascending page ID for ties",
                          "MetaStorage compact addresses are first-appearance mappings, NOT physical sequentiality",
                          "timestamps preserved; file concatenation uses natural filename order, NOT global time sort",
                          "snapshot file metadata detects ordinary input changes, not cryptographic trace identity"]}
    write_json(output / "manifest.json", metadata)
    counters = dict.fromkeys(["input_lines", "unparsed_lines", "skipped_requests", "accepted_requests",
                            "io_calls", "page_references", "read_page_references", "write_page_references",
                            "logical_read_bytes", "logical_write_bytes"], 0)
    options = SimpleNamespace(dataset=dataset, address_mode=args.address_mode,
                              block_size=args.block_size, segment_size=args.segment_size,
                              chunk_size=args.chunk_size, unknown_policy="skip", read_only=False,
                              max_events=args.max_events)
    reservoir = Reservoir(args.plot_points, args.seed)
    rows, previous_pages, previous_hot = [], None, None
    current, previous_bytes, previous_time = None, (0, 0), None
    regressions, max_page, started = 0, 0, time.monotonic()
    try:
        # Exact global unique count on disk, not an unbounded Python page set.
        # Counter and previous-window sets still scale with per-window footprint;
        # the existing MetaStorage mapper scales with distinct mapped segments.
        with tempfile.TemporaryDirectory(prefix="wss-", dir=output) as tmp:
            db = sqlite3.connect(str(Path(tmp) / "unique.sqlite"))
            try:
                db.execute("PRAGMA journal_mode=OFF")
                db.execute("PRAGMA synchronous=OFF")
                db.execute("PRAGMA cache_size=-8192")
                db.execute("CREATE TABLE pages (device TEXT, page INTEGER, PRIMARY KEY (device, page)) WITHOUT ROWID")

                def finish_window():
                    nonlocal previous_pages, previous_hot
                    row, previous_pages, previous_hot = current.finish(previous_pages, previous_hot)
                    rows.append(row)
                    db.executemany("INSERT OR IGNORE INTO pages VALUES (?, ?)",
                                   (page_identity(p) for p in current.counts))
                    db.commit()
                    if shutil.disk_usage(output).free < args.min_free_mib * 1024**2:
                        raise RuntimeError("disk reserve reached; stopped offline analysis")
                    print(f"[{dataset}/{name}] requests={row['request_end']:,} refs={counters['page_references']:,} window_pages={row['unique_pages']:,}", flush=True)

                references = (fiu_references(options, module, files, counters) if dataset == "fiu"
                              else converter.references(options, module, files, counters))
                for timestamp, page, action in references:
                    request = counters["accepted_requests"]
                    window_id = (request - 1) // args.window_requests
                    if current is None or current.number != window_id:
                        if current is not None:
                            finish_window()
                        current = Window(window_id)
                    timestamp = timestamp / module.TICKS_PER_SECOND if dataset == "msr" else timestamp
                    if previous_time is not None and timestamp < previous_time:
                        regressions += 1
                    previous_time = timestamp
                    after_bytes = (counters["logical_read_bytes"], counters["logical_write_bytes"])
                    current.add(request, timestamp, page, action, previous_bytes, after_bytes)
                    previous_bytes = after_bytes
                    if len(current.counts) > args.max_window_pages:
                        raise RuntimeError("window page limit exceeded; lower --window-requests or explicitly raise --max-window-pages")
                    reservoir.add((request, counters["page_references"], page, action))
                    max_page = max(max_page, page_identity(page)[1])
                if current is None:
                    raise ValueError("no valid page references")
                finish_window()
                unique = db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]
                device_footprints = {
                    dev: count * PAGE for dev, count in
                    db.execute("SELECT device, COUNT(*) FROM pages GROUP BY device")
                } if dataset == "fiu" else {}
            finally:
                db.close()
        if [file_info(p) for p in files] != metadata["traces"]:
            raise RuntimeError("trace files changed during analysis")
        for column, source_key in [("page_references", "page_references"),
                                   ("requests", "accepted_requests"),
                                   ("logical_read_bytes", "logical_read_bytes"),
                                   ("logical_write_bytes", "logical_write_bytes")]:
            if sum(row[column] for row in rows) != counters[source_key]:
                raise RuntimeError(f"window totals do not match parser counters: {column}")
        wss = args.wss_bytes or unique * PAGE
        plans = replay_plan(args, dataset, files, output, wss, counters.get("fiu_devices", []))
        metadata.update(status="complete", counters=counters, unique_pages=unique,
                        page_identity="(major:minor, logical_page)" if dataset == "fiu" else "mapped_page",
                        device_footprint_bytes=device_footprints,
                        analyzed_footprint_bytes=unique * PAGE, capacity_basis_bytes=wss,
                        capacity_basis="explicit --wss-bytes" if args.wss_bytes else metadata["scope"] + " unique-page footprint",
                        timestamp_regressions=regressions, max_mapped_page=max_page,
                        windows=len(rows), wall_seconds=time.monotonic() - started,
                        sampled_points=len(reservoir.items), sample_seed=args.seed,
                        sampling="uniform reservoir over page references; one large request contributes multiple references",
                        replay_plans=plans)
        with (output / "windows.csv").open("x", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        with (output / "access_sample.csv").open("x", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["request_sequence", "page_reference_sequence", "mapped_page", "operation", "device"])
            writer.writerows((r, seq, page_identity(p)[1], a, page_identity(p)[0])
                             for r, seq, p, a in sorted(reservoir.items))
        write_json(output / "replay_plan.json", plans)
        address_note = ("MetaStorage: compact mapped page IDs; diagonals can be mapping artifacts, not sequential IO."
                        if dataset == "metastorage" else
                        "FIU: separate device panels; features count (device, page) over the combined request stream."
                        if dataset == "fiu" else "Single-volume logical page addresses; no per-window renumbering.")
        render_svg(output / "access_patterns.svg", reservoir.items, rows,
                   counters["accepted_requests"], max_page,
                   {p["label"]: p["memory_max_bytes"] for p in plans},
                   f"{dataset}/{name} [{metadata['scope']}]", address_note,
                   counters.get("fiu_device_max_page"))
        write_json(output / "manifest.json", metadata)
        print(f"[done] {output} footprint={unique * PAGE:,} bytes", flush=True)
        return metadata
    except BaseException as error:
        metadata.update(status="failed", error=str(error), counters=counters)
        write_json(output / "manifest.json", metadata)
        raise


def execute_replays(args, metadata, output):
    unsupported = [p for p in metadata["replay_plans"] if not p["supported"]]
    if unsupported:
        raise ValueError(unsupported[0]["reason"] + "; offline results were saved")
    seed = args.backing_seed.resolve(strict=True)
    if not seed.is_file() or seed.stat().st_size < (metadata["max_mapped_page"] + 1) * PAGE:
        raise ValueError("backing seed is not a sufficiently large regular file")
    seed_before = file_info(seed)
    if metadata["dataset"] == "fiu":
        # Existing FIU wrapper accepts a directory, not a file selection. Keep
        # duplicate archives outside that directory so replay equals analysis.
        selected = output / "selected_traces"
        selected.mkdir(exist_ok=False)
        for trace in metadata["traces"]:
            source = Path(trace["path"])
            (selected / source.name).symlink_to(source)
    records = []
    for plan in metadata["replay_plans"]:
        target = Path(plan["backing"])
        target.parent.mkdir(exist_ok=False)
        # Distinct copies prevent the first arm's writes changing the second's
        # initial file contents. No drop_caches/sysctl/automatic preparation.
        subprocess.run(["cp", "--reflink=auto", "--sparse=always", "--", str(seed), str(target)], check=True)
        record = dict(plan, seed=seed_before, status="running")
        records.append(record)
        write_json(output / "replay_execution.json", records)
        print("[replay] " + plan["shell_command"], flush=True)
        with (target.parent / "console.log").open("x") as log:
            try:
                result = subprocess.run(plan["command"], stdout=log, stderr=subprocess.STDOUT)
            except BaseException:
                record["status"] = "interrupted"
                write_json(output / "replay_execution.json", records)
                raise
        record.update(returncode=result.returncode, status="complete" if result.returncode == 0 else "failed")
        write_json(output / "replay_execution.json", records)
        if file_info(seed) != seed_before:
            raise RuntimeError("seed changed; stop comparative replay")
        if result.returncode:
            raise RuntimeError("replay failed; see " + str(target.parent / "console.log"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", nargs="?", default="all", choices=["all", *DATA_DIRS])
    parser.add_argument("--base", type=Path, default=BASE, help="directory containing existing run_cachesim.py and replayers")
    parser.add_argument("--trace-dir", type=Path)
    parser.add_argument("--trace-glob")
    parser.add_argument("--output-dir", type=Path, help="result root; dataset/trace/full_NNN or prefix_NNN; no overwrites")
    parser.add_argument("--list", action="store_true", help="list independent trace jobs without reading trace contents")
    parser.add_argument("--window-requests", type=int, help="default: MSR/FIU 100000, MetaStorage 1000 (large requests)")
    parser.add_argument("--max-events", type=int, default=0, help="0=all; FIU limit counts page IOs, MSR/MetaStorage original requests (same as existing parser)")
    parser.add_argument("--plot-points", type=int, default=50000)
    parser.add_argument("--seed", type=int, default=20261017)
    parser.add_argument("--max-window-pages", type=int, default=2000000)
    parser.add_argument("--min-free-mib", type=int, default=1024)
    parser.add_argument("--fractions", type=float, nargs="+", default=[.5, .05])
    parser.add_argument("--wss-bytes", type=int, help="explicit whole-trace WSS for capacity when analyzing a prefix; one trace only")
    parser.add_argument("--address-mode", choices=["compact-segment", "compact-block"], default="compact-segment", help="MetaStorage only; FIU/MSR retain logical offsets")
    parser.add_argument("--block-size", type=int, default=8 * 1024**2)
    parser.add_argument("--segment-size", type=int, default=128 * 1024)
    parser.add_argument("--chunk-size", type=int, default=1024**2)
    parser.add_argument("--run-replay", action="store_true", help="explicitly run existing FIU/MSR wrapper at both capacities after offline statistics")
    parser.add_argument("--backing-seed", type=Path, help="populated immutable seed; required for --run-replay; user must verify it contains real data, not sparse holes")
    parser.add_argument("--sample-interval", type=float, default=1)
    args = parser.parse_args(argv)
    if args.dataset == "all" and (args.trace_dir or args.trace_glob):
        parser.error("select one dataset when overriding trace directory/pattern")
    if args.trace_glob and ("/" in args.trace_glob or "**" in args.trace_glob):
        parser.error("trace glob must be a nonrecursive filename pattern")
    if args.dataset == "fiu" and args.trace_glob not in (None, "*.blkparse"):
        parser.error("FIU replay uses all *.blkparse in the selected directory")
    if (min(args.window_requests if args.window_requests is not None else 1, args.plot_points, args.max_window_pages, args.block_size,
            args.segment_size, args.chunk_size) <= 0 or args.max_events < 0 or args.min_free_mib < 0):
        parser.error("invalid size/limit")
    if args.segment_size % PAGE or args.block_size % args.segment_size:
        parser.error("require page-aligned segment size and block-size multiple of segment size")
    if args.wss_bytes is not None and args.wss_bytes <= 0:
        parser.error("WSS must be positive")
    if not args.fractions or any(not 0 < p <= 1 for p in args.fractions) or len(set(args.fractions)) != len(args.fractions):
        parser.error("fractions must be distinct numbers in (0,1]")
    if not math.isfinite(args.sample_interval) or args.sample_interval <= 0:
        parser.error("sample interval must be finite and positive")
    args.base = args.base.resolve(strict=True)
    converter = load_converter(args.base)
    jobs = discover(args, converter)
    if args.list:
        for dataset, name, files in jobs:
            if dataset == "fiu":
                files, _ = select_fiu_texts(files, verify=False)
            print(f"{dataset}\t{name}\t{len(files)} files\t{sum(p.stat().st_size for p in files):,} bytes")
        return 0
    if args.wss_bytes and len(jobs) != 1:
        parser.error("--wss-bytes requires exactly one trace")
    if args.run_replay:
        if len(jobs) != 1 or jobs[0][0] == "metastorage":
            parser.error("--run-replay supports one FIU/MSR trace only; existing wrapper has no MetaStorage replay")
        if not args.backing_seed or not args.backing_seed.is_file():
            parser.error("--run-replay requires an existing populated --backing-seed")
        if args.backing_seed.resolve() in jobs[0][2]:
            parser.error("backing seed must not be a trace")
    root = (args.output_dir or args.base / "trace_statistics_results").resolve()
    with result_root(root):
        for dataset, name, files in jobs:
            if shutil.disk_usage(root).free < args.min_free_mib * 1024**2:
                raise RuntimeError("insufficient disk reserve")
            target = next_output(root, dataset, name, bool(args.max_events))
            effective = SimpleNamespace(**vars(args))
            effective.window_requests = args.window_requests or (1000 if dataset == "metastorage" else 100000)
            try:
                metadata = analyze(effective, converter, dataset, name, files, target)
                if args.run_replay:
                    execute_replays(args, metadata, target)
            finally:
                refresh_indexes(root)
    print(f"[index] {root / 'index.html'}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"[error] {error}", file=sys.stderr)
        raise SystemExit(1)
