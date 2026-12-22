"""Exercise the real ordinary-remove wrapper against its lifetime/lock contract.

The stubs check call boundaries; node races are covered separately by
test_delete_split. Neither harness substitutes for in-kernel RCU/lockdep.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_node_free_removed import function

ROOT = Path(__file__).resolve().parents[2]


class FilemapRemoveSplitTests(unittest.TestCase):
    def test_extracted_wrapper_boundaries(self):
        wrapper = function((ROOT/'linux/mm/filemap.c').read_text(), 'filemap_remove_folio')
        source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
struct inode { int i_lock; };
struct address_space { struct inode *host; int i_pages; };
struct folio { struct address_space *mapping; bool locked; int refs; bool charged; };
struct cache_ext_delete_ctx { struct folio *folio; bool active; };
static bool tracked, shrinkable, rcu_active, deleted, finished, freed;
static struct address_space *original;
#define BUG_ON(x) assert(!(x))
static bool folio_test_locked(struct folio *f) { return f->locked; }
static void spin_lock(int *p) { assert(!*p); *p=1; }
static void spin_unlock(int *p) { assert(*p); *p=0; }
static void xa_lock_irq(int *p) { assert(original->host->i_lock); spin_lock(p); }
static void xa_unlock_irq(int *p) { spin_unlock(p); }
static bool mapping_shrinkable(struct address_space *m) { return shrinkable; }
static void inode_add_lru(struct inode *i) { assert(i->i_lock && !original->i_pages); }
static void __filemap_remove_folio_begin(struct folio *f, void *shadow,
                                        struct cache_ext_delete_ctx *ctx) {
    assert(f->locked && f->refs==2 && f->charged);
    assert(f->mapping==original && original->i_pages && original->host->i_lock);
    assert(!shadow && !deleted && !rcu_active);
    ctx->folio=f; ctx->active=tracked; rcu_active=tracked;
    /* Native removal drops mapping; the folio and charge remain owned. */
    f->mapping=NULL; deleted=true;
}
static void valid_folios_del_finish(struct cache_ext_delete_ctx *ctx) {
    assert(deleted && !finished && !freed);
    assert(!original->i_pages && !original->host->i_lock);
    assert(ctx->folio->refs==2 && ctx->folio->charged && ctx->folio->locked);
    assert(!ctx->folio->mapping && rcu_active==ctx->active);
    rcu_active=false; finished=true;
}
static void filemap_free_folio(struct address_space *m, struct folio *f) {
    assert(m==original && deleted && finished && !freed && !rcu_active);
    assert(!m->i_pages && !m->host->i_lock);
    assert(f->refs==2 && f->locked && f->charged);
    /* Callback/ref drop must happen only after finish. Caller keeps one ref. */
    f->refs--; freed=true;
}
'''+wrapper+r'''
int main(void) {
    for(int t=0;t<2;t++) for(int s=0;s<2;s++) {
        struct inode inode={0}; struct address_space mapping={&inode,0};
        struct folio f={&mapping,true,2,true}; original=&mapping;
        tracked=t; shrinkable=s; rcu_active=deleted=finished=freed=false;
        filemap_remove_folio(&f);
        assert(freed && finished && !rcu_active && f.refs==1 && f.locked);
    }
}
'''
        with tempfile.TemporaryDirectory(prefix='filemap-remove-split-') as tmp:
            src, binary = Path(tmp)/'test.c', Path(tmp)/'test'
            src.write_text(source)
            subprocess.run(['cc', '-std=gnu11', '-O1', '-Wall', '-Wextra',
                            '-Wno-unused-parameter', '-Werror', '-fsanitize=undefined',
                            str(src), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    unittest.main()
