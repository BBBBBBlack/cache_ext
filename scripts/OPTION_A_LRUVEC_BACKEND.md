# Option A: cache_ext as an lruvec list backend

2026-11-24. Design proposal only — nothing here is implemented. It builds on:

- [the architecture review](../results/analysis/architecture_overhead_review_20261124/README.md),
  for the measured cost composition, the benefit-side analysis, and switching compatibility (§6);
- the current kernel tree (Split v2 + G2 + G3 + F1 + F2/cap1) and the policy sources;
- the switching prototype (`policies/a_*`, `policies/temp/`).

All line references are to the current tree.

## 1. Goal and principle

**Kernel owns structures; BPF owns decisions.** For folios of managed files, the policy's lists
*are* the LRU:

- `folio->lru` links each folio into one of a small set of policy lists held in `struct lruvec`,
  protected by the existing `lru_lock`.
- Per-folio policy state lives in the 8-byte field the tree already added to `struct page` /
  `struct folio` (`cache_ext_node`, `include/linux/mm_types.h:196,332`). Today that field
  points to a separately allocated node.
- Ghost history comes from the workingset shadow entries the kernel already writes on eviction.

Goals, in priority order:

1. Remove the parallel per-folio structure: heap node, registry rwlock, all_nodes, pins,
   two-phase delete, migration binding, and the separate ghost hash. These are the largest
   measured cost items (review §1.3).
2. Make policy switching native: the kernel supports two owners per memcg, with O(1) or
   rate-limited list transfer and no folio pointers leaving the kernel.
3. Provide cheap monitoring signals (refault distance, owner-tagged refaults, list sizes) for
   policy selection.
4. Keep the existing safety mechanisms that still apply: SRCU ops publication/drain, the budget
   mode, admission, and struct_ops attach per cgroup.

Non-goals for v1:

- policies that need arbitrary per-folio BPF structures (LHD, BPF-MGLRU, get_scan) — these stay
  on the legacy backend;
- switching between a legacy-backend policy and an A-backend policy;
- anonymous memory;
- coexistence with MGLRU on the same memcg (attach is refused while `lru_gen_enabled()`).

### 1.1 A closed vocabulary, not a command set

Option A does **not** expose atomic operations for policies to compose. That model is roughly
today's interface:

- 44 kfuncs — list add/move/del/pop, 3 iterate and 2 sample variants, 5 ghost, 4 metadata,
  9 map, 8 handle, registry/generation;
- plus 6 callbacks.

Each kfunc is its own transaction (resolve the handle, lock, validate, act, unlock). A policy
that composes several of them per page pays several rounds, and the kernel can never batch,
because it does not see the whole intent.

Option A fixes the loop and asks the policy only for decisions:

| What the policy provides | Form | Size |
|---|---|---|
| Structure | declared at `init`: lists, an access mode per list (none / counter / stamp / BPF), a shadow class per list | data, not code |
| Insertion choice | `classify` → list id plus initial policy bits (sees refault distance and tags) | 1 callback |
| Cold-end choice | `decide` → one of EVICT, MOVE(list, hot/cold), KEEP, SKIP, STOP | 1 callback, 5 verdicts |
| Optional | `reclaim_begin` (list order and quotas), `decide_batch` (sampling), BPF `accessed` | ≤3 callbacks |
| Switching and control | `bpf_ce_list_size`, `bpf_ce_move`, `bpf_ce_splice`, routing update | ~4 kfuncs |

The kernel-side work (link, unlink, access recording, scan, isolate, shadow) is the same for
every policy. It is integration done once (M1); it does not grow with each policy.

