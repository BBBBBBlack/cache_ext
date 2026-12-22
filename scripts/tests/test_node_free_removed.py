"""Exercise extracted kernel lifetime functions with C11 atomics and deferred RCU.

No actual kernel RCU/folio/lockdep coverage: the harness retains node storage
until all racing calls finish, modeling the callers' lifetime protection.
"""
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


def function(text, name):
    start = re.search(r'^.*\b' + name + r'\([^;]*?\)\s*\{', text, re.M)
    if not start:
        raise ValueError(name)
    opening = text.index('{', start.start())
    depth = 1
    end = opening + 1
    while depth:
        depth += (text[end] == '{') - (text[end] == '}')
        end += 1
    return text[start.start():end]


class NodeRetirementTests(unittest.TestCase):
    def test_extracted_lifetime_paths(self):
        ds = (ROOT/'linux/mm/cache_ext_ds.c').read_text()
        header = (ROOT/'linux/include/linux/cache_ext.h').read_text()
        functions = '\n'.join(function(header, n) for n in (
            'cache_ext_list_node_removed', 'cache_ext_list_node_freed',
            'cache_ext_list_node_mark_removed', 'cache_ext_list_node_try_mark_freed'))
        functions += '\n' + '\n'.join(function(ds, n) for n in (
            'cache_ext_list_node_free_removed', 'cache_ext_list_node_free',
            'cache_ext_list_node_put_pin', 'cache_ext_list_node_unpin',
            'cache_ext_list_node_unpin_for_reclaim',
            'cache_ext_migration_end'))
        preamble = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <pthread.h>
#include <stdio.h>
#define BIT(n) (1U << (n))
typedef _Atomic int atomic_t;
#define atomic_read(p) atomic_load(p)
#undef atomic_fetch_or
#define atomic_fetch_or(v,p) atomic_fetch_or_explicit(p,v,memory_order_seq_cst)
#define atomic_or(v,p) ((void)atomic_fetch_or(v,p))
#define atomic_andnot(v,p) ((void)atomic_fetch_and(p,~(v)))
#define atomic_dec_and_test(p) (atomic_fetch_sub(p,1)==1)
#define smp_store_release(p,v) __atomic_store_n(p,v,__ATOMIC_RELEASE)
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x)=(v))
struct cache_ext_list_node;
struct folio { atomic_t refs; struct cache_ext_list_node *cache_ext_node; };
struct cache_ext_list_node {
    atomic_t state, pin_count, scheduled;
    struct folio *folio;
    uint64_t ready_generation;
};
struct cache_ext_ds_registry { pthread_mutex_t lock; };
struct cache_ext_migration {
    struct cache_ext_list_node *node;
    struct cache_ext_ds_registry *registry;
};
#define write_lock_irqsave(lock,flags) do { (flags)=0; pthread_mutex_lock(lock); } while (0)
#define write_unlock_irqrestore(lock,flags) do { (void)(flags); pthread_mutex_unlock(lock); } while (0)
static void folio_put(struct folio *f) { assert(atomic_fetch_sub(&f->refs,1)>1); }
static void schedule_free(struct cache_ext_list_node *n) {
    assert(atomic_read(&n->pin_count)==0);
    assert(n->ready_generation==0);
    assert(atomic_fetch_add(&n->scheduled,1)==0);
}
#define kfree_rcu(n,field) schedule_free(n)
'''
        defines = '\n'.join(re.findall(r'^#define CACHE_EXT_NODE_.*$', header, re.M))
        cases = r'''
