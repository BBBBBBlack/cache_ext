"""Exercise the actual l1s1nf code (scripts/L1_NODE_FREE_PROPOSAL.en.md §8) on stub folios:

- test_l1s1nf_reclaim.c: the forced walk without a cap argument (always capped, always in the
  policy's list order), the walker handing the callback the folio itself, the order kfunc with
  lruvec handles only, and the shortfall switch refusing 0 and 3;
- test_l1s1nf_meta.c: bpf_cache_ext_folio_meta_add_return values and errors, the other metadata
  accessors, and the WARN on an untagged word in admit and can_admit.
"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import lruvec_l1 as l1  # noqa: E402
import lruvec_l1s1nf as nf  # noqa: E402

TESTS = Path(__file__).resolve().parent


def extract(src, signature, end='\n}'):
    start = src.index(signature)
    return src[start:src.index(end, start) + len(end)] + '\n'


def defines(src, first, stop):
    """The #define block from @first up to (not including) @stop."""
    start = src.index(first)
    return src[start:src.index(stop, start)] + '\n'


def line(src, prefix):
    start = src.index(prefix)
    return src[start:src.index('\n', start)] + '\n'


def stack(base):
    """linux/ at F1 + C1 + L1 + L1s1 + L1s1nf under @base (copies only)."""
    l1._copy(sorted(set(l1.STACK_KERNEL_FILES) | set(nf.KERNEL_EXTRA_FILES)), base)
    for patch in nf.STACK:
        l1.apply(base / 'linux', patch)
    return base / 'linux'


def build_and_run(tmp, name, body):
    d = Path(tmp) / name
    d.mkdir()
    (d / 'helpers.h').write_text('\n'.join(body))
    subprocess.run(['cc', '-std=gnu11', '-Wall', '-Werror', '-O2', '-I', str(d),
                    str(TESTS / f'{name}.c'), '-o', str(d / 'test')], check=True)
    subprocess.run([str(d / 'test')], check=True, timeout=10)


class L1s1nfReclaim(unittest.TestCase):
    def test_patch_stack(self):
        subprocess.run([sys.executable, '-B', 'scripts/lruvec_l1s1nf.py', 'check-patch'],
                       cwd=ROOT, check=True, stdout=subprocess.PIPE)

    def test_extracted_sources_exist(self):
        """The signatures the C harnesses extract are in the patched sources (no compiler needed)."""
        with tempfile.TemporaryDirectory() as tmp:
            linux = stack(Path(tmp))
            ce = (linux / 'mm/cache_ext_lruvec.c').read_text()
            ds = (linux / 'mm/cache_ext_ds.c').read_text()
            vm = (linux / 'mm/vmscan.c').read_text()
            self.assertIn('cb_ret = fn(iter, (u64)(unsigned long)folio, 0, 0, 0);', ce)
            self.assertNotIn('ce_call_with_view', ce)
            self.assertIn('unsigned long *nr_scanned)\n{', ce)
            self.assertIn('__bpf_kfunc s64 bpf_cache_ext_folio_meta_add_return(', ds)
            self.assertIn('static int cache_ext_shortfall_mode __read_mostly = 1;', vm)
            self.assertNotIn('__cache_ext_isolate_and_reclaim', vm)

    @unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
    def test_walk_order_and_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            linux = stack(Path(tmp))
            state = (linux / 'include/linux/cache_ext_state.h').read_text()
            inline = (linux / 'include/linux/mm_inline.h').read_text()
            ce = (linux / 'mm/cache_ext_lruvec.c').read_text()
            ds = (linux / 'mm/cache_ext_ds.c').read_text()
            vm = (linux / 'mm/vmscan.c').read_text()
            internal = (linux / 'mm/internal.h').read_text()
            build_and_run(tmp, 'test_l1s1nf_reclaim', [
                extract(internal, 'struct ce_scan_limits {', '\n};'),
                extract(ce, 'struct ce_sink {', '\n};'),
                extract(ce, 'struct cache_ext_l1_call {', '\n};'),
                extract(state, 'static inline unsigned long ce_managed_through('),
                extract(inline, 'static __always_inline bool ce_lruvec_add('),
                extract(inline, 'static __always_inline bool ce_lruvec_del('),
                extract(vm, 'struct ce_scan_limits cache_ext_scan_limits('),
                extract(vm, 'bool cache_ext_skip_cma('),
                extract(ce, 'static inline bool ce_skip_zone('),
                extract(ce, 'static inline bool ce_skip_mapped('),
                extract(ce, 'static bool ce_sink_take('),
                extract(ce, 'static int ce_walk('),
                extract(vm, 'unsigned long cache_ext_reclaim_lruvec('),
                extract(ce, 'unsigned long cache_ext_lruvec_fallback('),
                extract(vm, 'static unsigned long cache_ext_l1_fallback_budget('),
                extract(ce, 'static int ce_handle_id('),
                extract(ce, 'int cache_ext_l1_forced_order('),
                extract(ds, 'void cache_ext_ds_registry_open_init('),
                extract(ds, 'void cache_ext_ds_registry_end_init('),
                extract(ds, '__bpf_kfunc int bpf_cache_ext_list_set_forced_order('),
                extract(vm, 'static int cache_ext_shortfall_mode __read_mostly = 1;'),
            ])

    @unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
    def test_state_word_accessors(self):
        with tempfile.TemporaryDirectory() as tmp:
            linux = stack(Path(tmp))
            state = (linux / 'include/linux/cache_ext_state.h').read_text()
            header = (linux / 'include/linux/cache_ext.h').read_text()
            ce = (linux / 'mm/cache_ext_lruvec.c').read_text()
            ds = (linux / 'mm/cache_ext_ds.c').read_text()
            build_and_run(tmp, 'test_l1s1nf_meta', [
                defines(state, '#define CE_NR_LISTS', 'static_assert(CE_NR_LISTS'),
                line(header, '#define CACHE_EXT_META_ERR'),
                extract(state, 'static inline unsigned int ce_home('),
                extract(state, 'static inline unsigned int ce_epoch('),
                extract(state, 'static inline s64 ce_meta('),
                extract(state, 'static inline s64 ce_meta_clamp('),
                extract(state, 'static inline unsigned long ce_meta_put('),
                extract(ce, 'static struct cache_ext_ds_registry *ce_folio_registry('),
                extract(ce, 'static int ce_handle_id('),
                extract(ce, 'static bool ce_word_current('),
                extract(ce, 'int cache_ext_l1_admit('),
                extract(ce, 'int cache_ext_l1_can_admit('),
                extract(ce, 'int cache_ext_l1_meta_get('),
                extract(ce, 'int cache_ext_l1_meta_add('),
                extract(ce, 'int cache_ext_l1_meta_set('),
                extract(ds, '__bpf_kfunc int bpf_cache_ext_folio_meta_get('),
                extract(ds, '__bpf_kfunc int bpf_cache_ext_folio_meta_set('),
                extract(ds, '__bpf_kfunc s64 bpf_cache_ext_folio_meta_add_return('),
                extract(ds, '__bpf_kfunc int bpf_cache_ext_folio_can_admit('),
            ])


if __name__ == '__main__':
    unittest.main()
