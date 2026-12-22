# C1: native shadow entries as the cache_ext ghost

Status: design only. Nothing here is built or applied. Line numbers refer to the local tree
(Linux 6.6.8 plus the cache_ext patches). MGLRU is off, as cache_ext requires.

Part 1 explains the native shadow mechanism. Part 2 lists the code changes needed to use it as
S3FIFO's ghost on today's architecture.

Background: review §4 C1 and follow-up §2 in `results/analysis/architecture_overhead_review_20261124/`.

---

## Part 1. The native shadow mechanism

### 1.1 What a shadow entry is

When reclaim evicts a page-cache folio, the kernel leaves a small integer in the folio's old
xarray slot. That integer is the *shadow entry*. It is an xarray **value entry**: an integer
tagged so it can't be mistaken for a pointer, built by `xa_mk_value()`. It is not a pointer.

`pack_shadow()` (`workingset.c:198–207`) builds it like this:

```text
 63                                   28 27        12 11        2  1    0
+---------------------------------------+------------+-----------+----+---+
|  eviction timestamp (36 bits)         | memcg id   | node id   | WS | 1 |
|  = nonresident_age >> bucket_order    | (16 bits)  | (10 bits) |    |   |
+---------------------------------------+------------+-----------+----+---+
                                                                   |    +-- xa_mk_value tag
                                                                   +------- workingset bit: folio was active when evicted
```

- **Field widths.** `EVICTION_SHIFT` (`workingset.c:183–185`) = 1 (value tag) + 1 (workingset)
  + `NODES_SHIFT` (10 in this config) + `MEM_CGROUP_ID_SHIFT` (16) = 28. That leaves 36 bits
  for the timestamp.
- **Coarsening.** `workingset_init()` (`workingset.c:779–798`) drops low timestamp bits
  (`bucket_order`) only if memory needs more than 36 bits. A 16 GB host has ≈ 4.05 M pages, so
  `max_order` = 22 and `bucket_order` = 0: timestamps are exact.
- **What it holds.** The shadow records *where* the folio was evicted from (memcg id and node, so
  one lruvec) and *when* (a clock reading). It does not record which file or offset: that is
  implied by the slot it sits in.

### 1.2 The clock: `lruvec->nonresident_age`

Each lruvec (one per memcg per NUMA node) has an atomic counter `nonresident_age`.
`workingset_age_nonresident()` (`workingset.c:355–371`) adds to it, **and to every ancestor
memcg's lruvec**, because a parent's LRU order includes its children's.

It is aged at four places:

| Event | Where | Amount |
|---|---|---|
| Eviction of a file folio | `workingset_eviction`, `workingset.c:401` | `folio_nr_pages` |
| Activation on a second access | `folio_mark_accessed` → `workingset_activation`, `swap.c:500` → `workingset.c:567–585` | `folio_nr_pages` |
| Folio put back as active after a reclaim scan | `move_folios_to_lru`, `vmscan.c:2762–2763` | `folio_nr_pages` |
| A refault judged recent (activated on refault) | `workingset_refault`, `workingset.c:546` | `nr` |

So the clock counts **evictions plus activations**. The header comment (`workingset.c:80–99`)
explains why: their sum bounds the number of inactive-list accesses in between, which turns the
clock difference into a minimum access distance.

### 1.3 Eviction: how a shadow is written

```text
shrink_folio_list
  └─ __remove_mapping(mapping, folio, reclaimed=true, target_memcg)      vmscan.c ~1440–1545
       xa_lock_irq(&mapping->i_pages); folio refcount frozen to 0
       if (reclaimed && folio_is_file_lru && !mapping_exiting && !dax)   vmscan.c:1527–1529
           shadow = workingset_eviction(folio, target_memcg)             workingset.c:381–404
               lruvec   = mem_cgroup_lruvec(target_memcg, pgdat)
               eviction = nonresident_age >> bucket_order
               workingset_age_nonresident(lruvec, nr)                   (the clock ticks)
               return pack_shadow(memcg id, node, eviction, PG_workingset)
       __filemap_remove_folio_begin(folio, shadow, ...)
           cache_ext folios_evicted hook                                filemap.c:225–236
           page_cache_delete(mapping, folio, shadow)                    filemap.c:126–148
               xas_store(&xas, shadow)        <- the slot now holds the shadow
```

