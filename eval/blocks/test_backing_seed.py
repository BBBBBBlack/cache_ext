"""Content reset checks for the Blocks comparison backing seed."""

import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bench"))
spec = importlib.util.spec_from_file_location("a_bench_blocks", ROOT / "bench/a_bench_blocks.py")
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)


class BackingSeedTests(unittest.TestCase):
    def test_first_stage_uses_seed_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backing = root / "backing.img"
            with backing.open("wb") as stream:
                os.posix_fallocate(stream.fileno(), 0, 1024 * 1024)
            seed = root / "seed.img"
            benchmark.reset_backing_for_stage(backing, seed, "create")
            self.assertEqual(backing.read_bytes(), seed.read_bytes())
            self.assertEqual(backing.stat().st_blocks, seed.stat().st_blocks)

    def test_restore_original_sparse_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backing = root / "backing" / "data.img"
            backing.parent.mkdir()
            with backing.open("wb") as stream:
                stream.write(b"first")
                stream.seek(1024 * 1024)
                stream.write(b"last")
            original = backing.read_bytes()
            seed = root / "results" / "seed.img"
            benchmark.copy_backing_atomic(backing, seed, create=True)
            with self.assertRaises(FileExistsError):
                benchmark.copy_backing_atomic(backing, seed, create=True)
            backing.write_bytes(b"changed")
            benchmark.copy_backing_atomic(seed, backing)
            self.assertEqual(backing.read_bytes(), original)
            self.assertEqual(seed.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
