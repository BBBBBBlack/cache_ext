#!/usr/bin/env python3
"""Run the archived pre-multiworker feeder/worker without editing it."""

import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "backups/blocks_single_worker/pre_multi_binary/blocks/trace_stream.py"
ARCHIVE_SHA256 = "8e9662bb4ffd78d13788575d44b304e2b7d88c3170d2b254f978297c0f4883a6"


def verify_archive():
    digest = hashlib.sha256(ARCHIVE.read_bytes()).hexdigest()
    if digest != ARCHIVE_SHA256:
        raise RuntimeError(f"archived single-worker transport changed: {ARCHIVE}")
    return digest


def load_archive():
    verify_archive()
    # The snapshot imported replay_*.py and convert_trace.py from its original
    # blocks directory. Resolve those unchanged dependencies from this checkout.
    sys.path.insert(0, str(ROOT / "blocks"))
    spec = importlib.util.spec_from_file_location("archived_single_worker_transport", ARCHIVE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import trace_stream
    if (module.PROTOCOL, module.MAGIC, module.RECORD.format, module.BATCH_RECORDS) != (
            trace_stream.PROTOCOL, trace_stream.MAGIC, trace_stream.RECORD.format,
            trace_stream.BATCH_RECORDS):
        raise RuntimeError("archived transport protocol differs from current binary converter")
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("feed", "worker"))
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--stats", type=Path)
    parser.add_argument("--ready-fd", type=int)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["config"]
    digest = verify_archive()
    if config.get("replay_backend") != "legacy" or config.get("workers") != 1:
        raise ValueError("legacy transport requires replay_backend=legacy and workers=1")
    if config.get("legacy_source_sha256") != digest:
        raise ValueError("run config has a different archived transport hash")
    if args.mode == "feed" and config.get("feeder_source", "binary") != "binary":
        raise ValueError("archived binary feeder requires feeder_source=binary")
    load_archive().main()


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, KeyError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
