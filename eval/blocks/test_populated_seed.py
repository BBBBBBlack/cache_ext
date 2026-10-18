"""Nonzero MSR seed preparation and sparse-copy regression tests."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "blocks"))
from prepare_msr_seed import prepare, trace_ranges


class PopulatedSeedTests(unittest.TestCase):
    def test_merge_partial_pages(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory) / "trace.csv"
            trace.write_text("1,h,0,Read,512,4096,0\n2,h,0,Write,4096,4096,0\n"
                             "3,h,0,Read,16384,512,0\n")
            ranges, requests, pages = trace_ranges(trace)
            self.assertEqual(ranges, [(0, 8192), (16384, 20480)])
            self.assertEqual(requests, {"Read": 2, "Write": 1})
            self.assertEqual(pages, {"Read": 3, "Write": 1})

    def test_verified_seed_survives_sparse_copy_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            trace, seed, copy = root / "trace.csv", root / "seed", root / "copy"
            trace.write_text("1,h,0,Read,0,4096,0\n2,h,0,Write,1048576,8192,0\n")
            result = prepare(trace, seed)
            self.assertEqual(result["verified_bytes"], 12288)
            self.assertEqual(result["page_accesses"], {"Read": 1, "Write": 2})
            subprocess.run(["cp", "--sparse=always", str(seed), str(copy)], check=True)
            with copy.open("rb") as stream:
                for start, end in [(0, 4096), (1048576, 1056768)]:
                    self.assertGreaterEqual(os.lseek(stream.fileno(), start, os.SEEK_HOLE), end)
                    self.assertNotIn(0, os.pread(stream.fileno(), end - start, start))
            with self.assertRaises(FileExistsError):
                prepare(trace, seed)


if __name__ == "__main__":
    unittest.main()
