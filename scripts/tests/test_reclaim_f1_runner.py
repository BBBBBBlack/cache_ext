"""Validate actual F1 preparation, shell planning and existing reference results."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'scripts'))
import reclaim_f1_ab as f

class F1RunnerTests(unittest.TestCase):
    def test_real_prepare_plans_and_reference_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'experiment'
            with patch.object(f,'experiment',lambda _:root):
                f.prepare('test')
                manifest=f.read(root/'experiment.json');f.common.check_inputs(manifest)
                for smoke in [True,False]:
                    plan=f.run('A','test','smoke' if smoke else 'A1',smoke,False)
                    self.assertEqual(len(plan['commands']),3 if smoke else 12)
                    for cmd in plan['commands']:
                        self.assertEqual(sum(x.startswith('policy_loader=') for x in cmd),1)
                        text=subprocess.check_output(cmd+['dry_run=true'],text=True,stderr=subprocess.STDOUT)
                        self.assertIn('[Command:direct_'+cmd[4]+']',text)
                        self.assertNotIn('[SKIP_CAP]',text)
                        if smoke:self.assertIn('--cgroup-sizes 64M',text)
                with self.assertRaises(RuntimeError):f.prepare('test')
                # The same validator accepts recorded FIFO/LFU native runs.
                for policy in ['fifo','lfu']:
                    p=f.common.REFERENCE/'src2_1'/policy/'repeat1/no_perf'
                    # Reference result includes a baseline; select the loader
                    # entry into temporary results, retaining artifact paths.
                    entries=f.read(p/'results.json')
                    selected=[x for x in entries if x['config']['policy_mode']=='loader']
                    dest=Path(tmp)/policy;dest.mkdir();f.write(dest/'results.json',selected)
                    result=f.validate(dest,'src2_1',policy,manifest,False)
                    self.assertGreater(result['reclaimed_op'],0)

if __name__=='__main__':unittest.main()