- **Which memcg the shadow names.** It names the *reclaim target's* lruvec (`target_memcg`), not
  necessarily the folio's own memcg. Under memcg limit reclaim (the cache_ext case) that is the
  cache_ext cgroup. Under global reclaim `target_memcg` is NULL, so the root lruvec is named.
- **Removals that leave no shadow.** Truncate, invalidate (`fadvise DONTNEED`, `drop_caches`) and
  `delete_from_page_cache_batch` store NULL. Truncate also deletes existing shadows
  (`truncate.c:31–41`). So only *reclaim* leaves history.
- **cache_ext evictions take the same path.** In the stored src2_1 runs, 4.5–4.7 M refaults per
  run found a shadow.

### 1.4 Refault: how a shadow is read and consumed

```text
filemap_add_folio(mapping, folio, index, gfp)                            filemap.c:1028–1053
  __filemap_add_folio(..., &shadow)                                      filemap.c:925–1025
      xas_lock_irq
      xas_for_each_conflict: a value entry found -> old                  filemap.c:961–967
      *shadowp = old                                                     filemap.c:969–971
      xas_store(&xas, folio)      <- shadow overwritten: consumed once   filemap.c:982
      xas_unlock_irq
      valid_folios_add(folio); cache_ext folio_added hook (no xa_lock)   filemap.c:1002–1014
  if (!(gfp & __GFP_WRITE) && shadow)
      workingset_refault(folio, shadow)                                  filemap.c:1048–1049
  folio_add_lru(folio)
```

`workingset_refault()` (`workingset.c:508–561`) does the following:
1. Counts `WORKINGSET_REFAULT_FILE` on the *refaulting* folio's lruvec (line 540).
2. Calls `workingset_test_recent()` (lines 417–497):
   - unpacks the shadow;
   - finds the eviction memcg by id. If it is gone, the refault is not recent. The id may also
     have been recycled by a new cgroup; lines 439–444 accept that.
   - reads that lruvec's current clock;
   - computes `refault_distance = (now − eviction) & EVICTION_MASK`;
   - compares the distance with `workingset_size` = `NR_ACTIVE_FILE`, plus anon if swap is
     available.
3. If the refault is recent:
   - `folio_set_active` (the folio joins the active list when it is added);
   - ages the clock;
   - counts `WORKINGSET_ACTIVATE`.
4. If the workingset bit was also set:
   - `folio_set_workingset`;
   - `lru_note_cost_refault`;
   - counts `WORKINGSET_RESTORE`.

`PG_workingset` drives PSI's thrashing accounting: `folio_wait_bit_common`
(`filemap.c:1330`) and readahead (`readahead.c:262, 485`) enter a memory stall for such folios.

There is one other reader of the shadow format: `cachestat()` (`filemap.c:~4389`), which counts
"recently evicted" pages through `workingset_test_recent`.

### 1.5 How long shadows live

- **Shadow-only xarray nodes are tracked.**
  - `workingset_update_node()` (`workingset.c:601–627`) runs on every xarray update in page-cache
    mappings.
  - It puts any `xa_node` holding *only* shadows on the memcg-aware list_lru `shadow_nodes`, and
    counts it in `WORKINGSET_NODES`.
- **A shrinker caps them.**
  - `count_shadow_nodes()` (`workingset.c:629–685`) allows `max_nodes = pages >> 3` per memcg
    and node, where `pages` is that memcg's LRU pages plus slab (lines 668–680). That is enough
    for full retention as long as at least 8 of each node's 64 slots hold a shadow.
  - Excess nodes are deleted by `shadow_lru_isolate()` (lines 687–756), which counts
    `WORKINGSET_NODERECLAIM`.
- **Inode reclaim.** A file whose mapping holds only shadows can be reclaimed as an inode
  (`mapping_shrinkable` → `inode_add_lru`), and that drops all of its shadows.
- **Truncate** deletes them (§1.3).
- **In the stored src2_1 runs**, `workingset_nodereclaim` was 0, so the cap never bit.

### 1.6 What this means for cache_ext today

- Every cache_ext eviction already writes a native shadow (§1.3).
- cache_ext folios are also on the native LRU, so native activations of cache_ext folios also
  tick the clock, and native `workingset_refault` still runs on their refaults.
- The kernel ghost FIFO (`cache_ext_ghost.c`) stores the same eviction fact a second time.

---

## Part 2. Changes to implement C1

