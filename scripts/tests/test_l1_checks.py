"""Check logic of scripts/l1_checks.py on synthetic results (no host access)."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'scripts'))
import l1_checks as lc  # noqa: E402


def result(**kw):
    r = {'stat_before': {}, 'stat_mid': {}, 'stat_after': {}, 'events_before': {},
         'events_after': {}, 'bad_dmesg': [], 'dmesg': [], 'attached': True,
         'loader_exits': [0], 'loader_exit': 0}
    r.update(kw)
    return r


class L1ChecksTests(unittest.TestCase):
    def test_parse_kv_ignores_non_numeric(self):
        text = 'calls 3\nforced_pages 10\nnode_api_calls 0\nbad line here\nx y\n'
        self.assertEqual(lc.parse_kv(text), {'calls': 3, 'forced_pages': 10, 'node_api_calls': 0})

    def test_bad_dmesg_patterns(self):
        lines = ['cache_ext: Registering struct ops',
                 'WARNING: CPU: 3 PID: 1 at mm/cache_ext_lruvec.c:100 ce_move+0x1',
                 'list_del corruption. prev->next should be ...',
                 'Memory cgroup out of memory: Killed process 1 (cat)',
                 'cache_ext L1 drain: memcg=000000001 nid=0 moved=12']
        bad = lc.bad_lines(lines)
        self.assertEqual(len(bad), 2)
        self.assertTrue(lc.BAD_DMESG.search('oom-kill:constraint=CONSTRAINT_MEMCG'))

    def test_drain_lines(self):
        lines = ['cache_ext L1 drain: memcg=00000000abcd nid=0 moved=12',
                 'cache_ext L1 drain: memcg=00000000abcd nid=1 moved=0 tagged_left=3 checked=70']
        self.assertEqual(lc.drain_lines(lines),
                         [{'nid': 0, 'moved': 12, 'tagged_left': None},
                          {'nid': 1, 'moved': 0, 'tagged_left': 3}])

    def test_smoke_lruvec_pass_and_fail(self):
        case = dict(name='fifo_b1', variant='fifo', backend=1, workload='read2+dirty',
                    expect_policy_reclaim=True)
        ok = result(stat_before={'reclaimed_pages': 5}, stat_mid={'l1_managed_pages': 100},
                    stat_after={'reclaimed_pages': 50, 'l1_managed_pages': 0},
                    dmesg=['cache_ext L1 drain: memcg=1 nid=0 moved=100'])
        self.assertTrue(all(lc.evaluate(case, ok).values()))
        leak = result(stat_mid={'l1_managed_pages': 100},
                      stat_after={'reclaimed_pages': 1, 'l1_managed_pages': 7,
                                  'node_api_calls': 2},
                      dmesg=['cache_ext L1 drain: memcg=1 nid=0 moved=93 tagged_left=1'])
        c = lc.evaluate(case, leak)
        self.assertFalse(c['managed_0_after_detach'])
        self.assertFalse(c['node_api_calls_0'])
        self.assertFalse(c['drain_no_tagged_left'])

    def test_node_backend_skips_lruvec_checks(self):
        case = dict(name='fifo_b0', variant='fifo', backend=0, workload='read1',
                    expect_policy_reclaim=True)
        c = lc.evaluate(case, result(stat_after={'reclaimed_pages': 3}))
        self.assertNotIn('drain_logged', c)
        self.assertNotIn('managed_during_run', c)
        self.assertTrue(all(c.values()))

    def test_expected_attach_failure(self):
        case = next(c for c in lc.torture_cases() if c['name'] == 'lists_8_fails')
        r = result(attached=False, loader_exit=3, loader_exits=[3], first_failed_list=8)
        c = lc.evaluate(case, r)
        self.assertEqual(set(c), {'no_bad_dmesg', 'no_oom_kill', 'attach_as_expected',
                                  'first_failed_list', 'loader_exit_3'})
        self.assertTrue(all(c.values()))
        self.assertFalse(lc.evaluate(case, result(attached=True))['attach_as_expected'])

    def test_oom_and_forced(self):
        case = next(c for c in lc.torture_cases() if c['name'] == 'never_evict')
        r = result(events_before={'oom_kill': 0}, events_after={'oom_kill': 1},
                   stat_mid={'l1_managed_pages': 9}, stat_after={'forced_pages': 0},
                   dmesg=['cache_ext L1 drain: memcg=1 nid=0 moved=9'])
        c = lc.evaluate(case, r)
        self.assertFalse(c['no_oom_kill'])
        self.assertFalse(c['forced_pages_gt_0'])

    def test_rmdir_skips_drain_checks(self):
        case = next(c for c in lc.torture_cases() if c['name'] == 'rmdir_resident')
        c = lc.evaluate(case, result(stat_mid={'l1_managed_pages': 4},
                                     stat_after={'l1_managed_pages': 0}))
        self.assertNotIn('drain_logged', c)
        self.assertNotIn('drain_no_tagged_left', c)
        self.assertTrue(all(c.values()))
        # t1: the drain still ran; its tagged_left is checked when present.
        r = result(stat_mid={'l1_managed_pages': 4}, stat_after={'l1_managed_pages': 0},
                   dmesg=['cache_ext L1 drain: memcg=1 nid=0 moved=4 tagged_left=2 checked=4'])
        self.assertFalse(lc.evaluate(case, r)['drain_no_tagged_left'])

    def test_torture_line_takes_last(self):
        text = ('[L1 torture] attach=fail errno=1\n'
                '[L1 torture] periodic mode=2 init_calls=1 lists_created=6 first_failed_list=0\n'
                '[L1 torture] final mode=2 init_calls=1 lists_created=7 first_failed_list=8\n')
        line = lc.torture_line(text)
        self.assertEqual(line['first_failed_list'], 8)
        self.assertEqual(line['lists_created'], 7)

    def test_s3fifo_loader_gets_cgroup_size(self):
        s3 = '/x/s3fifo_shadow_l1/policies/cache_ext_s3fifo.out'
        self.assertEqual(lc.loader_args({}, s3, 256), ['--cgroup_size', str(256 << 20)])
        self.assertEqual(lc.loader_args({}, '/x/fifo/policies/cache_ext_fifo.out', 256), [])
        case = next(c for c in lc.torture_cases() if c['name'] == 'lists_8_fails')
        args = lc.loader_args(case, '/x/torture/policies/cache_ext_l1_torture.out', 256)
        self.assertEqual(args, case['loader_args'])
        self.assertIsNot(args, case['loader_args'])

    def test_cold_start_check(self):
        case = dict(name='fifo_b0', variant='fifo', backend=0, workload='read1')
        self.assertTrue(lc.evaluate(case, result(data_cached_pages_before=0))['cold_start'])
        self.assertFalse(lc.evaluate(case, result(data_cached_pages_before=5))['cold_start'])
        self.assertNotIn('cold_start', lc.evaluate(case, result()))

    def test_drop_file_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp)
            (data/'files').mkdir()
            for name in ('files/f0.img', 'files/f1.img', 'dirty.img'):
                (data/name).write_bytes(os.urandom(64 * 4096))
            self.assertEqual([p.name for p in lc.data_files(data)], ['f0.img', 'f1.img', 'dirty.img'])
            fs = subprocess.run(['stat', '-f', '-c', '%T', tmp], capture_output=True,
                                text=True).stdout.strip()
            left = lc.drop_file_cache(data)
            if fs != 'tmpfs':  # DONTNEED does not evict shmem pages
                self.assertEqual(left, 0)
            (data/'files/f0.img').read_bytes()
            self.assertEqual(lc.file_cache_pages(data/'files/f0.img'), 64)

    def test_cycles_attach_detection(self):
        """Torture t1: a shared log made later cycles look attached; count real attaches."""
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp)/'l.log'
            log.write_text('[L1 torture] attach=ok\n[L1 torture] final mode=2\n')
            start = log.stat().st_size
            self.assertEqual(lc.read_from(log, start), '')
            self.assertFalse(lc.loader_attached(lc.read_from(log, start)))
            with log.open('a') as f:
                f.write('[L1 torture] attach=fail errno=1\n')
            self.assertFalse(lc.loader_attached(lc.read_from(log, start)))
            self.assertTrue(lc.loader_attached('Press Ctrl-C to exit...\n'))
        case = next(c for c in lc.torture_cases() if c['name'] == 'lists_7_cycles')
        reg = 'cache_ext: ' + 'Registering struct ops'
        t1 = result(loader_exits=[0]+[-2]*9, dmesg=[reg, 'cache_ext L1 drain: memcg=1 nid=0 moved=0'])
        c = lc.evaluate(case, t1)
        self.assertFalse(c['all_cycles_attached'])
        self.assertFalse(c['loader_exit_0'])
        ok = result(loader_exits=[0]*10, dmesg=[reg]*10 + ['cache_ext L1 drain: memcg=1 nid=0 moved=0'])
        self.assertTrue(all(lc.evaluate(case, ok).values()))
        single = next(c for c in lc.smoke_cases() if c['name'] == 'fifo_b0')
        self.assertNotIn('all_cycles_attached', lc.evaluate(single, result()))

    def test_case_names_unique_and_variants_known(self):
        import lruvec_l1
        known = set(lruvec_l1.POLICY_VARIANTS) | set(lruvec_l1.TORTURE_WRAPPERS)
        for cases in (lc.smoke_cases(), lc.torture_cases()):
            names = [c['name'] for c in cases]
            self.assertEqual(len(names), len(set(names)))
            for c in cases:
                self.assertIn(c['variant'], known)


if __name__ == '__main__':
    unittest.main()