The vocabulary stays small because practical replacement algorithms share one shape: a few
queues, a small per-object counter/bit/stamp, a rule at insertion, and a rule at the queue's cold
end. FIFO, CLOCK/LRU, SIEVE, 2Q, S3-FIFO, segmented LRU, and ARC (with ghost classes in the
shadow) all fit. Policy-specific logic lives *inside* `classify`/`decide` (arbitrary BPF code,
BPF globals for aggregate state such as ARC's p) and in the 48 BPF-owned bits of the folio word.

The same shape is used elsewhere in the kernel:

- sched_ext: kernel-owned dispatch queues plus a few dispatch/consume calls;
- XDP: verdicts;
- TCP congestion control: callbacks return values, and the kernel acts;
- MGLRU: generations plus refs bits.

Escape hatches:

- `decide_batch` for score-based policies, which sample K cold-end folios — this is how LFU
  already works;
- the legacy backend for policies outside the model;
- adding one verdict or one access mode, if a future algorithm needs a genuinely new action.
  That is a small, reviewable change, not a new command language.

## 2. Today vs Option A

```text
TODAY (parallel structure)                     OPTION A (lruvec backend)
─────────────────────────                      ─────────────────────────
folio ─ native lruvec list (lru_lock)          folio ─ ONE list: native list if unmanaged,
  └─ cache_ext_node* ──► kmalloc'd node              policy list i in lruvec if managed
        ├─ node->node  ─ policy list (registry rwlock)  (lru_lock in both cases)
        ├─ all_node    ─ all_nodes (all_nodes_lock)
        ├─ pin_count / state / rcu / ready_gen     folio->cache_ext_state (u64, in struct page)
        └─ metadata[2]                                 list id | epoch | access field | policy bits
ghost: 4M-slot hash + spinlock (~138 MiB)      ghost: tag bits + clock in the shadow entry
switch: pop/push per folio via u64 handles     switch: kernel move/splice between owners' lists
```

## 3. What happens to the existing mechanisms

| Mechanism (current tree) | In Option A | Why |
|---|---|---|
| SRCU publication of ops, `cache_ext_sem`, unpublish → `synchronize_srcu` (`kernel/bpf/bpf_struct_ops.c:933–942`) | **Kept** | Still protects BPF program lifetime for classify/decide/reclaim hooks. Not needed on the access path (§5.3) |
| struct_ops link per cgroup, `init` | **Kept**; `init` also declares lists and access modes | — |
| Budget mode 1 (`vmscan.c:7032–7133`) | **Kept** with the same semantics | Policy-reclaimed pages are deducted from the native inactive-file budget. The remaining native scan now only finds *unmanaged* file folios, so the "fallback dilution" problem disappears for managed files |
| Admission (`admit_folio`, `filemap_read_folio_cache_ext`) | **Kept** unchanged | Runs before page-cache insertion |
| Watchlist (`dir_watcher.bpf.h`: BPF hash on `i_ino`, filled at `fexit/vfs_open`) | **Adapted** | The same fexit program calls a kfunc that sets `AS_CACHE_EXT` on the `address_space`. Hooks test a bit instead of a hash lookup (removes ~120 cycles per event) |
| Policy generation / `ready_generation` | **Adapted** to an *epoch* field in the folio state word | Gives lazy reinitialisation after attach or switch without per-folio work |
| `cache_ext_reclaim_stat` counters | **Kept**, adapted | Same reasons (submitted, reclaimed, keep_*, fallback) |
| Deferred dirty/writeback handling (iterate `deferred_list`) | **Adapted** into decide verdicts plus kernel rotation | Same intent: do not burn eviction slots on dirty or writeback folios |
| `cache_ext_list_node`, registry rwlock, all_nodes, `nr_nodes`, try_pin/unpin, freed/removed arbitration | **Removed** | Node lifetime becomes folio lifetime |
| Split v1/v2/v3 two-phase delete; B1 | **Removed** | There is no node to retire on delete |
| Migration binding transaction (`migrate.c:955–985`, `cache_ext_migration_*`) | **Replaced** by copying the state word in `folio_migrate_flags` | The migrated folio is re-linked by the normal putback path |
| F1 reference transfer, F2 lock batching | **Subsumed** | Victims are isolated in place under the `lru_lock` already held for scanning |
| Kernel ghost FIFO (G2/G3), BPF `LRU_HASH` ghosts (`a_s3fifo`, `a_arc`, temp dispatcher GHR map) | **Replaced** by shadow tags (§5.6) | Removes the largest S3FIFO cost item and its lock inside `xa_lock` |
| Dispatcher with freplace slots and `pointer ^ secret` handles | **Replaced** by kernel two-owner dispatch (§7). The controller logic (temp's TCP-style phases) is kept | Handles exist only because 6.6 global BPF functions cannot take kernel pointers |
| Legacy node backend | **Kept** behind an attach flag | For policies outside the list model |

## 4. Kernel data structures

### 4.1 Per lruvec

`struct lruvec` (`include/linux/mmzone.h`) gains:

```c
#define CE_NR_LISTS 16            /* id 0 = "not on a policy list" */
struct cache_ext_lruvec {
	struct list_head lists[CE_NR_LISTS];   /* hot end = head, cold end = tail */
	unsigned long    nr_pages[CE_NR_LISTS];
	u8               owner[CE_NR_LISTS];   /* slot 0/1, or CE_OWNER_NONE */
	u8               access_mode[CE_NR_LISTS];
	u8               epoch;                /* current epoch per owner, see 4.2 */
	bool             enabled;              /* written under lru_lock */
	atomic_long_t    evict_clock;          /* cache_ext eviction clock, for shadows */
	/* monitoring (5.7) */
};
```

- **Lists:** 16 lists × 16 B = 256 B per lruvec, plus counters. No per-zone split. Zone-restricted
  reclaim skips folios above `sc->reclaim_idx`, as `isolate_lru_folios` already does.
- **List ids:** owner slot 0 uses ids 1–7, slot 1 uses ids 8–14, and id 15 is the adoption
  inbox (§6.1). The assignment is configurable at init.
- **Accounting invariant:** managed folios have `PG_active` clear and are counted as
  `LRU_INACTIVE_FILE` in `lru_zone_size` through `update_lru_size`.
  - `get_scan_count`, budget mode, and `lruvec_lru_size` therefore stay consistent.
  - On detach, splicing a policy list into `lists[LRU_INACTIVE_FILE]` needs no size change.
  - The cost is that native `inactive_is_low(file)` sees all managed pages as inactive (open
    question Q1).

### 4.2 Per folio: the state word

The existing field becomes a union:

```c
union {
	struct cache_ext_list_node *cache_ext_node;  /* legacy backend; 8-byte aligned => bit0 = 0 */
	unsigned long cache_ext_state;               /* Option A; bit0 = 1 */
};
```

| Bits | Field | Writer |
|---|---|---|
| 0 | format tag = 1 | kernel |
| 1–4 | list id (0 = not on a policy list) | kernel, under `lru_lock` |
| 5–12 | epoch of the owner that last classified the folio | kernel |
| 13–15 | access counter (saturating) | kernel, lock-free cmpxchg, in COUNT mode |
| 16–31 | policy flags (e.g. S3FIFO `in_main`, ARC `in_t2`) | BPF, via ctx in classify/decide |
| 32–63 | policy value (stamp in STAMP mode; count for LFU; otherwise BPF-owned) | kernel (STAMP/WIDE_COUNT) or BPF |

The field is read lock-free on the access path, and written under `lru_lock` for list-id
changes. Every update is a whole-word cmpxchg, as `folio_inc_refs` does on `folio->flags`, so a
concurrent access bump never loses a list-id change.

- **Bit 0** lets a debug check tell a legacy node pointer from a state word if a memcg's backend
  ever changed with folios resident. Detach clears the words (§6.2), so in normal operation the
  two formats never meet.
- The field is cleared when the folio leaves the page cache (`__filemap_remove_folio_impl`,
  `filemap.c:221`, where today's evicted/delete hooks sit) and copied in
  `folio_migrate_flags`.

### 4.3 Per memcg

- the A-backend ops pointer, published as today;
- two owner slots, each holding an ops pointer plus an owner epoch;
- the routing state (§7.3), a small kernel struct the controller updates;
- monitoring counters (§5.7), exported in `memory.cache_ext_stat` (extending today's
  `cache_ext_reclaim_stat` file at `memcontrol.c:6924`).

### 4.4 How the kernel knows what metadata to maintain

The kernel does not interpret policy metadata in general. It maintains a field itself only when
the field must change on an event the policy is not called for. In Option A that event is the
page access, which is deliberately callback-free. Everything else the policy writes itself.

| Per-folio field | Who updates it, and when | How the kernel knows the method |
|---|---|---|
| list id, epoch | kernel, on link/move/splice | fixed semantics |
| access field (bits 13–15, or the 32-bit value in WIDE/STAMP modes) | kernel on every access (lock-free cmpxchg); the policy may also change it in `decide` | **declared per list at `init`** (the access mode) |
| policy flags (16 bits) and the 32-bit value when no kernel mode claims it | BPF only, through ctx in `classify`/`decide` | the kernel just stores the bits |
| shadow tags at eviction | kernel, at eviction | **declared per list** (`shadow_class`) plus the owner slot |
| per-list page counts, eviction clock | kernel, always | fixed |

The declaration is a descriptor that `init` fills in:

```c
struct ce_list_desc {
	u8 access;        /* CE_ACCESS_NONE | _COUNT | _WIDE_COUNT | _STAMP | _BPF */
	u8 count_cap;     /* COUNT: saturation value, 1..7 (1 = referenced bit, CLOCK/SIEVE) */
	u8 shadow_class;  /* 0..3, stored in the shadow entry on eviction */
};
struct ce_policy_desc {
	u32 nr_lists;                     /* ≤ 7 per owner */
	struct ce_list_desc lists[7];
	u32 stamp_shift;                  /* STAMP granularity: evict_clock >> stamp_shift */
};

/* S3FIFO */
d->nr_lists = 2;
d->lists[SMALL] = (struct ce_list_desc){ .access = CE_ACCESS_COUNT, .count_cap = 3, .shadow_class = 0 };
d->lists[MAIN]  = (struct ce_list_desc){ .access = CE_ACCESS_COUNT, .count_cap = 3, .shadow_class = 1 };
```

- **Validation and storage.** The kernel validates the descriptor at attach: modes known, caps in
  range, list ids within the owner's range. It copies the per-list access mode into a small table
  per memcg (kernel memory, not BPF).
- **Access path.** One table lookup by the folio's list id gives the method. No BPF program and no
  SRCU are needed: the table outlives every folio on those lists, and detach drains the lists
  before the table is freed.
- **Writes from `decide`** (e.g. S3FIFO main `count−−`) are applied as deltas inside the kernel's
  cmpxchg loop, so a concurrent access increment is not lost. Today's code has this race (an
  atomic add followed by a plain store at the cap).
- **BPF write rights.** BPF may write only its own fields and the access field. The ctx-access
  check rejects writes to list id and epoch, as `bpf_cache_ext_btf_struct_access` already
  restricts ctx access today.
- **Interpretation follows the list.** A folio's fields are read according to the mode of the
  list it is *currently* on, so MOVE between lists with different modes, or a transfer to another
  owner, carries an explicit reset (`init_flags_value`, or the epoch check making the new owner
  classify it). The kernel never needs to know what another policy's bits meant.

The mode menu covers the policies in this project:

| Need | Mode |
|---|---|
| no access tracking | FIFO: NONE |
| referenced bit | CLOCK/SIEVE: COUNT cap 1 |
| small saturating frequency | S3FIFO: COUNT cap 3 |
| frequency | LFU: WIDE_COUNT; aging is done lazily in `decide`, e.g. halving when seen |
| recency | LRU, ARC: STAMP |

A policy whose per-access logic is not one of these uses `CE_ACCESS_BPF`. It then pays today's
per-hit callback cost for its own lists only. Examples: a TinyLFU sketch updated on every hit, or
LRU-K / LIRS needing several timestamps (a `STAMP2` mode with two 16-bit stamps would be the
natural single addition).

## 5. Data path

### 5.1 Insert: classify, then link

1. `__filemap_add_folio` (`filemap.c:1003–1013`). The hook stays where `folio_added` is today:
   after `xas_unlock_irq`, folio locked, not yet on any LRU. For a managed mapping
   (`AS_CACHE_EXT`, the attached backend enabled), the kernel calls `classify(ctx)` inside the
   existing SRCU section.
   - `ctx` carries the folio (read-only), the refault info decoded from the old shadow
     (`*shadowp` is already known here: valid, distance, tags; §5.6), and the incoming owner
     chosen by routing (§7.3).
   - BPF returns a list id within that owner's range and initial policy flags/value. The kernel
     writes the state word. No lock is taken: the folio is private to this path.
2. `filemap_add_folio` → `folio_add_lru` (`swap.c:516`) → per-CPU `lru_add` batch →
   `lru_add_fn` (`swap.c:163`) → `lruvec_add_folio` (`mm_inline.h:318`). A new branch next to
   `lru_gen_add_folio`:

```c
if (cache_ext_add_folio(lruvec, folio, /*reclaiming=*/false))
	return;
```

`cache_ext_add_folio` handles the folio when:

- the lruvec's `enabled` flag is set,
- the folio is file-backed and evictable, and
- its state word has a list id whose owner epoch matches the current one.

It links the folio at the **hot end** (the cold end for `lruvec_add_folio_tail`, i.e. rotation),
clears `PG_active`, and updates `nr_pages[list]` and the zone size. One `lru_lock` acquisition
already covers up to 15 folios (the existing per-CPU batch).

Insert cost compared with today: no kzalloc, no registry or all_nodes locks, no ghost
lookup+lock, no list handle lookup.

### 5.2 Delete and isolation by others

`lruvec_del_folio` (`mm_inline.h:346`) gets the same branch, `cache_ext_del_folio`. It applies
when the folio's list id is non-zero and valid for this lruvec and the folio is not unevictable:
the hook unlinks the folio and decrements `nr_pages`. The list id stays in the state word as the
folio's **home list**.

Whether the folio is currently linked is decided the way native code decides it. A folio is on
an LRU whenever `lruvec_del_folio` is called for it, and an evictable folio with a valid home
list is always on that policy list, because `cache_ext_add_folio` skips unevictable folios.
While mlocked, a folio sits on the native unevictable list and keeps its home list for when it
returns.

This single hook covers every native isolator — migration, compaction, mlock, `madvise`,
`folio_isolate_lru` (`vmscan.c:2632`) — and the final release (`__page_cache_release`). Putback
goes through `lru_add_fn` and re-links the folio into its recorded list. There is no separate
delete transaction and nothing runs inside `xa_lock`.

### 5.3 Access

`folio_mark_accessed` (`swap.c:458`) gets a branch modelled on the `lru_gen_enabled()` branch at
`swap.c:475`:

```c
if (cache_ext_folio_managed(folio)) {       /* state word valid, list id != 0 */
	cache_ext_folio_accessed(folio);        /* per-list access mode, lock-free */
	return;                                 /* no native activation for managed folios */
}
```

The kernel applies the per-list access mode:

| Mode | Kernel action | Policies |
|---|---|---|
| `CE_ACCESS_NONE` | nothing (`PG_referenced` only) | FIFO |
| `CE_ACCESS_COUNT(n)` | saturating counter in bits 13–15 (n ≤ 7), or in the 32-bit value field (`WIDE`) | S3FIFO (n=3), LFU (`WIDE`) |
| `CE_ACCESS_STAMP` | value field = per-lruvec coarse clock | LRU, ARC (replaces the global atomic `access_seq` in `a_lru`/`a_arc`) |
| `CE_ACCESS_BPF` | call the optional BPF `accessed` hook under SRCU | anything that truly needs it |

- Only `CE_ACCESS_BPF` enters SRCU on the hit path. FIFO's hit-path cost today (90% SRCU) and
  S3FIFO's (~1,000 cycles per request on prxy_1) disappear.
- During a transition each folio follows the mode of its *current owner's* list, so accesses
  need no fan-out.
- Mapped pages referenced through page tables are seen by `shrink_folio_list`'s reference check.
  Its "activate" outcome, for a managed folio, becomes "bump the access field and put back at the
  hot end" (open question Q4).

### 5.4 Reclaim

`shrink_lruvec` (`vmscan.c:7037`) keeps its structure. The call
`cache_ext_isolate_and_reclaim(lruvec, cache_ext_target, sc, &active)` (`vmscan.c:7093`) is
replaced by:

```text
cache_ext_lruvec_reclaim(lruvec, target, sc):
  SRCU read section (as today, once per call)
  reclaim_begin(ctx)        BPF, optional: list order + per-list quotas for this call
                            (S3FIFO: small vs main; transition: old-first or p-weighted, 7.3)
  while reclaimed < target:
    spin_lock_irq(lru_lock)
    for up to CE_SCAN_BATCH (32) folios from the cold ends, in list order:
      skip if folio_zonenum > sc->reclaim_idx           (like isolate_lru_folios)
      verdict = decide(ctx{folio ro, state fields rw, list id})   BPF, non-sleepable
      EVICT     -> folio_try_get, folio_test_clear_lru, unlink, sizes, add to local list
      MOVE(l,e) -> relink to list l at end e (hot/cold), update list id
      KEEP      -> rotate to the hot end of the same list
      SKIP      -> leave in place, continue
      STOP      -> end this list
      (kernel writes back state fields the BPF modified)
    spin_unlock_irq(lru_lock)
    reclaim_folio_list(local list)  -> shrink_folio_list (unchanged)
    putback of failures via move_folios_to_lru -> lruvec_add_folio -> 5.1 branch
  SRCU unlock
```

- **Locking.** The decide callbacks run under an IRQ-disabled spinlock. Today's iterate callbacks
  already do the same under the registry rwlock (`write_lock_irqsave`, `cache_ext_ds.c:846`), so
  this is not a new class of constraint. `CE_SCAN_BATCH` bounds the hold time. Kfuncs callable
  from `decide` are limited to read-only folio tests (`folio_test_*`) and list sizes; nothing that
  takes `lru_lock` or sleeps.
- **What disappears:** no try_pin/unpin, no separate isolation lock, no node validation
  (`vmscan.c:6881–6897`), and no candidate array of untrusted pointers.
- **Budget.** Mode 1 deducts `cache_ext_reclaimed` from `nr[LRU_INACTIVE_FILE]` exactly as at
  `vmscan.c:7110–7111`.
- **Dirty and writeback.** `decide` sees `folio_test_dirty` / `folio_test_writeback`, as today's
  callbacks do (FIFO skip, S3FIFO `RETRY_LATER`/`DEFERRED`), and returns KEEP or SKIP. The
  kernel-side flusher wake-up at `vmscan.c:6954–6960` is kept. `folio_rotate_reclaimable` →
  `lru_move_tail_fn` → del + `add_tail` puts written-back folios at the cold end of their list,
  matching native behaviour.
- **Sampling policies** (LFU sample of 10, sampled LRU) get `decide_batch`. The kernel passes up
  to K cold-end folios' state fields in one ctx array, BPF picks victims by index, and the
  others are rotated. This replaces `__bpf_cache_ext_list_sample_extended` (LFU's largest unique
  cost) with an array scan under the lock already held.

### 5.5 Removal from the page cache

`__filemap_remove_folio_impl` (`filemap.c:221`) keeps the delete site:

- **Single-folio delete:** no BPF call; clear the state word. Shadow creation is native and
  happens in `__remove_mapping` (`vmscan.c:1499/1529`), extended as in §5.6.
- **Batch delete** (`delete_from_page_cache_batch`) is the same: no BPF, no node finish.

The `folios_evicted` hook becomes optional. It only fires (outside `xa_lock`, batched) for
policies that declare it, e.g. for statistics.

### 5.6 Ghost history in shadow entries (the C1 idea, built in)

`workingset_eviction` (`workingset.c:381`) gets a branch modelled on `lru_gen_eviction`
(`workingset.c:231`), which already packs its own token into the shadow. For a managed folio it
packs:

```text
shadow = pack_shadow(memcgid, pgdat, token, 0)
token  = (evict_clock_at_eviction << CE_TAG_BITS) | tags
tags   = owner slot (1 bit) | list class (2 bits, policy-defined per list at init)
```

- **Bit budget.** `EVICTION_SHIFT` = 1 (xa value) + 1 (workingset) + `NODES_SHIFT` (10 in this
  config) + `MEM_CGROUP_ID_SHIFT` (16) = 28, which leaves **36 bits** for the token. 3 tag bits
  leave a 33-bit clock, with `bucket_order` coarsening if needed, as native already does.
- **`evict_clock`** is a per-lruvec counter of policy evictions only. It does not count
  activations, unlike `nonresident_age`, so "distance < N" means "among the last N evictions",
  which is exactly a FIFO ghost of size N.
- **On refault**, `classify` receives `refault.valid`, `refault.distance`, and `refault.tags`:
  - S3FIFO's ghost test becomes `valid && distance < ghost_size`;
  - ARC's B1/B2 distinction comes from the list-class tag;
  - the switch controller's regret signal comes from the owner tag (§7.4).
- **Semantics differ from today's exact FIFO** (evaluate as a policy change):
  - the history window is also bounded by the shadow-node shrinker;
  - truncated pages leave no shadow — arguably more correct;
  - a shadow is consumed by refault, matching today's consume-once.
- **Gone:** the 4M-slot array (~138 MiB), the ghost spinlock, both record and consume, and the
  record inside `xa_lock`.

Native `workingset_refault` statistics (`WORKINGSET_REFAULT_FILE`) are kept for managed folios.
The native activation decision is skipped.

### 5.7 Monitoring signals (for policy selection)

All of these are counted where the kernel already has the data; none needs a per-event BPF call:

- refault-distance histogram (log2 buckets) per memcg, filled where §5.6 decodes the distance;
- refaults by owner tag and by list-class tag;
- evictions by owner and list; `nr_pages` per list;
- access-field distribution of evicted folios (e.g. the fraction evicted with count 0);
- per-owner reclaim counters (the `cache_ext_reclaim_stat` fields split by owner).

A controller (BPF or user space) reads them through `memory.cache_ext_stat` or a read-only kfunc.
The histogram is the standard input for miss-ratio-curve style policy selection: LRU-friendly
vs scan-resistant vs frequency-heavy behaviour.

## 6. Attach and detach

### 6.1 Attach

The existing `bpf_cache_ext_reg` (`cache_ext.c:159`) flow is kept, minus registry generation:

1. Refuse the attach if `lru_gen_enabled()`, or if the memcg has a legacy-backend attachment.
2. `init(memcg, cfg)` declares the lists (ids, owner slot, access mode, shadow list-class).
3. For each lruvec of the memcg, under `lru_lock`: initialise the lists, set `enabled`, advance
   the epoch.
4. Publish the ops (as today: `rcu_assign_pointer` under `cache_ext_sem`).
5. **Adoption of resident folios.** Managed folios already on native lists are moved into the
   **inbox** (id 15) by a bounded sweep: a workqueue item that processes the native file lists
   in batches of 32–256 under `lru_lock`, then drops it. Until a folio is adopted it stays on the
   native list, is reclaimed natively, and its access is native.
6. Inbox folios have a stale epoch. The first `decide` on such a folio sees `epoch mismatch` and
   the policy classifies it (sets list and flags) before deciding. The same mechanism serves
   switching.

### 6.2 Detach

The existing protocol (`bpf_struct_ops.c:933–942`) is kept:

1. `cache_ext_sem` write lock, `enabled = false` at the cgroup level.
2. Unpublish the ops and `synchronize_srcu`. No classify, decide, or begin runs after this point.
3. Replace `cache_ext_cgroup_detach_begin` / `registry_close` / `del_all` with a **drain**. For
   each lruvec, under `lru_lock` in batches:
   - clear `lruvec->ce.enabled` first, so new adds go native;
   - move policy-list folios to the head of `lists[LRU_INACTIVE_FILE]`;
   - clear their state words.

   Sizes need no change (the §4.1 invariant). Detach is rare, so O(n) in batches is acceptable
   and avoids epoch wrap-around ambiguity (Q3).
4. Folios in flight (isolated by reclaim or migration while the drain runs) see `enabled == false`
   at putback and go to native lists.

Compared with today: no `kfree_rcu` storm, no all_nodes walk, no preservation flags
(`CACHE_EXT_NODE_DETACH_PRESERVE`).

## 7. Policy switching on Option A

### 7.1 Kernel-native two-owner dispatch

The kernel holds **two owner slots** per memcg, each an ordinary A-backend struct_ops attachment:

- the *primary* — the running policy;
- the *candidate* — the incoming policy.

The kernel dispatches by list owner and routing state:

| Event | Steady state | Transition |
|---|---|---|
| classify | primary | routed (7.3): candidate, or p-weighted |
| access | kernel, mode of the folio's list | kernel, mode of the folio's *current* list — no fan-out |
| decide | owner of the scanned list | owner of the scanned list (exactly one) |
| reclaim_begin | primary | both are asked for their own lists; the kernel merges by routing (7.3) |
| shadow tag | primary's slot bit | evicting owner's slot bit |

What this fixes compared with the prototype:

- Each policy is a normal struct_ops program with typed pointers. There is no freplace,
  `slot_*1/2` stubs, `pointer ^ secret` handle, or `handle_to_*` kfunc (review §6.5 item 3).
- Ownership is by list, so a policy never writes another policy's folio state. The LFU→S3FIFO
  clobbering and the S3FIFO counter drift (review §6.5 item 2) cannot happen.
- Per-list sizes are kernel counters (`bpf_ce_list_size`), so S3FIFO's global
  `small_list_size`/`main_list_size` atomics are no longer needed.

### 7.2 Transfer: replaces `slot_pop` / `slot_push`

There are two primitives, both executed by the kernel under `lru_lock` with no folio pointer
leaving the lock:

```c
/* Move up to n folios from the cold end of `from` (old owner) to end `e` of `to`
 * (new owner), stamping the new owner's epoch and the given initial flags/value.
 * Callable from a syscall/timer BPF program or a kernel worker; batched per lruvec. */
long bpf_ce_move(struct mem_cgroup *memcg, u32 from, u32 to, u32 n, u32 end,
                 u64 init_flags_value);

/* O(1): splice all of `from` into `to` and change list ownership; the new owner
 * classifies lazily via the epoch check at decide time. */
long bpf_ce_splice(struct mem_cgroup *memcg, u32 from, u32 to, u32 end);
```

- **Gradual handoff** (the temp TCP-style controller): `bpf_ce_move` with n = 1024·p per tick
  replaces `trigger_pull`'s pop/push. The prototype's fixed initialisation, e.g. `s3fifo_push`
  setting freq=3 and in_main=1, becomes `init_flags_value`.
- **Instant switch:** `bpf_ce_splice`, or simply reassign list ownership.
- **Rollback** (temp `PHASE_TIMEOUT` with low progress): the same move in the opposite direction.
- **Safety by construction:** a folio is never unlinked without being relinked under the same
  lock hold. This closes the prototype's two hazards — no reference held across pop→push, and
  orphaning when push fails (review §6.5 item 1).
- **Repeated switches:** the slot roles alternate (candidate becomes primary), the retired owner's
  list ids are recycled, and the epoch advances. The prototype only supports slot1→slot2.

### 7.3 Routing

The routing state is a small kernel struct per memcg, written by the controller and read once
per classify or reclaim call:

```c
struct ce_route {
	u32 phase;        /* STEADY, TRANSITION, COMPLETE (temp's phases map onto these) */
	u32 p;            /* 0..10000: share routed to the candidate */
	u8  evict_order;  /* OLD_FIRST (current a_dispatcher) | P_WEIGHTED (temp) */
	u8  add_target;   /* CANDIDATE (current) | P_WEIGHTED */
};
```

Both prototype variants map onto it:

- **`a_dispatcher`:** `add_target = CANDIDATE`, `evict_order = OLD_FIRST`, and drain by
  `bpf_ce_move` until the old lists are empty, then `phase = COMPLETE`.
- **`temp/`:** `P_WEIGHTED` for both, with p driven by the controller and migration
  `n = 1024·p`.

### 7.4 Controller and transition signal

temp's state machine (slow start, CA, fast recovery, timeout with rollback) is kept as the
controller. It runs as a timer or syscall BPF program, or in user space via the loader/dispatcher
daemons that already exist (`a_dispatcher.c`, `a_user_loader.c`). Only its *input* changes:

- **Today:** GHR is the share of `folio_added` events that hit a dispatcher `LRU_HASH`
  (1M entries) of folios evicted during the transition by either policy, sampled under a
  `bpf_spin_lock`.
- **Option A:** owner-tagged refault counters from §5.6/5.7. For example, *regret of the
  candidate* = refaults with owner tag = candidate and distance < W, divided by evictions by the
  candidate in the same window. Old-policy regret is counted the same way. This is a more
  specific signal: today's GHR cannot tell whose eviction caused the refault. It costs no hash
  table and no per-event BPF.

### 7.5 Transition cost compared with today

| | Today, during a transition | Option A, during a transition |
|---|---|---|
| per hit | SRCU + 2 BPF calls (both slots) + handle kfuncs + node lookup | one cmpxchg on the state word |
| per insert | node alloc + registry locks + BPF (+ old slot add failing with `-EEXIST` in temp) | 1 classify (routed owner) |
| per eviction | BPF to both slots on evicted + registry/all_nodes/ghost work | none beyond native |
| per transferred folio | pop (registry write) + push (registry read+write) + metadata rewrite, unpinned | relink under an `lru_lock` already held for the batch |

## 8. Porting the existing policies

### FIFO

- `init`: one list `L1`, `ACCESS_NONE`.
- `classify` → `L1`.
- `decide`: `!uptodate || writeback` → KEEP, otherwise EVICT.

This is the same as `bpf_fifo_evict_cb`; the deferred-to-tail behaviour becomes KEEP.

### S3FIFO

Today: `cache_ext_s3fifo.bpf.c` / `a_s3fifo_policy.bpf.c`.

- **init:** `SMALL` (COUNT, cap 3, shadow class 0) and `MAIN` (COUNT, cap 3, class 1).
  `ghost_size` is a policy constant, e.g. the main size or the cache size.
- **classify:** if `refault.valid && refault.distance < ghost_size`, go to MAIN; otherwise SMALL.
  The access counter is 0.
- **reclaim_begin:** use the existing condition
  `small ≥ cache/15 || main ≤ 2·small` (with sizes from `bpf_ce_list_size`). If it holds, order
  `[SMALL, MAIN]`, else `[MAIN, SMALL]`.
- **decide(SMALL):**
  - `!uptodate || writeback` → KEEP
  - `count + dirty_penalty > 1` → `MOVE(MAIN, hot)`, setting `in_main`
  - otherwise → EVICT
- **decide(MAIN):**
  - `!uptodate || writeback` → KEEP
  - `count > 0` → count−−, KEEP (reinsert at the hot end)
  - otherwise → EVICT

This is the canonical S3FIFO main-queue reinsertion, done in one pass under one lock. It
replaces today's four `iterate_extended` passes with thresholds 0..3
(`MAIN_ITER_FN(0..3)`). Compare hit ratios when validating.

### LFU

Today: `cache_ext_lfu.bpf.c`, `a_lfu_policy.bpf.c`.

- **init:** one list, `ACCESS_COUNT WIDE` (count kept in the 32-bit value).
- **classify:** count = 1.
- **decide_batch(K = 10):** choose the minimum `count + dirty_penalty` among K cold-end folios,
  EVICT it, and rotate the others. This replaces `bpf_cache_ext_list_sample` and its
  pin/unpin/putback.

### LRU and ARC

Today: `a_lru_policy.bpf.c`, `a_arc_policy.bpf.c`.

- **LRU:** `ACCESS_STAMP`, `decide_batch` picks the minimum stamp. CLOCK (decide: if stamp is
  newer than the last scan, KEEP; else EVICT) is a cheaper alternative. That is a semantic
  choice to evaluate.
- **ARC:** T1/T2 lists with shadow classes 0/1. B1/B2 hits come from `refault.tags`, and the
  adaptation target p is a BPF global. The two `BPF_MAP_TYPE_HASH` ghost maps go away.

Policies staying on the legacy backend in v1: LHD, BPF-MGLRU, get_scan, sampling variants that
need BPF maps keyed per folio.

## 9. Expected effect (targets to verify, not predictions)

Mapped onto the measured per-eviction increments (review §1.3; perf from older kernels):

| Today's cost bucket | FIFO | S3FIFO | LFU | Option A element that removes it |
|---|---:|---:|---:|---|
| ghost | — | 1,175 | — | shadow tags (5.6) |
| node lifecycle | 592 | 459 | 1,406 | state word, no node (4.2) |
| registry/list | 277 | 199 | 776 | lists under `lru_lock` (4.1) |
| SRCU | 200 | 159 | 183 | hit path without SRCU; one section per reclaim/classify |
| RCU (kfree_rcu, reads) | 36 | 326 | 39 | no node frees |
| ready-node lookup, pins | 28 | 128 | 228 | state word, in-place isolation |
| LFU sampling | — | — | large part of "other" | `decide_batch` |
| **Sum of the removable buckets** | **~1,130 of 1,662** | **~2,450 of 2,751** | **~2,630 of 3,911** | |

New costs:

- a BPF `decide` per scanned folio (the BPF guard and body costs remain, at roughly 80–260 cycles
  per eviction today);
- a classify call per insert;
- a cmpxchg per access;
- the adoption sweep at attach.

Memory: today's ~96 B slab per managed page plus ~138 MiB ghost become 0 per page and
~0.5 KiB per lruvec.

Multi-worker: the shared write points (registry rwlock, all_nodes lock, ghost lock, global BPF
counters) disappear. What remains is `lru_lock`, which native reclaim already uses.

## 10. Milestones

Every milestone is an independent kernel patch with its own release suffix, archived identity,
and runner, following the project's A/B rules: same boot when possible, reverse ordering,
smoke ≠ performance, and no overwriting of records.

| | Scope | Pass criteria |
|---|---|---|
| **M0** | Review this design; settle Q1–Q6 | written decisions |
| **M1** | Kernel skeleton without BPF: lruvec lists, state word, add/del/access branches, reclaim with a built-in kernel FIFO decide, shadow tags, attach/adoption/detach drain, migration copy | Torture: truncate, `fadvise DONTNEED`, migration/compaction, mlock/munlock, memcg rmdir with resident pages, writeback rotation, concurrent attach/detach under reclaim. Debug-VM, lockdep, KASAN builds. Overhead vs native baseline on src2_1 should be ≈0 |
| **M2** | BPF ops (`init`/`classify`/`reclaim_begin`/`decide`) + FIFO port | src2_1 and stg_1, w1c1 and w2c2: CPU per reclaimed page vs current FIFO (expected well below today's +0.30–0.56 µs) |
| **M3** | S3FIFO port with shadow ghost | Hit and refault ratio vs current S3FIFO on usr_0/web_0/proj_3 (semantic change); cost on src2_1 |
| **M4** | Two-owner dispatch, `bpf_ce_move`/`splice`, routing, owner-tagged signals, port of temp's controller | FIFO↔S3FIFO switch both ways; rollback; repeated switches; no orphaned or double-owned folios (debug counters: Σ `nr_pages[list]` vs walked lists) |
| **M5** | LFU/LRU/ARC ports; evaluation on traces chosen by offline miss-ratio simulation, with filled backing (real miss cost) | policy-selection value is visible, not just cost |

M1 is the go/no-go point. If the mm integration cannot be made robust within reasonable effort,
fall back to Option B (page_ext nodes) plus C1–C3 from the review.

## 11. Open questions and risks

- **Q1 Accounting.** Counting all managed folios as inactive file keeps `get_scan_count` and
  budget mode consistent. It changes `inactive_is_low(file)` for unmanaged file pages in the same
  memcg. Alternative: map some lists to the active bucket (as MGLRU maps young generations), at
  the price of a size move on MOVE between classes.
- **Q2 Work under `lru_lock` with IRQs off.** `CE_SCAN_BATCH` and the decide program size bound
  the hold time. Measure p99 hold time in M2. A peek/decide/apply variant with revalidation is the
  fallback if hold times are too long.
- **Q3 Epoch width.** 8 bits wraps after 256 switches. This is safe because detach clears state
  words and the epoch is only compared for folios on lists of the current backend. A long-lived
  inbox folio could still alias after 256 switches without being touched. Widen to 12 bits or
  sweep the inbox at each epoch advance.
- **Q4 Mapped-page references.** `shrink_folio_list`'s activate outcome must become "access bump
  + hot-end putback" for managed folios. `PG_active` must never be left set on a managed folio
  (accounting invariant).
- **Q5 Large folios and THP split.** ext4 in this tree does not create large page-cache folios
  (no `mapping_set_large_folios` in `fs/ext4`). The design must still handle
  `lru_add_page_tail` (`huge_memory.c:2381`), which links tails next to the head directly: copy
  the state word and account per list.
- **Q6 Shadow-ghost semantics.** History is bounded by the shadow shrinker. `evict_clock` is
  per lruvec, i.e. per NUMA node; S3FIFO's ghost today is per memcg. Validate in M3.
- **Generality.** Option A deliberately narrows what an A-backend policy can express (lists + one
  u64 + verdicts). The legacy backend remains for the rest, but cross-backend switching is out of
  scope for v1. *Update 2026-11-25:* five generic mechanisms (E1 scan mode/hand, E2 per-class
  eviction clocks, E3 state tiers including 16 B inline, E4 deferred move on access, E5 insertion
  end and declared list count) plus a kfunc-compatible adapter would bring LHD, BPF-MGLRU,
  GET-SCAN, sampling, ARC, 2Q, CLOCK-Pro and SIEVE onto this structure without per-policy kernel
  changes. That proposal is to add them to M0. See
  [`followup_20261125.md`](../results/analysis/architecture_overhead_review_20261124/followup_20261125.md) §3.
- **Size.** It touches `mm_inline.h`, `swap.c`, `vmscan.c`, `workingset.c`, `filemap.c`,
  `migrate.c`, `huge_memory.c`, `memcontrol.c`, `bpf_struct_ops.c`, and the cache_ext files.
  MGLRU is the precedent that these hook points can carry an alternative policy. It is still the
  largest change in the project and needs M1's torture suite before any performance claim.

## Appendix A. Worked folio lifecycles

Notation:

- `{L=…, c=…, v=…, f=…}` is the folio state word: home list, 3-bit access counter, 32-bit value,
  policy flags. Omitted fields are 0.
- **K** means the kernel acts with no BPF call; **B** means a BPF callback runs.
- Lists have a hot end (insert) and a cold end (scan).

Facts about this tree the examples rely on:

- `filemap_read` calls `folio_mark_accessed` for the folio it reads (`filemap.c:2873–2875`),
  including the read that caused the miss. Readahead pages that are never read get no access.
- Dirty file folios found by cgroup reclaim are kept with `PG_reclaim` set
  (`vmscan.c:~2131`). When writeback ends, `folio_end_writeback` rotates them for prompt reclaim
  (`filemap.c:1697–1699`).

### A.1 FIFO: a page read once

| # | Event (kernel path) | Who | State / where |
|---|---|---|---|
| 1 | read miss → `__filemap_add_folio` | B `classify` → list FIFO | `{L=FIFO}`, not linked yet |
| 2 | `folio_add_lru` → per-CPU batch → `lru_add_fn` → `cache_ext_add_folio` | K, one `lru_lock` for ≤15 folios | hot end of FIFO |
| 3 | the read itself → `folio_mark_accessed` | K: mode NONE, nothing to do | unchanged |
| 4 | later inserts push it toward the cold end | — | — |
| 5 | reclaim → `decide`: uptodate, not under writeback | B → EVICT | — |
| 6 | isolate in place, then `shrink_folio_list` → `__remove_mapping` | K: shadow `{clock=c₀, owner=0, class=0}`, `evict_clock++`, state cleared | freed |

Per page this is 2 BPF calls and the `lru_lock` already shared with native work. There is no
node allocation or free, no registry or all_nodes lock, and no pin.

### A.2 FIFO: a dirty page

| # | Event | Who | State / where |
|---|---|---|---|
| 1 | `write()` to a new offset → `write_begin` adds the folio | B `classify` | `{L=FIFO}`, hot end, dirty |
| 2 | reaches the cold end; `decide`: not under writeback | B → EVICT | isolated |
| 3 | `shrink_folio_list`: dirty file page in cgroup reclaim | K: `PG_reclaim` set, kept; the existing flusher wake-up fires if every isolated page was dirty | putback |
| 4 | putback → `cache_ext_add_folio` | K: clears `PG_active` (invariant §4.1), relinks to its home list | hot end of FIFO |
| 5 | flusher writes it; `folio_end_writeback` sees `PG_reclaim` → `lru_move_tail_fn` | K: del + `add_tail` | **cold end** of FIFO |
| 6 | next reclaim: `decide` → EVICT; now clean | B, K | freed, shadow written |

Variant: `decide` returns KEEP for dirty pages to save the wasted isolation in step 2. Today's
FIFO only skips pages under writeback.

### A.3 S3FIFO: a one-hit wonder

Lists: SMALL (id 1) and MAIN (id 2), both COUNT with cap 3. `ghost_size` = 100,000 pages.

| # | Event | Who | State / where |
|---|---|---|---|
| 1 | read miss; no shadow in the slot | B `classify`: `refault.valid = 0` → SMALL | `{L=SMALL, c=0}` |
| 2 | the read → `folio_mark_accessed` | K: COUNT, cmpxchg | `c=1` |
| 3 | reclaim → `reclaim_begin`: `small ≥ cache/15` → order `[SMALL, MAIN]` | B (once per reclaim call) | — |
| 4 | `decide(SMALL)`: `c + dirty_penalty = 1`, not > 1 | B → EVICT | — |
| 5 | eviction at `evict_clock = 50,000` | K: shadow `{clock=50,000, owner=0, class=SMALL}` | freed |

MAIN is never touched and there is no ghost hash or lock. A readahead page that was never read
reaches step 4 with `c=0` and is evicted the same way.

### A.4 S3FIFO: a hot page promoted to MAIN

| # | Event | Who | State / where |
|---|---|---|---|
| 1 | read miss → SMALL; the read | B `classify`; K access | `{L=SMALL, c=1}` |
| 2 | two more reads while in SMALL | K, K | `c=2`, then `c=3` (cap) |
| 3 | `decide(SMALL)`: 3 > 1 | B → MOVE(MAIN, hot), sets `f=in_main` | `{L=MAIN, c=3, f=in_main}`, hot end of MAIN |
| 4 | more reads | K (already at cap) | `c=3` |
| 5 | MAIN scanned three times with no access in between | B `decide(MAIN)`: `c>0` → `c−−` (applied as a delta), KEEP | `c=2, 1, 0`, back to the hot end each time |
| 6 | read during that period | K | `c` goes back up by 1 — a concurrent hit is not lost (§4.4) |
| 7 | `decide(MAIN)` with `c=0` | B → EVICT | shadow `{owner=0, class=MAIN}` |

Today's code reaches the same outcome with up to four `iterate_extended` passes, thresholds 0–3,
each a registry write-lock transaction.

### A.5 S3FIFO: refault inside the ghost window

| # | Event | Who | State / where |
|---|---|---|---|
| 1 | page from A.3 evicted at clock 50,000 | K | shadow in its xarray slot |
| 2 | 20,000 evictions later the page is read again (clock 70,000) | K: `__filemap_add_folio` replaces the shadow and returns it in `*shadowp` | — |
| 3 | `classify` receives `refault = {valid, distance=20,000, owner=0, class=SMALL}`; 20,000 < `ghost_size` | B → MAIN | `{L=MAIN, c=0}` |
| 4 | the read | K | `c=1` |
| 5 | monitoring | K: refault histogram bucket [16K, 32K) += 1; refaults(owner 0, class SMALL) += 1 | — |

If the distance were 150,000, it is a ghost miss → SMALL. If the shadow had been reclaimed by the
shadow shrinker, `refault.valid = 0` → SMALL (semantic difference Q6).

Today the same decision costs a ghost consume (hash + spinlock) at insert and a ghost record
(hash + spinlock, inside `xa_lock`) at eviction.

### A.6 LFU with `decide_batch`

One list, mode WIDE_COUNT (count kept in `v`); dirty penalty 10, as in `cache_ext_lfu.bpf.c`.

| # | Event | Who | State / where |
|---|---|---|---|
| 1 | read miss | B `classify` | `{L=LFU, v=1}` |
| 2 | each later read | K | `v++` |
| 3 | reclaim → `decide_batch` sees 10 cold-end folios with `v = [12, 1, 4, 1*, 30, 2, 7, 1, 9, 3]` (* = dirty, score 11) | B: lowest score is the clean `v=1` nearest the cold end → EVICT; the other 9 → KEEP (rotate to hot end); optional aging halves `v` of rotated folios | — |
| 4 | eviction | K | shadow `{owner=0, class=0}` |

This replaces `bpf_cache_ext_list_sample`: a registry write lock, 10 try_pin/unpin pairs and a
putback, which is LFU's largest unique cost today.

### A.7 Switching FIFO → S3FIFO (gradual, as in `a_dispatcher`)

- FIFO is owner slot 0, list 1.
- S3FIFO is loaded as candidate slot 1, with SMALL = 8 and MAIN = 9.
- Routing: `{phase=TRANSITION, add_target=CANDIDATE, evict_order=OLD_FIRST}`.
- X and Z are resident FIFO pages; Y is new.

| # | Event | Who | Effect |
|---|---|---|---|
| 1 | X is read | K: list 1 mode NONE | nothing — X still follows FIFO rules |
| 2 | Y read miss | B: S3FIFO `classify` (routed to the candidate) | `Y {L=8, c=0, E=S3FIFO}`; the read gives `c=1` (list 8 mode) |
| 3 | reclaim | K scans list 1 first; B: FIFO `decide` | X evicted; shadow owner=0 |
| 4 | controller tick: `bpf_ce_move(from=1, to=9, n=1024·p, end=cold, init={c=3, in_main})` | K, one `lru_lock` hold per batch | Z relinked into MAIN with the S3FIFO epoch, as `s3fifo_push` does today, but never unlinked without a relink |
| 5 | X refaults | K: owner tag 0 → old-policy regret += 1 | X is classified by S3FIFO (the candidate) |
| 6 | a page evicted by S3FIFO refaults | K: owner tag 1 → candidate regret += 1 | the controller compares the two regrets, then raises p, holds, or rolls back (`bpf_ce_move` 9 → 1) |
| 7 | list 1 empty | controller: `phase = COMPLETE` | slot 1 becomes primary; ids 1–7 are free for the next candidate |

**Instant variant:** `bpf_ce_splice(1 → 8)` at step 1. Spliced folios carry FIFO's epoch, so the
first `decide(SMALL)` on each sees an epoch mismatch and S3FIFO initialises it (e.g. `c=0`),
then decides.

At no step does a policy write another policy's folio, and no folio pointer leaves the kernel.

### A.8 Events the policy never sees

| Event | Kernel action | State |
|---|---|---|
| compaction or NUMA migration | `folio_isolate_lru` → del hook unlinks; `folio_migrate_flags` copies the state word; putback → add hook relinks into the home list (hot end) | preserved; the list position is reset to the hot end (MGLRU behaves similarly) |
| truncate / unlink | del hook unlinks; state cleared at page-cache removal; truncation writes no shadow | no ghost entry (today's S3FIFO records one) |
| mlock → munlock | isolated, then `lru_add_fn` puts it on the native unevictable list (the add hook skips unevictable folios); on munlock, putback relinks it into its home list | home list kept throughout |
| `fadvise(DONTNEED)` / `deactivate_file_folio` | `lru_deactivate_file_fn`: del + add_tail → cold end of its home list | unchanged |
| policy detach | drain: moved to the native inactive list, state cleared (§6.2) | native from then on |

## Appendix B. Interface and the FIFO / S3FIFO programs

### B.1 Proposed kernel interface (`include/linux/cache_ext_lru.h`)

```c
#define CE_MAX_LISTS   7        /* per owner slot */
#define CE_LIST_INBOX  0xff     /* pages adopted at attach, not yet classified */
enum { CE_HOT, CE_COLD };

enum ce_access_mode {
	CE_ACCESS_NONE,         /* PG_referenced only */
	CE_ACCESS_COUNT,        /* 3-bit saturating counter, cap = count_cap */
	CE_ACCESS_WIDE_COUNT,   /* 32-bit counter kept in value */
	CE_ACCESS_STAMP,        /* value = evict_clock >> stamp_shift */
	CE_ACCESS_BPF,          /* ops->accessed is called (with SRCU) */
};

struct ce_list_desc   { u8 access; u8 count_cap; u8 shadow_class; };
struct ce_policy_desc { u32 nr_lists; struct ce_list_desc lists[CE_MAX_LISTS]; u32 stamp_shift; };

/* Page-flag snapshot taken once by the kernel; policies need no folio dereference. */
#define CE_PF_UPTODATE    (1U << 0)
#define CE_PF_DIRTY       (1U << 1)
#define CE_PF_WRITEBACK   (1U << 2)
#define CE_PF_REFERENCED  (1U << 3)
#define CE_PF_ACTIVE      (1U << 4)   /* adopted page that was on the native active list */

struct ce_refault {
	u8  valid;        /* a shadow entry was found in the slot */
	u8  same_owner;   /* evicted by the current owner slot */
	u8  list_class;   /* shadow_class of the list it was evicted from */
	u64 distance;     /* evictions in this lruvec since then */
};

struct ce_classify_ctx {          /* process context, folio locked, not on any LRU, no locks */
	struct folio *folio;          /* in, read-only */
	struct ce_refault refault;    /* in */
	u32 page_flags;               /* in */
	u32 list;                     /* out: local list id */
	u8  counter;                  /* out: initial access counter */
	u16 flags;                    /* out: policy flags */
	u32 value;                    /* out: initial value */
};

struct ce_reclaim_ctx {           /* once per reclaim call, SRCU held, no lru_lock */
	u64 nr_to_reclaim;            /* in */
	u64 cache_pages;              /* in: memcg memory.max in pages */
	u64 list_pages[CE_MAX_LISTS]; /* in: this owner's list sizes */
	u64 inbox_pages;              /* in */
	u32 order[CE_MAX_LISTS + 1];  /* out: scan order, may include CE_LIST_INBOX */
	u32 nr_order;                 /* out: 0 = default (inbox, then lists 0..n-1) */
};

struct ce_decide_ctx {            /* under lru_lock, IRQs off, non-sleepable */
	struct folio *folio;          /* in, read-only (for mapping/index-aware policies) */
	u32 list;                     /* in: local list id or CE_LIST_INBOX */
	u32 page_flags;               /* in */
	u8  stale;                    /* in: last classified by another owner or epoch */
	u8  counter;                  /* in/out: written back as a delta (no lost hits) */
	u16 flags;                    /* in/out */
	u32 value;                    /* in/out: delta in WIDE_COUNT/STAMP lists, set otherwise */
	u32 dest_list, dest_end;      /* out, for CE_MOVE */
};

enum ce_verdict {
	CE_EVICT,  /* isolate and reclaim */
	CE_MOVE,   /* relink to dest_list at dest_end */
	CE_KEEP,   /* rotate to the hot end of the same list */
	CE_SKIP,   /* leave at the cold end; not re-examined in this reclaim call */
	CE_STOP,   /* stop scanning this list for this call */
};

struct cache_ext_lru_ops {
	s32  (*init)(struct mem_cgroup *memcg, struct ce_policy_desc *desc); /* sleepable, required */
	void (*classify)(struct ce_classify_ctx *ctx);                       /* required */
	void (*reclaim_begin)(struct ce_reclaim_ctx *ctx);                   /* optional */
	u32  (*decide)(struct ce_decide_ctx *ctx);                           /* required */
	u32  (*decide_batch)(struct ce_batch_ctx *ctx);                      /* optional (sampling) */
	void (*accessed)(struct ce_access_ctx *ctx);                         /* only for CE_ACCESS_BPF */
	void (*release)(struct mem_cgroup *memcg);                           /* optional, after drain */
	char name[16];
};
```

- **Slot-agnostic list ids.** List ids are *local*, 0..`nr_lists`−1. The kernel maps them to
  global ids by owner slot, so the same object runs as primary or as switch candidate.
- **Watchlist.** `classify` is only called for mappings marked `AS_CACHE_EXT`; the policy no
  longer filters.
- **No callbacks for access or eviction.** There is no `folio_accessed` callback unless a list
  declares `CE_ACCESS_BPF`, and there is no `folios_evicted` callback at all.

### B.2 FIFO

```c
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include "cache_ext_lib.bpf.h"

char _license[] SEC("license") = "GPL";

enum { FIFO_LIST = 0, FIFO_NR_LISTS };

s32 BPF_STRUCT_OPS_SLEEPABLE(fifo_init, struct mem_cgroup *memcg, struct ce_policy_desc *d)
{
	d->nr_lists = FIFO_NR_LISTS;
	d->lists[FIFO_LIST].access = CE_ACCESS_NONE;   /* hits cost nothing */
	d->lists[FIFO_LIST].shadow_class = 0;
	return 0;
}

void BPF_STRUCT_OPS(fifo_classify, struct ce_classify_ctx *ctx)
{
	ctx->list = FIFO_LIST;                         /* every new page: hot end */
}

u32 BPF_STRUCT_OPS(fifo_decide, struct ce_decide_ctx *ctx)
{
	/* Also covers inbox pages adopted at attach: they are the oldest. */
	if (!(ctx->page_flags & CE_PF_UPTODATE) || (ctx->page_flags & CE_PF_WRITEBACK))
		return CE_SKIP;                            /* today: CONTINUE + continue_mode SKIP */
	return CE_EVICT;
}

SEC(".struct_ops.link")
struct cache_ext_lru_ops fifo_ops = {
	.init     = (void *)fifo_init,
	.classify = (void *)fifo_classify,
	.decide   = (void *)fifo_decide,
	.name     = "fifo",
};
```

### B.3 S3FIFO

```c
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include "cache_ext_lib.bpf.h"

char _license[] SEC("license") = "GPL";

enum { SMALL = 0, MAIN = 1, S3_NR_LISTS };

#define S3_IN_MAIN      (1U << 0)  /* diagnostic; the list id already says it */
#define S3_DIRTY_GRACE  (1U << 1)  /* today's dirty penalty: one extra lap in MAIN */

const volatile u64 ghost_pages = 4000000;   /* set by the loader; today's ghost capacity */

s32 BPF_STRUCT_OPS_SLEEPABLE(s3fifo_init, struct mem_cgroup *memcg, struct ce_policy_desc *d)
{
	d->nr_lists = S3_NR_LISTS;
	d->lists[SMALL] = (struct ce_list_desc){ .access = CE_ACCESS_COUNT, .count_cap = 3, .shadow_class = 0 };
	d->lists[MAIN]  = (struct ce_list_desc){ .access = CE_ACCESS_COUNT, .count_cap = 3, .shadow_class = 1 };
	return 0;
}

/* Replaces s3fifo_folio_added: the kernel filters the watchlist and decodes the shadow. */
void BPF_STRUCT_OPS(s3fifo_classify, struct ce_classify_ctx *ctx)
{
	if (ctx->refault.valid && ctx->refault.distance < ghost_pages) {
		ctx->list  = MAIN;          /* ghost hit */
		ctx->flags = S3_IN_MAIN;
	} else {
		ctx->list  = SMALL;
	}
	ctx->counter = 0;
}

/* Replaces the queue choice at the top of s3fifo_evict_folios. */
void BPF_STRUCT_OPS(s3fifo_reclaim_begin, struct ce_reclaim_ctx *ctx)
{
	u64 small = ctx->list_pages[SMALL], main = ctx->list_pages[MAIN];
	bool small_first = small >= ctx->cache_pages / 15 || main <= 2 * small;

	ctx->order[0] = CE_LIST_INBOX;
	ctx->order[1] = small_first ? SMALL : MAIN;
	ctx->order[2] = small_first ? MAIN : SMALL;
	ctx->nr_order = 3;
}

static __always_inline u32 decide_small(struct ce_decide_ctx *ctx)
{
	u32 pf = ctx->page_flags;

	if (!(pf & CE_PF_UPTODATE) || (pf & CE_PF_WRITEBACK))
		return CE_KEEP;                               /* today: RETRY_LATER -> tail */
	if (ctx->counter + ((pf & CE_PF_DIRTY) ? 1 : 0) > 1) {
		ctx->flags |= S3_IN_MAIN;                     /* hit again while in SMALL */
		ctx->dest_list = MAIN;
		ctx->dest_end  = CE_HOT;
		return CE_MOVE;                               /* counter kept, as today */
	}
	return CE_EVICT;
}

static __always_inline u32 decide_main(struct ce_decide_ctx *ctx)
{
	u32 pf = ctx->page_flags;

	if (!(pf & CE_PF_UPTODATE) || (pf & CE_PF_WRITEBACK))
		return CE_KEEP;
	if (ctx->counter > 0) {
		ctx->counter--;                               /* one lap per hit */
		return CE_KEEP;
	}
	if ((pf & CE_PF_DIRTY) && !(ctx->flags & S3_DIRTY_GRACE)) {
		ctx->flags |= S3_DIRTY_GRACE;
		return CE_KEEP;
	}
	return CE_EVICT;
}

u32 BPF_STRUCT_OPS(s3fifo_decide, struct ce_decide_ctx *ctx)
{
	if (ctx->stale) {
		/* Adopted at attach (inbox) or handed over at a switch without init
		 * values: seed the counter from the native hints, once. */
		u32 pf = ctx->page_flags;
		ctx->counter = (pf & CE_PF_ACTIVE) ? 2 : (pf & CE_PF_REFERENCED) ? 1 : 0;
		ctx->flags   = ctx->list == MAIN ? S3_IN_MAIN : 0;
	}
	return ctx->list == MAIN ? decide_main(ctx) : decide_small(ctx);  /* inbox -> SMALL rules */
}

SEC(".struct_ops.link")
struct cache_ext_lru_ops s3fifo_ops = {
	.init          = (void *)s3fifo_init,
	.classify      = (void *)s3fifo_classify,
	.reclaim_begin = (void *)s3fifo_reclaim_begin,
	.decide        = (void *)s3fifo_decide,
	.name          = "s3fifo",
};
```

### B.4 Mapping from today's callbacks

| Today | FIFO today | S3FIFO today | Option A |
|---|---|---|---|
| `init` | create one registry list | generation, kernel ghost init (4M slots), two registry lists, `memory.max` | fill `ce_policy_desc` |
| `folio_added` | watchlist hash + `list_add_tail` (read lock, then write lock) | watchlist hash, `folio_to_node`, ghost consume (hash + spinlock), `admit_tail` (write lock), global size atomics, diag counters | `classify`: pick a list from `refault`; the kernel links it in the `lru_add` batch |
| `folio_accessed` | — (but SRCU is still entered) | ready-node lookup + atomic add, cap 3 | **no program:** `CE_ACCESS_COUNT`, cap 3 |
| `evict_folios` | `iterate_extended` + per-node callback under the registry write lock, then pin + separate LRU isolation | choose a queue, then 1 iterate (small) or up to 4 (main, thresholds 0–3), plus size bookkeeping | `reclaim_begin` (S3FIFO only) + `decide` per page under `lru_lock`, isolated in place |
| `folios_evicted` | empty (SRCU still entered, inside `xa_lock`) | ready check, ghost record (inside `xa_lock`), size atomics | **none:** `shadow_class` declared |
| BPF lines | 130 | 517 (534 for the slot version) | ~40 / ~100 |

Behavioural differences to validate in M3:

- **Promotion.** A promoted page keeps its counter, as today. MAIN reinsertion is one lap per
  hit instead of today's 4-pass threshold escalation.
- **Dirty penalty.** It becomes one grace lap.
- **Queue fallback.** The second list is scanned when the first runs dry; today one queue is
  chosen per call.
- **Ghost.** It is distance-based (Q6).

**Loader changes.**

- `bpf_map__attach_cache_ext_ops(skel->maps.s3fifo_ops, cgroup_fd)` stays; the struct_ops type
  selects the backend.
- `ghost_pages` replaces `ghost_capacity`.
- The `dir_watcher` fexit program calls `bpf_cache_ext_mark_mapping(file)` instead of inserting
  the inode number into `inode_watchlist`.

### B.5 How `decide_small` / `decide_main` relate to `evict_small` / `evict_main_iter`

Today's `evict_small` and `evict_main_iter` do two jobs:

1. **Driver:** call `iterate_extended` with options saying where CONTINUE, EVICT, and RETRY
   nodes go, run up to four passes, and update the global size counters.
2. **Per-page rule:** the callbacks `bpf_s3fifo_score_small_fn` and
   `bpf_s3fifo_score_main_iter_fn_0..3`.

Option A moves job 1 into the kernel (scan loop, locking, batches, list sizes) and into
`reclaim_begin` (queue choice). `decide_small` / `decide_main` are the revised **per-page rules**,
with each destination from today's `iterate_opts` folded into the verdict.

| Today (`cache_ext_s3fifo.bpf.c`) | Option A |
|---|---|
| `s3fifo_evict_folios`: `small ≥ cache/15 ‖ main ≤ 2·small` → `evict_small` else `evict_main_iter` | `reclaim_begin` returns the same choice as a list order (the other list is scanned if the first runs dry) |
| `evict_small` opts: `continue_list = main_list`, TAIL | `decide_small` returns `CE_MOVE`, `dest = MAIN`, `CE_HOT` (TAIL = newest end = hot end) |
| `evict_list = SELF`, TAIL (park candidates at the newest end until isolated) | not needed: isolation happens in place under `lru_lock`; a failed reclaim puts the page back at the hot end |
| `retry_list = SELF`, TAIL | `CE_KEEP` |
| `deferred_list = SELF`, TAIL | the kernel's `PG_reclaim` rotation (A.2) |
| `score_small_fn`: `!uptodate ‖ !lru ‖ writeback` → `RETRY_LATER` | `KEEP`; the `!lru` test disappears because the kernel only presents linked pages. (`a_s3fifo_policy` instead moves such pages to main — the two versions differ today) |
| `score_small_fn`: `metadata[0] + dirty > 1` → `metadata[1] = 1`, CONTINUE; else EVICT | identical rule on `ctx->counter` / `ctx->flags` |
| `small_list_size -= n; main_list_size += n` | kernel `nr_pages[]` |
| `main_iter_fn_0`: `c = --metadata[0]`; `c + dirty < 0` → EVICT, else CONTINUE (TAIL) | `decide_main`: `counter > 0` → `counter−−`, KEEP; clean and 0 → EVICT; dirty and 0 → one grace lap. Same result as pass 0 |
| `main_iter_fn_1..3`: further passes only if the request is not filled; decrement again and evict at `c + dirty < 1, 2, 3` | no equivalent yet: the kernel simply keeps scanning, and each further visit decrements again (see the `round` option below) |
| `metadata[0]` can go negative (decrement without a floor) | the counter is a 3-bit unsigned field with a floor of 0 |
| `evict_main` (sampling version) | not ported; it is not called today |

**Option to keep the 4-pass escalation exactly.** Add `u8 round` to `ce_decide_ctx`. The kernel
increments it each time a reclaim call wraps around the same list. `decide_main` then evicts when
`counter + dirty < round` after the decrement, reproducing `main_iter_fn_0..3` at the cost of one
more ctx field.
