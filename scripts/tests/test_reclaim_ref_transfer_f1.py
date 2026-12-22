"""Execute actual candidate/isolation/reclaim glue against ownership stubs.

RCU storage is retained by the harness; this is not a kernel lockdep test.
"""
from pathlib import Path
import os
import re
import subprocess
import tempfile
import unittest
from test_node_free_removed import function

ROOT = Path(__file__).resolve().parents[2]

class RefTransferTests(unittest.TestCase):
    def build_code(self):
        ds=(ROOT/'linux/mm/cache_ext_ds.c').read_text()
        vm=(ROOT/'linux/mm/vmscan.c').read_text()
        h=(ROOT/'linux/include/linux/cache_ext.h').read_text()
        body=function(vm,'__cache_ext_isolate_and_reclaim')
        stats=sorted(set(re.findall(r'CACHE_EXT_RECLAIM_\w+',body)))
        code=r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stddef.h>
#include <string.h>
#include <stdio.h>
#define __always_inline inline __attribute__((always_inline))
#define noinline
#define BIT(n) (1U<<(n))
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,v) ((x)=(v))
#define smp_store_release(p,v) (*(p)=(v))
#define atomic_read(p) atomic_load(p)
#define atomic_inc(p) ((void)atomic_fetch_add(p,1))
#define atomic_dec_and_test(p) (atomic_fetch_sub(p,1)==1)
#undef atomic_fetch_or
#define atomic_fetch_or(v,p) atomic_fetch_or_explicit(p,v,memory_order_seq_cst)
#define atomic_or(v,p) ((void)atomic_fetch_or(v,p))
#define pr_debug(...) ((void)0)
#define pr_debug_ratelimited(...) ((void)0)
#define ARRAY_SIZE(x) (sizeof(x)/sizeof((x)[0]))
#define min(a,b) ((a)<(b)?(a):(b))
#define WB_REASON_VMSCAN 0
#define VMSCAN_THROTTLE_WRITEBACK 0
struct list_head { struct list_head *next,*prev; };
#define LIST_HEAD(name) struct list_head name={&name,&name}
static void list_add(struct list_head *n,struct list_head *h) {
 n->next=h->next;n->prev=h;h->next->prev=n;h->next=n;
}
static void list_del(struct list_head *n) {n->next->prev=n->prev;n->prev->next=n->next;}
struct cache_ext_list_node;
struct folio {struct list_head lru;struct cache_ext_list_node *cache_ext_node;
 int refs,gets,puts,pages,zone,vec,id;bool unevictable,on_lru,anon,active;};
struct cache_ext_list_node {struct folio *folio; _Atomic int pin_count,state;
 uint64_t ready_generation;int frees;};
struct lruvec {int lock,delta,lru,zone;};
static struct lruvec lv, lv_other;
static int held, acquisitions, releases;
static bool remove_during_isolation;
static void (*on_lock)(struct folio *);
enum lru_list {LRU_ACTIVE_ANON,LRU_INACTIVE_ANON,LRU_ACTIVE_FILE,LRU_INACTIVE_FILE};
static bool folio_try_get(struct folio *f) {if(!f->refs)return false;f->refs++;f->gets++;return true;}
static void folio_put(struct folio *f) {assert(!held);assert(f->refs>0);f->refs--;f->puts++;}
static bool folio_test_unevictable(struct folio *f){return f->unevictable;}
static bool folio_test_clear_lru(struct folio *f){bool old=f->on_lru;f->on_lru=false;return old;}
static bool folio_test_anon(struct folio *f){return f->anon;}
static bool folio_test_active(struct folio *f){return f->active;}
static bool folio_is_file_lru(struct folio *f){return !f->anon;}
static int folio_nr_pages(struct folio *f){return f->pages;}
static int folio_zonenum(struct folio *f){return f->zone;}
static struct lruvec *folio_lruvec_lock_irq(struct folio *f){
 struct lruvec *l=f->vec?&lv_other:&lv;
 assert(!held && !l->lock && !f->on_lru);held=1;acquisitions++;l->lock=1;
 if(on_lock)on_lock(f);return l;
}
static void update_lru_size(struct lruvec *l,enum lru_list type,int z,long n){assert(l->lock);l->delta+=n;l->lru=type;l->zone=z;}
static void unlock_page_lruvec_irq(struct lruvec *l){assert(held && l->lock);l->lock=0;held=0;releases++;}
static struct lruvec *folio_lruvec_relock_irq(struct folio *f,struct lruvec *l){
 assert(!f->on_lru); // memcg match must follow PG_lru ownership
 struct lruvec *want=f->vec?&lv_other:&lv;
 if(l){assert(held && l->lock);if(l==want)return l;unlock_page_lruvec_irq(l);}
 return folio_lruvec_lock_irq(f);
}
static void free_node(struct cache_ext_list_node *n){assert(!held);assert(!atomic_read(&n->pin_count));assert(!n->frees++);}
#define kfree_rcu(n,field) free_node(n)
struct cache_ext_eviction_ctx {unsigned long request_nr_folios_to_evict,nr_folios_to_evict;
 struct folio *folios_to_evict[32];struct cache_ext_list_node *nodes_to_evict[32];};
