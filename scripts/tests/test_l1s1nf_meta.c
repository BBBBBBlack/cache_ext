/* Userspace fixtures for the actual state-word functions extracted in test_l1s1nf_reclaim.py
 * (F1 + C1 + L1 + L1s1 + L1s1nf): admission, can_admit, the metadata accessors and the new
 * bpf_cache_ext_folio_meta_add_return. The CE_* layout and helpers come from
 * <linux/cache_ext_state.h> itself.
 */
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>

typedef unsigned long long u64;
typedef long long s64;
typedef unsigned int u32;
typedef unsigned char u8;
#define READ_ONCE(x) (x)
#define WRITE_ONCE(x,y) ((x)=(y))
#define BIT(n) (1UL << (n))
#define GENMASK(h,l) (((~0UL) << (l)) & (~0UL >> (63 - (h))))
#define GENMASK_ULL(h,l) (((~0ULL) << (l)) & (~0ULL >> (63 - (h))))
#define FIELD_GET(m,v) (((v) & (m)) >> __builtin_ctzll(m))
#define FIELD_PREP(m,v) ((((unsigned long)(v)) << __builtin_ctzll(m)) & (m))
#define clamp_t(t,v,lo,hi) ({ t __v = (v), __l = (lo), __h = (hi); \
	__v = __v < __l ? __l : __v; __v > __h ? __h : __v; })
#define S64_MIN ((s64)(-9223372036854775807LL - 1))
static inline s64 sign_extend64(u64 value, int index)
{
	unsigned char shift = 63 - index;
	return (s64)(value << shift) >> shift;
}
#define try_cmpxchg(p,o,n) ({ bool __ok = *(p) == *(o); \
	if (__ok) *(p) = (n); else *(o) = *(p); __ok; })
static int warns;
#define WARN_ON_ONCE(c) ({ bool __w = !!(c); if (__w) warns++; __w; })
struct cache_ext_ds_registry { u64 generation; unsigned char id_bitmap; };
struct mem_cgroup { struct cache_ext_ds_registry reg; };
#define cache_ext_ds_registry_from_memcg(m) (&(m)->reg)
struct folio { unsigned long cache_ext_state; struct mem_cgroup *memcg; bool large; };
#define folio_memcg(f) ((f)->memcg)
#define folio_test_large(f) ((f)->large)
/* The folio whose folio_added hook runs (a per-CPU variable in the kernel). */
static struct folio *cache_ext_l1_adding;
#define this_cpu_read(x) (x)
#define __bpf_kfunc
#include "helpers.h"

#define H(gen,id) (((u64)(gen) << CE_ID_BITS) | (id))

int main(void)
{
	struct mem_cgroup m = { .reg = { .generation = 5, .id_bitmap = BIT(1) | BIT(2) } };
	struct folio f = { .memcg = &m }, g = { .memcg = &m }, big = { .memcg = &m, .large = true };
	unsigned long w;
	s64 v = 0;

	/* can_admit: only for the folio whose folio_added hook runs, and not a large one. */
	assert(bpf_cache_ext_folio_can_admit(&f) == 0);
	assert(bpf_cache_ext_folio_can_admit(NULL) == -EINVAL);
	cache_ext_l1_adding = &big;
	assert(bpf_cache_ext_folio_can_admit(&big) == 0);
	cache_ext_l1_adding = &f;
	assert(bpf_cache_ext_folio_can_admit(&f) == 1);

	/* Admission writes a tagged word with the attach epoch and both values. */
	assert(!cache_ext_l1_admit(&f, H(5, 1), false, true, 5, 3, -2));
	assert((f.cache_ext_state & CE_TAG) && ce_home(f.cache_ext_state) == 1);
	assert(ce_epoch(f.cache_ext_state) == 5);
	assert(cache_ext_l1_admit(&f, H(5, 1), false, true, 5, 0, 0) == -EEXIST);
	assert(cache_ext_l1_admit(&f, H(5, 1), false, true, 4, 0, 0) == -ESTALE);

	/* meta_add_return: the value it stored, saturating at the cap and at 24 bits. */
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, -1, CE_META_MAX, 5) == 2);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, -1, CE_META_MAX, 5) == 1);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, 10, 4, 5) == 4);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, 1LL << 50, 1LL << 50, 5) == CE_META_MAX);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, -(1LL << 50), CE_META_MAX, 5) == CE_META_MIN);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 1, 1, CE_META_MAX, 5) == -1);
	assert(!bpf_cache_ext_folio_meta_get(&f, 0, 5, &v) && v == CE_META_MIN);
	assert(!bpf_cache_ext_folio_meta_get(&f, 1, 5, &v) && v == -1);
	assert(!bpf_cache_ext_folio_meta_set(&f, 0, 7, 5));
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, -1, CE_META_MAX, 5) == 6);

	/* Errors: a bad index, NULL, another attach's generation, no generation. The word is
	 * unchanged. */
	w = f.cache_ext_state;
	assert(bpf_cache_ext_folio_meta_add_return(&f, 2, 1, CE_META_MAX, 5) == CACHE_EXT_META_ERR);
	assert(bpf_cache_ext_folio_meta_add_return(NULL, 0, 1, CE_META_MAX, 5) == CACHE_EXT_META_ERR);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, 1, CE_META_MAX, 6) == CACHE_EXT_META_ERR);
	assert(bpf_cache_ext_folio_meta_add_return(&f, 0, 1, CE_META_MAX, 0) == CACHE_EXT_META_ERR);
	assert(f.cache_ext_state == w);
	/* An unadmitted folio (word 0): every accessor fails and nothing is written. */
	assert(bpf_cache_ext_folio_meta_add_return(&g, 0, 1, CE_META_MAX, 5) == CACHE_EXT_META_ERR);
	assert(bpf_cache_ext_folio_meta_get(&g, 0, 5, &v) == -ENOENT);
	assert(bpf_cache_ext_folio_meta_set(&g, 0, 1, 5) == -ENOENT && !g.cache_ext_state);
	assert(warns == 0);

	/* With no node pointers left, an untagged nonzero word is a bug: WARN and refuse it, and
	 * leave the word as it is. */
	g.cache_ext_state = 0x1000;
	cache_ext_l1_adding = &g;
	assert(bpf_cache_ext_folio_can_admit(&g) == 0 && warns == 1);
	assert(cache_ext_l1_admit(&g, H(5, 2), false, true, 5, 0, 0) == -EBUSY && warns == 2);
	assert(g.cache_ext_state == 0x1000);
	assert(bpf_cache_ext_folio_meta_add_return(&g, 0, 1, CE_META_MAX, 5) == CACHE_EXT_META_ERR);
	return 0;
}
