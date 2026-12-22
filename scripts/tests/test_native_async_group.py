"""Compile real scheduler/decoder with a temporary mock IO body; no cgroup/trace."""
import ast
import ctypes as C
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[2]


class NativeAsyncGroupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory();cls.addClassCleanup(cls.tmp.cleanup)
        directory=Path(cls.tmp.name)
        source=(ROOT/'blocks/native_replay.cpp').read_text()
        start=source.index('static Completed transfer(');brace=source.index('{',start)
        depth=1;end=brace+1
        while depth:
            depth+=(source[end]=='{')-(source[end]=='}');end+=1
        instrumented=(source[:start]+
                      'static std::function<Completed(int,const Task&,Buffers&,bool)> test_transfer;\n'
                      'static unsigned test_notifications = 0;\n'+source[start:brace]+
                      '{ return test_transfer(fd, task, buffers, fixed_write_chunks); }'+source[end:])
        instrumented=instrumented.replace('class AsyncEngine {','class AsyncEngine {\npublic:')
        instrumented=instrumented.replace('changed.notify_one();','++test_notifications; changed.notify_one();')
        (directory/'replay_under_test.cpp').write_text(instrumented)
        cls.binary=directory/'test_async'
        subprocess.run(['g++','-std=c++17','-O1','-g','-pthread','-fsanitize=undefined',
                        '-fno-sanitize-recover=all','-Wall','-Wextra','-I',str(directory),
                        str(ROOT/'scripts/tests/native_async_group_harness.cc'),'-o',str(cls.binary)],check=True)
        cls.library=directory/'real.so'
        subprocess.run(['g++','-std=c++17','-O2','-pthread','-shared','-fPIC',
                        str(ROOT/'blocks/native_replay.cpp'),'-o',str(cls.library)],check=True)

    def run_case(self,*args):
        r=subprocess.run([str(self.binary),*map(str,args)],text=True,capture_output=True,timeout=12)
        self.assertEqual(r.returncode,0,r.stderr)

    def test_dependencies_counts_and_slot_bounds(self):
        for workers in [2,4]:
            for depth in [1,2,8,32]:
                with self.subTest(workers=workers,depth=depth):
                    self.run_case('dependencies',workers,depth)

    def test_immediate_dependency_release_without_wave_barrier(self):
        self.run_case('immediate')

    def test_error_releases_waiters_partial_and_full(self):
        for count in [1,8,200]:
            for depth in [1,32]:
                with self.subTest(count=count,depth=depth):self.run_case('errors',count,depth)

    def test_credit_notification_edges(self):
        self.run_case('notifications')

    def test_partial_batch_before_blocking_input(self):
        self.run_case('stream',2,1,0)
        self.run_case('stream',2,1,1)  # FIU page limit may truncate original request.

    def test_inline_and_wave_still_execute(self):
        self.run_case('stream',1,1,0)
        self.run_case('stream',2,0,0)

    def test_python_syntax(self):
        ast.parse((ROOT/'blocks/native_replay.py').read_text())

    def real_io(self,workers,dispatch,truncated=False):
        class Result(C.Structure):
            _fields_=[(name,C.c_uint64) for name in (
                'requests','read_requests','write_requests','bytes_read','bytes_written',
                'ranges','source_requests','io_calls','input_batches')]+[
                ('elapsed_seconds',C.c_double),('input_receive_seconds',C.c_double),
                ('footer',C.c_char*16385),('error',C.c_char*512)]
        lib=C.CDLL(str(self.library));fn=lib.cache_ext_replay
        fn.argtypes=[C.c_int,C.c_int,C.c_uint64,C.c_uint64,C.c_uint,C.c_int,C.c_int,C.c_double,
                     C.c_int,C.c_uint64,C.c_uint,C.c_int,C.POINTER(Result)]
        # A multi-span write crosses an input-batch boundary, followed by reads
        # and another write in the same page. Real pread/pwrite, no cgroup.
        records=[(0,32,3),(8192,64,5),(8,16,6),(4096,32,7),(4104,8,6)]
        if truncated:records=[(10240,32,6)]
        footer=b'{}'
        payload=b'CEXTIN01'
        for batch in [records[:1],records[1:]]:
            if not batch:continue
            payload+=struct.pack('<I',len(batch))+b''.join(struct.pack('<QQdQ',o,n,0.,f) for o,n,f in batch)
        payload+=struct.pack('<II',0,len(footer))+footer
        with tempfile.TemporaryFile() as stream,tempfile.TemporaryFile() as backing:
            stream.write(payload);stream.seek(0)
            initial=b'X'*12288
            backing.write(initial if not truncated else b'X'*8);backing.flush();backing.seek(0)
            result=Result()
            rc=fn(stream.fileno(),backing.fileno(),12288,4096,workers,0,0,1.,0,0,32,dispatch,C.byref(result))
            if truncated:
                self.assertNotEqual(rc,0);self.assertIn(b'zero-length backing I/O',result.error);return
            self.assertEqual(rc,0,result.error)
            self.assertEqual((result.requests,result.ranges,result.source_requests),(4,5,4))
            self.assertEqual((result.bytes_written,result.bytes_read,result.io_calls),(128,24,5))
            expected=bytearray(initial)
            for offset,size,flags in records:
                if flags&1:expected[offset:offset+size]=b'\0'*size
            backing.seek(0);self.assertEqual(backing.read(),bytes(expected))
            self.assertEqual(lib.cache_ext_replay_abi(),4)
            self.assertEqual(lib.cache_ext_async_submit_group(),8)

    def test_real_io_multispan_across_wire_batches_and_inline_wave(self):
        for workers,dispatch in [(1,1),(2,1),(4,1),(2,0)]:
            with self.subTest(workers=workers,dispatch=dispatch):self.real_io(workers,dispatch)

    def test_real_io_error_propagation(self):
        self.real_io(2,1,truncated=True)


if __name__=='__main__':unittest.main()