static void init(struct cache_ext_list_node *n, struct folio *f, int pins) {
    atomic_init(&n->state,0); atomic_init(&n->pin_count,pins);
    atomic_init(&n->scheduled,0); n->folio=f; n->ready_generation=123;
    atomic_init(&f->refs,1+pins); f->cache_ext_node=n;
}
static pthread_barrier_t barrier;
struct task { struct cache_ext_list_node *node; int unpin; };
static void *race(void *arg) {
    struct task *t=arg;
    pthread_barrier_wait(&barrier);
    if(t->unpin==2) cache_ext_list_node_unpin_for_reclaim(t->node);
    else if(t->unpin) cache_ext_list_node_unpin(t->node);
    else cache_ext_list_node_free_removed(t->node);
    return NULL;
}
int main(void) {
    struct cache_ext_list_node n;
    struct folio f, dst;
    cache_ext_list_node_free(NULL);
    init(&n,&f,0); cache_ext_list_node_free(&n);
    assert(cache_ext_list_node_removed(&n) && cache_ext_list_node_freed(&n));
    assert(atomic_read(&n.scheduled)==1);
    puts("PASS unpublished/free(NULL)");
    init(&n,&f,0); cache_ext_list_node_mark_removed(&n);
    cache_ext_list_node_free_removed(&n); cache_ext_list_node_free_removed(&n);
    assert(atomic_read(&n.scheduled)==1);
    puts("PASS premarked deletion / repeated release within protected lifetime");
    for(int pins=1;pins<=3;pins++) {
        init(&n,&f,pins); cache_ext_list_node_mark_removed(&n);
        cache_ext_list_node_free_removed(&n);
        assert(!atomic_read(&n.scheduled));
        for(int i=0;i<pins;i++) {
            cache_ext_list_node_unpin(&n);
            assert(atomic_read(&n.scheduled)==(i==pins-1));
        }
        assert(atomic_read(&f.refs)==1);
    }
    puts("PASS final ordinary unpin / folio reference balance");
    struct cache_ext_ds_registry registry;
    pthread_mutex_init(&registry.lock,NULL);
    for(int success=0;success<=1;success++) {
        init(&n,&f,0); atomic_store(&n.pin_count,1); // node-only migration reservation
        atomic_or(CACHE_EXT_NODE_MIGRATING,&n.state); dst.cache_ext_node=NULL;
        struct cache_ext_migration m={&n,&registry};
        cache_ext_list_node_mark_removed(&n); f.cache_ext_node=NULL;
        cache_ext_list_node_free_removed(&n); assert(!atomic_read(&n.scheduled));
        cache_ext_migration_end(&f,&dst,&m,success);
        assert(atomic_read(&n.scheduled)==1 && atomic_read(&f.refs)==1);
        assert(dst.cache_ext_node==NULL && m.node==NULL && m.registry==NULL);
        assert(!(atomic_read(&n.state)&CACHE_EXT_NODE_MIGRATING));
    }
    pthread_mutex_destroy(&registry.lock);
    puts("PASS removal wins over migration success/failure, no folio_put for reservation");
    for(int transfer=0;transfer<=1;transfer++) for(int i=0;i<500;i++) {
        init(&n,&f,1); cache_ext_list_node_mark_removed(&n);
        pthread_barrier_init(&barrier,NULL,4);
        struct task tasks[3]={{&n,0},{&n,0},{&n,transfer?2:1}};
        pthread_t threads[3];
        for(int j=0;j<3;j++) assert(!pthread_create(&threads[j],NULL,race,&tasks[j]));
        pthread_barrier_wait(&barrier);
        for(int j=0;j<3;j++) pthread_join(threads[j],NULL);
        pthread_barrier_destroy(&barrier);
        assert(atomic_read(&n.scheduled)==1 && atomic_read(&f.refs)==1+transfer);
        if(transfer) folio_put(&f); // reclaim eventually releases transferred ref
    }
    puts("PASS 500 ordinary + 500 transfer release/release/final-unpin races");
}
'''
        with tempfile.TemporaryDirectory(prefix='node-free-removed-') as td:
            src, binary = Path(td)/'test.c', Path(td)/'test'
            src.write_text(preamble + defines + '\n' + functions + '\n' + cases)
            subprocess.run(['gcc', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-O2',
                            '-pthread', '-fsanitize=address,undefined', str(src), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == '__main__':
    unittest.main()
