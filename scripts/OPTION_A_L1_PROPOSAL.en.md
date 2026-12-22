# Option A L1: implementation proposal

2026-12-08. Patches written 2026-12-09 (§12); nothing is compiled or run yet. It turns
[the L1 plan](OPTION_A_L1_STRUCTURE_FIRST.en.md) into concrete code changes, checked against the
F1 source in the local mirror (`linux/`, `policies/`) and the C1 patches
(`patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch` and its `_policy.patch`). The
plan stays the reference for scope, validation and decisions (plan §7, §8, §12); this document
says how to build it.

- **Base:** F1 + C1, release `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1`.
- **Proposed release:** `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1`.
- **Line references** are to the F1 mirror. C1 shifts lines around the `folio_added` call in
  `mm/filemap.c` and in `mm/workingset.c`; the patch itself is made against F1 + C1.
- **Code blocks are sketches.** They fix names, data layout and locking; they are not compiled and
  will change while the patch is written. The `mm/vmscan.c` changes (§5.13) were approved on
  2026-12-09 (§11) and are in the patch (§12).

## 1. Summary

- **One kernel patch and one policy patch**, as in the plan. Most new code goes into a new file,
  `mm/cache_ext_lruvec.c`. Existing files get small hooks; the user-owned `mm/vmscan.c` gets four
  small changes plus a mechanical refactor (§5.13).
- **Per-page work that disappears** on the lruvec backend:
  - a node allocation and RCU free for every page added to a `cache_ext*` cgroup;
  - the registry write lock on admit, delete and migration;
  - the node pin and unpin atomics, and one `lru_lock` round trip per eviction candidate;
  - native activation of managed pages and its clock updates (Q2).
- **What stays:** SRCU and one BPF call per hook, one callback per scanned page, and S3FIFO's
  repeated passes (plan §11).
- **Seven corrections to the plan** came out of reading the source (§3).

## 2. How the node backend works today

### 2.1 Which cgroups get cache_ext

- `mem_cgroup_css_online` sets `memcg->cache_ext_valid` only for cgroups whose name starts with
  `cache_ext` (`mm/memcontrol.c:5710–5717`). `get_cache_ext_ops` returns NULL for any other
  cgroup (`:266`). The blocks bench's `cache_ext_blocks_policy` qualifies.
- In those cgroups, `__filemap_add_folio` calls `valid_folios_add` for **every** page added
  (`mm/filemap.c:1003–1005`), whether or not a policy is attached and whether or not the policy
  wants the page.

### 2.2 One page's life on the node backend

| Event | Code today | Locks, allocations, atomics |
|---|---|---|
| Add to page cache | `valid_folios_add` (`mm/memcontrol.c:339`): allocate a `cache_ext_list_node`, link it into `registry->all_nodes`, publish `folio->cache_ext_node` | `kzalloc(GFP_NOWAIT)`; registry write lock with IRQs off; `all_nodes_lock` |
| Admit (`folio_added`) | FIFO: `bpf_cache_ext_list_add_tail` → `cache_ext_ds_registry_get` → `__cache_ext_list_add_impl` (`mm/cache_ext_ds.c:385`). S3FIFO: `bpf_cache_ext_list_admit_tail` (`:438`) | registry read lock for the handle lookup, then the write lock for the link |
| Link to the LRU | `folio_add_lru` → per-CPU batch → `lru_add_fn` (`mm/swap.c:163`) → native inactive list | `lru_lock` once per batch of up to 15 pages |
| Access | S3FIFO: `folio_to_ready_node` and an atomic add on `node->metadata[0]` (`policies/cache_ext_s3fifo.bpf.c:364–381`). Native: `folio_activate` on the second access, then `workingset_activation` | node cache line; activation batch and `lru_lock`; one atomic per ancestor memcg |
| Choose victims | `cache_ext_list_iterate_extended` (`mm/cache_ext_ds.c:775–986`); EVICT pins the node (`folio_try_get` and `pin_count`) and moves it per `evict_mode` | registry write lock, IRQs off, for the whole walk of up to 4,097 callbacks |
| Isolate victims | Pin loop (`mm/vmscan.c:6818–6860`), then `cache_ext_isolate_pinned_folio` (`:6728–6770`) | one `lru_lock` acquisition per candidate; unpin atomics |
| Reclaim | `reclaim_pages_with_stats` (`mm/vmscan.c:3068`) → `shrink_folio_list` | as native |
| Delete from page cache | `folios_evicted` hook, then `valid_folios_del_begin` (`mm/memcontrol.c:389`) | registry write lock; `all_nodes_lock`; `kfree_rcu` |
| Migrate | `cache_ext_migration_begin/end` around the filesystem callback (`mm/migrate.c:955–985`, `mm/cache_ext_ds.c:173–308`) | registry write lock, twice |

Managed pages sit on both the policy list and the native list, so native reclaim can also evict
them, in native LRU order (plan §3.8.1).

## 3. Corrections to the plan

These were folded into the plan on 2026-12-09; the plan now states the corrected design.

1. **The registry already caps lists.** `CACHE_EXT_REGISTRY_MAX_ENTRIES` is 5
   (`include/linux/cache_ext.h:310`), enforced in `cache_ext_ds_registry_new_list`
   (`mm/cache_ext_ds.c:1672`). Plan §3.2 says there is no cap. With 8 slots (7 ids), the lruvec
   backend allows more lists than the node backend, not fewer.
2. **S3FIFO doesn't call `list_sample`.** `s3fifo_evict_folios` calls `evict_small` or
   `evict_main_iter` (`policies/cache_ext_s3fifo.bpf.c:353–362`), both built on
   `list_iterate_extended`; the sampling `evict_main` (`:202–220`) is unused. L1 doesn't need
   `list_sample` or `list_sample_extended`, which can return `-EOPNOTSUPP` on the lruvec backend.
   Plan §3.5 and work-order step 6 shrink accordingly.
3. **Clearing the state word in `__page_cache_release` misses most frees.** Reclaimed pages are
   freed by `shrink_folio_list` without passing through it, and batch frees go through
   `release_pages` (`mm/swap.c:975`). Every freed page passes `free_pages_prepare`
   (`mm/page_alloc.c:1075`), which is not in the plan's file list (§5.6).
4. **The detach drain must not splice and then walk.** If `lru_lock` is dropped between the splice
   and the walk that clears state words, a concurrent `lruvec_del_folio` sees a home id on a page
   that is already on the native list and corrupts `nr_pages`. Move pages one batch at a time and
   clear each word in the same lock hold (§5.11).
5. **The fallback must also run when no policy is published.** Between unpublishing the ops and
   finishing the drain, managed pages exist but the SHORT branch, inside `if (cache_ext_active)`,
   is not reached. Run the plan §3.8.1 split whenever the lruvec has managed pages (§5.13).
6. **`mm/migrate.c` needs no change to the migration transaction.**
   `cache_ext_migration_mapping_ready/begin/end` read `src->cache_ext_node`
   (`mm/cache_ext_ds.c:173–308`); with the tag check (§5.12.1) they see "no node" for a state word
   and do nothing. Only `folio_migrate_flags` needs to copy the word.
7. **Two plan items need no code where the plan put them.** Kept pages come back through
   `lruvec_add_folio`, whose branch clears `PG_active`, so the "mapped-page activation rule" needs
   nothing in `mm/vmscan.c`. The drain runs from `bpf_cache_ext_unreg` (`mm/cache_ext.c:199`),
   which `kernel/bpf/bpf_struct_ops.c` already calls after `synchronize_srcu` (`:936–942`), so
   that file needs no change.

## 4. Data structures

### 4.1 The state word

