"""Execute the actual G3 key wrappers and load-time filter with boundary stubs.

Does not substitute for the running new kernel's verifier or lifecycle tests.
"""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

class GhostG3Tests(unittest.TestCase):
    def test_key_lifetime_boundaries_and_filter(self):
        src = (ROOT/'linux/mm/cache_ext_ghost.c').read_text()
        wrappers = src[src.index('static __always_inline int cache_ext_ghost_folio_op'):src.index('BTF_ID_LIST(cache_ext_ghost_folio_btf_ids)')]
        filt = src[src.index('static int cache_ext_ghost_folio_filter'):src.index('BTF_SET8_START(cache_ext_ghost_kfunc_ids)')]
        c = r'''
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
#include <assert.h>
#include <errno.h>
typedef uint64_t u64;
typedef uint32_t u32;
#define __bpf_kfunc
#define READ_ONCE(x) (x)
#define ARRAY_SIZE(x) (sizeof(x)/sizeof((x)[0]))
#define PAGE_MAPPING_FLAGS 3UL
#define BPF_PROG_TYPE_STRUCT_OPS 27
struct inode { int dummy; };
struct address_space { struct inode *host; };
struct folio { struct address_space *mapping; unsigned long index; };
struct cache_ext_evicted_ctx { unsigned long nr_folios; struct folio *folios[32]; };
struct aux { bool sleepable; u32 attach_btf_id; const char *attach_func_name; };
struct bpf_prog { int type; struct aux *aux; };
static u32 cache_ext_ghost_folio_btf_ids[] = {40, 41, 42};
static unsigned calls;
static u64 expect0, expect1, expectgen;
static bool expectconsume;
static int answer;
static int cache_ext_ghost_op(struct folio *f, u64 gen, u64 k0, u64 k1, bool consume) {
    assert(f && gen == expectgen && k0 == expect0 && k1 == expect1);
    assert(consume == expectconsume); calls++; return answer;
}
''' + wrappers + filt + r'''
int main(void) {
    struct inode inode = {};
    struct address_space mapping = { &inode };
    struct folio f = { &mapping, (1UL<<50) + 7 };
    struct cache_ext_evicted_ctx ctx = { .nr_folios = 32 };
    ctx.folios[31] = &f;
    expect0 = (u64)(uintptr_t)&inode; expect1 = f.index; expectgen = 5;
    for (unsigned i=0;i<100000;i++) {
        f.index = ((u64)i << 35) | i; expect1 = f.index;
        expectconsume = true;
        answer = i % 3 == 0 ? -ESTALE : i % 2;
        assert(bpf_cache_ext_ghost_fifo_consume_folio(&f,5)==answer);
        expectconsume = false;
        assert(bpf_cache_ext_ghost_fifo_record_ctx(&ctx,31,5)==answer);
    }
    unsigned old = calls;
    assert(bpf_cache_ext_ghost_fifo_record_ctx(NULL,0,5)==-EINVAL);
    assert(bpf_cache_ext_ghost_fifo_record_ctx(&ctx,32,5)==-EINVAL);
    assert(bpf_cache_ext_ghost_fifo_record_ctx(&ctx,UINT32_MAX,5)==-EINVAL);
    ctx.nr_folios = 31;
    assert(bpf_cache_ext_ghost_fifo_record_ctx(&ctx,31,5)==-EINVAL);
    assert(bpf_cache_ext_ghost_fifo_record_ctx(&ctx,0,5)==-EINVAL);
    assert(bpf_cache_ext_ghost_fifo_consume_folio(NULL,5)==-EINVAL);
    assert(bpf_cache_ext_ghost_fifo_consume_folio(&f,0)==-EINVAL);
    f.mapping = NULL;
    assert(bpf_cache_ext_ghost_fifo_consume_folio(&f,5)==-EINVAL);
    for (uintptr_t flag=1;flag<=3;flag++) {
        f.mapping = (void *)flag;
        assert(bpf_cache_ext_ghost_fifo_consume_folio(&f,5)==-EINVAL);
    }
    f.mapping = &mapping; mapping.host = NULL;
    assert(bpf_cache_ext_ghost_fifo_consume_folio(&f,5)==-EINVAL);
    assert(calls == old);
    struct aux aux = { false, 40, "folio_added" };
    struct bpf_prog prog = { 27, &aux };
    assert(cache_ext_ghost_folio_filter(&prog,41)==0);
    assert(cache_ext_ghost_folio_filter(&prog,42)==-EACCES);
    aux.attach_func_name = "folios_evicted";
    assert(cache_ext_ghost_folio_filter(&prog,42)==0);
    assert(cache_ext_ghost_folio_filter(&prog,41)==-EACCES);
    aux.attach_func_name = "folio_accessed";
    assert(cache_ext_ghost_folio_filter(&prog,41)==-EACCES);
    aux.attach_func_name = NULL;
    assert(cache_ext_ghost_folio_filter(&prog,42)==-EACCES);
    aux.attach_func_name = "folio_added"; aux.sleepable = true;
    assert(cache_ext_ghost_folio_filter(&prog,41)==-EACCES);
    aux.sleepable = false; aux.attach_btf_id = 99;
    assert(cache_ext_ghost_folio_filter(&prog,41)==-EACCES);
    aux.attach_btf_id = 40; prog.type = 1;
    assert(cache_ext_ghost_folio_filter(&prog,41)==-EACCES);
    assert(cache_ext_ghost_folio_filter(&prog,99)==0);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p/'test.c').write_text(c)
            subprocess.run(['clang-17', '-O2', '-g', '-fsanitize=address,undefined',
                            str(p/'test.c'), '-o', str(p/'test')], check=True)
            # LSan cannot run under the sandbox's ptrace; this harness has no
            # heap allocation. Keep AddressSanitizer/UBSan enabled.
            subprocess.run([str(p/'test')], check=True,
                           env={**os.environ, 'ASAN_OPTIONS': 'detect_leaks=0'})

if __name__ == '__main__':
    unittest.main()
