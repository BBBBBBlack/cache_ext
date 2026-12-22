/* Userspace fixtures for the actual functions extracted in test_l1s1_reclaim.py (F1 + C1 + L1 +
 * L1s1). Same stubs as test_l1_reclaim.c, plus the registry fields, lock and task the l1s1 order
 * kfunc uses.
 */
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

typedef unsigned long u64;
typedef unsigned int u32;
#define CONFIG_CMA 1
#define MAX_NR_ZONES 3
#define CE_NR_LISTS 8
#define CE_ID_BITS 3
#define SWAP_CLUSTER_MAX 32
#define LRU_INACTIVE_FILE 0
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,y) ((x)=(y))
#define likely(x) (x)
#define unlikely(x) (x)
#define BIT(n) (1UL << (n))
#define VM_WARN_ON_ONCE_FOLIO(x,f) assert(!(x))
#define VM_BUG_ON_FOLIO(x,f) assert(!(x))
#define min(a,b) ((a)<(b)?(a):(b))
#define min_t(t,a,b) min(a,b)
#define DIV_ROUND_UP(a,b) (((a)+(b)-1)/(b))
#define mult_frac(x,a,b) ((x)*(a)/(b))
#define EPERM 1
#define ENOENT 2
#define EINVAL 22
#define EALREADY 114
typedef signed char s8;
struct list_head { struct list_head *prev, *next; };
#define LIST_HEAD(x) struct list_head x = {&x,&x}
static bool list_empty(struct list_head *h) { return h->next == h; }
static void list_del(struct list_head *x) { x->prev->next=x->next; x->next->prev=x->prev; }
static void list_add(struct list_head *x, struct list_head *h) {
	x->prev=h; x->next=h->next; h->next->prev=x; h->next=x;
}
static void list_move(struct list_head *x, struct list_head *h) { list_del(x); list_add(x,h); }
static void list_splice(struct list_head *a, struct list_head *h) {
	if (list_empty(a)) return;
	a->next->prev=h; a->prev->next=h->next; h->next->prev=a->prev; h->next=a->next;
}

struct folio {
	struct list_head lru;
	unsigned long cache_ext_state;
	int zone, seq;
	bool mapped, busy, cma, mapping;
};
struct cache_ext_lruvec {
	struct list_head lists[CE_NR_LISTS];
	unsigned long nr_pages[CE_NR_LISTS], nr_zone[MAX_NR_ZONES];
	bool enabled;
	int epoch;
};
struct scan_control { s8 reclaim_idx; bool may_unmap; };
struct cache_ext_reclaim_stats { int unused; };
struct reclaim_stat { int unused; };
enum { CACHE_EXT_RECLAIM_forced_scanned, CACHE_EXT_RECLAIM_forced_pages,
       CACHE_EXT_RECLAIM_forced_first_scanned, NR_STATS };