`struct page` (`include/linux/mm_types.h:196`) and `struct folio` (`:332`):

```c
union {
	struct cache_ext_list_node *cache_ext_node;	/* bit 0 clear: node backend */
	unsigned long cache_ext_state;			/* bit 0 set: lruvec backend */
};
```

`FOLIO_MATCH(cache_ext_node, cache_ext_node)` (`:388`) still checks the offset.

Field macros, in `include/linux/cache_ext.h`, matching plan §3.3:

```c
#define CE_TAG			BIT(0)
#define CE_ID_SHIFT		1
#define CE_ID_BITS		3			/* ilog2(CE_NR_LISTS) */
#define CE_ID_MASK		GENMASK(3, 1)
#define CE_EPOCH_MASK		GENMASK(11, 4)
#define CE_RECLAIM_DEFERRED	BIT(12)
#define CE_RECENT_DEFERRED	BIT(13)
#define CE_INSERT_COLD		BIT(14)
						/* bit 15 reserved */
#define CE_META_SHIFT(i)	(16 + 24 * (i))		/* i = 0, 1 */
#define CE_META_MAX		((1L << 23) - 1)
#define CE_META_MIN		(-(1L << 23))

static_assert(CE_NR_LISTS == 1 << CE_ID_BITS);
static_assert(CE_ID_MASK == GENMASK(CE_ID_SHIFT + CE_ID_BITS - 1, CE_ID_SHIFT));
```

The lruvec backend is built only with `CONFIG_64BIT`, where a further `static_assert` checks
`CE_META_SHIFT(1) + 24 == BITS_PER_LONG`.

Helpers:

```c
/* Every node-backend reader goes through this (§5.12.1). */
static inline struct cache_ext_list_node *cache_ext_folio_node(struct folio *folio)
{
	unsigned long w = READ_ONCE(folio->cache_ext_state);

	return (w & CE_TAG) ? NULL : (struct cache_ext_list_node *)w;
}

static inline unsigned int ce_home(unsigned long w)
{
	return (w & CE_TAG) ? FIELD_GET(CE_ID_MASK, w) : 0;
}

static inline s64 ce_meta(unsigned long w, int i)
{
	return sign_extend64((w >> CE_META_SHIFT(i)) & GENMASK(23, 0), 23);
}
```

Update rules:

- **Every update is a `try_cmpxchg` loop that gives up if the tag is clear.** No update can
  produce an untagged nonzero word, which a node-backend reader would dereference. Plain `set_bit`
  is not used for the flags for the same reason: setting bit 12 on a word that another path just
  cleared would leave `0x1000`, which looks like a node pointer.
- **The home id changes only** in admit (before the page reaches any LRU batch, §5.12.3), under
  `lru_lock` while the page is linked, or when the word is cleared.
- **Clearing** is `WRITE_ONCE(word, 0)` from code that owns the page's LRU state (under
  `lru_lock`, or in `free_pages_prepare`); concurrent `cmpxchg` users then fail and retry against
  zero.

### 4.2 Per lruvec

At the end of `struct lruvec` (`include/linux/mmzone.h:618–644`, after `pgdat`):

```c
#define CE_NR_LISTS 8
struct cache_ext_lruvec {
	struct list_head lists[CE_NR_LISTS];	/* [0] unused; head = hot, tail = cold */
	unsigned long	 nr_pages[CE_NR_LISTS];
	bool		 enabled;		/* under lru_lock */
	u8		 epoch;			/* generation & 0xff; set before enabled */
};
```

200 bytes. `epoch` sits here so the add branch compares the word's epoch with one load from a
structure it already touches, instead of going lruvec → memcg → registry.

### 4.3 Registry fields

The registry in `memcg->nodeinfo[0]`, which `cache_ext_ds_registry_from_memcg` returns
(`mm/cache_ext_ds.c:1656`), gains:

```c
	u8 backend;	/* CACHE_EXT_BACKEND_NODE (0) or _LRUVEC (1), from the last attach */
	u8 id_bitmap;	/* lruvec backend: ids handed out in this attach; bit 0 unused */
```

Both are written under `registry->lock` (at attach and in `new_list`) and read with `READ_ONCE`
next to `generation`, which the same paths already read.

### 4.4 List handles

Today a handle is the address of a `struct cache_ext_list`, resolved by a hash lookup under the
registry read lock on every list kfunc (`cache_ext_ds_registry_get`, `mm/cache_ext_ds.c:1692`).
On the lruvec backend a handle encodes the attach generation and the id:

```c
#define CE_HANDLE(gen, id)	(((u64)(gen) << CE_ID_BITS) | (id))	/* id 1..7, never 0 */

static int ce_handle_id(struct cache_ext_ds_registry *reg, u64 handle)
{
	unsigned int id = handle & (CE_NR_LISTS - 1);
	u64 gen = READ_ONCE(reg->generation);

	if (!id || !gen || (handle >> CE_ID_BITS) != gen ||
	    !(READ_ONCE(reg->id_bitmap) & BIT(id)))
		return -ENOENT;
	return id;
}
```

- No lock and no hash. A handle from an earlier attach fails because the generation changed,
  which is what `list->retired` gives today.
- Policies treat handles as opaque `u64`s (FIFO's `main_list`, S3FIFO's `main_list` and
  `small_list`), so nothing changes for them.
- Generations come from a boot-wide sequence (`mm/cache_ext_ds.c:1617`), so the shift leaves 61
  bits.

### 4.5 The active reclaim call and the callback view

```c
struct cache_ext_l1_call {
	struct cache_ext_eviction_ctx ctx;	/* BPF sees &call->ctx */
	struct lruvec *lruvec;			/* what the walker walks */
	struct mem_cgroup *memcg;
	struct ce_sink *sink;			/* what EVICT does (§5.12.4); NULL refuses EVICT */
	bool in_walk;				/* a walker holds lru_lock */
};

DEFINE_PER_CPU(struct cache_ext_l1_call *, cache_ext_l1_active);
DEFINE_PER_CPU(struct cache_ext_list_node, cache_ext_l1_view);
DEFINE_PER_CPU(struct folio *, cache_ext_l1_adding);	/* §5.7, §5.12.3 */
```

- **Ctx validation.** The reclaim entry sets `cache_ext_l1_active` with preemption disabled
  around `ops->evict_folios` (§5.13, §12 item 5). Every lruvec-backend kfunc that takes a ctx
  requires `this_cpu_read(cache_ext_l1_active)` to be the call that contains `ctx`, or returns
  `-EINVAL`. That rejects a NULL ctx, which today's `iterate_extended` would dereference on
  EVICT, and any ctx outside the running call, including one rebuilt with
  `bpf_cache_ext_handle_to_ctx` (`mm/cache_ext_ds.c:1879`) from an older call. The running
  call's ctx rebuilt from its own handle is the same pointer, which is safe.
- **No reclaim output in the call.** The pages reclaim takes go on a list that the reclaim entry
  owns and reaches only through the sink (§5.12.4), so a kfunc that validates a ctx doesn't get
  reclaim's list with it.
- **Deadlock guard.** `in_walk` makes the kfuncs that take `lru_lock` (`list_del`) return
  `-EDEADLK` when called from a walker callback. Today's TODO at `mm/cache_ext_ds.c:902` notes the
  same hazard with the registry lock.
- **The view** is what callbacks receive instead of a real node: `folio` and `metadata[0..1]`
  (sign-extended) are filled from the page, every other field is zero. After the callback,
  nonzero metadata differences are added back to the state word with saturation (§5.12.4).

## 5. Changes by file

### 5.1 `include/linux/mm_types.h`