struct mem_cgroup {};
struct cache_ext_ops {void (*evict_folios)(struct cache_ext_eviction_ctx *,struct mem_cgroup *);};
struct reclaim_stat {unsigned long nr_unqueued_dirty,nr_dirty,nr_congested,nr_writeback,nr_immediate;};
struct scan_control {struct {unsigned long dirty,congested,unqueued_dirty,writeback,immediate,taken,file_taken;} nr;};
static struct mem_cgroup *lruvec_memcg(struct lruvec *l){(void)l;return NULL;}
static void *lruvec_pgdat(struct lruvec *l){return l;}
static bool writeback_throttling_sane(struct scan_control *s){(void)s;return true;}
static void reclaim_throttle(void *p,int why){(void)p;(void)why;}
static void wakeup_flusher_threads(int why){(void)why;}
'''
        code+='\n'.join(re.findall(r'^#define CACHE_EXT_NODE_.*$',h,re.M))+'\n'
        code+='enum {'+','.join(stats)+', STAT_COUNT};\nstruct cache_ext_reclaim_stats {unsigned long count[STAT_COUNT];};\n'
        code+='\n'.join(function(h,n) for n in ['cache_ext_list_node_removed','cache_ext_list_node_freed','cache_ext_list_node_migrating','cache_ext_list_node_mark_removed','cache_ext_list_node_try_mark_freed'])
        code+='\n'+'\n'.join(function(ds,n) for n in ['cache_ext_list_node_free_removed','cache_ext_list_node_try_pin','cache_ext_list_node_put_pin','cache_ext_list_node_unpin','cache_ext_list_node_unpin_for_reclaim'])
        code+=r'''
static struct folio f,wrong;
static struct cache_ext_list_node node;
static int mode,isolated,selected;
static void select_pages(struct cache_ext_eviction_ctx *ctx,struct mem_cgroup *m) {
 (void)m;
 for(int i=0;i<(mode==3?2:1);i++) {
  assert(cache_ext_list_node_try_pin(&node));
  ctx->folios_to_evict[i]=mode==4?&wrong:&f;ctx->nodes_to_evict[i]=&node;
  ctx->nr_folios_to_evict++;selected++;
 }
 if(mode==5) {cache_ext_list_node_mark_removed(&node);f.cache_ext_node=NULL;}
}
static void simulate_delete(struct folio *folio) {
 assert(atomic_read(&node.pin_count)>0); // migration_begin cannot rebind here
 if(remove_during_isolation) {
  cache_ext_list_node_mark_removed(&node);folio->cache_ext_node=NULL;
  cache_ext_list_node_free_removed(&node);assert(!node.frees);
 }
}
static unsigned long reclaim_pages_with_stats(struct list_head *head,struct cache_ext_reclaim_stats *s,
 struct scan_control *sc,struct reclaim_stat *r) {
 (void)s;(void)sc;(void)r;unsigned long pages=0;
 assert(!atomic_read(&node.pin_count)); // including duplicate failed candidates
 while(head->next!=head) {
  struct folio *x=(void *)((char *)head->next - offsetof(struct folio,lru));
  assert(x==&f && !x->on_lru && x->refs==2); // backing ref + ONE isolation ref
  isolated++;pages+=x->pages;list_del(&x->lru);
  folio_put(x); // simulate reclaim/putback returning its one isolation ref
 }
 return pages;
}
'''
        setting=re.search(r'static unsigned int cache_ext_lru_lock_batch __read_mostly = (\d+);',vm)
        if setting:code+='\nstatic unsigned int cache_ext_lru_lock_batch = '+setting[1]+';\n'
        code+='\n'+function(vm,'cache_ext_isolate_pinned_folio')+'\n'+body
        code+=r'''
