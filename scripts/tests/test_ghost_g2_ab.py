"""Orchestration guards only; these tests do not boot or exercise a new kernel."""
import contextlib
import difflib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ghost_g2_ab as g


class Guards(unittest.TestCase):
    def test_source_roundtrip_and_reject_unrelated_edits(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            root=Path(tmp);(root/'linux/mm').mkdir(parents=True)
            files=['linux/mm/cache_ext_ghost.c','linux/mm/cache_ext_ghost_fifo_core.h']
            maps={v:{} for v in 'AB'};patch_text=''
            for name in files:
                a,b='old\n','new\n'
                (root/name).write_text(b)
                for v,text in [('A',a),('B',b)]:
                    maps[v][name]=hashlib.sha256(text.encode()).hexdigest()
                patch_text+=''.join(difflib.unified_diff(a.splitlines(True),b.splitlines(True),fromfile='a/'+name[6:],tofile='b/'+name[6:]))
            (root/'linux/.config').write_text('unchanged')
            for v in 'AB':maps[v]['linux/.config']=g.digest(root/'linux/.config')
            p=root/'compact.patch';p.write_text(patch_text)
            a_record=root/'A.json';b_record=root/'B.json'
            g.write(a_record,dict(sources=maps['A']))
            g.write(b_record,dict(sources=maps['B'],patch=p.name,patch_sha256=g.digest(p)))
            with patch.object(g,'ROOT',root),patch.object(g,'BASE_RECORD',a_record),patch.object(g,'G2_RECORD',b_record):
                self.assertFalse(g.switch('A')['execute'])
                g.check_sources('B')
                g.switch('A',True);g.check_sources('A')
                g.switch('B',True);g.check_sources('B')
                (root/'linux/.config').write_text('user edit')
                with self.assertRaisesRegex(RuntimeError,'Source/config mismatch'):
                    g.switch('A',True)
                self.assertEqual((root/files[0]).read_text(),'new\n')

    def test_seed_changes_rejected(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            p=Path(tmp)/'seed.img'
            with p.open('wb') as f:f.truncate(2**30)
            before=g.seed_identity(p)
            self.assertEqual(before['blocks'],0)
            with p.open('r+b') as f:f.write(b'x')
            with self.assertRaisesRegex(RuntimeError,'all-hole'):
                g.seed_identity(p)

    def test_input_change_rejected(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp:
            p=Path(tmp)/'loader';p.write_text('original')
            manifest=dict(inputs={str(p):g.digest(p)},seeds={})
            g.check_inputs(manifest)
            p.write_text('changed')
            with self.assertRaisesRegex(RuntimeError,'input changed'):
                g.check_inputs(manifest)

    def test_runtime_checks_before_mode_writes(self):
        with tempfile.TemporaryDirectory(dir='/tmp') as tmp, contextlib.ExitStack() as stack:
            root=Path(tmp);arc=root/'archive';arc.mkdir()
            expected={'source':'archive hash'}
            g.write(arc/'identity.json',dict(variant='Split_v2_ghost_G2_A',sources=expected,
                                          kernel_release=g.RELEASES['A'],build_id='abcdef'))
            paths={n:root/n.lstrip('/') for n in ['/sys/kernel/notes',
                '/sys/kernel/mm/lru_gen/enabled','/sys/module/vmscan/parameters/cache_ext_budget_mode',
                '/proc/sys/kernel/random/boot_id']}
            for name,p in paths.items():
                p.parent.mkdir(parents=True,exist_ok=True);p.write_text('boot' if 'boot_id' in name else '0')
            stack.enter_context(patch.object(g,'Path',side_effect=lambda p:paths.get(str(p),Path(p))))
            stack.enter_context(patch.object(g,'archive',return_value=arc))
            stack.enter_context(patch.object(g,'sources',return_value=expected))
            stack.enter_context(patch.object(g.os,'uname',return_value=SimpleNamespace(release=g.RELEASES['A'])))
            stack.enter_context(patch.object(g,'note_build_id',return_value='abcdef'))
            stack.enter_context(patch.object(g.subprocess,'check_output',return_value='Build ID: abcdef\n'))
            for mock in [patch.object(g,'note_build_id',return_value='bad'),
                         patch.object(g.subprocess,'check_output',return_value='Build ID: bad\n'),
                         patch.object(g.os,'uname',return_value=SimpleNamespace(release='wrong'))]:
                with mock,self.assertRaises(RuntimeError):g.verify('A',True)
                self.assertEqual(paths['/sys/module/vmscan/parameters/cache_ext_budget_mode'].read_text(),'0')
            with self.assertRaisesRegex(RuntimeError,'budget_mode=1'):g.verify('A')
            self.assertEqual(g.verify('A',True)['budget_mode'],1)
            self.assertEqual(g.verify('A')['boot_id'],'boot')

    def test_matrix_default_does_not_execute(self):
        self.assertEqual(g.RELEASES['A'],'6.6.8-cache-ext-budgetmode1-b1-delsplit2')
        self.assertEqual(g.RELEASES['B'],g.RELEASES['A']+'-g2')
        plan=g.run('B','unused_test_experiment','B1',False)
        commands=plan['commands']
        self.assertEqual(len(commands),12)
        self.assertEqual(sum(c[4]=='fifo' for c in commands),3)
        for c in commands:
            for arg in ['skip_baseline=true','backing_seed_mode=restore','cpu=1','workers=1']:
                self.assertIn(arg,c)


if __name__=='__main__':
    unittest.main()
