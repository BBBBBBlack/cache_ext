"""Extract real begin/finish and release helpers; exercise ownership interleavings.

Userspace RCU model retains storage, not a substitute for kernel RCU/lockdep tests.
"""
from pathlib import Path
import subprocess
import tempfile
import unittest
from test_node_free_removed import function

ROOT = Path(__file__).resolve().parents[2]


class DeleteSplitTests(unittest.TestCase):
    def test_extracted_transitions(self):
        mem = (ROOT/'linux/mm/memcontrol.c').read_text()
        ds = (ROOT/'linux/mm/cache_ext_ds.c').read_text()
        h = (ROOT/'linux/include/linux/cache_ext.h').read_text()
        actual = '\n'.join(function(h, n) for n in
                           ('cache_ext_list_node_mark_removed', 'cache_ext_list_node_try_mark_freed'))
        actual += '\n' + function(ds, 'cache_ext_list_node_free_removed')
        actual += '\n' + '\n'.join(function(mem, n) for n in
                                     ('valid_folios_del_begin', 'valid_folios_del_finish', 'valid_folios_del'))
        preamble = r'''
#include <assert.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#define CACHE_EXT_NODE_REMOVED 1
#define CACHE_EXT_NODE_FREED 2
#define READ_ONCE(x) __atomic_load_n(&(x), __ATOMIC_ACQUIRE)
#define WRITE_ONCE(x,v) __atomic_store_n(&(x), (v), __ATOMIC_RELEASE)
#define smp_store_release(p,v) __atomic_store_n(p,v,__ATOMIC_RELEASE)
#define atomic_read(p) atomic_load(p)
#undef atomic_fetch_or
#define atomic_fetch_or(v,p) atomic_fetch_or_explicit(p,v,memory_order_seq_cst)
#define atomic_or(v,p) ((void)atomic_fetch_or(v,p))
#define atomic64_dec(p) ((void)atomic_fetch_sub(p,1))
struct list_head { struct list_head *next, *prev; };
static void init_list(struct list_head *h) { h->next=h->prev=h; }
static bool list_empty(struct list_head *h) { return h->next==h; }
static void list_del_init(struct list_head *h) {
    h->next->prev=h->prev; h->prev->next=h->next; init_list(h);
}
static void add(struct list_head *h, struct list_head *n) {
    n->next=h->next; n->prev=h; h->next->prev=n; h->next=n;
}
struct folio;
struct cache_ext_list_node {
    struct folio *folio;
    struct list_head node, all_node;
    _Atomic int state, pin_count, frees;
    uint64_t ready_generation;
};
struct cache_ext_ds_registry {
    pthread_mutex_t lock, all_nodes_lock;
    _Atomic int nr_nodes;
    struct list_head policy, all_nodes;
};
struct folio { struct cache_ext_list_node *cache_ext_node; struct cache_ext_ds_registry *reg; };
struct cache_ext_delete_ctx { struct cache_ext_list_node *node; struct cache_ext_ds_registry *registry; };
static _Atomic int readers;
static void rcu_read_lock(void) { atomic_fetch_add(&readers,1); }
static void rcu_read_unlock(void) { assert(atomic_fetch_sub(&readers,1)>0); }
static void free_rcu(struct cache_ext_list_node *n) {
    assert(atomic_read(&n->pin_count)==0); assert(n->ready_generation==0);
    assert(atomic_fetch_add(&n->frees,1)==0);
}
#define kfree_rcu(n,field) free_rcu(n)
#define spin_lock_irqsave(p,f) do { (f)=0; pthread_mutex_lock(p); } while(0)
#define spin_unlock_irqrestore(p,f) do { (void)(f); pthread_mutex_unlock(p); } while(0)
static struct cache_ext_ds_registry *cache_ext_ds_registry_from_folio(struct folio *f) { return f->reg; }
static void (*during_lock)(struct folio *);
static unsigned long cache_ext_ds_registry_write_lock(struct folio *f) {
    if(during_lock) { void (*hook)(struct folio *)=during_lock; during_lock=0; hook(f); }
    pthread_mutex_lock(&f->reg->lock); return 0;
}
static void cache_ext_ds_registry_write_unlock(struct folio *f, unsigned long flags) {
    (void)flags; pthread_mutex_unlock(&f->reg->lock);
}
'''
        cases = r'''
/* The single-node part of detach: same lock order and unlink/free arbitration. */
static void detach(struct folio *f) {
    struct cache_ext_ds_registry *r=f->reg;
    pthread_mutex_lock(&r->lock); pthread_mutex_lock(&r->all_nodes_lock);
    if(!list_empty(&r->all_nodes)) {
        struct cache_ext_list_node *n=(void *)((char *)r->all_nodes.next-
            __builtin_offsetof(struct cache_ext_list_node,all_node));
        cache_ext_list_node_mark_removed(n);
        if(READ_ONCE(f->cache_ext_node)==n) WRITE_ONCE(f->cache_ext_node,NULL);
        if(!list_empty(&n->node)) list_del_init(&n->node);
        list_del_init(&n->all_node); atomic64_dec(&r->nr_nodes);
        cache_ext_list_node_free_removed(n);
    }
    pthread_mutex_unlock(&r->all_nodes_lock); pthread_mutex_unlock(&r->lock);
}
static void init(struct cache_ext_ds_registry *r, struct cache_ext_list_node *n, struct folio *f) {
    init_list(&r->policy); init_list(&r->all_nodes);
    init_list(&n->node); init_list(&n->all_node);
    add(&r->policy,&n->node); add(&r->all_nodes,&n->all_node);
    atomic_store(&r->nr_nodes,1); atomic_store(&n->state,0);
    atomic_store(&n->pin_count,0); atomic_store(&n->frees,0);
    n->ready_generation=7; n->folio=f; f->reg=r; f->cache_ext_node=n;
}
static void *detach_thread(void *f) { detach(f); return NULL; }
int main(void) {
    struct cache_ext_ds_registry r={.lock=PTHREAD_MUTEX_INITIALIZER,
                                   .all_nodes_lock=PTHREAD_MUTEX_INITIALIZER};
    struct cache_ext_list_node n; struct folio f;
    struct cache_ext_delete_ctx c;
    valid_folios_del_begin(NULL,&c); valid_folios_del_finish(&c); assert(!atomic_load(&readers));
    init(&r,&n,&f); f.cache_ext_node=NULL;
    valid_folios_del_begin(&f,&c); valid_folios_del_finish(&c); assert(!atomic_load(&readers));
    init(&r,&n,&f); valid_folios_del_begin(&f,&c);
    assert(atomic_load(&readers)==1 && !f.cache_ext_node && n.ready_generation==0);
    assert(list_empty(&n.node) && !list_empty(&n.all_node));
    assert(atomic_load(&r.nr_nodes)==1 && !atomic_load(&n.frees));
    valid_folios_del_finish(&c); valid_folios_del_finish(&c); detach(&f);
    assert(!atomic_load(&r.nr_nodes) && atomic_load(&n.frees)==1 && !atomic_load(&readers));
    init(&r,&n,&f); during_lock=detach;
    valid_folios_del_begin(&f,&c); assert(!c.node && !atomic_load(&readers));
    valid_folios_del_finish(&c); assert(atomic_load(&n.frees)==1);
    init(&r,&n,&f); valid_folios_del_begin(&f,&c); detach(&f);
    assert(atomic_load(&readers)==1 && atomic_load(&n.frees)==1);
    valid_folios_del_finish(&c); assert(atomic_load(&n.frees)==1 && !atomic_load(&r.nr_nodes));
    init(&r,&n,&f); atomic_store(&n.pin_count,1);
    valid_folios_del_begin(&f,&c); valid_folios_del_finish(&c);
    assert(!atomic_load(&n.frees)); atomic_store(&n.pin_count,0);
    cache_ext_list_node_free_removed(&n); assert(atomic_load(&n.frees)==1);
    init(&r,&n,&f); atomic_store(&n.pin_count,1); valid_folios_del_begin(&f,&c);
    atomic_store(&n.pin_count,0); cache_ext_list_node_free_removed(&n);
    assert(atomic_load(&readers)==1); valid_folios_del_finish(&c);
    assert(atomic_load(&n.frees)==1 && !atomic_load(&r.nr_nodes));
    init(&r,&n,&f); valid_folios_del(&f);
    assert(!atomic_load(&readers) && !atomic_load(&r.nr_nodes) && atomic_load(&n.frees)==1);
    for(int i=0;i<1000;i++) {
        pthread_t t; init(&r,&n,&f); valid_folios_del_begin(&f,&c);
        assert(!pthread_create(&t,NULL,detach_thread,&f));
        valid_folios_del_finish(&c); pthread_join(t,NULL);
        assert(atomic_load(&n.frees)==1 && !atomic_load(&r.nr_nodes) && !atomic_load(&readers));
    }
    /* Full batch: keep every successful begin protected until its finish.
     * Different registries and detach racing the drain must not mix owners,
     * double-decrement counts, or end another pending node's protection.
     */
    for(int round=0;round<32;round++) {
        struct cache_ext_ds_registry regs[15]={0};
        struct cache_ext_list_node nodes[15];
        struct folio folios[15]; struct cache_ext_delete_ctx pending[15];
        pthread_t threads[15];
        for(int i=0;i<15;i++) {
            assert(!pthread_mutex_init(&regs[i].lock,NULL));
            assert(!pthread_mutex_init(&regs[i].all_nodes_lock,NULL));
            init(&regs[i],&nodes[i],&folios[i]);
            valid_folios_del_begin(&folios[i],&pending[i]);
            assert(atomic_load(&readers)==i+1);
        }
        for(int i=0;i<15;i++)
            assert(!pthread_create(&threads[i],NULL,detach_thread,&folios[i]));
        for(int i=0;i<15;i++) {
            valid_folios_del_finish(&pending[i]);
            assert(atomic_load(&readers)==14-i);
        }
        for(int i=0;i<15;i++) {
            pthread_join(threads[i],NULL);
            assert(atomic_load(&nodes[i].frees)==1 && !atomic_load(&regs[i].nr_nodes));
            assert(!folios[i].cache_ext_node);
            pthread_mutex_destroy(&regs[i].lock);
            pthread_mutex_destroy(&regs[i].all_nodes_lock);
        }
    }
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp)/'test.c'; binary = Path(tmp)/'test'
            src.write_text(preamble+'\n'+actual+'\n'+cases)
            subprocess.run(['cc', '-std=gnu11', '-O1', '-g', '-Wall', '-Werror',
                            '-fsanitize=undefined', '-pthread', str(src), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def test_native_commit_boundary(self):
        src = (ROOT/'linux/mm/vmscan.c').read_text()
        body = function(src, '__remove_mapping')
        begin = body.index('__filemap_remove_folio_begin(')
        finish = body.index('valid_folios_del_finish(')
        self.assertLess(body.index('folio_ref_freeze('), begin)
        self.assertLess(body.index('folio_test_dirty('), begin)
        self.assertLess(body.index('xa_unlock_irq(', begin), finish)
        self.assertLess(body.index('spin_unlock(&mapping->host->i_lock)', begin), finish)
        self.assertLess(finish, body.index('free_folio(folio)'))
        self.assertNotIn('valid_folios_del_', body[body.index('cannot_free:'):])
        for name in ('folio_get(', 'folio_put('): self.assertNotIn(name, body[begin:finish])


if __name__ == '__main__': unittest.main()