enum { CACHE_EXT_BACKEND_NODE = 0, CACHE_EXT_BACKEND_LRUVEC = 1 };
/* The l1s1 registry fields, with an int for the rwlock. */
struct task_struct { int pid; };
struct cache_ext_ds_registry {
	int lock;
	u64 generation;
	unsigned char backend, id_bitmap;
	struct task_struct *order_task;
	bool order_called;
	u32 forced_order;
};
struct mem_cgroup { unsigned long cache_ext_reclaim_stats[NR_STATS]; struct cache_ext_ds_registry reg; };
#define cache_ext_ds_registry_from_memcg(m) (&(m)->reg)
struct lruvec {
	struct cache_ext_lruvec ce;
	struct mem_cgroup memcg;
	struct list_head lists[1];
	unsigned long native;
};
#define lruvec_memcg(l) (&(l)->memcg)
#define lruvec_pgdat(l) 1
#define folio_pgdat(f) 1
#define folio_nr_pages(f) 1
#define folio_zonenum(f) ((f)->zone)
#define folio_mapped(f) ((f)->mapped)
#define skip_cma(f,sc) ((f)->cma)
#define folio_try_get(f) true
#define folio_test_clear_lru(f) (!(f)->busy)
#define folio_put(f) ((void)0)
#define folio_test_unevictable(f) false
#define folio_test_active(f) false
#define folio_clear_active(f) ((void)0)
#define ce_home(x) (x)
#define ce_epoch(x) 0
#define folio_test_anon(f) false
#define folio_test_large(f) false
#define folio_test_swapbacked(f) false
#define CE_INSERT_COLD 1
#define ce_word_andnot(word,mask) 0
#define list_add_tail(x,h) list_add(x,(h)->prev)
#define update_lru_size(...) ((void)0)
#define atomic64_add(n,p) (*(p)+=(n))
#define lruvec_lru_size(l,lr,idx) ((l)->native+ce_managed_through(&(l)->ce,idx))
static int held, visits, locks, total_visits, no_reclaim, taken, feedback, order[256];
static bool keep;
#define spin_lock_irq(l) do { assert(!held && ++locks < 100); held=1; visits=0; } while(0)
#define spin_unlock_irq(l) do { assert(held && visits<=32); held=0; } while(0)
#define cond_resched() assert(!held)
static struct folio *lru_to_folio(struct list_head *h) {
	assert(held && !list_empty(h)); visits++; total_visits++;
	return (struct folio *)h->prev;
}
static unsigned memalloc_noreclaim_save(void) { assert(!held && !no_reclaim); no_reclaim=1; return 7; }
static void memalloc_noreclaim_restore(unsigned f) { assert(no_reclaim && f==7); no_reclaim=0; }
static unsigned long reclaim_folio_list(struct list_head *h, int node,
		struct cache_ext_reclaim_stats *s, struct scan_control *sc, struct reclaim_stat *r) {
	unsigned long n=0;
	assert(no_reclaim && !held && node==1);
	while (!list_empty(h)) {
		struct folio *f=(struct folio *)h->prev;
		assert(f->zone<=sc->reclaim_idx && !f->cma && (!f->mapped || sc->may_unmap));
		order[taken++]=f->seq;
		list_del(&f->lru); n++;
	}
	return keep ? 0 : n;
}
#define cache_ext_reclaim_feedback(l,sc,n,m,r) do { assert(!held && (m)==(n)); feedback+=(n); } while(0)
/* Keep the real policy walk, replacing the BPF callback by an eligibility assertion. */
typedef int bpf_callback_t;
struct cache_ext_eviction_ctx { struct folio *folios_to_evict[32]; unsigned nr_folios_to_evict; };
struct cache_ext_iterate_opts {
	int nr_folios_deferred, nr_folios_continue, nr_folios_retry, nr_folios_evict;
};
enum { CACHE_EXT_DONE_ITER, CACHE_EXT_MAX_ITER_REACHED, CACHE_EXT_CONTINUE_ITER,
       CACHE_EXT_RETRY_LATER, CACHE_EXT_STOP_ITER, CACHE_EXT_EVICT_NODE, CACHE_EXT_EVICT_ARRAY_FILLED };
#define CE_MAX_ITER 4096
#define ARRAY_SIZE(a) (sizeof(a)/sizeof(*(a)))
#define list_first_entry(h,t,m) ((struct folio *)(h)->next)
#define list_for_each_entry_safe_reverse(f,p,h,m) \
	for ((f)=(struct folio *)(h)->prev; (struct list_head *)(f)!=(h) && \
	     ((p)=(struct folio *)(f)->lru.prev,1); (f)=(p))
#define ce_move(...) assert(0)
#define ce_set_putback(...) ((void)0)
#define cache_ext_evict_ctx_full(c) false
#define pr_warn_once(...) assert(0)
#define ce_consume_deferred(memcg,f) (assert((f)->seq==3),false)
#define ce_call_with_view(fn,it,f) (assert(held && (f)->seq==3),CACHE_EXT_EVICT_NODE)
/* The order kfunc: registry write lock, the calling task, node-backend list lookup. */
static int wlocked;
static struct task_struct task_a, task_b, *cur = &task_a;
#define current cur
#define __bpf_kfunc
#define write_lock_irqsave(l,f) do { assert(!wlocked); wlocked=1; (f)=0; } while(0)
#define write_unlock_irqrestore(l,f) do { assert(wlocked); wlocked=0; (void)(f); } while(0)
struct cache_ext_list { int unused; };
static struct cache_ext_list node_lists[2];
static struct cache_ext_list *cache_ext_ds_registry_get(struct cache_ext_ds_registry *r, u64 h) {
	(void)r;
	assert(!wlocked);	/* the node lookup takes the registry lock itself */
	return (h == (u64)&node_lists[0] || h == (u64)&node_lists[1]) ? (struct cache_ext_list *)h : NULL;
}
#include "helpers.h"

