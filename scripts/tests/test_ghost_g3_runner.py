"""Exercise the real resolver/shell dry-run: the smoke must RUN, not SKIP_CAP."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'scripts'))
import ghost_g3_ab as g


class G3RunnerTests(unittest.TestCase):
    def test_real_smoke_resolution_and_shell_command(self):
        manifest = g.read(ROOT/'results/analysis/ghost_g2_ab_splitv2_g2_01/experiment.json')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'smoke'
            for mode in ['scalar', 'folio']:
                cmd = g.command(path, 'src2_1', mode, manifest, True)
                self.assertEqual(sum(x.startswith('cgroup_pct=') for x in cmd), 1)
                pct = next(x.split('=', 1)[1] for x in cmd if x.startswith('cgroup_pct='))
                result = subprocess.check_output([sys.executable, str(ROOT/'eval/blocks/blocks_config.py'),
                    'resolve', 'msr', '--trace', 'src2_1', '--pct', pct, '--max-bytes', '0'], text=True)
                plan = json.loads(result)
                self.assertEqual(plan['status'], 'RUN')
                self.assertEqual(plan['cgroup_bytes'], 64*1024*1024)
                output = subprocess.check_output(cmd+['dry_run=true'], text=True, stderr=subprocess.STDOUT)
                self.assertIn('--cgroup-sizes 64M', output)
                self.assertIn('[Command:direct_s3fifo]', output)
                self.assertIn('[Dry-run]', output)
                self.assertNotIn('[SKIP_CAP]', output)
                self.assertFalse(path.exists())
            full = g.command(path, 'src2_1', 'folio', manifest, False)
            self.assertIn('cgroup_pct=50', full)
            self.assertIn('max_cgroup_bytes=0', full)
            self.assertNotIn('max_events=32768', full)

    def test_missing_results_is_clear_and_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            log = p/'console.log'
            log.write_text('[SKIP_CAP] test\n')
            with self.assertRaisesRegex(RuntimeError, 'skipped or incomplete'):
                g.require_result(p/'arm', log)
            self.assertEqual(log.read_text(), '[SKIP_CAP] test\n')


if __name__ == '__main__':
    unittest.main()
