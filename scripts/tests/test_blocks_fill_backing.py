#!/usr/bin/env python3
"""Small-file tests for optional backing population; no cgroup or replay."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bench"))
import a_bench_blocks as blocks


@unittest.skipUnless(os.name == "posix" and hasattr(os, "pwrite"), "requires Linux/POSIX pwrite")
class BackingFillTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="blocks-fill-test-")
        root = Path(self.temporary.name)
        self.backing = root / "work" / "backing.img"
        self.seed = root / "seeds" / "backing.filled.img"
        self.backing.parent.mkdir()
        self.size = blocks.BACKING_FILL_CHUNK + 1237

    def tearDown(self):
        self.temporary.cleanup()

    def make_sparse_backing(self):
        with self.backing.open("wb") as stream:
            stream.truncate(self.size)

    def populate(self):
        self.make_sparse_backing()
        result = blocks.populate_backing_file(self.backing)
        self.assertEqual(result["scheme"], blocks.BACKING_FILL_SCHEME)
        self.assertEqual(result["logical_bytes"], self.size)
        self.assertEqual(result["written_bytes"], self.size)
        self.assertEqual(result["extent_checked_bytes"], self.size)
        self.assertEqual(result["verified_bytes"], 0)
        self.assertFalse(result["content_readback"])
        self.assertGreater(result["allocated_bytes"], 0)
        with self.backing.open("rb") as stream:
            self.assertEqual(stream.read(512), blocks.BACKING_FILL_PATTERN[:512])
            tail_offset = self.size - 257
            stream.seek(tail_offset)
            relative = tail_offset % blocks.BACKING_FILL_CHUNK
            expected = (blocks.BACKING_FILL_PATTERN * 2)[relative:relative + 257]
            self.assertEqual(stream.read(), expected)
        return result

    def test_populate_writes_full_file_and_checks_extents(self):
        result = self.populate()
        self.assertGreaterEqual(result["allocated_bytes"], self.size)
        expected = (blocks.BACKING_FILL_PATTERN * 2)[:self.size]
        self.assertEqual(self.backing.read_bytes(), expected)
        fd = os.open(self.backing, os.O_RDONLY)
        try:
            self.assertEqual(os.lseek(fd, self.size - 1, os.SEEK_HOLE), self.size)
        finally:
            os.close(fd)

    def test_population_never_reads_back_payload(self):
        self.make_sparse_backing()
        with patch.object(blocks.os, 'pread', side_effect=AssertionError('unexpected payload readback')):
            result = blocks.populate_backing_file(self.backing)
        self.assertEqual(result['written_bytes'], self.size)
        self.assertFalse(result['content_readback'])

    def test_fsync_error_is_not_reported_as_success(self):
        self.make_sparse_backing()
        with patch.object(blocks.os, 'fsync', side_effect=OSError('fixture sync failure')):
            with self.assertRaisesRegex(OSError, 'fixture sync failure'):
                blocks.populate_backing_file(self.backing)

    def test_extent_hole_is_still_rejected(self):
        self.make_sparse_backing()
        with patch.object(blocks.os, 'lseek', return_value=self.size // 2):
            with self.assertRaisesRegex(RuntimeError, 'hole inside populated backing'):
                blocks.populate_backing_file(self.backing)

    def test_filled_seed_create_and_restore_preserves_contents(self):
        self.populate()
        blocks.reset_backing_for_stage(self.backing, self.seed, "create", fill_backing=True)
        manifest = blocks.backing_fill_manifest(self.seed)
        record = json.loads(manifest.read_text())
        self.assertEqual(record["scheme"], blocks.BACKING_FILL_SCHEME)
        self.assertEqual(record["logical_bytes"], self.size)
        expected = self.seed.read_bytes()
        self.backing.write_bytes(b"overwritten")
        blocks.reset_backing_for_stage(self.backing, self.seed, "restore", fill_backing=True)
        self.assertEqual(self.backing.read_bytes(), expected)

    def test_refill_resets_replay_writes_without_a_seed(self):
        self.populate()
        initial = self.backing.read_bytes()
        for marker in (b'A', b'B'):
            self.backing.write_bytes(marker * self.size)
            result = blocks.populate_backing_file(self.backing)
            self.assertEqual(result['written_bytes'], self.size)
            self.assertEqual(result['verified_bytes'], 0)
            self.assertEqual(self.backing.read_bytes(), initial)
            self.assertFalse(self.seed.exists())

    def test_filled_seed_is_rejected_for_unfilled_restore(self):
        self.populate()
        blocks.reset_backing_for_stage(self.backing, self.seed, "create", fill_backing=True)
        with self.assertRaisesRegex(ValueError, "cannot be restored as an unfilled arm"):
            blocks.reset_backing_for_stage(self.backing, self.seed, "restore", fill_backing=False)

    def test_unfilled_seed_is_rejected_for_filled_restore(self):
        self.make_sparse_backing()
        blocks.reset_backing_for_stage(self.backing, self.seed, "create")
        with self.assertRaisesRegex(FileNotFoundError, "provenance missing"):
            blocks.reset_backing_for_stage(self.backing, self.seed, "restore", fill_backing=True)

    def test_default_unfilled_create_restore_is_unchanged(self):
        self.backing.write_bytes(b"old sparse-compatible contents")
        blocks.reset_backing_for_stage(self.backing, self.seed, "create")
        self.assertFalse(blocks.backing_fill_manifest(self.seed).exists())
        self.backing.write_bytes(b"new")
        blocks.reset_backing_for_stage(self.backing, self.seed, "restore")
        self.assertEqual(self.backing.read_bytes(), b"old sparse-compatible contents")

    def test_create_refuses_an_existing_fill_manifest(self):
        self.make_sparse_backing()
        self.seed.parent.mkdir()
        manifest = blocks.backing_fill_manifest(self.seed)
        manifest.write_text("{}\n")
        with self.assertRaises(FileExistsError):
            blocks.reset_backing_for_stage(self.backing, self.seed, "create", fill_backing=True)
        self.assertFalse(self.seed.exists())


class FilledShellPlanTests(unittest.TestCase):
    """Run the real shell planners in an isolated tree; never start a workload."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='blocks-fill-shell-')
        self.root = Path(self.temporary.name)
        scripts = self.root / 'eval/blocks'
        scripts.mkdir(parents=True)
        for name in ('a_total_single_policy_compare.sh', 'a_single_policy_compare.sh', 'blocks_config.py'):
            shutil.copy2(ROOT / 'eval/blocks' / name, scripts / name)
        policies = self.root / 'policies'
        policies.mkdir()
        for policy in ('fifo', 's3fifo'):
            loader = policies / ('cache_ext_' + policy + '.out')
            loader.write_text('#!/bin/sh\nexit 99\n')
            loader.chmod(0o755)
        self.data = self.root / 'data'
        self.data.mkdir()
        (self.data / 'tiny.csv').write_text('')
        (self.data / 'msr_wss.csv').write_text('trace,wss_bytes\ntiny,67108864\n')

    def tearDown(self):
        self.temporary.cleanup()

    def plan(self, *options):
        return subprocess.run([
            'bash', str(self.root / 'eval/blocks/a_total_single_policy_compare.sh'),
            'dataset=msr', 'traces=tiny', 'policies=fifo,s3fifo', 'repetitions=2',
            'data_dir=' + str(self.data), 'results_dir=' + str(self.root / 'results'),
            'backing_root=' + str(self.root / 'work'), 'dry_run=true', *options,
        ], capture_output=True, text=True)

    def commands(self, output):
        return [shlex.split(line.split('] ', 1)[1]) for line in output.splitlines()
                if line.startswith('[Command:')]

    def test_refill_reaches_every_baseline_and_policy_arm_without_seed(self):
        result = self.plan('fill_backing=true', 'backing_seed_mode=refill')
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.commands(result.stdout)
        self.assertEqual(len(commands), 6)  # Two baselines shared by four policy arms.
        for cmd in commands:
            self.assertIn('--prepare', cmd)
            self.assertIn('--fill-backing', cmd)
            self.assertNotIn('--backing-seed', cmd)
            self.assertNotIn('--backing-seed-mode', cmd)
        self.assertFalse((self.root / 'results').exists())
        self.assertFalse((self.root / 'work').exists())

    def test_default_seed_workflow_and_filled_seed_workflow_remain_available(self):
        for fill in ('false', 'true'):
            with self.subTest(fill=fill):
                result = self.plan('fill_backing=' + fill)
                self.assertEqual(result.returncode, 0, result.stderr)
                commands = self.commands(result.stdout)
                self.assertEqual(len(commands), 6)
                modes = [cmd[cmd.index('--backing-seed-mode') + 1] for cmd in commands]
                self.assertEqual(modes, ['create'] + ['restore'] * 5)
                for cmd in commands:
                    self.assertIn('--backing-seed', cmd)
                    self.assertEqual('--fill-backing' in cmd, fill == 'true')

    def test_refill_requires_full_preparation(self):
        for options in (('backing_seed_mode=refill',),
                        ('backing_seed_mode=refill', 'fill_backing=true', 'prepare=false')):
            with self.subTest(options=options):
                result = self.plan(*options)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.commands(result.stdout))
                self.assertFalse((self.root / 'results').exists())


if __name__ == "__main__":
    unittest.main()