The union in §4.1. `struct cache_ext_eviction_ctx` (`:1392`) keeps its layout, so the policies'
BTF doesn't change. `nodes_to_evict[]` is left NULL on the lruvec backend.

### 5.2 `include/linux/mmzone.h`

`struct cache_ext_lruvec` and the `ce` member at the end of `struct lruvec` (§4.2).

### 5.3 `include/linux/cache_ext.h`

- The state-word macros and helpers (§4.1), `enum { CACHE_EXT_BACKEND_NODE, _LRUVEC }`, the
  registry fields (§4.3), `struct cache_ext_l1_call` (§4.5) and prototypes for
  `mm/cache_ext_lruvec.c`.
- `X(forced_scanned)` and `X(forced_pages)` join `CACHE_EXT_RECLAIM_STATS` (`:32–62`), so they
  appear in `memory.cache_ext_reclaim_stat` with no further code (`mm/memcontrol.c:6925–6937`).
- `node_api_calls` is counted outside reclaim, so it becomes a per-memcg `atomic64_t` printed
  after the list, like `cache_ext_node_alloc_fail_folios` (`include/linux/memcontrol.h:384`).

### 5.4 `include/linux/mm_inline.h`

Branches at the top of `lruvec_add_folio` (`:318`), `lruvec_add_folio_tail` (`:332`) and
`lruvec_del_folio` (`:346`), after the `lru_gen_*` calls:

```c
/* Returns true if the folio went onto a policy list. Caller holds lru_lock. */
static __always_inline bool ce_lruvec_add(struct lruvec *lruvec, struct folio *folio, bool tail)
{
	unsigned long w = READ_ONCE(folio->cache_ext_state);
	unsigned int id = ce_home(w);
	long nr;

	if (likely(!id))
		return false;			/* unmanaged, or a node pointer */
	if (folio_test_unevictable(folio))
		return false;			/* native unevictable list; keep the home id */
	if (!lruvec->ce.enabled || FIELD_GET(CE_EPOCH_MASK, w) != lruvec->ce.epoch ||
	    !folio->mapping || folio_test_anon(folio) || folio_test_swapbacked(folio) ||
	    folio_test_large(folio)) {
		WRITE_ONCE(folio->cache_ext_state, 0);	/* stale or not linkable: native */
		return false;
	}
	folio_clear_active(folio);
	nr = folio_nr_pages(folio);
	update_lru_size(lruvec, LRU_INACTIVE_FILE, folio_zonenum(folio), nr);
	if (tail || ce_test_clear_insert_cold(folio))
		list_add_tail(&folio->lru, &lruvec->ce.lists[id]);	/* cold end */
	else
		list_add(&folio->lru, &lruvec->ce.lists[id]);		/* hot end */
	lruvec->ce.nr_pages[id] += nr;
	return true;
}

static __always_inline bool ce_lruvec_del(struct lruvec *lruvec, struct folio *folio)
{
	unsigned int id = ce_home(READ_ONCE(folio->cache_ext_state));
	long nr;

	if (likely(!id) || folio_test_unevictable(folio))
		return false;
	VM_WARN_ON_ONCE_FOLIO(folio_test_active(folio), folio);
	nr = folio_nr_pages(folio);
	list_del(&folio->lru);
	update_lru_size(lruvec, LRU_INACTIVE_FILE, folio_zonenum(folio), -nr);
	lruvec->ce.nr_pages[id] -= nr;
	return true;
}
```

**The invariant everything rests on:** a folio on an LRU list that is evictable and has a nonzero
home id is linked on policy list `id` of its lruvec. The add branch establishes it, by linking or
by clearing the word. Home ids change only under `lru_lock` while linked. Every linker and unlinker
in 6.6 goes through these two functions, with three exceptions that don't matter here:

- `isolate_lru_folios` only walks the native `lruvec->lists[]`;
- the node backend's own isolation only runs on the node backend;
- THP split's `lru_add_page_tail` links tails next to their head, but the add branch never manages
  a large folio (`folio_test_large`), so a managed head can't reach it (§5.10).

The debug-build walk in plan §7.3 checks the invariant.

For unmanaged pages the cost is one load from `struct page` and a branch, on every LRU add and
delete system-wide.

### 5.5 `mm/swap.c`

In `folio_mark_accessed` (`:458`), after the BPF hook and the `lru_gen_enabled()` check:

```c
	if (ce_home(READ_ONCE(folio->cache_ext_state))) {
		/* lruvec backend: the policy owns the order; no activation, no clock (Q2) */
		if (!folio_test_referenced(folio))
			folio_set_referenced(folio);
		if (folio_test_idle(folio))
			folio_clear_idle(folio);
		return;
	}
```

Nothing else in this file: `lru_add_fn` (`:163`), `lru_move_tail_fn` (`:237`),
`lru_deactivate_file_fn` (`:576`), `folio_activate_fn` and `release_pages` (`:975`) all go through
the §5.4 branches.

### 5.6 `mm/page_alloc.c`

In `free_pages_prepare` (`:1075`), which every freed page passes:

```c
	/* cache_ext L1: a freed page must not carry a state word into its next use. */
	if (unlikely(READ_ONCE(page->cache_ext_state) & CE_TAG))
		page->cache_ext_state = 0;
```

Node pointers are left to the node backend, as today. Tail pages are never managed in L1.

### 5.7 `mm/filemap.c`

At the add hook (F1 `:1003–1013`; the C1 hunk changes the call to
`folio_added(folio, refault_distance, refault_flags)`):

```c
	if (memcg && memcg->cache_ext_valid &&
	    READ_ONCE(cache_ext_ds_registry_from_memcg(memcg)->backend) != CACHE_EXT_BACKEND_LRUVEC)
		valid_folios_add(folio);
	...
		if (pcext_ops && pcext_ops->folio_added) {
			...C1 decode...
			migrate_disable();
			this_cpu_write(cache_ext_l1_adding, folio);	/* §5.12.3 */
			pcext_ops->folio_added(folio, refault_distance, refault_flags);
			this_cpu_write(cache_ext_l1_adding, NULL);
			migrate_enable();
		}
```

The deletion paths (`:238–243`, `:412–413`) are unchanged: `valid_folios_del*` see "no node"
through the tag check.

### 5.8 `mm/memcontrol.c`

- `valid_folios_add` (`:339`, existing-node check at `:370`), `valid_folios_del_begin` (`:389`,
  `:407`, `:415`, `:420`), `valid_folios_del` (`:459`) and `valid_folios_exists_unlocked` (`:485`)
  read the field through `cache_ext_folio_node()`.
- `cache_ext_reclaim_stat_show` prints `node_api_calls` (§5.3).

### 5.9 `mm/migrate.c`

In `folio_migrate_flags` (`:555`), which runs only after `folio_migrate_mapping` succeeded:

```c
	if (READ_ONCE(folio->cache_ext_state) & CE_TAG)
		WRITE_ONCE(newfolio->cache_ext_state, READ_ONCE(folio->cache_ext_state));
```

The destination joins its home list through the normal putback. `move_to_new_folio`
(`:955–985`) is unchanged (§3 item 6). A metadata update that reaches the source after the copy is
lost; for S3FIFO that is one frequency increment on a page being migrated.

### 5.10 `mm/huge_memory.c`

In `lru_add_page_tail` (`:2381`):
`VM_WARN_ON_ONCE(ce_home(READ_ONCE(page_folio(head)->cache_ext_state)));`. The add branch already
refuses large folios, and ext4 in this tree creates none, so this is a check, not a code path.
Tails start with a zero word and stay unmanaged.

### 5.11 `mm/cache_ext.c`

**Parameter.** The file is built in, so this is `cache_ext.backend=` on the command line and
`/sys/module/cache_ext/parameters/backend` at run time:

```c
static unsigned int cache_ext_backend;	/* 0 node (default), 1 lruvec */
module_param_named(backend, cache_ext_backend, uint, 0644);
```

**Attach**, in `bpf_cache_ext_reg` (`:159`), which runs before the ops pointer is published:

```c
	backend = READ_ONCE(cache_ext_backend);
	if (backend == CACHE_EXT_BACKEND_LRUVEC &&
	    (lru_gen_enabled() || !IS_ENABLED(CONFIG_64BIT)))
		return -EOPNOTSUPP;
	ret = cache_ext_ds_registry_begin_generation(memcg, backend);	/* stores backend,
									   clears id_bitmap */
	if (ret)
		return ret;
	if (backend == CACHE_EXT_BACKEND_LRUVEC)
		cache_ext_lruvec_prepare(memcg);	/* per node, under lru_lock: init lists,
						   nr_pages = 0, epoch = generation & 0xff */
	ret = ops->init ? ops->init(memcg) : 0;	/* new_list hands out ids */
	if (ret) {
		cache_ext_ds_registry_del_all(memcg);
		return ret;
	}
	if (backend == CACHE_EXT_BACKEND_LRUVEC)
		cache_ext_lruvec_enable(memcg);		/* per node: enabled = true */
```

**Detach**, in `bpf_cache_ext_unreg` (`:199`), before `cache_ext_ds_registry_del_all` (`:220`).
It runs after `synchronize_srcu`, in process context, so it may sleep between batches:

```c
void cache_ext_lruvec_drain(struct mem_cgroup *memcg)
{
	unsigned int id, n;
	int nid;

	for_each_node(nid) {
		struct lruvec *lruvec = mem_cgroup_lruvec(memcg, NODE_DATA(nid));

		spin_lock_irq(&lruvec->lru_lock);
		lruvec->ce.enabled = false;		/* new links and putbacks go native */
		spin_unlock_irq(&lruvec->lru_lock);

		for (id = 1; id < CE_NR_LISTS; id++) {
			bool more;

			do {
				spin_lock_irq(&lruvec->lru_lock);
				for (n = 0; n < 256 && !list_empty(&lruvec->ce.lists[id]); n++) {
					struct folio *folio = list_last_entry(&lruvec->ce.lists[id],
									      struct folio, lru);

					ce_to_native(lruvec, folio);	/* §5.12.4 */
				}
				more = !list_empty(&lruvec->ce.lists[id]);
				spin_unlock_irq(&lruvec->lru_lock);
				cond_resched();
			} while (more);
		}
	}
}
```

- Taking the coldest page first and moving each to the head leaves the moved pages in their
  policy order, ahead of the pages already on the native list.
- Zone sizes don't change: both lists count as `LRU_INACTIVE_FILE`.
- `ce_to_native` clears the word in the same lock hold as the move, which is the §3 item 4
  correction.
- `backend` stays set after detach, so `mm/filemap.c` keeps skipping node allocation for this
  memcg.

### 5.12 `mm/cache_ext_ds.c` and the new `mm/cache_ext_lruvec.c`

`mm/Makefile:57` gains `cache_ext_lruvec.o`.

#### 5.12.1 Node-backend readers

Every raw load of `folio->cache_ext_node` goes through `cache_ext_folio_node()`, so a state word
reads as "no node":

- `mm/cache_ext_ds.c`: the migration helpers (`:179`, `:203`, `:207`, `:233`, `:235`),
  `cache_ext_folio_to_node_fast` (`:317`) and `bpf_cache_ext_folio_to_node` (`:1943`);
- `mm/memcontrol.c` (§5.8) and the keep path in `mm/vmscan.c` (§5.13).

The comparison in the detach sweep (`mm/cache_ext_ds.c:1793`) and in the pin loop
(`mm/vmscan.c:6839`) only compares against a known node, so it stays as is.

#### 5.12.2 Dispatch

Each list kfunc starts with a backend check on the registry it already looks up:

```c
	reg = cache_ext_ds_registry_from_memcg(memcg);	/* or folio_memcg(folio) */
	if (READ_ONCE(reg->backend) == CACHE_EXT_BACKEND_LRUVEC)
		return ce_l1_<op>(...);
```

| Kfunc | Lruvec backend |
|---|---|
| `ds_registry_new_list`, `_from_folio` | Under `registry->lock`: refuse if `closing`; take the lowest free id 1–7 from `id_bitmap`; return `CE_HANDLE(generation, id)`, or 0 when all are taken |
| `policy_generation` | Unchanged |
| `list_add`, `list_add_tail` | `ce_l1_admit(folio, handle, cold, 0, 0)` (§5.12.3) |
| `list_admit_tail` | Check `generation == reg->generation`, then `ce_l1_admit(folio, handle, false, m0, m1)` |
| `list_iterate_extended` | The walker (§5.12.4) |
| `list_iterate` | The walker with every mode `SKIP` |
| `list_iterate_scan`, `list_sample`, `list_sample_extended`, `list_move`, `list_pop` | `-EOPNOTSUPP`; neither FIFO nor S3FIFO calls them (§3 item 2) |
| `list_del` | Under the folio's `lru_lock`, unless called from a walker (`-EDEADLK`): if linked, `ce_to_native` (§5.12.4), which also clears the word; otherwise just clear the word |
| `folio_to_node`, `folio_to_ready_node` | NULL; count `node_api_calls` |
| `folio_set_metadata`, `folio_add_metadata` (existing) | Same meaning, through the state word |
| `node_set_metadata`, `node_add_metadata` (existing) | Unchanged: inside a callback the pointer is the view, and its changes are merged back |
| New `folio_meta_get/add/set`, `folio_can_admit` | §5.12.5 |
| `ghost_fifo_*` (`mm/cache_ext_ghost.c`) | Unchanged: they take folios, not nodes |

`list_del` must put the page somewhere because it stays on an LRU with `PG_lru` set; moving it to
the native inactive list keeps the §5.4 invariant. The plan's "unlink, home id 0" is completed
this way.

#### 5.12.3 Admission

```c
static int ce_l1_admit(struct folio *folio, struct cache_ext_ds_registry *reg, u64 handle,
		       bool cold, s64 m0, s64 m1)
{
	int id = ce_handle_id(reg, handle);
	unsigned long old, new;
	u8 epoch;

	if (id < 0)
		return id;
	if (this_cpu_read(cache_ext_l1_adding) != folio)
		return -EINVAL;			/* admit only from folio_added */
	epoch = READ_ONCE(reg->generation) & 0xff;
	old = READ_ONCE(folio->cache_ext_state);
	do {
		if (old && !(old & CE_TAG))
			return -EBUSY;		/* node left by a node-backend attach */
		if (ce_home(old) && FIELD_GET(CE_EPOCH_MASK, old) == epoch)
			return -EEXIST;
		new = CE_TAG | FIELD_PREP(CE_ID_MASK, id) | FIELD_PREP(CE_EPOCH_MASK, epoch) |
		      (cold ? CE_INSERT_COLD : 0) | ce_meta_pack(m0, m1);
	} while (!try_cmpxchg(&folio->cache_ext_state, &old, new));
	return 0;
}
```

**Why admission is limited to `folio_added`.** `lru_add_fn` decides under `lru_lock` whether the
page goes to a policy list, by reading the word once. If a policy could admit a page at any time,
the admit could land after that decision and leave a home id on a page sitting on the native list,
breaking the §5.4 invariant. `folio_added` runs in `__filemap_add_folio`, and the same thread only
calls `folio_add_lru` after it returns (`mm/filemap.c:1035–1050`), so a word written there is
always seen by the link. The per-CPU `cache_ext_l1_adding` marker (§5.7) enforces the rule. FIFO
and S3FIFO admit only from `folio_added`.