static struct lruvec lv;
static struct folio pages[256];
static struct scan_control sc={.reclaim_idx=0};
static void reset(unsigned long native) {
	assert(!held && !no_reclaim && taken==feedback);
	memset(&lv,0,sizeof(lv)); memset(pages,0,sizeof(pages));
	for (int i=0;i<CE_NR_LISTS;i++)
		lv.ce.lists[i].next=lv.ce.lists[i].prev=&lv.ce.lists[i];
	lv.lists[0].next=lv.lists[0].prev=&lv.lists[0];
	lv.ce.enabled=true; lv.native=native; locks=total_visits=taken=feedback=0; keep=false;
}
static void add(int seq,int zone,int id) {
	struct folio *f=&pages[seq];
	f->zone=zone; f->cache_ext_state=id; f->seq=seq;
	f->mapping=true;
	assert(ce_lruvec_add(&lv, f, false));
}
static unsigned long ce_stat(int i) { return lv.memcg.cache_ext_reclaim_stats[i]; }
/* S3FIFO's order: small (list 2) first, then the rest by id. */
#define SMALL_FIRST (2u | 1u<<4 | 3u<<8 | 4u<<12 | 5u<<16 | 6u<<20 | 7u<<24)
#define H(gen,id) (((u64)(gen) << CE_ID_BITS) | (id))
#define SET(m,a) bpf_cache_ext_list_set_forced_order((m),(a),sizeof(a))
static void reopen(struct mem_cgroup *m) {
	m->reg.order_called=false; m->reg.forced_order=0;
	cache_ext_ds_registry_open_init(m);
}

