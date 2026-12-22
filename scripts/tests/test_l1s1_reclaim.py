"""Exercise the actual l1s1 code (scripts/L1_SHORTFALL_PROPOSAL.en.md) on stub folios: the capped
forced walk, the policy's list order, the order encoding and the set_forced_order kfunc rules
(init only, attaching task only, once; per-backend handle checks)."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import lruvec_l1 as l1  # noqa: E402
import lruvec_l1s1 as s1  # noqa: E402


def extract(src, signature, end='\n}'):
    start = src.index(signature)
    return src[start:src.index(end, start) + len(end)] + '\n'


class L1s1Reclaim(unittest.TestCase):
    def test_patch_stack(self):
        subprocess.run([sys.executable, '-B', 'scripts/lruvec_l1s1.py', 'check-patch'],
                       cwd=ROOT, check=True, stdout=subprocess.PIPE)

    @unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
    def test_scan_order_and_kfunc(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            linux = base / 'linux'
            l1._copy(l1.STACK_KERNEL_FILES, base)
            for patch in s1.STACK:
                l1.apply(linux, patch)
            state = (linux / 'include/linux/cache_ext_state.h').read_text()
            inline = (linux / 'include/linux/mm_inline.h').read_text()
            ce = (linux / 'mm/cache_ext_lruvec.c').read_text()
            ds = (linux / 'mm/cache_ext_ds.c').read_text()
            vm = (linux / 'mm/vmscan.c').read_text()
            internal = (linux / 'mm/internal.h').read_text()
            body = [
                extract(internal, 'struct ce_scan_limits {', '\n};'),
                extract(ce, 'struct ce_sink {', '\n};'),
                extract(state, 'static inline unsigned long ce_managed_through('),
                extract(inline, 'static __always_inline bool ce_lruvec_add('),
                extract(inline, 'static __always_inline bool ce_lruvec_del('),
                extract(vm, 'struct ce_scan_limits cache_ext_scan_limits('),
                extract(vm, 'bool cache_ext_skip_cma('),
                extract(ce, 'static inline bool ce_skip_zone('),
                extract(ce, 'static inline bool ce_skip_mapped('),
                extract(ce, 'static bool ce_sink_take('),
                extract(vm, 'unsigned long cache_ext_reclaim_lruvec('),
                extract(ce, 'unsigned long cache_ext_lruvec_fallback('),
                extract(vm, 'static unsigned long cache_ext_l1_fallback_budget('),
                extract(ce, 'static int ce_handle_id('),
                extract(ce, 'int cache_ext_l1_forced_order('),
                extract(ds, 'void cache_ext_ds_registry_open_init('),
                extract(ds, 'void cache_ext_ds_registry_end_init('),
                extract(ds, '__bpf_kfunc int bpf_cache_ext_list_set_forced_order('),
            ]
            (base / 'helpers.h').write_text('\n'.join(body))
            subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', '-O2', '-I', tmp,
                            str(Path(__file__).with_suffix('.c')), '-o', str(base / 'test')],
                           check=True)
            subprocess.run([str(base / 'test')], check=True, timeout=10)


if __name__ == '__main__':
    unittest.main()
