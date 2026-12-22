"""Offline checks for audit identity, planning and raw-result reduction."""
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from audit_filemap_lock_coverage import note_build_id
from run_filemap_probe_audit import summarize, EXPECTED_BUILD


class AuditTest(unittest.TestCase):
    def test_build_id_and_malformed_notes(self):
        self.assertEqual(note_build_id(struct.pack('<III', 4, 3, 3)+b'GNU\0'+b'\x01\x02\x03\0'), '010203')
        with self.assertRaises(ValueError):
            note_build_id(b'')
        with self.assertRaisesRegex(ValueError, 'truncated'):
            note_build_id(struct.pack('<III', 4, 30, 3)+b'GNU\0')

    def test_plan_and_invalid_integration(self):
        command = [sys.executable, '-B', str(SCRIPTS/'run_filemap_probe_audit.py')]
        result = subprocess.run(command+['--dry-run', '--run-id', 'offline_test'], capture_output=True, text=True, check=True)
        data = json.loads(result.stdout)
        profiles = [x['profile'] for x in data['plan']]
        self.assertEqual(profiles, list(reversed(profiles)))
        self.assertEqual(len(profiles), 10)
        self.assertFalse(data['execute'])
        bad = subprocess.run(command+['--integration', '--dry-run'], capture_output=True)
        self.assertEqual(bad.returncode, 2)

    def test_summary_and_identity_rejection(self):
        with tempfile.TemporaryDirectory() as temporary:
            exp = Path(temporary)
            plan = [{'name': '00_none', 'profile': 'none'}, {'name': '01_perf', 'profile': 'perf'}]
            for i, arm in enumerate(plan):
                out = exp/'arms/blocks/test'/arm['name']
                meta = exp/'meta/blocks/test'/arm['name']
                out.mkdir(parents=True)
                meta.mkdir(parents=True)
                config = {'perf_mode': arm['profile'] if i == 0 else 'record', 'native_sha256': 'same'}
                result = {'operations': 10, 'elapsed_seconds': 2+i, 'resource_window': {
                    'errors': [], 'cpu_stat': {'delta': {'usage_usec': 100+i*10}},
                    'io_stat': {'253:1': {'delta': {'rbytes': 20, 'wbytes': 10}}},
                    'memory_stat_delta': {'workingset_refault_file': 2, 'pgsteal': 3},
                    'memory_psi': {'full': {'delta_total_us': 1}},
                    'cache_ext_reclaim_stat': {'delta': {'reclaimed_pages': 4}}}}
                (out/'results.json').write_text(json.dumps([{'config': config, 'results': result}]))
                (out/'run.json').write_text('{"status":"success"}')
                (meta/'exit_status.txt').write_text('0')
                for phase in ('before', 'after'):
                    folder = meta/phase
                    folder.mkdir()
                    for name, value in [('mode.txt', '1'), ('mglru.txt', '0x0000'),
                                        ('kernel_build_id.txt', EXPECTED_BUILD), ('boot_id.txt', 'same')]:
                        (folder/name).write_text(value)
            summary = summarize(exp, 'test', plan)
            self.assertAlmostEqual(summary['effects']['perf_vs_none_pct']['cpu_us_op'], 10)
            out = exp/'arms/blocks/test/01_perf/results.json'
            data = json.loads(out.read_text())
            data[0]['config']['native_sha256'] = 'changed'
            out.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'configuration changed'):
                summarize(exp, 'test', plan)


if __name__ == '__main__':
    unittest.main()