int main(void) {
	unsigned long b, scanned;

	/* Mode 0 (no cap): test_l1_reclaim.c's cases, unchanged. */
	reset(100);
	for (int i=0;i<200;i++) add(i,1,1);
	b=32;
	assert(!cache_ext_l1_fallback_budget(&lv,&sc,&b,32,false) && b==32 && !locks);
	assert(!cache_ext_lruvec_fallback(&lv,32,32,&sc,&scanned,false));
	assert(!scanned && total_visits==200 && lv.ce.nr_pages[1]==200);
	reset(4);
	for (int i=0;i<101;i++) add(i,2,1);
	for (int i=101;i<105;i++) add(i,0,1);
	b=8;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,8,false)==4 && b==4);
	assert(total_visits==105 && locks==4 && lv.ce.nr_zone[0]==0);
	for (int i=0;i<4;i++) assert(order[i]==101+i);
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1+i%2);
	pages[0].busy=true; pages[1].mapped=true;
	for(int i=2;i<68;i++) pages[i].cma=true;
	b=70;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,70,false)==2);
	assert(b==66 && total_visits==70 && ce_stat(CACHE_EXT_RECLAIM_forced_scanned)==4);
	/* Mode 0 overshoots: a 1-page goal takes a whole batch. */
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1);
	b=70;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,1,false)==32 && locks==1 && !b);

	/* Cap: a 1-page goal takes 1 page, the coldest; goal met, so the whole share is deducted. */
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1);
	b=70;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,1,true)==1 && locks==1 && !b);
	assert(taken==1 && order[0]==0 && !ce_stat(CACHE_EXT_RECLAIM_forced_first_scanned));
	/* Cap with every forced folio kept: batches of the missing 2 until the credit is spent. */
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1);
	b=70; keep=true;
	assert(!cache_ext_l1_fallback_budget(&lv,&sc,&b,2,true) && !b && taken==70 && locks==35);

	/* Mode 0 ignores a policy order: proportional, list 1 first. */
	reset(0);
	for(int i=0;i<50;i++) add(i,0,1);
	for(int i=50;i<60;i++) add(i,0,2);
	lv.memcg.reg.forced_order=SMALL_FIRST;
	b=60;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,60,false)==60 && order[0]==0);
	assert(!ce_stat(CACHE_EXT_RECLAIM_forced_first_scanned));
	/* Cap without an order: id order, list 1 (S3FIFO main) first. */
	reset(0);
	for(int i=0;i<50;i++) add(i,0,1);
	for(int i=50;i<60;i++) add(i,0,2);
	b=60;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,1,true)==1 && order[0]==0);
	/* Cap with the order: list 2 first, coldest first, then list 1 when list 2 runs out. */
	reset(0);
	for(int i=0;i<50;i++) add(i,0,1);
	for(int i=50;i<60;i++) add(i,0,2);
	lv.memcg.reg.forced_order=SMALL_FIRST;
	b=60;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,3,true)==3 && locks==1);
	for (int i=0;i<3;i++) assert(order[i]==50+i);
	assert(ce_stat(CACHE_EXT_RECLAIM_forced_first_scanned)==3);
	b=60;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,15,true)==15 && locks==2);
	for (int i=3;i<10;i++) assert(order[i]==50+i);
	for (int i=10;i<18;i++) assert(order[i]==i-10);
	assert(ce_stat(CACHE_EXT_RECLAIM_forced_first_scanned)==10 && ce_stat(CACHE_EXT_RECLAIM_forced_scanned)==18);
	assert(lv.ce.nr_pages[2]==0 && lv.ce.nr_pages[1]==42);

	/* Order encoding on the lruvec backend: named lists first, the rest by id. */
	struct mem_cgroup *m=&lv.memcg;
	struct cache_ext_ds_registry *reg=&m->reg;
	u32 o=0;
	reset(0);
	reg->generation=5; reg->id_bitmap=BIT(1)|BIT(2); reg->backend=CACHE_EXT_BACKEND_LRUVEC;
	u64 two[2]={H(5,2),H(5,1)}, stale[1]={H(4,1)}, unused[1]={H(5,3)}, dup[2]={H(5,1),H(5,1)};
	u64 eight[8]={H(5,1),H(5,2),1,2,3,4,5,6};
	assert(!cache_ext_l1_forced_order(reg,two,2,&o) && o==SMALL_FIRST);
	assert(cache_ext_l1_forced_order(reg,stale,1,&o)==-ENOENT);
	assert(cache_ext_l1_forced_order(reg,unused,1,&o)==-ENOENT);

	/* The kfunc: only while init runs, only from the attaching task, only once. */
	assert(SET(m,two)==-EPERM && !reg->order_called && !reg->forced_order);
	cache_ext_ds_registry_open_init(m);
	assert(reg->order_task==&task_a);
	cur=&task_b;
	assert(SET(m,two)==-EPERM && !reg->order_called);
	cur=&task_a;
	assert(SET(m,two)==0 && reg->forced_order==SMALL_FIRST && reg->order_called);
	assert(SET(m,two)==-EALREADY && reg->forced_order==SMALL_FIRST);
	cache_ext_ds_registry_end_init(m);
	assert(!reg->order_task && SET(m,two)==-EPERM);
	/* A bad first call stores nothing and still uses up the one call. */
	reopen(m);
	assert(bpf_cache_ext_list_set_forced_order(m,two,12)==-EINVAL);
	assert(SET(m,two)==-EALREADY && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	reopen(m);
	assert(bpf_cache_ext_list_set_forced_order(m,two,0)==-EINVAL && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	reopen(m);
	assert(SET(m,dup)==-EINVAL && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	reopen(m);
	assert(SET(m,eight)==-EINVAL && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	reopen(m);
	assert(SET(m,stale)==-ENOENT && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	assert(bpf_cache_ext_list_set_forced_order(NULL,two,sizeof(two))==-EINVAL);

	/* Node backend: handles are list addresses, checked by the registry lookup; nothing stored. */
	reg->backend=CACHE_EXT_BACKEND_NODE;
	u64 nodes[2]={(u64)&node_lists[1],(u64)&node_lists[0]};
	reopen(m);
	assert(SET(m,nodes)==0 && reg->order_called && !reg->forced_order);
	assert(SET(m,nodes)==-EALREADY);
	cache_ext_ds_registry_end_init(m);
	reopen(m);
	assert(SET(m,two)==-ENOENT && !reg->forced_order);
	cache_ext_ds_registry_end_init(m);
	assert(!wlocked && !held);
	return 0;
}