> **Implemented 2026-11-25 as patches on F1:**
> - `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch` (kernel);
> - `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1_policy.patch` (S3FIFO backend 2, plus an audit build).
>
> Changes, reasons and validation status are in
> `results/analysis/native_shadow_ghost_c1/README.md`. Not compiled or loaded yet.
>
> Two differences from the plan below:
> - `CACHE_EXT_REFAULT_WRITE` is set on every write add, not only when a shadow exists.
> - Shadow-build counters are per-CPU slots instead of one global atomic.

### 2.1 What is replaced

| Step | Today | File |
|---|---|---|
| Set-up | `bpf_cache_ext_ghost_fifo_init(memcg, ghost_capacity)` in `s3fifo_init` (4 M slots, ~138 MiB) | `cache_ext_s3fifo.bpf.c:134`, `cache_ext_ghost.c` |
| Record | `bpf_cache_ext_ghost_fifo_record_ctx` in `folios_evicted`. Runs for *every* removal of an admitted node, truncation included, inside `xa_lock` on the reclaim path. Key = inode pointer + index. | `cache_ext_s3fifo.bpf.c:~405`, `cache_ext_ghost.c:179–212` |
| Consume | `folio_in_ghost` → `bpf_cache_ext_ghost_fifo_consume_folio` in `folio_added`. RCU, jhash, `spin_lock_irqsave`, bucket walk. | `cache_ext_s3fifo.bpf.c:103–128, 466` |

### 2.2 How the shadow reaches the policy

The shadow is already available in `__filemap_add_folio` when `folio_added` runs (§1.4), but the
hook only receives the folio. Three ways to pass it on:

| Option | Problem |
|---|---|
| A new callback taking a ctx struct with a `folio` field | A folio pointer *inside* a ctx struct is not trusted by the verifier. This tree already hit that with `cache_ext_evicted_ctx` (`cache_ext_ghost.c:204–206`). `folio_to_node` and `admit_tail` on that folio would then be rejected. |
| Stash the shadow in a per-CPU variable and read it with a kfunc | The hook runs preemptible inside SRCU, so a migration plus another add on the same CPU could overwrite it. |
| **Add scalar arguments to `folio_added`, computed by the kernel** | Chosen. The folio stays a trusted top-level argument. The policy sees a distance and flags, not the shadow format, so a later C1-exact or Option A can change the format without touching policies. |

**Compatibility of the extra arguments.** For struct_ops programs, the verifier checks context
reads against the member's prototype (`btf_ctx_access`, `cache_ext.c:100`). A program that
declares only `folio` never reads the new arguments, and libbpf matches struct_ops members by
name. So existing policies should load unchanged. **Verify this by loading every policy after the
change.**

### 2.3 C1-min: kernel changes

**K1 — `include/linux/mm_types.h:1418`, the hook prototype**

```c
	void (*folio_added)(struct folio *folio, u64 refault_distance, u32 refault_flags);
```

Flags, in an enum next to the ops struct. Policies should also define them locally, since an
enum that no type uses may be missing from BTF:

```c
enum cache_ext_refault_flags {
	CACHE_EXT_REFAULT_SHADOW      = 1U << 0, /* a shadow entry was found in the slot */
	CACHE_EXT_REFAULT_SAME_MEMCG  = 1U << 1, /* evicted by reclaim targeting this memcg */
	CACHE_EXT_REFAULT_WORKINGSET  = 1U << 2, /* folio was active when evicted */
	CACHE_EXT_REFAULT_WRITE       = 1U << 3, /* added for a write (__GFP_WRITE) */
	CACHE_EXT_REFAULT_STALE       = 1U << 4, /* eviction memcg no longer exists */
};
```

**K2 — `mm/workingset.c`: a decoder with no side effects** (declare in `include/linux/swap.h`
next to line 346)

It copies lines 431–473 of `workingset_test_recent()` without the activation decision. It never
ages the clock, activates or counts anything.