#### 5.12.4 The walker and the evict sink

Reclaim is split in three so that the walker holds no reclaim code (added 2026-12-09):

```text
layer          owns                                          doesn't know about
─────────────  ────────────────────────────────────────────  ───────────────────────────
list helpers   links, nr_pages, zone size                    BPF, reclaim
walker         walk order, max_iter, stop node, deferred     references, PG_lru, the
               bits, the view, ctx->folios_to_evict[]        reclaim list, scan_control
sink           what EVICT does to a page, under lru_lock     walk order, BPF
reclaim entry  the sink's list, the active call,             list internals
               reclaim_pages_with_stats (§5.13)
```

The one thing that stays coupled is the reason the walker isolates in place: the page leaves the
list in the same `lru_lock` hold as the decision, so no other reclaimer or isolator can take it in
between.

**List helpers.** Four functions write `ce.lists[]` and `ce.nr_pages[]`, and only they call
`update_lru_size` for managed pages:

- `ce_lruvec_add` and `ce_lruvec_del` (§5.4): link and unlink;
- `ce_move(lruvec, folio, from, to, mode)`: to either end of the same or another policy list; moves
  `nr_pages` and rewrites the home id (`cmpxchg`); no zone-size change;
- `ce_to_native(lruvec, folio)`: unlink, move to the head of `LRU_INACTIVE_FILE` and clear the
  word; no zone-size change (drain, `list_del`).

Apart from list setup at attach, nothing else touches the lists. The walker, the sink, the
fallback, the drain and `list_del` call these.

**The sink:**

```c
struct ce_sink {
	enum ce_sink_kind { CE_SINK_ISOLATE } kind;	/* a later milestone may add kinds */
	struct list_head *out;				/* CE_SINK_ISOLATE: the taken pages */
	unsigned long nr_taken;				/* pages */
};

/* Caller holds lruvec->lru_lock. Returns true if the folio left its list. */
static bool ce_sink_take(struct ce_sink *s, struct lruvec *lruvec, struct folio *folio)
{
	switch (s->kind) {
	case CE_SINK_ISOLATE:
		if (!folio_try_get(folio))
			return false;			/* being freed */
		if (!folio_test_clear_lru(folio)) {
			folio_put(folio);		/* another isolator holds a reference */
			return false;
		}
		ce_lruvec_del(lruvec, folio);		/* nr_pages and zone size */
		list_add(&folio->lru, s->out);
		s->nr_taken += folio_nr_pages(folio);
		return true;
	}
	return false;
}
```

**The walker:**

```c
static int ce_l1_iterate(struct cache_ext_l1_call *call, unsigned int id, bpf_callback_t fn,
			 struct cache_ext_iterate_opts *opts, const unsigned int to[3])
						/* target ids: continue, retry, deferred */
{
	struct lruvec *lruvec = call->lruvec;
	struct list_head *head = &lruvec->ce.lists[id];
	struct folio *folio, *prev, *stop;
	u64 iter = 0;
	int ret = CACHE_EXT_DONE_ITER;

	spin_lock_irq(&lruvec->lru_lock);
	call->in_walk = true;
	if (list_empty(head))
		goto out;
	stop = list_first_entry(head, struct folio, lru);	/* hottest page at the start */
	list_for_each_entry_safe_reverse(folio, prev, head, lru) {	/* cold end first */
		bool reached_stop = folio == stop;

		if (iter > 4096) {
			ret = CACHE_EXT_MAX_ITER_REACHED;
			break;
		}
		iter++;
		if (ce_consume_deferred(call->memcg, folio)) {
			ce_move(lruvec, folio, id, to[2], opts->deferred_mode);
			opts->nr_folios_deferred++;
		} else switch (ce_call_with_view(fn, iter - 1, folio)) {
		case CACHE_EXT_CONTINUE_ITER:
			ce_move(lruvec, folio, id, to[0], opts->continue_mode);
			opts->nr_folios_continue++;
			break;
		case CACHE_EXT_RETRY_LATER:
			ce_move(lruvec, folio, id, to[1], opts->retry_mode);
			opts->nr_folios_retry++;
			break;
		case CACHE_EXT_EVICT_NODE:
			if (unlikely(!call->sink)) {
				ret = -EINVAL;		/* this caller may not evict */
				goto out;
			}
			if (!ce_sink_take(call->sink, lruvec, folio))
				break;			/* being freed, or another isolator has it */
			call->ctx.folios_to_evict[call->ctx.nr_folios_to_evict++] = folio;
			opts->nr_folios_evict++;
			if (cache_ext_evict_ctx_full(&call->ctx)) {
				ret = CACHE_EXT_EVICT_ARRAY_FILLED;
				goto out;
			}
			break;
		case CACHE_EXT_STOP_ITER:
			goto out;
		default:
			pr_warn_once("cache_ext: unknown iterate return code\n");
			goto out;
		}
		if (reached_stop)
			break;
	}
out:
	call->in_walk = false;
	spin_unlock_irq(&lruvec->lru_lock);
	return ret;
}
```

- **Same contract as today** (`mm/cache_ext_ds.c:775–986`): `max_iter` 4096, the stop node, the
  deferred check before the callback, the same output counters and return codes.
- **Orientation** (plan §3.2): `ITERATE_TAIL`, today's tail, is the hot end, so it maps to
  `list_move` to the head; `ITERATE_HEAD` maps to `list_move_tail`; `SKIP` leaves the page.
  `ce_move` to another list also moves `nr_pages` and rewrites the home id (`cmpxchg`, under
  `lru_lock`). S3FIFO's small pass sends survivors to `main_list`'s hot end this way.
- **`evict_list` and `evict_mode` choose where a kept page goes back** (§12 item 15): the page
  leaves the list at EVICT, so the walker records the place in the word and putback links it
  there. FIFO and S3FIFO (`SELF`, `ITERATE_TAIL`) get the hot end, as today.
- **EVICT goes to the sink.** The walker never touches references, `PG_lru` or the reclaim
  list. It records only the pages the sink took in `ctx->folios_to_evict[]`, so the policies'
  counters keep working. With no sink it refuses EVICT, so a caller that only walks can't isolate
  by accident; in L1 the reclaim entry always sets one.
- **The isolate sink** is the native isolation step, in `isolate_lru_folios` order. The
  `folio_put` under `lru_lock` is safe for the same reason it is there: a failed
  `folio_test_clear_lru` means another isolator holds a reference, so this one is never the last.
  It doesn't touch `NR_ISOLATED_FILE`, like today's `cache_ext_isolate_pinned_folio`.
- **One sink kind in L1.** A later kind (for example, moving pages to another list when
  switching policies) would reuse the walker unchanged. The fallback (§5.13) uses the isolate sink
  without BPF.
- **`ce_consume_deferred`** is `cache_ext_list_node_consume_reclaim_deferred`
  (`mm/cache_ext_ds.c:325–383`) on bits 12 and 13, with the same stats.
- **`ce_call_with_view`** fills the per-CPU view, calls `fn`, and if `metadata[i]` changed, adds
  the difference to the word, saturating at 24 bits. FIFO's callback reads only `a->folio`, so the
  write-back never runs for FIFO.
- **Why `list_for_each_entry_safe_reverse` is safe here**: it saves the next-hotter neighbour
  before the callback. Moving the current page to either end, to another list or off the list
  doesn't touch that neighbour, and no other CPU can change the list while `lru_lock` is held.

#### 5.12.5 Accessors (both backends)

