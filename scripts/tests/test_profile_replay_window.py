"""CPU window control tests; no real perf, replay, cgroup or boot changes."""
import importlib.util
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SCRIPT=Path(__file__).resolve().parents[1]/'profile_replay_window.py'
spec=importlib.util.spec_from_file_location('profile_replay_window',SCRIPT)
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


class ProfileWindowTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        env=patch.dict(os.environ,REPLAY_PROFILE_START_OPS='100',REPLAY_PROFILE_END_OPS='200',
                       REPLAY_PROFILE_SECONDS='20',REPLAY_PROFILE_CALL_GRAPH='dwarf,8192')
        env.start();self.addCleanup(env.stop)
        self.mon=m.WindowMonitor(self.root,'record',lambda p,v:p.write_text(json.dumps(v)),frequency=49)
        self.mon.metadata['target_pid']=123
        (self.root/'replay.log').touch()

    def test_low_frequency_and_disabled_start(self):
        command=self.mon.command('record',123,4,5)
        self.assertIn('--delay=-1',command)
        self.assertEqual(command[command.index('-F')+1],'49')
        self.assertEqual(command[command.index('--call-graph')+1],'dwarf,8192')
        with patch.object(m.PerfMonitor,'enable') as enable:
            self.mon.enable();enable.assert_not_called()

    def test_progress_start_and_end_close_once(self):
        calls=[]
        def close(monitor,strict=False):
            calls.append(strict);monitor.closed=True;monitor.save()
        with patch.object(m.PerfMonitor,'enable') as enable, \
             patch.object(m.PerfMonitor,'close',close), \
             patch.object(m,'thread_snapshot',return_value={'threads':{},'clock_ticks':100}):
            self.mon.check(SimpleNamespace(pid=123));enable.assert_not_called()
            with (self.root/'replay.log').open('a') as f:f.write('[progress] requests=100, elapsed=1.0s\n')
            self.mon.check(SimpleNamespace(pid=123));enable.assert_called_once()
            with (self.root/'replay.log').open('a') as f:f.write('[progress] requests=200, elapsed=2.0s\n')
            self.mon.check(SimpleNamespace(pid=123));self.mon.check(SimpleNamespace(pid=123))
        self.assertEqual(calls,[True]);self.assertTrue(self.mon.window_finished)
        self.assertEqual(self.mon.metadata['window']['end_ops_observed'],200)
        self.assertEqual(self.mon.metadata['window']['stop_reason'],'end_ops')

    def test_time_limit_stops_without_end_progress(self):
        self.mon.window_started=1.0;self.mon.metadata['window']['threads_before']={'threads':{},'clock_ticks':100}
        def close(monitor,strict=False):monitor.closed=True
        with patch.object(m.time,'monotonic',return_value=22.0), \
             patch.object(m.PerfMonitor,'close',close), \
             patch.object(m,'thread_snapshot',return_value={'threads':{},'clock_ticks':100}):
            self.mon.check(SimpleNamespace(pid=123))
        self.assertTrue(self.mon.window_finished)
        self.assertEqual(self.mon.metadata['window']['stop_reason'],'seconds_limit')

    def test_unreached_window_fails_strict(self):
        with patch.object(m.PerfMonitor,'close'):
            with self.assertRaisesRegex(RuntimeError,'before the requested CPU window'):
                self.mon.close(strict=True)
        self.assertEqual(self.mon.metadata['window']['state'],'not_reached')

    def test_partial_progress_line(self):
        with (self.root/'replay.log').open('a') as f:f.write('[progress] requests=150')
        self.mon.read_progress();self.assertEqual(self.mon.ops,0)
        with (self.root/'replay.log').open('a') as f:f.write(', elapsed=2s\n')
        self.mon.read_progress();self.assertEqual(self.mon.ops,150)
        self.mon.reader.close();self.mon.reader=None

    def test_thread_delta_and_missing_threads(self):
        def row(u,s,vol):
            fields=['0']*25;fields[0]='R';fields[11]=str(u);fields[12]=str(s);fields[19]='1000'
            return dict(stat='123 (name with spaces) '+' '.join(fields),comm='worker\n',
                        status=f'voluntary_ctxt_switches:\t{vol}\nnonvoluntary_ctxt_switches:\t2\n')
        a={'clock_ticks':100,'threads':{'123':row(10,20,5),'456':row(0,0,0)}}
        b={'clock_ticks':100,'threads':{'123':row(15,30,8)}}
        delta=m.thread_deltas(a,b)
        self.assertAlmostEqual(delta['123']['user_cpu_s'],0.05)
        self.assertAlmostEqual(delta['123']['system_cpu_s'],0.1)
        self.assertEqual(delta['123']['voluntary_ctxt_switches'],3)
        self.assertTrue(delta['456']['unavailable'])

    def test_option_replacement(self):
        command=['python','bench','--cpu','1']
        m.replace_option(command,'--cpu',2);m.replace_option(command,'--workers',2)
        self.assertEqual(command,['python','bench','--cpu','2','--workers','2'])


class NativeSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root/'blocks').mkdir()
        for name in ('native_replay.cpp', 'native_replay.py'):
            (self.root/'blocks'/name).write_text('current source')
        self.library = self.root/'current.so'
        self.library.write_bytes(b'current binary')
        self.sha = hashlib.sha256(self.library.read_bytes()).hexdigest()
        root = patch.object(m, 'ROOT', self.root)
        root.start(); self.addCleanup(root.stop)
        build = patch('native_replay.build', return_value=dict(
            native_library=str(self.library), native_sha256=self.sha,
            native_build_key='key', native_async_submission_group=8))
        self.build = build.start(); self.addCleanup(build.stop)

    def test_source_mode_requires_historical_sha(self):
        with self.assertRaisesRegex(RuntimeError, '--native-version current'):
            m.select_native({'native_sha256': 'historical'}, 'source')

    def test_source_mode_accepts_same_sha(self):
        selection = m.select_native({'native_sha256': self.sha}, 'source')
        m.verify_native(selection)
        self.assertEqual(selection['version'], 'source')

    def test_current_mode_pins_and_records_both_versions(self):
        selection = m.select_native({'native_sha256': 'historical'}, 'current')
        self.assertEqual(selection['source_native_sha256'], 'historical')
        self.assertEqual(selection['native_sha256'], self.sha)
        self.assertEqual(selection['native_async_submission_group'], 8)
        m.verify_native(selection); m.verify_native(selection)
        self.build.assert_called_once()

    def test_changed_library_is_rejected(self):
        selection = m.select_native({'native_sha256': 'historical'}, 'current')
        self.library.write_bytes(b'changed binary')
        with self.assertRaisesRegex(RuntimeError, 'selected native binary changed'):
            m.verify_native(selection)

    def test_changed_source_is_rejected(self):
        selection = m.select_native({'native_sha256': 'historical'}, 'current')
        (self.root/'blocks/native_replay.cpp').write_text('changed source')
        with self.assertRaisesRegex(RuntimeError, 'native replay source changed'):
            m.verify_native(selection)

    def test_source_change_during_build_is_rejected(self):
        result = self.build.return_value
        def changed():
            (self.root/'blocks/native_replay.py').write_text('changed during build')
            return result
        self.build.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, 'native replay source changed'):
            m.select_native({'native_sha256': 'historical'}, 'current')


if __name__=='__main__':unittest.main()
