/* Userspace fixtures for the actual functions extracted in test_l1_reclaim.py. */
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

#define CONFIG_CMA 1
#define MAX_NR_ZONES 3
#define CE_NR_LISTS 8
#define SWAP_CLUSTER_MAX 32
#define LRU_INACTIVE_FILE 0
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,y) ((x)=(y))
#define likely(x) (x)
#define unlikely(x) (x)
#define VM_WARN_ON_ONCE_FOLIO(x,f) assert(!(x))
#define VM_BUG_ON_FOLIO(x,f) assert(!(x))
#define min(a,b) ((a)<(b)?(a):(b))
#define min_t(t,a,b) min(a,b)
#define DIV_ROUND_UP(a,b) (((a)+(b)-1)/(b))
#define mult_frac(x,a,b) ((x)*(a)/(b))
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
enum { CACHE_EXT_RECLAIM_forced_scanned, CACHE_EXT_RECLAIM_forced_pages };
struct mem_cgroup { unsigned long cache_ext_reclaim_stats[2]; };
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
typedef unsigned long u64;
typedef int bpf_callback_t;
struct cache_ext_eviction_ctx { struct folio *folios_to_evict[32]; unsigned nr_folios_to_evict; };
struct cache_ext_iterate_opts {
	int nr_folios_deferred, nr_folios_continue, nr_folios_retry, nr_folios_evict;
};
enum { CACHE_EXT_DONE_ITER, CACHE_EXT_MAX_ITER_REACHED, CACHE_EXT_CONTINUE_ITER,
       CACHE_EXT_RETRY_LATER, CACHE_EXT_STOP_ITER, CACHE_EXT_EVICT_NODE, CACHE_EXT_EVICT_ARRAY_FILLED };
#define EINVAL 22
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
int main(void) {
	unsigned long b, scanned;
	reset(100);
	for (int i=0;i<200;i++) add(i,1,1);
	b=32;
	assert(!cache_ext_l1_fallback_budget(&lv,&sc,&b,32) && b==32 && !locks);
	/* No eligible pages even though the caller reserved credits. */
	assert(!cache_ext_lruvec_fallback(&lv,32,32,&sc,&scanned));
	assert(!scanned && total_visits==200 && lv.ce.nr_pages[1]==200);
	reset(4);
	for (int i=0;i<101;i++) add(i,2,1);
	for (int i=101;i<105;i++) add(i,0,1);
	b=8;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,8)==4 && b==4);
	assert(total_visits==105 && locks==4 && lv.ce.nr_zone[0]==0);
	for (int i=0;i<4;i++) assert(order[i]==101+i);
	ce_to_native(&lv,&pages[0],1);
	assert(lv.ce.nr_zone[2]==100 && lv.ce.nr_pages[1]==100);
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1+i%2);
	pages[0].busy=true; pages[1].mapped=true;
	for(int i=2;i<68;i++) pages[i].cma=true;
	b=70;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,70)==2);
	assert(b==66 && total_visits==70 && lv.memcg.cache_ext_reclaim_stats[0]==4);
	reset(0);
	for(int i=0;i<40;i++) add(i,0,1);
	b=40; keep=true;
	assert(!cache_ext_l1_fallback_budget(&lv,&sc,&b,40) && b==0 && taken==40);
	reset(0);
	for(int i=0;i<70;i++) add(i,0,1);
	b=70;
	assert(cache_ext_l1_fallback_budget(&lv,&sc,&b,1)==32 && locks==1 && !b);
	reset(0);
	LIST_HEAD(out);
	struct ce_sink sink={.out=&out, .limits=cache_ext_scan_limits(&sc)};
	struct cache_ext_l1_call call={.lruvec=&lv, .sink=&sink};
	struct cache_ext_iterate_opts opts={};
	add(0,1,1); add(1,0,1); add(2,0,1); add(3,0,1);
	pages[1].cma=true; pages[2].mapped=true;
	assert(ce_walk(&call,1,0,&opts,NULL,true)==CACHE_EXT_DONE_ITER);
	assert(!held && !call.in_walk && call.ctx.nr_folios_to_evict==1);
	assert(call.ctx.folios_to_evict[0]==&pages[3] && sink.nr_taken==1);
	assert(lv.ce.nr_zone[0]==2 && lv.ce.nr_zone[1]==1 && lv.ce.nr_pages[1]==3);
	return 0;
}