```c
__bpf_kfunc int bpf_cache_ext_folio_meta_get(struct folio *folio, u32 idx, u64 generation,
					     s64 *val);
__bpf_kfunc int bpf_cache_ext_folio_meta_add(struct folio *folio, u32 idx, s64 delta, s64 cap,
					     u64 generation);
__bpf_kfunc int bpf_cache_ext_folio_meta_set(struct folio *folio, u32 idx, s64 value,
					     u64 generation);
__bpf_kfunc int bpf_cache_ext_folio_can_admit(struct folio *folio);
```

- **Return 0, or `-ENOENT`** when the page isn't managed by this attach: on the node backend,
  `folio_to_ready_node(folio, generation)` would return NULL; on the lruvec backend, the home id is
  0 or the epoch isn't `generation & 0xff`.
- **`meta_add` with a cap** saturates at `min(cap, CE_META_MAX)` and at `CE_META_MIN` in one
  `cmpxchg` loop, on the node too. That replaces S3FIFO's atomic add followed by a plain store at
  the cap (`policies/cache_ext_s3fifo.bpf.c:380–381`).
- **`folio_can_admit`** replaces S3FIFO's pre-add node check. Node backend: a node exists and was
  never admitted. Lruvec backend: called from `folio_added` for this folio, and the word is zero or
  carries a stale epoch.
- **No `KF_TRUSTED_ARGS`**: S3FIFO passes folios read from `ectx->folios[]` in `folios_evicted`,
  as it does to `folio_to_ready_node` today. The trust level is unchanged.

### 5.13 `mm/vmscan.c` (user-owned: approved 2026-12-09)

The logic lives in `mm/cache_ext_lruvec.c`; `mm/vmscan.c` gets four small changes and one
mechanical refactor:

1. **Export the helper.** `reclaim_pages_with_stats` (`:3068`) loses `static` and is declared in
   `mm/internal.h` next to `reclaim_pages` (`:807`).
2. **Refactor, no behaviour change.** The dirty/writeback feedback after the reclaim loop
   (`free:` block, `:6883–6905`) moves into a helper that both backends call, because
   `writeback_throttling_sane` is static in this file.
3. **Dispatch** in `cache_ext_isolate_and_reclaim` (`:6908`, call at `:6932`):

   ```c
   	if (cache_ext_memcg_backend(memcg) == CACHE_EXT_BACKEND_LRUVEC)
   		reclaimed = cache_ext_l1_reclaim(lruvec, nr_to_evict, pcext_ops, &stats, sc);
   	else
   		reclaimed = __cache_ext_isolate_and_reclaim(lruvec, nr_to_evict, pcext_ops,
   							    &stats, sc);
   ```

4. **Keep path** (`:2331–2343`): a tagged word gets the reclaim-deferred bit through the
   `cmpxchg` helper; the node path reads the field through `cache_ext_folio_node()`.
5. **Fallback** in `shrink_lruvec` (`:6972`), after the cache_ext block and before the native
   loop, outside `if (cache_ext_active)` (§3 item 5):

   ```c
   	/* L1: managed pages are invisible to the native loop (plan §3.8.1). */
   	managed = cache_ext_lruvec_managed(lruvec);		/* 0 unless backend 1 */
   	if (managed && nr[LRU_INACTIVE_FILE] && nr_reclaimed < nr_to_reclaim) {
   		unsigned long total = lruvec_lru_size(lruvec, LRU_INACTIVE_FILE,
   						      sc->reclaim_idx);
   		unsigned long share = mult_frac(nr[LRU_INACTIVE_FILE], min(managed, total),
   						max(total, 1UL));

   		nr[LRU_INACTIVE_FILE] -= share;
   		nr_reclaimed += cache_ext_lruvec_fallback(lruvec, share,
   							  nr_to_reclaim - nr_reclaimed, sc);
   	}
   ```

Estimated size: 40–60 changed lines, plus the moved feedback block.

The two functions it calls, in `mm/cache_ext_lruvec.c`:

```c
unsigned long cache_ext_l1_reclaim(struct lruvec *lruvec, long request, struct cache_ext_ops *ops,
				   struct cache_ext_reclaim_stats *stats, struct scan_control *sc)
{
	LIST_HEAD(isolated);
	struct ce_sink sink = { .kind = CE_SINK_ISOLATE, .out = &isolated };
	struct cache_ext_l1_call call = {
		.lruvec = lruvec, .memcg = lruvec_memcg(lruvec), .sink = &sink,
	};
	struct reclaim_stat rstat = {};
	unsigned long reclaimed = 0;

	while (request > 0) {
		long batch = min(32L, request);

		memset(&call.ctx, 0, sizeof(call.ctx));
		call.ctx.request_nr_folios_to_evict = batch;

		migrate_disable();
		this_cpu_write(cache_ext_l1_active, &call);
		ops->evict_folios(&call.ctx, call.memcg);
		this_cpu_write(cache_ext_l1_active, NULL);
		migrate_enable();

		/* requested / returned / short / zero stats as today (mm/vmscan.c:6793-6816) */
		/*
		 * Always, whatever the program returned: taken pages hold a reference and have
		 * PG_lru clear. reclaim_pages_with_stats() empties the list.
		 */
		reclaimed += reclaim_pages_with_stats(&isolated, stats, sc, &rstat);
		request -= batch;
	}
	cache_ext_reclaim_feedback(lruvec, sc, sink.nr_taken, &rstat);	/* item 2 */
	return reclaimed;
}

unsigned long cache_ext_lruvec_fallback(struct lruvec *lruvec, unsigned long nr_to_scan,
					unsigned long goal, struct scan_control *sc)
{
	/*
	 * Loop: under lru_lock, take up to SWAP_CLUSTER_MAX pages from the cold ends of
	 * lists 1-7 in proportion to nr_pages[id] (plan Q8 default), passing each to
	 * ce_sink_take() on a local CE_SINK_ISOLATE sink (no BPF call, no active call);
	 * drop the lock; reclaim_pages_with_stats(); stop at nr_to_scan pages scanned or
	 * `goal` pages reclaimed. Pages the sink refuses count as scanned, so the loop is
	 * bounded. Count forced_scanned and forced_pages.
	 */
}
```

Pages taken by the fallback go through the same `shrink_folio_list` as policy evictions, without
ignoring references, so dirty, writeback and referenced mapped pages are handled as native reclaim
handles them, and kept pages return to their home list's hot end.

### 5.14 Policies

- **`policies/cache_ext_lib.bpf.h`**: declare the four new kfuncs.
- **`policies/cache_ext_s3fifo.bpf.c`** (one source for the shadow, kernel-ghost and audit
  builds):
  - `folio_added` (`:460–465`, F1 numbering): replace the `bpf_cache_ext_folio_to_node` check with
    `if (bpf_cache_ext_folio_can_admit(folio) <= 0)`, keeping the
    `diag_pre_add_node_missing` count.
  - `folio_accessed` (`:364–381`):
    `if (bpf_cache_ext_folio_meta_add(folio, 0, 1, 3, policy_generation))` then the existing
    missing-node diagnostics.
  - `folios_evicted` (`:396–399`, `:432`): read `in_main` with
    `bpf_cache_ext_folio_meta_get(folio, 1, policy_generation, &in_main)` and `continue` when it
    fails, as the NULL node does today.
  - The callbacks stay as they are; on the lruvec backend they receive the view.
- **`policies/cache_ext_fifo.bpf.c`**: no change.

On the node backend the port changes one thing: the frequency cap is now a single atomic step. The
plan's accessor control arm (plan §7.6) measures that.

## 6. Locking and ordering

