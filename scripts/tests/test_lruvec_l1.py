"""L1 patch stack and state-word helpers.

The patch test runs anywhere (patch(1) only). The C test compiles the patched
include/linux/cache_ext_state.h against small stand-ins for the kernel headers it
includes and needs a host C compiler, so it is skipped where there is none. It does not
substitute for a kernel build, the verifier, or the smoke and torture runs.
"""
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'scripts'))
import lruvec_l1 as l1  # noqa: E402

CC = shutil.which('cc') or shutil.which('gcc') or shutil.which('clang')

# Stand-ins for the headers cache_ext_state.h includes (64-bit host assumed).
STUBS = {
    'generated/bounds.h': '#define MAX_NR_ZONES 5\n',
    'linux/types.h': '''
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
typedef uint8_t u8; typedef uint32_t u32; typedef uint64_t u64; typedef int64_t s64;
''',
    'linux/compiler.h': '''
#define READ_ONCE(x) (*(volatile __typeof__(x) *)&(x))
#define WRITE_ONCE(x, v) (*(volatile __typeof__(x) *)&(x) = (v))
''',
    'linux/bits.h': '''
#define BIT(n) (1UL << (n))
#define GENMASK(h, l) (((~0UL) << (l)) & (~0UL >> (63 - (h))))
#define GENMASK_ULL(h, l) (((~0ULL) << (l)) & (~0ULL >> (63 - (h))))
''',
    'linux/bitops.h': '''
static inline s64 sign_extend64(u64 value, int index)
{
	int shift = 63 - index;
	return (s64)(value << shift) >> shift;
}
''',
    'linux/bitfield.h': '''
#define FIELD_GET(m, v) (((v) & (m)) >> __builtin_ctzl(m))
#define FIELD_PREP(m, v) ((((unsigned long)(v)) << __builtin_ctzl(m)) & (m))
''',
    'linux/minmax.h': '''
#define clamp_t(t, v, lo, hi) ((t)(v) < (t)(lo) ? (t)(lo) : (t)(v) > (t)(hi) ? (t)(hi) : (t)(v))
''',
    'linux/atomic.h': '''
#define try_cmpxchg(p, o, n) __atomic_compare_exchange_n(p, o, n, 0, __ATOMIC_SEQ_CST, __ATOMIC_SEQ_CST)
''',
    'linux/list.h': '''
struct list_head { struct list_head *next, *prev; };
static inline void INIT_LIST_HEAD(struct list_head *l) { l->next = l; l->prev = l; }
''',
}

HARNESS = r'''
#include <assert.h>
#include <stdio.h>
#include <linux/types.h>
#include <linux/compiler.h>
/* glibc's assert.h defines static_assert in C11 mode; use the kernel's
 * definition (include/linux/build_bug.h), which allows the one-argument form. */
#undef static_assert
#define static_assert(expr, ...) __static_assert(expr, ##__VA_ARGS__, #expr)
#define __static_assert(expr, msg, ...) _Static_assert(expr, msg)
#include <linux/cache_ext_state.h>

int main(void)
{
	unsigned long w, old, node = 0xffff888012345678UL & ~7UL;
	struct cache_ext_lruvec ce = {0};
	int i;

	/* Layout: tag bit 0, id bits 1-3, epoch 4-11, flags 12-14, metadata 16-39 and 40-63. */
	assert(CE_TAG == 1 && CE_ID_MASK == 0xe && CE_EPOCH_MASK == 0xff0);
	assert(CE_RECLAIM_DEFERRED == 0x1000 && CE_RECENT_DEFERRED == 0x2000 &&
	       CE_INSERT_COLD == 0x4000);
	assert(CE_META_MAX == 8388607 && CE_META_MIN == -8388608);

	/* ce_home: 0 for 0, a node pointer and an unadmitted word. */
	assert(ce_home(0) == 0 && ce_home(node) == 0 && ce_home(CE_TAG) == 0);
	for (i = 1; i < CE_NR_LISTS; i++) {
		w = CE_TAG | FIELD_PREP(CE_ID_MASK, i) | FIELD_PREP(CE_EPOCH_MASK, 0xab);
		assert(ce_home(w) == (unsigned int)i && ce_epoch(w) == 0xab);
		/* A node pointer that happens to have bits 1-3 set is still no home. */
		assert(ce_home(w & ~CE_TAG) == 0);
	}

	/* Metadata round trip and saturation, fields independent. */
	w = CE_TAG | FIELD_PREP(CE_ID_MASK, 3);
	w = ce_meta_put(w, 0, -1);
	w = ce_meta_put(w, 1, 1);
	assert(ce_meta(w, 0) == -1 && ce_meta(w, 1) == 1 && ce_home(w) == 3);
	w = ce_meta_put(w, 0, 1LL << 40);
	assert(ce_meta(w, 0) == CE_META_MAX && ce_meta(w, 1) == 1);
	w = ce_meta_put(w, 1, -(1LL << 40));
	assert(ce_meta(w, 1) == CE_META_MIN && ce_meta(w, 0) == CE_META_MAX);
	assert((w & 0xffff) == (CE_TAG | FIELD_PREP(CE_ID_MASK, 3)));
	w = ce_meta_put(w, 0, 3);
	assert(ce_meta(w, 0) == 3);

	/* Bit updates give up on 0 and on node pointers. */
	old = 0;
	assert(ce_word_or(&old, CE_RECLAIM_DEFERRED) == 0 && old == 0);
	old = node;
	assert(ce_word_or(&old, CE_RECLAIM_DEFERRED) == node && old == node);
	assert(ce_word_andnot(&old, 0x8) == node && old == node);
	old = CE_TAG | CE_INSERT_COLD;
	assert(ce_word_andnot(&old, CE_INSERT_COLD) == (CE_TAG | CE_INSERT_COLD));
	assert(old == CE_TAG);
	assert(ce_word_andnot(&old, CE_INSERT_COLD) == CE_TAG && old == CE_TAG);
	assert(ce_word_or(&old, CE_RECENT_DEFERRED) == CE_TAG && old == (CE_TAG | CE_RECENT_DEFERRED));

	/* Lists and the managed estimate. */
	cache_ext_lruvec_init(&ce);
	for (i = 0; i < CE_NR_LISTS; i++) {
		assert(ce.lists[i].next == &ce.lists[i]);
		ce.nr_pages[i] = i;
	}
	assert(cache_ext_lruvec_managed(&ce) == 1 + 2 + 3 + 4 + 5 + 6 + 7);
	ce.nr_zone[0] = 3;
	ce.nr_zone[2] = 25;
	assert(ce_managed_through(&ce, 1) == 3);
	assert(ce_managed_through(&ce, 2) == 28);
	puts("ok");
	return 0;
}
'''