```c
/* cache_ext C1: describe a page-cache shadow for a policy. No side effects. */
u32 workingset_shadow_info(void *shadow, struct mem_cgroup *memcg, u64 *distance)
{
	struct mem_cgroup *eviction_memcg;
	struct pglist_data *pgdat;
	unsigned long eviction, now;
	bool workingset;
	int memcgid;
	u32 flags;

	*distance = 0;
	if (!shadow || !xa_is_value(shadow) || lru_gen_enabled())
		return 0;
	flags = CACHE_EXT_REFAULT_SHADOW;
	unpack_shadow(shadow, &memcgid, &pgdat, &eviction, &workingset);
	if (workingset)
		flags |= CACHE_EXT_REFAULT_WORKINGSET;
	eviction <<= bucket_order;

	rcu_read_lock();                         /* mem_cgroup_from_id requires it */
	eviction_memcg = mem_cgroup_from_id(memcgid);
	if (!eviction_memcg) {
		flags |= CACHE_EXT_REFAULT_STALE;
	} else {
		if (eviction_memcg == memcg)
			flags |= CACHE_EXT_REFAULT_SAME_MEMCG;
		now = atomic_long_read(&mem_cgroup_lruvec(eviction_memcg, pgdat)->nonresident_age);
		*distance = (now - eviction) & EVICTION_MASK;  /* same formula as line 473 */
	}
	rcu_read_unlock();
	return flags;
}
```

The shadow comes from the kernel's own xarray, never from BPF, so its node id is valid. If the
shadow were ever taken from BPF instead (for example through a kfunc), the node id would have to
be validated before `NODE_DATA()`.

**K3 — `mm/filemap.c:925–1014`, `__filemap_add_folio`: capture the shadow and pass it on**

```c
	XA_STATE(xas, &mapping->i_pages, index);
	void *shadow = NULL;                                   /* C1 */
	bool for_write = gfp & __GFP_WRITE;                    /* C1: before line 948 masks it off */
	...
		xas_for_each_conflict(&xas, entry) { ... }
		shadow = old;                                      /* C1: per attempt; old is NULL or a value */
		if (old) {
			if (shadowp)
				*shadowp = old;
	...
		if (pcext_ops && pcext_ops->folio_added) {
			u64 distance = 0;
			u32 rflags = workingset_shadow_info(shadow, memcg, &distance);

			if (rflags && for_write)
				rflags |= CACHE_EXT_REFAULT_WRITE;
			pcext_ops->folio_added(folio, distance, rflags);
		}
```

- `__GFP_WRITE` must be read before line 948, because `GFP_RECLAIM_MASK` (`mm/internal.h:24–27`)
  removes it.
- `shadow = old` is assigned on every attempt of the `xas_nomem` retry loop.
- The decode runs only when a policy with `folio_added` is attached and a shadow exists: one idr
  lookup and one atomic read per refault.
- `folio_added` has one call site (`filemap.c:1012`). The hugetlb caller (`hugetlb.c:5780`) passes
  `shadowp = NULL`, but the local variable still captures the shadow.
- Native `workingset_refault` still runs afterwards, unchanged.

**Not needed for C1-min:** no change to `workingset_eviction`, the shadow format,
`workingset_refault`, `cachestat`, the shrinker, or `vmscan.c`. Eviction is untouched.

### 2.4 C1-min: policy changes

**P1 — `policies/cache_ext_s3fifo.bpf.c`: a third ghost backend `S3FIFO_GHOST_FIFO=2`
("native shadow")**

```c
const volatile __u64 ghost_window = 4000000;   /* in nonresident_age units, see 2.5 */
u64 diag_ghost_hits = 0;

void BPF_STRUCT_OPS(s3fifo_folio_added, struct folio *folio,
		    u64 refault_distance, u32 refault_flags)
{
	...
#if S3FIFO_GHOST_FIFO == 2
	const u32 need = CE_REFAULT_SHADOW | CE_REFAULT_SAME_MEMCG;
	bool is_ghost = (refault_flags & need) == need && refault_distance < ghost_window;
#else
	bool is_ghost = folio_in_ghost(folio);
#endif
	if (is_ghost)
		__sync_fetch_and_add(&diag_ghost_hits, 1);
	...                                         /* rest unchanged: MAIN if ghost, else SMALL */
}
```

- **`s3fifo_init`:** skip `bpf_cache_ext_ghost_fifo_init` when the backend is 2.
- **`folios_evicted`:** skip the ghost-record block (lines ~404–436) when the backend is 2. Keep
  the `small_list_size` / `main_list_size` accounting.
- **Compile-time checks:** the `#error` checks at lines 24–37 currently allow only backends 0 and
  1, and tie the folio key to backend 1. Extend them for 2.

**P2 — `policies/Makefile:37–51`:** add a build variant that passes `-DS3FIFO_GHOST_FIFO=2`.

**P3 — `policies/cache_ext_s3fifo.c:~199–207`:** set `rodata->ghost_window` (a new option) and
log the backend as `native_shadow`.