| Data | Written by | Protection |
|---|---|---|
| Policy-list membership, `nr_pages`, `enabled`, `epoch` | The four list helpers (§5.12.4), called from the §5.4 branches, walker, sink, fallback, `list_del` and drain; attach | `lruvec->lru_lock`, IRQs off |
| Home id, insert-cold, epoch in the word | Admit (only from `folio_added`, before any LRU batch); cross-list moves (under `lru_lock`); clearing | `try_cmpxchg`; the link decision reads the word under `lru_lock` |
| Deferred bits 12, 13 | Keep path (folio isolated); walker (under `lru_lock`) | `try_cmpxchg` |
| Metadata | Accessors (any context); view write-back (under `lru_lock`) | `try_cmpxchg` with saturation |
| `backend`, `id_bitmap`, `generation` | Attach, `new_list`, close | `registry->lock`; `READ_ONCE` readers |

- **`lru_lock` is innermost** for L1 code: nothing takes `registry->lock` or another lock while
  holding it. BPF callbacks run under it and may call only lock-free kfuncs; the one kfunc that
  takes `lru_lock` returns `-EDEADLK` there (§4.5).
- If a future policy called the ghost-FIFO kfuncs from a walker callback, the order would be
  `lru_lock` → ghost lock. The ghost lock is never held while taking `lru_lock`, so there is no
  inversion. FIFO and S3FIFO don't do this.
- `lru_lock` is taken with `spin_lock_irq` in process context (reclaim, attach, drain), as native
  code does.

## 7. Races

| Case | What happens |
|---|---|
| Admit vs link | Admit runs only in `folio_added`, before the same thread calls `folio_add_lru`, so `lru_add_fn` always reads the final word (§5.12.3) |
| Access vs walker write-back | Both use `cmpxchg`; the walker adds differences, so neither update is lost |
| Walker vs another isolator (compaction, migration, `folio_isolate_lru`) | `folio_test_clear_lru` in the sink decides; the loser skips the page. The winner unlinks under `lru_lock` through `lruvec_del_folio` (compaction at `mm/compaction.c:1166`) |
| Truncate while linked | `folios_evicted` runs with the word intact, so accessors still work; the page stays linked until its last reference goes, when `lruvec_del_folio` unlinks it and `free_pages_prepare` clears the word |
| Truncate while isolated by our reclaim | At putback the add branch sees no mapping, clears the word and sends the page native |
| Migration | Source isolated through the del branch; the word is copied; the destination is linked at its home list's hot end on putback |
| `mlock` / `munlock` | The page moves to the native unevictable list keeping its home id, and returns to its home list's hot end on `munlock` |
| Detach during reclaim | `synchronize_srcu` waits for `evict_folios` callers; the drain moves pages under `lru_lock` per batch; pages isolated at the time see `enabled == false` at putback and go native with a cleared word |
| Attach while pages from the previous attach are still isolated | Their epoch is stale, so the add branch clears the word at putback |
| Fallback vs walker on the same lruvec | Both hold `lru_lock` while touching the lists, so they run one after the other |
| EVICT returned for a page someone else is isolating | `folio_test_clear_lru` fails; the page is skipped and not counted |

## 8. Cost per event, before and after

| Event | Node backend today | Lruvec backend |
|---|---|---|
| Add | `kzalloc`, registry write lock, `all_nodes_lock`; admit adds a hash lookup under the read lock and the write lock again | One `cmpxchg` on the folio's word; linking rides the existing `lru_add` batch |
| Access (S3FIFO) | Node pointer chase, atomic add, plain store; native activation (batch, `lru_lock`) and clock atomics up the memcg tree | One `cmpxchg` on the folio's word and `PG_referenced` |
| Choose victims | Registry write lock with IRQs off; callbacks on nodes; a pin per candidate | `lru_lock` with IRQs off; callbacks on the per-CPU view, with a decode and a rare write-back per page |
| Isolate victims | One `lru_lock` acquisition per candidate | Done inside the walk |
| Delete from page cache | Registry write lock, `all_nodes_lock`, `kfree_rcu` | Nothing |
| Free | Nothing | One tag test in `free_pages_prepare` |
| Migrate | Registry write lock, twice | One word copy |

**New system-wide costs:** one load and branch in `lruvec_add_folio`, `lruvec_del_folio` and
`free_pages_prepare` for every page, managed or not. The baseline arm of the A/B runs on the same
L1 kernel, so these costs are inside the baseline too. A rough check is to compare that arm with
earlier baseline runs on C1, keeping in mind that those ran on another boot.

None of this is measured yet. The plan §7.6 A/B measures the net effect against the 44–58% bar.

## 9. Patch layout and order

Estimated added lines (rough):

| File | Lines |
|---|---|
| `mm/cache_ext_lruvec.c` (new) | 600 |
| `include/linux/cache_ext.h` | 120 |
| `mm/cache_ext_ds.c` | 120 |
| `include/linux/mm_inline.h` | 50 |
| `mm/vmscan.c` | 40–60, plus the moved feedback block |
| `mm/cache_ext.c` | 40 |
| `mm/memcontrol.c` | 15 |
| `include/linux/mmzone.h` | 12 |
| `mm/swap.c`, `mm/filemap.c` | 10 each |
| `include/linux/mm_types.h` | 6 |
| `mm/page_alloc.c`, `mm/migrate.c`, `mm/huge_memory.c`, `mm/Makefile` | 1–4 each |
| **Total** | **about 1,050** |

The policy patch is about 40 lines.

Order of work inside the one patch, revising plan §9:

1. State word, union, helpers; `struct cache_ext_lruvec`; registry fields; the four list helpers
   (§5.4 branches, `ce_move`, `ce_to_native`); `free_pages_prepare`; node-reader guards (§5.12.1).
2. Backend parameter, attach, drain; `new_list`, handles, admission and the `folio_added` marker.
3. Evict sink, walker, view, ctx validation; `cache_ext_l1_reclaim`; keep path; fallback.
4. `folio_mark_accessed`; migration copy; THP warning.
5. Accessors and `folio_can_admit` on both backends; `list_del`; `-EOPNOTSUPP` stubs.
6. Policy patch; the scripts and tests in plan §2.

`list_sample` drops out of the order (§3 item 2).

## 10. Risks

- **The §5.4 invariant is the core.** A path that links or unlinks an LRU folio without
  `lruvec_add_folio` / `lruvec_del_folio` would break it. In this tree that is only
  `isolate_lru_folios`, which walks native lists only, and the node backend's own isolation. The
  debug-build walk and the torture tests (plan §7.3, §7.4) check it.
- **Zone size accounting.** Only the four list helpers (§5.12.4) call `update_lru_size` for
  managed pages, so the pairing is checked in one place; `DEBUG_VM` catches negative sizes.
- **IRQ-off time.** Callbacks run under `lru_lock` with interrupts off, up to 4,097 per walk, as
  they run under the registry lock today. The lock-hold diagnostic (plan §7.7) measures it.
- **System-wide branches** in the LRU add/delete and page-free paths (§8).
- **Switching backends on one memcg.** Admit returns `-EBUSY` on a node left by an earlier
  node-backend attach, so such pages stay unmanaged. The blocks bench uses a fresh cgroup per run.
- **Writes to the view.** Changes to view fields other than `metadata` are dropped. No current
  policy writes them.
- **24-bit metadata** saturates (plan Q4).

## 11. What needs your approval or decision

1. **The `mm/vmscan.c` changes** in §5.13: four small changes and the feedback-block refactor,
   written only into the patch file. **Approved by the user on 2026-12-09.** Any other
   `mm/vmscan.c` change needs a new approval.
2. **Later, as in plan §2:** building on tashi123, installing the performance and debug kernels,
   rebooting, and every run.