class LruvecL1Tests(unittest.TestCase):
    def test_check_patch_forward_reverse_exact(self):
        self.assertEqual(l1.check_patch()['forward_reverse_exact'], 'PASS')

    def test_files_lists_match_the_patch(self):
        text = (ROOT/l1.KERNEL_PATCH).read_text()
        touched = {'linux/'+line[6:].strip() for line in text.splitlines()
                   if line.startswith('+++ b/')}
        self.assertEqual(touched, set(l1.KERNEL_FILES) | set(l1.KERNEL_NEW_FILES))
        new = {'linux/'+n.split('+++ b/')[1].strip()
               for n in text.split('--- /dev/null\n')[1:]
               for n in [n.splitlines()[0]]}
        self.assertEqual(new, set(l1.KERNEL_NEW_FILES))
        ptext = (ROOT/l1.POLICY_PATCH).read_text()
        self.assertEqual({line[6:].strip() for line in ptext.splitlines()
                          if line.startswith('+++ b/')}, set(l1.POLICY_FILES))

    def test_vmscan_hunks_stay_within_the_approval(self):
        """Limit edits to the L1 integration and reclaim changes in the frozen C1 source."""
        text = (ROOT/l1.KERNEL_PATCH).read_text()
        part = text.split('+++ b/mm/vmscan.c\n', 1)[1].split('\n--- a/', 1)[0]
        added = [l[1:] for l in part.splitlines() if l.startswith('+')]
        joined = '\n'.join(added)
        for needle in ('cache_ext_folio_mark_reclaim_deferred', 'cache_ext_reclaim_lruvec',
                       'cache_ext_scan_limits', 'cache_ext_l1_fallback_budget',
                       'void cache_ext_reclaim_feedback', 'cache_ext_l1_reclaim',
                       'cache_ext_lruvec_fallback'):
            self.assertIn(needle, joined)
        self.assertEqual(re.findall(r'^@@ -(\d+,\d+) ', part, re.M),
                         ['2330,7', '2343,6', '2484,6', '3065,10', '6720,6',
                          '6881,26', '6929,8', '6969,6', '7066,6'])
        self.assertNotIn('unsigned long reclaim_pages_with_stats(', joined)

    @unittest.skipUnless(CC, 'no host C compiler')
    def test_state_word_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            l1._copy(l1.STACK_KERNEL_FILES, tmp)
            l1.apply(tmp/'linux', l1.c1.KERNEL_PATCH)
            l1.apply(tmp/'linux', l1.KERNEL_PATCH)
            inc = tmp/'inc'
            for name, body in STUBS.items():
                (inc/name).parent.mkdir(parents=True, exist_ok=True)
                (inc/name).write_text(body)
            shutil.copy2(tmp/'linux/include/linux/cache_ext_state.h',
                         inc/'linux/cache_ext_state.h')
            (tmp/'t.c').write_text(HARNESS)
            subprocess.run([CC, '-std=gnu11', '-Wall', '-Werror', '-I', str(inc),
                            '-o', str(tmp/'t'), str(tmp/'t.c')], check=True)
            out = subprocess.run([str(tmp/'t')], capture_output=True, text=True, check=True)
            self.assertEqual(out.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