int main(void) {
 for(mode=0;mode<7;mode++) for(int kind=0;kind<4;kind++) {
  struct cache_ext_reclaim_stats stats={};struct scan_control sc={};
  struct cache_ext_ops ops={select_pages};
  memset(&f,0,sizeof(f));memset(&node,0,sizeof(node));memset(&lv,0,sizeof(lv));
  node.folio=&f;node.ready_generation=123;f.cache_ext_node=&node;f.refs=1;
  f.on_lru=mode!=2;f.unevictable=mode==1;f.anon=kind<2;f.active=!(kind&1);
  f.pages=(kind&1)?1:512;f.zone=2;f.lru.next=f.lru.prev=&f.lru;
  held=acquisitions=releases=0;isolated=selected=0;remove_during_isolation=mode==6;on_lock=simulate_delete;
  unsigned long reclaimed=__cache_ext_isolate_and_reclaim(&lv,2,&ops,&stats,&sc);
  bool success=mode==0||mode==3||mode==6;
  assert(isolated==success && reclaimed==(success?f.pages:0));
  assert(f.refs==1 && !atomic_read(&node.pin_count));
  assert(f.gets==selected && f.puts==selected); // no isolate get / successful unpin put
  assert(lv.delta==(success?-f.pages:0));
  if(success)assert(lv.lru==kind && lv.zone==2);
  assert(node.frees==(mode==5||mode==6));
 }
 // Existing full-unpin users and transfer users share final-free arbitration.
 memset(&node,0,sizeof(node));memset(&f,0,sizeof(f));node.folio=&f;f.refs=1;
 for(int i=0;i<3;i++)assert(cache_ext_list_node_try_pin(&node));
 cache_ext_list_node_mark_removed(&node);cache_ext_list_node_free_removed(&node);
 cache_ext_list_node_unpin_for_reclaim(&node);assert(f.refs==4 && !node.frees);
 cache_ext_list_node_unpin(&node);assert(f.refs==3 && !node.frees);
 cache_ext_list_node_unpin_for_reclaim(&node);assert(f.refs==3 && node.frees==1);
 folio_put(&f);folio_put(&f);assert(f.refs==1);
 memset(&node,0,sizeof(node));node.folio=&f;
 atomic_store(&node.state,CACHE_EXT_NODE_MIGRATING);
 assert(!cache_ext_list_node_try_pin(&node));
 atomic_store(&node.state,0);f.refs=0;assert(!cache_ext_list_node_try_pin(&node));
 puts("PASS real reclaim glue: success/failure/duplicate/binding/removal; 4 LRU classes, large folios, final pin, migration exclusion");
}
'''
        return code

    def run_code(self, code):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'test.c';binary=Path(tmp)/'test';src.write_text(code)
            subprocess.run(['clang-17','-O1','-g','-Wno-macro-redefined','-fsanitize=address,undefined',str(src),'-o',str(binary)],check=True)
            subprocess.run([str(binary)],check=True,env={**os.environ,'ASAN_OPTIONS':'detect_leaks=0'})

    def test_actual_glue_reference_accounting(self):
        self.run_code(self.build_code())

if __name__=='__main__':
    unittest.main()