## 12. Implementation notes (2026-12-09)

The patches are written: `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1.patch`
(kernel, on F1 + C1) and `..._policy.patch` (S3FIFO, on the C1 policy patch). They have not been
compiled, loaded or run. How to check, build and test them: [L1_RUNBOOK.en.md](L1_RUNBOOK.en.md).
Where the code differs from the sketches above:

1. **Two more files.** `include/linux/cache_ext_state.h` holds the state-word macros, helpers and
   `struct cache_ext_lruvec`, so `mmzone.h` and `mm_inline.h` can use them without the
   BPF-facing `cache_ext.h`. `mm/cache_ext_internal.h` holds the iterate types, moved unchanged
   from `mm/cache_ext_ds.c` so the walker can use them.
2. **`mm/mmzone.c`** initialises the policy list heads in `lruvec_init`, so every lruvec has valid
   heads. Attach (`cache_ext_lruvec_prepare`) only checks that they are empty, and fails the
   attach with `-EBUSY` otherwise.
3. **Branch order** (§5.4): the L1 branches run after the `lru_gen_*` calls, in the same order
   for add and del (plan §3.6 said "before"; the review on 2026-12-09 showed why not).
   - Attach refuses the lruvec backend while MGLRU is on. The local `.config` has
     `CONFIG_LRU_GEN_ENABLED=y`, so MGLRU must be switched off at run time first
     (`lruvec_l1.py verify --configure` does that).
   - **Not supported: turning MGLRU on while an L1 policy is attached.** MGLRU reclaim never
     calls the cache_ext hooks, so folios already on the policy lists can't be reclaimed until
     MGLRU is off again or detach drains them. With this order, new links at least go to MGLRU
     and stay reclaimable. Refusing the toggle needs a change in `lru_gen_change_state`
     (`mm/vmscan.c`, outside the approved items).
4. **`list_del` on the lruvec backend** (§5.12.2) takes LRU ownership the native way
   (`folio_try_get`, then `folio_test_clear_lru`), then deletes, clears the word and re-adds
   through the native path. It returns `-EBUSY` while another isolator owns the folio or before
   the folio reaches an LRU. Under `lru_lock` alone it can't tell "still linked, `PG_lru` cleared
   by a waiting isolator" from "already unlinked by that isolator". `ce_to_native` is used only
   by the drain, which moves folios it finds linked.
   - It only tries `lru_lock` and returns `-EBUSY` if the lock is busy. The list kfuncs are also
     registered for TRACING and SYSCALL programs, which can run where this CPU already holds
     `lru_lock`; the walker's `in_walk` guard doesn't cover those.
5. **Preemption, not migration, is disabled** around `evict_folios` (the active call) and around
   `folio_added` (the admission marker), so a second reclaimer on the same CPU can't replace the
   active call. Neither program type is sleepable.
6. **`folio_can_admit`** mirrors the check it replaces. On the node backend it is "the folio has
   a live node". On the lruvec backend it is "called from `folio_added` for this folio, and the
   field is not a node pointer". An earlier admission is reported by admit (`-EEXIST`), as today,
   so the accessor control arm keeps today's decisions.
7. **Accessor values are signed and saturate at 24 bits on both backends**, so one object
   behaves the same on either. One known difference from the unported S3FIFO: its cap compares
   the `u64` metadata, so an access to a folio whose frequency is -2 or lower stores 3. The port
   keeps the value negative. The accessor control arm (plan §7.6) includes this difference.
8. **The fallback** takes `sc->reclaim_idx`, as `isolate_lru_folios` does:
   - folios above it are set aside and not counted as scanned;
   - folios the sink refuses count as scanned;
   - both go back to the hot end of their list before `lru_lock` is dropped, so the next batch
     moves past them instead of rescanning the same cold folios.

   It passes its own stats struct to reclaim, so its keep reasons don't mix with the policy's,
   and it publishes `forced_scanned` and `forced_pages`. The dirty/writeback feedback
   (`cache_ext_reclaim_feedback`) runs after each batch, as `shrink_inactive_list` does per call
   of at most 32 pages, so a clean page in one batch doesn't suppress the flusher wakeup for the
   others. The policy path keeps one feedback per invocation, as the node backend's reclaim
   entry does, so the FIFO/S3FIFO A/B compares one factor.
9. **Kfuncs on the lruvec backend:** `list_iterate` needs the active call's ctx (`-EINVAL`
   without one); `list_iterate_scan`, `list_sample`, `list_sample_extended` and `list_move` return
   `-EOPNOTSUPP`; `list_pop` returns NULL (L1 handles are not in the global handle index). A
   callback that calls an iterate kfunc gets `-EDEADLK`.
10. **`node_api_calls`** counts node-API calls on a folio with a state word, or with an empty
    field in a memcg whose last attach used the lruvec backend. Node pointers take the old path
    with no extra load.
11. **New lines in `memory.cache_ext_reclaim_stat`:** `forced_scanned`, `forced_pages`,
    `node_api_calls` and `l1_managed_pages` (Σ `nr_pages` over the memcg's lruvecs). The drain
    logs one line per node with the number of folios it moved. The debug build also counts
    tagged words left on the two native file lists, checking up to 65,536 folios per list from
    the hot end, where the drain put its folios, so the IRQs-off walk stays bounded.
12. **Large folios are never admitted.** Admit returns `-EINVAL` and `folio_can_admit` returns 0
    for them, since the add branch would never link them and policy counters would never be
    debited. This also keeps hugetlb folios, which never reach an LRU or `free_pages_prepare`
    while pooled, from keeping a state word.
13. **Review findings, 2026-12-09.** An independent read of the patch found no compile errors.
    Its two behaviour bugs (the fallback rescanning the same cold folios; the branch order under
    an MGLRU toggle) and three smaller items (large folios, the debug walk, `list_del` against
    `lru_lock` holders) are fixed as described in items 3, 4, 8, 11 and 12. The node path of
    `folio_meta_add` uses `try_cmpxchg64`, and the ctx-check comment no longer claims that a ctx
    rebuilt from the current call's handle is rejected (it is the same pointer, and that is safe).
    Remaining known risk: an epoch collision mod 256 between a detach and a later attach could
    relink an isolated folio on a list id the new policy doesn't own; only the fallback or the
    next drain would reach it.
14. **Detach after `rmdir`.** `offline_css` clears the cgroup's memory subsystem pointer, so
    `bpf_cache_ext_unreg` can't find the memcg and no drain runs. The managed folios stay on the
    offline memcg's policy lists and are reclaimed through the fallback; nothing leaks, because
    every folio holds a memcg reference. The node backend's registry teardown has the same gap.
15. **Where a kept page goes back** (added 2026-12-09). On the node backend EVICT moves the node
    per `evict_list` and `evict_mode` at once, and a page that reclaim keeps stays there. On L1
    the page leaves the list, so right after the sink takes it the walker records that place in
    the state word (`ce_set_putback`), and putback links it there:
    - the home id becomes the `evict_list` id. The old list's `nr_pages` was already debited
      when the sink took the page, and the putback link credits the new one;
    - `ITERATE_TAIL` links at the hot end; `ITERATE_HEAD` and `SKIP` set `CE_INSERT_COLD` and
      link at the cold end. `SKIP` has no exact equivalent, because "in place" no longer exists;
      candidates come from the cold end.

    The bit is set only after a successful take, so a refused page that stays linked is never
    misplaced at a later link. `ce_lruvec_add` now always consumes the bit, also when `_tail`
    decides the end anyway. FIFO and S3FIFO (`SELF`, `ITERATE_TAIL`) behave exactly as before.
    Pages taken by the fallback carry no request and go back to the hot end.
