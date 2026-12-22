"""Run the extracted batch wrapper with lock, RCU and callback boundary checks.

Compare callback/deletion events against archived Split v2. The lifecycle stubs
model begin/finish ownership; test_delete_split exercises the real helpers and
detach races separately. Neither harness substitutes for kernel RCU/lockdep.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_node_free_removed import function

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'backups/source_snapshots/6.6.8-cache-ext-budgetmode1-b1-delsplit2/20261115_before_split3/mm/filemap.c'


class BatchDeleteSplitTests(unittest.TestCase):
    def test_boundaries_and_v2_events(self):
        name = 'delete_from_page_cache_batch'
        wrapper = function((ROOT / 'linux/mm/filemap.c').read_text(), name)
        old = function(BASE.read_text(), name).replace(name, name + '_v2', 1)
        source = r'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>
#define PAGEVEC_SIZE 15
struct inode { int i_lock; };
struct address_space { struct inode *host; int i_pages; };
struct cache_ext_evicted_ctx;
struct cache_ext_ops { void (*folios_evicted)(struct cache_ext_evicted_ctx *); };
struct cgroup { struct { struct cache_ext_ops *cache_ext_ops; } bpf; };
struct cache_ext_ds_registry { int id; };
struct mem_cgroup {
    struct { struct cgroup *cgroup; } css;
    bool cache_ext_valid;
    struct cache_ext_ds_registry registry;
};
struct folio;
struct cache_ext_list_node { struct folio *folio; };
struct folio {
    struct address_space *mapping;
    struct mem_cgroup *memcg;
    struct cache_ext_list_node node;
    int id, refs, evictions, accounted, finished;
    bool locked, charged, tracked, pending, fail_begin;
};
struct folio_batch { unsigned char nr; struct folio *folios[PAGEVEC_SIZE]; };
struct cache_ext_evicted_ctx { unsigned long nr_folios; struct folio *folios[32]; };
struct cache_ext_delete_ctx {
    struct cache_ext_list_node *node;
    struct cache_ext_ds_registry *registry;
};
static struct address_space *original;
static struct folio_batch *batch;
static int rcu_depth, srcu_depth, cache_ext_srcu, begun, finished, freed;
static bool shrinkable, old_mode;
static int events[128], nevents;
static void event(int kind, int id) { assert(nevents < 128); events[nevents++]=kind*100+id; }
static int folio_batch_count(struct folio_batch *b) { return b->nr; }
static struct mem_cgroup *folio_memcg(struct folio *f) { return f->memcg; }
#define rcu_access_pointer(p) (p)
static struct cache_ext_ops *get_cache_ext_ops(struct mem_cgroup *m) {
    return m ? m->css.cgroup->bpf.cache_ext_ops : NULL;
}
static int srcu_read_lock(int *s) { (void)s; assert(!srcu_depth); return ++srcu_depth; }
static void srcu_read_unlock(int *s, int idx) {
    (void)s; assert(srcu_depth==1 && idx==1); srcu_depth--;
}
static void callback(struct cache_ext_evicted_ctx *ctx) {
    assert(srcu_depth==1 && !rcu_depth && !begun);
    assert(!original->host->i_lock && !original->i_pages);
    assert(ctx->nr_folios>0 && ctx->nr_folios<=PAGEVEC_SIZE);
    event(1,ctx->nr_folios);
    for(unsigned int i=0;i<ctx->nr_folios;i++) {
        struct folio *f=ctx->folios[i];
        assert(f->mapping==original && f->locked && f->charged && f->refs==2);
        assert(!f->evictions++); event(2,f->id);
    }
    /* Each invocation must receive zeroed unused entries, even if a prior
     * synchronous callback wrote its scratch buffer. */
    for(unsigned int i=ctx->nr_folios;i<32;i++) assert(!ctx->folios[i]);
    memset(ctx,0xa5,sizeof(*ctx));
}
static void spin_lock(int *p) { assert(!*p && !srcu_depth); *p=1; }
static void spin_unlock(int *p) { assert(*p); *p=0; }
static void xa_lock_irq(int *p) { assert(original->host->i_lock); spin_lock(p); }
static void xa_unlock_irq(int *p) { spin_unlock(p); }
static bool mapping_shrinkable(struct address_space *m) { (void)m; return shrinkable; }
static void inode_add_lru(struct inode *i) {
    assert(i->i_lock && !original->i_pages); event(5,0);
}
static void valid_folios_del_begin(struct folio *f, struct cache_ext_delete_ctx *ctx) {
    assert(original->host->i_lock && original->i_pages && !srcu_depth);
    assert(f->mapping==original && f->locked && f->charged && f->refs==2);
    *ctx=(struct cache_ext_delete_ctx){};
    if(!f->tracked || f->fail_begin) return;
    assert(!f->pending && !f->finished);
    ctx->node=&f->node; ctx->registry=&f->memcg->registry;
    f->tracked=false; f->pending=true; rcu_depth++; begun++;
}
static void valid_folios_del_finish(struct cache_ext_delete_ctx *ctx) {
    assert(ctx->node && ctx->registry); /* Only successful begins get queued. */
    struct folio *f=ctx->node->folio;
    assert(ctx->registry==&f->memcg->registry);
    assert(!original->host->i_lock && !original->i_pages && !srcu_depth);
    assert(!f->mapping && f->locked && f->refs==2 && f->charged);
    assert(f->pending && !f->finished && rcu_depth>0 && !freed);
    f->pending=false; f->finished++; finished++; rcu_depth--;
    *ctx=(struct cache_ext_delete_ctx){};
}
static void valid_folios_del(struct folio *f) {
    assert(old_mode && original->i_pages && original->host->i_lock);
    if(f->tracked && !f->fail_begin) { f->tracked=false; f->finished++; }
}
static void trace_mm_filemap_delete_from_page_cache(struct folio *f) { event(3,f->id); }
static void filemap_unaccount_folio(struct address_space *m, struct folio *f) {
    assert(m==original && m->i_pages && m->host->i_lock);
    assert(!f->accounted++); event(4,f->id);
}
static void page_cache_delete_batch(struct address_space *m, struct folio_batch *b) {
    assert(m->i_pages && m->host->i_lock);
    for(int i=0;i<b->nr;i++) {
        struct folio *f=b->folios[i]; assert(f->accounted==1);
        if(!old_mode && f->pending) assert(!f->finished && rcu_depth>0);
        f->mapping=NULL;
    }
}
static void filemap_free_folio(struct address_space *m, struct folio *f) {
    assert(m==original && !m->i_pages && !m->host->i_lock);
    assert(!rcu_depth && !srcu_depth && begun==finished);
    for(int i=0;i<batch->nr;i++) assert(!batch->folios[i]->pending);
    assert(f->locked && f->charged && !f->mapping && f->refs==2);
    f->refs--; freed++; event(6,f->id);
}
''' + old + '\n' + wrapper + r'''
static void run(int count, int mode, bool use_old, int shrink) {
    struct cache_ext_ops ops[3]={{callback},{callback},{NULL}};
    struct cgroup groups[3]={{{&ops[0]}},{{&ops[1]}},{{&ops[2]}}};
    struct mem_cgroup mem[3]={{{&groups[0]},true,{0}},
                              {{&groups[1]},true,{1}},{{&groups[2]},false,{2}}};
    struct inode inode={0}; struct address_space mapping={&inode,0};
    struct folio f[PAGEVEC_SIZE]={0}; struct folio_batch b={.nr=count};
    original=&mapping; batch=&b; old_mode=use_old; shrinkable=shrink;
    begun=finished=freed=rcu_depth=srcu_depth=nevents=0;
    if(mode==1 || mode==6) groups[0].bpf.cache_ext_ops=NULL;
    for(int i=0;i<count;i++) {
        f[i]=(struct folio){.mapping=&mapping,.memcg=&mem[0],.id=i,.refs=2,
                           .locked=true,.charged=true,.tracked=true};
        f[i].node.folio=&f[i]; b.folios[i]=&f[i];
        if(mode==1) f[i].memcg=NULL;
        if(mode==2) f[i].memcg=&mem[i%2];
        if(mode==3) { f[i].memcg=&mem[i%3]; f[i].tracked=(i%4!=0); }
        if(mode==4) f[i].fail_begin=(i%2==0);
        if(mode==5) f[i].memcg=(i%2==0 ? NULL : &mem[0]);
        if(mode==7) f[i].tracked=false;
        if(mode==8) f[i].memcg=&mem[2];
    }
    if(use_old) delete_from_page_cache_batch_v2(&mapping,&b);
    else delete_from_page_cache_batch(&mapping,&b);
    assert(freed==count && !rcu_depth && !srcu_depth && begun==finished);
    for(int i=0;i<count;i++) {
        bool retired=f[i].memcg && f[i].memcg->cache_ext_valid &&
            mode!=7 && !(mode==3 && i%4==0) && !f[i].fail_begin;
        assert(f[i].finished==(int)retired);
        assert(f[i].refs==1 && f[i].locked && f[i].charged);
    }
}
int main(void) {
    for(int n=0;n<=PAGEVEC_SIZE;n++) for(int m=0;m<9;m++) for(int s=0;s<2;s++) {
        int expected[128], expected_nr;
        run(n,m,true,s); expected_nr=nevents; memcpy(expected,events,sizeof(events));
        run(n,m,false,s);
        assert(nevents==expected_nr && !memcmp(expected,events,nevents*sizeof(int)));
    }
}
'''
        with tempfile.TemporaryDirectory(prefix='batch-delete-split-') as tmp:
            src, binary = Path(tmp) / 'test.c', Path(tmp) / 'test'
            src.write_text(source)
            subprocess.run(['cc', '-std=gnu11', '-O1', '-Wall', '-Wextra',
                            '-Werror', '-fsanitize=undefined', str(src),
                            '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    unittest.main()