**P4 — only for switching tests: `policies/a_dispatcher.bpf.c:96–110, 235–246`.** The dispatcher
uses freplace slots, whose signatures must match exactly. It keeps working as it is, but it would
need new slot signatures to forward the refault arguments to the active policy.

Keep the kernel ghost FIFO code (`cache_ext_ghost.c`) for the comparison arm.

### 2.5 How C1-min semantics differ from today

| Aspect | Today (kernel FIFO ghost) | C1-min |
|---|---|---|
| Window unit | The last 4 M records, one per removal of an admitted node | Distance on the native clock: evictions **plus activations** of all file pages in that memcg and node (§1.2). The window covers fewer evictions than its nominal size. |
| Truncated or invalidated pages | Recorded (the hook runs on every removal) | No shadow, so no ghost hit. Arguably more correct. |
| Retention | Fixed array of 4 M slots | Shadow-node shrinker and inode reclaim (§1.5) |
| Pages evicted before attach, or by another policy | Not in this attachment's store | A ghost hit if the memcg id matches. memcg ids can be recycled between runs, so the harness must drop the backing file's shadows (truncate or recreate it) before each run. |
| Global reclaim (no target memcg) | Recorded | Shadow names the root, so `SAME_MEMCG` is not set and there is no hit |
| Write adds | Consumed like reads | Flagged `WRITE`; the policy decides |
| Consume once | Explicit delete | Natural: the folio overwrites the shadow (§1.4) |

**Calibrating `ghost_window`.** Start equal to `ghost_capacity`. Then measure, in one run, both
decisions side by side (§2.7 step 3) and adjust the window until shadow-based hits match
FIFO-based hits on the same trace.

### 2.6 Optional C1-exact (the part Option A would rebuild)

These changes make the window count only cache_ext evictions and reject shadows from earlier
attachments:

| | Change | Where |
|---|---|---|
| E1 | Add a 1-bit "cache_ext token" field to the shadow layout. `EVICTION_SHIFT` grows by 1, leaving 35 timestamp bits; `bucket_order` stays 0 here. | `workingset.c:182–207` |
| E2 | In `workingset_eviction`, if the folio has a cache_ext node and its memcg has ops attached, pack a token from a per-memcg cache_ext eviction clock plus a few policy-generation bits. Still age the native clock so the memcg's other file pages keep native semantics. | `workingset.c:381–404` |
| E3 | `workingset_refault` on a cache_ext token: count the refault, skip native activation. `workingset_test_recent` (used by `cachestat`): decode with the cache_ext clock. | `workingset.c:417–561` |
| E4 | `workingset_shadow_info` decodes cache_ext tokens and sets `SAME_MEMCG` only when the generation matches. | K2 |

Per-list class tags (ARC's B1/B2) are still not possible here: the kernel would need to know which
list the folio was on, and today's node doesn't record it. That needs Option A's state word.

### 2.7 Validation (each run needs approval and runs on the remote host)

1. **Build and load.**
   - Build the kernel with K1–K3.
   - Load every existing policy unchanged, to check prototype compatibility.
   - Load S3FIFO backends 1 and 2.
2. **Function tests:**
   - evict, then refault within the window → MAIN;
   - truncate, then re-read → SMALL;
   - refault from another cgroup → SMALL;
   - write add → `WRITE` flag set.
3. **Semantics in one run.** Run with backend 1 driving decisions, and also compute the backend-2
   decision without acting on it. Count the four combinations (both hit, FIFO only, shadow only,
   neither). This measures the semantic gap and calibrates `ghost_window` without changing
   behaviour. It needs K1–K3 only.
4. **A/B comparison.**
   - Backend 1 vs backend 2: miss ratio on usr_0 / web_0 / proj_3, and cost per eviction on
     src2_1 (w1c1, w2c2).
   - Record `workingset_nodereclaim` and `workingset_nodes` from the cgroup's `memory.stat`
     before and after each run.
5. **Harness check.** Confirm that backing files are truncated or recreated between runs, so no
   shadows survive under a recycled memcg id.

**Expected effect (an estimate, not measured):**
- S3FIFO's ghost item (1,175 cycles per eviction, 43% of its increment, review §1.3) is replaced
  by one idr lookup and one atomic read per refault. Nothing is added per eviction.
- The 138 MiB ghost array is no longer allocated.
