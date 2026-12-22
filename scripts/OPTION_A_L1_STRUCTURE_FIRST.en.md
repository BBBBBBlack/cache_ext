# Option A, step L1: lruvec lists behind today's kfunc API

2026-12-08. Patches written 2026-12-09; the performance kernel was built and passed smoke on
2026-12-10 (§7.3), the debug kernel passed all ten torture cases by 2026-12-14 (§7.4); the
A/B has not run. It narrows
[Option A](OPTION_A_LRUVEC_BACKEND.md) to its structure and follows §3.2 of the
[follow-up](../results/analysis/architecture_overhead_review_20261124/followup_20261125.md)
("separate structure from interface").

- **Base:** F1 + C1, release `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1`.
- **Proposed release:** `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1`.
- **Line references** are to the local mirror of the F1 tree (`linux/`), which is what C1's
  patch applies to. Policy line numbers are F1's `policies/` sources; the C1 policy patch shifts
  them.
- **Implementation detail** (code sketches, locking, races) is in the
  [proposal](OPTION_A_L1_PROPOSAL.en.md). Its §3 found seven statements in this plan that didn't
  match the source; they were corrected here on 2026-12-09 (§3.2, §3.3, §3.4, §3.5, §3.7,
  §3.8.1, §3.11–§3.13, §5, §9).
- **2026-12-09:** reclaim was split into a walker and an evict sink, so that the walker holds no
  reclaim code (§3.7, §3.8, §3.8.1; decision §12.4; proposal §5.12.4).
- **2026-12-09:** the kernel and policy patches are written, not yet compiled or run. Where the
  code differs from the proposal's sketches: proposal §12. How to check, build and test:
  [L1_RUNBOOK.en.md](L1_RUNBOOK.en.md).
- **2026-12-10:** `-l1` built, booted and passed smoke 5/5 on tashi123 (§7.3). Status of each
  step: `validation` in [record.json](../results/analysis/lruvec_l1/record.json).
- **2026-12-11:** `-l1dbg` torture passed 9/10 with no debug report. `lists_7_cycles` needs a
  rerun after a runner fix (§7.4).
- **2026-12-14:** the rerun passed `lists_7_cycles` (10 of 10 attaches) and repeated the
  attach/detach loop; torture is complete (§7.4).
- **2026-12-14:** the A/B runner and analyser are written (`scripts/run_l1_ab.sh`,
  `scripts/analyze_l1_ab.py`; §7.6), not yet run.

## 1. What L1 is

The policy lists move into `struct lruvec` and link pages through `folio->lru` under
`lru_lock`. Per-page state moves into the existing `cache_ext_node` field. **Every decision stays
in BPF:** `folio_added` still calls `list_add_tail` / `list_admit_tail`, `evict_folios` still
calls `list_iterate_extended`, and the callbacks still return
`CACHE_EXT_EVICT_NODE`, `CONTINUE_ITER` and `RETRY_LATER`. Only what sits behind those kfuncs
changes.

```text
Same memcg
│
└─ lruvec (one per NUMA node)
	└─ lruvec->lru_lock
		│
		├─ Native lists: unmanaged pages (not added to a policy list by BPF)
		│   ├─ active
		│   └─ inactive
		│
		└─ Policy lists: managed pages (ids 1-7, chosen by BPF via list handles)
			├─ small ── folio->lru ⇄ folio->lru ⇄ …
			└─ main  ── folio->lru ⇄ folio->lru ⇄ …
```

| In L1 | Not in L1 (later milestones) |
|---|---|
| Lists in `struct lruvec`, a state word in the existing field, add/del/putback/migration/mlock integration | `classify` / `decide` verdicts and `decide_batch` (Option A M2/M3) |
| Today's kfuncs reimplemented on those lists; callbacks unchanged | Kernel access modes (COUNT/STAMP): `folio_accessed` stays a BPF call under SRCU |
| A backend switch per attach, so both backends run on one boot | Shadow tags and `evict_clock` (C1's decode keeps serving the ghost) |
| In-place isolation in reclaim, a kernel fallback on the policy lists when reclaim falls short (§3.8.1) | Two-owner switching, `bpf_ce_move`/`splice`, routing (M4); a watchdog that auto-detaches (skipped for now, §12.2) |
| Attach on an empty cgroup, detach drain | Adoption of resident pages at attach |
| FIFO unchanged; S3FIFO (C1 shadow build) with a small accessor change | `list_move` on access (E4), large folios, other policies |

**Why this order.**

- **One factor.** The same policy programs make the same decisions; only the structure differs.
- **Same-boot A/B.** The node backend stays and is chosen per attach (§3.1), so one boot can
  alternate backends with the same loader binary.
- **The risk comes first.** The memory-management integration is Option A's go/no-go point (M1)
  in either order. Moving decisions into the kernel later becomes a smaller patch on top.

## 2. Deliverables, identity and approvals

| Item | Notes |
|---|---|
| `patches/<release>.patch` | One kernel patch (one factor), applied to F1 + C1 with `patch -p1 --fuzz=0`, checked forward and reverse on copies, like `native_shadow_c1.py check-patch` |
| `patches/<release>_policy.patch` | S3FIFO accessor change (§4). FIFO needs none |
| `scripts/lruvec_l1.py` | `check-patch`, `apply-kernel`, `revert-kernel`, `check-source`, `build-policies`, `verify`; modelled on `native_shadow_c1.py` |
| `scripts/build_install_lruvec_l1.sh` | Modelled on `build_install_native_shadow_c1.sh`: refuses to overwrite an archive or install, holds the blocks run lock, restores the F1 tree afterwards. Never reboots |
| `scripts/l1_checks.py` (smoke, torture), `scripts/run_l1_ab.sh`, `scripts/analyze_l1_ab.py`, tests under `scripts/tests/` | §7. Dry-run unless `--execute`; new experiment directories only |

**Approvals needed before each step:**

- **`mm/vmscan.c` is a user-owned file. Approved by the user on 2026-12-09.** L1 has to change it
  (reclaim entry, keep path, and the fallback when reclaim falls short; §3.8, §3.8.1), plus an
  export and a mechanical refactor. The approval covers the five items in proposal §5.13, about
  40–60 lines plus the moved feedback block:
  - `reclaim_pages_with_stats` loses `static`;
  - the dirty/writeback feedback block moves into a helper;
  - the backend dispatch in `cache_ext_isolate_and_reclaim`;
  - the keep-path bit;
  - the fallback call in `shrink_lruvec`.

  The change lives only inside the patch file; `linux/mm/vmscan.c` in the mirror is not edited.
  Any other `mm/vmscan.c` change needs a new approval.
- Building, installing, rebooting and every run on tashi123. WSL has no compiler, so the first
  compile check happens there.

## 3. Kernel design

### 3.1 Backend per attach

- A parameter `cache_ext.backend` (0 = node backend, today's, the default; 1 = lruvec) is read once
  in `bpf_cache_ext_reg` (`mm/cache_ext.c:159`) and stored in the memcg. Changing it affects only
  later attaches.
- Backend 1 is refused when MGLRU is on (the lists use the classic LRU hooks).
- Both backends implement every kfunc in §3.5. The same FIFO object, and the same ported S3FIFO
  object, load on either backend.

### 3.2 Per lruvec

`struct lruvec` (`include/linux/mmzone.h:618`) gains, at its end so that `lru_lock` and the native
list heads don't move to different cache lines:

```c
#define CE_NR_LISTS 8                       /* id 0 = unmanaged; 1-7 usable */
struct cache_ext_lruvec {
	struct list_head lists[CE_NR_LISTS];   /* head = hot end, tail = cold end (native) */
	unsigned long    nr_pages[CE_NR_LISTS];
	bool             enabled;              /* written under lru_lock */
};
```

- **Orientation.** Today's cache_ext lists are walked from the head, and `list_add_tail` inserts
  the newest page at the tail. So today's head is the **cold end** and today's tail is the **hot
  end**. The adapter translates: `*_add_tail` and `ITERATE_TAIL` mean the hot end; `list_add` and
  `ITERATE_HEAD` mean the cold end; iteration walks from the cold end.
- **List count.** No policy in the repo uses more than 4 lists: `cache_ext_mglru` 4
  (`MAX_NR_GENS`); `cache_ext_s3fifo`, `a_s3fifo` and `cache_ext_get_scan` 2 each; the rest 1. L1
  needs 1 for FIFO and 2 for S3FIFO.
  - 8 slots shrink the struct from 392 to 200 bytes. There is one per memcg per NUMA node, so the
    total saving is only tens of KB.
  - The list-id field in the state word drops from 4 bits to 3 (§3.3).
  - The field width is derived from `CE_NR_LISTS` and checked with `BUILD_BUG_ON`, so raising
    the constant later is a one-line change.
- **List ids.** Today the registry uses list pointers as handles and already caps a policy at
  `CACHE_EXT_REGISTRY_MAX_ENTRIES` = 5 lists (`include/linux/cache_ext.h:310`, enforced in
  `cache_ext_ds_registry_new_list`, `mm/cache_ext_ds.c:1672`). With 7 ids the lruvec backend
  allows more lists than the node backend, not fewer. The lruvec backend keeps a per-attach id
  bitmap in the memcg:
  - it is reset at every attach;
  - `ds_registry_new_list` hands out a free id from 1–7 and returns 0 when all are taken;
  - policies already treat 0 as an init failure, so attach fails cleanly;
  - repeated attach/detach can't use up the ids.

  A handle encodes the attach generation and the id, so the registry needs no handle-to-id table
  and a handle from an earlier attach fails (proposal §4.4). The list heads live in each lruvec of
  the memcg.

### 3.3 Per folio: the state word

The `cache_ext_node` field (`include/linux/mm_types.h:196` in `struct page`, `:332` in
`struct folio`) becomes a union of the node pointer and an `unsigned long` state word. Bit 0
tells them apart (node pointers are 8-byte aligned).

| Bits | Field | Writer |
|---|---|---|
| 0 | format tag = 1 | kernel |
| 1–3 | home list id (0 = unmanaged; width derived from `CE_NR_LISTS`, §3.2) | kernel: at admit (folio private), then under `lru_lock` |
| 4–11 | epoch = low 8 bits of the policy generation | kernel, at admit |
| 12 | reclaim-deferred (today `CACHE_EXT_NODE_RECLAIM_DEFERRED`) | kernel, reclaim keep path |
| 13 | recent-deferred (today `CACHE_EXT_NODE_RECENT_DEFERRED`) | kernel |
| 14 | insert at the cold end (`list_add`), consumed at link | kernel |
| 15 | reserved | — |
| 16–39 | `metadata[0]`, signed 24-bit, saturating | BPF, through the view (§3.9) or accessors (§3.10) |
| 40–63 | `metadata[1]`, signed 24-bit, saturating | same |

- The patch reaches every field through named field macros, never raw bit numbers, and a
  `BUILD_BUG_ON` checks that the fields fit in 64 bits. Backend 1 needs a 64-bit `unsigned long`
  and is not offered on 32-bit configs.
- Every update is a whole-word `cmpxchg`, as `folio_inc_refs` does on `folio->flags`, so a
  concurrent metadata update never loses a list-id change.
- 24-bit metadata covers FIFO (none) and S3FIFO (a counter capped at 3 and an in-main flag).
  Policies that need 64-bit metadata (LFU-style wide counts, LHD timestamps) stay on the node
  backend.

**The format tag.** With both backends in one kernel, the field can hold either a node pointer or
a state word.

- Paths such as `folio_migrate_flags`, `free_pages_prepare` and `lru_add_page_tail` would
  otherwise need a memcg lookup to know which backend owns the field.
- A page can be left over from an earlier attach of the other backend on the same memcg. For
  example, the node backend keeps some nodes alive across the detach sweep
  (`CACHE_EXT_NODE_DETACH_PRESERVE`, `mm/cache_ext_ds.c:1787–1790`).
- Bit 0 makes the field self-describing, at the cost of one bit test on a word that is already
  loaded.
- Every reader of a nonzero field tests bit 0 first. Node-backend readers treat a tagged word as
  "no node" before dereferencing anything:
  - `valid_folios_add`, `valid_folios_del_begin` and `valid_folios_exists_unlocked`
    (`mm/memcontrol.c:370`, `:407`, `:485`);
  - `cache_ext_folio_to_node_fast` (`mm/cache_ext_ds.c:317`);
  - the migration transaction (`mm/cache_ext_ds.c:179–291`), which therefore needs no other
    change (§3.12);
  - the keep path (`mm/vmscan.c:2333`).

  Lruvec-backend readers treat an untagged nonzero word as a node pointer that is not theirs.

### 3.4 Accounting

- Managed pages are counted as `LRU_INACTIVE_FILE` through `update_lru_size`, and `PG_active` is
  cleared when a page is linked. `get_scan_count`, budget mode and the shadow shrinker's sizing
  (`count_shadow_nodes`) therefore see the same totals as today.
- The native inactive-file list physically holds only unmanaged pages. `isolate_lru_folios`
  already copes with a list shorter than its size.
- Detach can move managed pages to `LRU_INACTIVE_FILE` with no size change (§3.13).

### 3.5 Kfuncs on the lruvec backend

| Kfunc (used by) | Lruvec backend |
|---|---|
| `ds_registry_new_list` (both) | Allocate an id from 1–7 from this attach's bitmap; initialise that list in each lruvec. Returns 0 when all are taken (§3.2) |
| `list_add_tail` (FIFO), `list_admit_tail` (S3FIFO), `list_add` | Called from `folio_added` before `folio_add_lru`: write list id, end, epoch and metadata into the state word. No lock (the folio is private here). The link happens in `lru_add_fn` (§3.6) |
| `list_iterate_extended` (both), `list_iterate` | Scan from the cold end under the ctx's `lru_lock` (§3.8) |
| `folio_to_node`, `folio_to_ready_node` | Return NULL and count `node_api_calls` (a new stat). The smoke test requires 0 |
| new `folio_meta_get` / `folio_meta_add` / `folio_meta_set` | §3.10 |
| `list_del` | Under `lru_lock`: unlink, move the page to the native inactive list (it keeps `PG_lru`, so it must stay on some list), clear the state word |
| `list_sample`, `list_sample_extended`, `list_iterate_scan`, `list_move`, `list_pop` | `-EOPNOTSUPP` in L1. Neither FIFO nor S3FIFO calls them: S3FIFO's `evict_folios` calls `evict_small` or `evict_main_iter` (`policies/cache_ext_s3fifo.bpf.c:353–362`), both built on `list_iterate_extended`; its sampling `evict_main` (`:202–220`) is unused. `list_move` on access needs the per-CPU deferred batch (E4) |

### 3.6 Insert

1. `__filemap_add_folio` (`mm/filemap.c:1003–1013`). On the lruvec backend `valid_folios_add`
   (`:1004–1005`) is skipped: there is no node. The `folio_added` hook runs as today, with C1's
   refault arguments.
2. `folio_add_lru` (`mm/swap.c:516`) → per-CPU batch → `lru_add_fn` (`mm/swap.c:163`) →
   `lruvec_add_folio` (`include/linux/mm_inline.h:318`) / `lruvec_add_folio_tail` (`:332`). A new
   branch after the `lru_gen_add_folio` call (proposal §12 item 3) links the page into its home
   list when all of these hold:
   - the lruvec's `enabled` flag is set;
   - the page is file-backed, evictable and still has a mapping;
   - its home list id is valid and its epoch is current.

   It links at the hot end (the cold end for `_tail` or the insert-cold bit), increments
   `nr_pages`, updates the zone size as `LRU_INACTIVE_FILE` and clears `PG_active`. Otherwise
   the page goes to the native list and a stale state word is cleared.
3. **Link delay.** The page joins its list when the per-CPU batch drains (up to 15 pages), not
   at `list_add_tail` time. With one worker, insertion order is preserved.

### 3.7 Delete, isolation, putback

- `lruvec_del_folio` (`include/linux/mm_inline.h:346`): if the page has a home list, unlink it,
  decrement `nr_pages` and the zone size. The home id stays in the state word.
- That one branch covers every isolator: migration and compaction, mlock, `folio_isolate_lru`,
  and the final release (`__page_cache_release`, `mm/swap.c:81`, and the batched
  `release_pages`, `:975`).
- **One owner for list accounting.** Four helpers link, unlink and move managed pages and update
  `nr_pages` and the zone size: the add and delete branches, a move between policy lists or ends,
  and a move to the native inactive list (drain, `list_del`). Apart from list setup at attach,
  every other path calls them (proposal §5.12.4).
- **Putback** goes through `lru_add_fn` and relinks the page on its home list. On the node
  backend a failed eviction stays where EVICT moved it (`evict_list`, `evict_mode`). L1 keeps
  that meaning: when the sink takes a page, the walker records `evict_list` as the home id and
  sets the cold-end bit for `ITERATE_HEAD` and `SKIP`, and putback links it there
  (proposal §12 item 15). FIFO and S3FIFO use `SELF` and `ITERATE_TAIL`: the hot end of the same
  list. Pages the fallback takes go back to the hot end.
- **Unevictable** pages go to the native unevictable list and keep their home id for when they
  come back.
- **Page-cache removal** (`mm/filemap.c:221–242`, batch `:363–413`): no node work on the lruvec
  backend; the `folios_evicted` hook still runs as today. The state word is not cleared at
  removal, so `nr_pages` stays exact while a removed page is still on a list.
  A page truncated while isolated has no mapping at putback, so the add branch sends it native.
- **Free.** The state word is cleared when the page is freed, in `free_pages_prepare`
  (`mm/page_alloc.c:1075`), if bit 0 is set. Clearing it in `__page_cache_release` would miss most
  frees: `shrink_folio_list` frees reclaimed pages through `free_unref_page_list`
  (`mm/vmscan.c:2389`), and `release_pages` (`mm/swap.c:975`) unlinks and frees batches itself.
  Every freed page passes `free_pages_prepare`.

### 3.8 Reclaim

`__cache_ext_isolate_and_reclaim` (`mm/vmscan.c:6772`) on the lruvec backend:

1. The kernel wraps the ctx in a private struct (`ctx`, lruvec, memcg and an evict sink, step 4)
   and calls `evict_folios` in batches of 32, as today. No BTF change to
   `cache_ext_eviction_ctx`. The list of taken pages belongs to the reclaim entry, not to this
   struct.
2. **Ctx validation.** The iterate kfuncs are not `KF_TRUSTED_ARGS`, and
   `handle_to_ctx` can turn a handle back into a ctx pointer. The kernel sets a per-CPU
   "active call" pointer around `evict_folios`, with migration disabled across the call, and the
   kfuncs require `ctx` to match before using `container_of`. Without a match they return
   `-EINVAL`.
3. **Iterate** (`mm/cache_ext_ds.c:775–986` today) takes `spin_lock_irq(&lruvec->lru_lock)`
   instead of the registry write lock. It walks from the cold end with today's bounds:
   `max_iter` 4096 and the stop-node rule. Continue, retry and deferred moves map to hot/cold
   ends (§3.2), including moves to another list, which update the home id (S3FIFO's small-list
   pass moves survivors to the hot end of main). The deferred check reads the reclaim-deferred
   bit (§3.3).
   There is no migrating-node check: a migrating page is not on the list. The walk saves the
   next-hotter page before each callback, so the current page may leave the list.
4. **EVICT goes to the evict sink**, in the same `lru_lock` hold as the decision. That is the one
   coupling that has to stay: the page leaves the list before any other reclaimer or isolator can
   take it. The options considered are in §12.4.
   - The isolate sink does `folio_try_get` (fails: skip), then `folio_test_clear_lru` (fails:
     `folio_put` and skip, because another isolator owns the page), then unlinks through the
     delete branch (`nr_pages` and the `LRU_INACTIVE_FILE` size) and adds the page to the reclaim
     entry's list.
   - The walker records only taken pages in `ctx->folios_to_evict[]` and `nr_folios_to_evict`, so
     the policies' counters keep working. It never touches references, `PG_lru` or the reclaim
     list. Without a sink it refuses EVICT (`-EINVAL`).
   - The fallback (§3.8.1) uses the same sink, and a later milestone can add a sink kind (for
     example, a move for policy switching) without a second walker.
5. After `evict_folios` returns, the reclaim entry always passes its list to the existing stats
   wrapper `reclaim_pages_with_stats` (`mm/vmscan.c:3068`, called today at `:6868`), whatever the
   program returned: taken pages hold a reference and have `PG_lru` clear. This replaces the pin
   validation loop (`:6821–6860`) and `cache_ext_isolate_pinned_folio` (`:6728–6770`).
6. **Keep path** (`mm/vmscan.c:2331–2343`): set the reclaim-deferred bit (§3.3) instead of the
   node flag.
7. **When reclaim falls short:** §3.8.1. Budget mode in `shrink_lruvec`
   (`mm/vmscan.c:7015–7067`) is unchanged.
8. **Lock hold.** The callbacks run up to 4,096 times with IRQs off, as today, but on
   `lru_lock`, which `lru_add` drains and native list operations also take. Measured in a
   separate diagnostic run (§7.7).

#### 3.8.1 Fallback when cache_ext reclaims too little

**Today** (`mm/vmscan.c:7015–7067`):

- `shrink_lruvec` asks cache_ext for `min(inactive-file scan budget, remaining goal)` pages, in
  batches of 32. A batch that returns nothing still uses up its share, so the call is bounded.
- If that falls short, the SHORT branch (`:7058–7067`) runs the native loop on the remaining
  budget. Budget mode 1 first subtracts what the policy reclaimed from `nr[LRU_INACTIVE_FILE]`.
- On the node backend every managed page is also on the native inactive list, so the native loop
  evicts managed pages in native LRU order.

**On L1 without a change:**

- Managed pages count toward the inactive-file size (§3.4) but are not on the native list.
- The native loop uses up its budget and finds only unmanaged pages.
- Reclaim escalates its priority and asks the policy again.
- If the policy keeps returning nothing, the cgroup ends up OOM-killing a process.

**Design:**

1. **Trigger: the reclaim goal is not met and the lruvec has managed pages.** It runs in
   `shrink_lruvec` after the cache_ext block and before the native loop.
   - With a policy published this is the same condition as today's SHORT branch
     (`:7058–7067`).
   - It must also run when no policy is published. Between unpublishing the ops at detach and
     the end of the drain (§3.13), managed pages exist but the SHORT branch, which sits inside
     `if (cache_ext_active)`, is not reached. So the check sits outside that block.
   - The trigger "a batch isolates nothing" is not used: a policy that returns 10 of 32 pages in
     every batch never triggers it, yet falls short every time.
2. **Split the remaining budget in proportion.** Let `M` be the lruvec's Σ `nr_pages` and `T` the
   `LRU_INACTIVE_FILE` size (managed pages included).
   - The policy-list share, `nr[LRU_INACTIVE_FILE] × M / T`, is subtracted from
     `nr[LRU_INACTIVE_FILE]` and handed to a new function, `cache_ext_lruvec_fallback()`.
   - The rest stays with the native loop, which reclaims unmanaged pages.
   - This mirrors how the native loop scans both kinds of page in proportion on a mixed list.
   - The budget comes from `get_scan_count`, so it is small at the default priority and grows
     only as reclaim escalates. No new knob.
3. **Isolate from the cold ends.** Under `lru_lock`, take pages from each list's cold end in
   proportion to its `nr_pages`, in batches of `SWAP_CLUSTER_MAX` (32). Each page goes through
   the same isolate sink as policy evictions (§3.8 step 4), with no BPF call. As in
   `isolate_lru_folios`, pages above the reclaim zone are set aside without counting, pages the
   sink refuses count as scanned, and both go back to the hot end. After each batch the
   dirty/writeback feedback runs, as `shrink_inactive_list` does per call: the flushers are woken
   when every page the batch took was dirty and not queued for I/O. `isolate_lru_folios` is not
   changed.
4. **Native reclaim semantics.** The isolated pages go to `reclaim_pages_with_stats` (`:3068`),
   the same path policy evictions use, which ends in `shrink_folio_list` without ignoring
   references.
   - Dirty, writeback and referenced mapped pages are handled exactly as native reclaim handles
     them.
   - Kept pages go back to the hot end of their home list through §3.7.
   - Page-cache removal still runs `folios_evicted`, so the policy hears about these evictions.
   - It stops once the reclaim goal is met.
5. **Stats:** new `forced_scanned` and `forced_pages` (pages scanned and reclaimed), recorded in
   `cache_ext_reclaim_stats` alongside `fallback_calls`.
6. **Why the cold end.** For FIFO, the cold end is exactly the page FIFO would evict next. For
   S3FIFO it ignores the frequency bits, but today's native fallback ignores the policy entirely
   and evicts in native LRU order, so this is no worse.

**Not used:**

- Moving managed pages back to the native lists on every shortfall. That permanently destroys the
  policy's order and costs time proportional to the list length.
- Calling `evict_folios` again in a loop. The policy has already said it has no candidates.

**No watchdog (skipped for now, decided 2026-12-08; §12.2).** `mm/vmscan.c:6882` has a TODO for
one: if forced evictions dominated over a time window, the policy would be detached
asynchronously from a workqueue, reusing the §3.13 drain. It is not implemented. So the fallback
above must pass the "adds but never evicts" torture test in §7.4 on its own, without an OOM kill.

**Limits of today's data.** In today's policy arms, native reclaim performs a median 0.6% of
evictions, at most 7.7% (FIFO hm_0); for S3FIFO, a median 0.5%, at most 2.7%. These come from
`pgsteal / (pgsteal + reclaimed_pages)` in `msr_filled_f1_w1c1_20261125T073230Z`.

- `pgsteal` mixes managed and unmanaged pages, and the runs are F1, not C1, so the size of
  `forced_pages` on L1 has to be measured.
- If it comes out well above these shares, L1 has changed the policy's behaviour, for example
  through the link delay or the putback rules.

### 3.9 Callback view

Callbacks keep `struct cache_ext_list_node *`. The kernel passes a per-CPU view holding `folio`
and `metadata[2]` decoded from the state word; the other fields are zero. After the callback it
writes back the metadata deltas with `cmpxchg`, so a concurrent `folio_accessed` increment is not
lost. FIFO reads only `a->folio`.

### 3.10 Metadata accessors (new kfuncs, both backends)

`bpf_cache_ext_folio_meta_get(folio, idx, generation)`,
`bpf_cache_ext_folio_meta_add(folio, idx, delta, cap, generation)`,
`bpf_cache_ext_folio_meta_set(folio, idx, value, generation)`.

- Node backend: today's ready-node check and `node->metadata[idx]`.
- Lruvec backend: epoch check and the state word.
- They fail (`-ENOENT`) for a page that isn't managed or ready, which is what
  `folio_to_ready_node` returning NULL means today.
- `meta_add` with a cap does the saturating increment S3FIFO does in `folio_accessed` atomically.
  Today it is an atomic add followed by a plain store at the cap.

### 3.11 Access, rotation, deactivation

- `folio_mark_accessed` (`mm/swap.c:458`): the BPF `folio_accessed` hook runs as today. For a
  managed page the native part only sets `PG_referenced`. It skips `folio_activate`
  (`mm/swap.c:352/371`), `__lru_cache_activate_folio` and `workingset_activation`. Native
  activation would delete and re-add the page, moving it to the hot end of its policy list and
  changing FIFO order. Skipping `workingset_activation` is what stops the C1 clock from counting
  these accesses (§6).
- `lru_move_tail_fn` (`mm/swap.c:237`, rotation after writeback) deletes and re-adds at the tail.
  Through the §3.6/§3.7 branches that puts the page at the cold end of its home list, as native
  does. No change needed.
- `lru_deactivate_file_fn` (`mm/swap.c:576`, fadvise and invalidate) also works through the
  branches unchanged: clean pages go to the cold end, dirty or writeback pages to the hot end with
  `PG_reclaim`, as native.
- A mapped page that `shrink_folio_list` wants to activate is put back at the hot end with
  `PG_active` clear. This needs no code in `mm/vmscan.c`: kept pages come back through
  `lruvec_add_folio`, whose branch (§3.6) already clears `PG_active`.

### 3.12 Migration, large folios

- `folio_migrate_flags` (`mm/migrate.c:555`) copies the state word. That is the only change in
  `mm/migrate.c`.
- The migration transaction (`mm/migrate.c:955–985`) and the mapping-ready check (`:411`) need no
  change. `cache_ext_migration_mapping_ready/begin/end` (`mm/cache_ext_ds.c:173–308`) read the
  field through the tag check (§3.3), see "no node" for a state word and do nothing.
- The destination is linked by normal putback. A metadata update that reaches the source after
  the copy is lost; for S3FIFO that is one frequency increment on a page being migrated.
- ext4 in this tree creates no large page-cache folios. `lru_add_page_tail`
  (`mm/huge_memory.c:2381`) gets a `VM_WARN_ON_ONCE` for a managed head; tails stay unmanaged in
  L1.

### 3.13 Attach and detach

- **Attach** (`mm/cache_ext.c:159`), backend 1: initialise the lists in each lruvec under
  `lru_lock`, then set `enabled`. Pages already charged to the cgroup stay native; the harness
  attaches before replay.
- **Detach.** The drain runs from `bpf_cache_ext_unreg` (`mm/cache_ext.c:199`), before
  `cache_ext_ds_registry_del_all`. `kernel/bpf/bpf_struct_ops.c` already calls it after
  `synchronize_srcu` (`:936–942`), so that file needs no change. For each lruvec:
  - clear `enabled` under `lru_lock`, so new adds and putbacks go native;
  - then, per policy list, in batches of 256 under `lru_lock`: take the coldest page, clear its
    state word and move it to the head of `LRU_INACTIVE_FILE` (no size change), all in the same
    lock hold;
  - drop the lock and `cond_resched()` between batches.

  The moved pages keep their policy order, ahead of the pages already on the native list.
- **Why not splice, then clear.** If `lru_lock` were dropped between a splice and the walk that
  clears the state words, a concurrent `lruvec_del_folio` would see a home id on a page that is
  already on the native list and corrupt `nr_pages`.
- Pages isolated while the drain runs see `enabled == false` at putback and go native with a
  cleared word. Reclaim during the drain reaches the managed pages through §3.8.1, which runs
  without a published policy.

## 4. Policy changes

- **FIFO** (`policies/cache_ext_fifo.bpf.c`): none. It uses `ds_registry_new_list`,
  `list_add_tail` and `list_iterate_extended`, and its callback reads only `a->folio`. The same
  object runs on both backends.
- **S3FIFO**, C1 shadow build (`S3FIFO_GHOST_FIFO=2`): replace the node accesses outside
  callbacks with the accessors.
  - `folio_added` reads `bpf_cache_ext_folio_to_node(folio)` (F1 line 460).
  - `folio_accessed` increments `metadata[0]` with a cap of 3 through `folio_to_ready_node`
    (`:364–381`).
  - `folios_evicted` reads through `folio_to_ready_node` (`:384–431`).
  - The callbacks (`a->metadata[...]`) stay as they are; on the lruvec backend they get the view.
    The ghost comes from C1's `folio_added` arguments, so no kernel ghost is involved.
- **Other policies** stay on the node backend.

## 5. Files the kernel patch touches

`kernel/bpf/bpf_struct_ops.c` is not touched: it already calls `bpf_cache_ext_unreg` after
`synchronize_srcu`, and the drain runs there (§3.13).

| File | Change |
|---|---|
| `include/linux/mm_types.h` | Union of `cache_ext_node` and the state word (`:196`, `:332`); per-CPU active-call type |
| `include/linux/mmzone.h`, new `include/linux/cache_ext_state.h`, `mm/mmzone.c` | `struct cache_ext_lruvec` at the end of `struct lruvec` (`:618`); the state-word macros and helpers in the new header; list heads initialised in `lruvec_init` |
| `include/linux/mm_inline.h` | Branches in `lruvec_add_folio`, `lruvec_add_folio_tail`, `lruvec_del_folio` (`:318`, `:332`, `:346`) |
| `include/linux/cache_ext.h` | State-word field macros and `BUILD_BUG_ON`, backend enum, registry fields `backend` and `id_bitmap`, `forced_scanned`/`forced_pages` and `node_api_calls` stats |
| `mm/swap.c` | Managed branch in `folio_mark_accessed` (no activation, no `workingset_activation`) |
| `mm/page_alloc.c` | Clear a tagged state word in `free_pages_prepare` (`:1075`), which every freed page passes (§3.7) |
| `mm/filemap.c` | Skip node allocation (`valid_folios_add`) on the lruvec backend; mark the folio being added around `folio_added`, so admission happens only there (proposal §5.7). The deletion paths are unchanged: `valid_folios_del*` see "no node" through the tag check |
| `mm/vmscan.c` (**user-owned; approved 2026-12-09**, §2) | Dispatch to the lruvec reclaim path in `cache_ext_isolate_and_reclaim`; keep-path bit; `cache_ext_lruvec_fallback()` in `shrink_lruvec` before the native loop, outside `if (cache_ext_active)` (§3.8.1); export `reclaim_pages_with_stats`; move the dirty/writeback feedback block into a helper both backends call (proposal §5.13). The mapped-page activate rule needs no code here (§3.11) |
| `mm/migrate.c` | State-word copy in `folio_migrate_flags` only; the migration transaction is unchanged (§3.12) |
| `mm/huge_memory.c` | Warning and unmanaged tails in `lru_add_page_tail` |
| `mm/cache_ext.c` | Backend parameter, list setup at attach (including the id-bitmap reset), drain in `bpf_cache_ext_unreg` (§3.13) |
| `mm/cache_ext_ds.c`, new `mm/cache_ext_lruvec.c`, new `mm/cache_ext_internal.h`, `mm/Makefile` | Backend dispatch and tag-checked node readers in the existing file; lruvec implementations of the kfuncs in §3.5, the list helpers, the walker, the evict sink, the view, the accessors, reclaim, fallback and drain in the new file; the iterate types move to the new header (proposal §5.12) |
| `mm/memcontrol.c` | Tag-checked readers in `valid_folios_*` (§3.3); new stats in `cache_ext_reclaim_stat` |

## 6. Expected differences even with identical decisions

- **Link delay** of up to 15 pages per CPU batch (§3.6).
- **No native activation for managed pages.** C1's clock (`nonresident_age`) then counts
  evictions and refault activations only. Distances get shorter, so S3FIFO's fixed 4M window
  admits more refaults to main than on C1. This new clock is accepted (Q2, §12.1):
  the window is recalibrated by repeating the audit's window analysis
  (`c1_shadow_audit_20261127a`) on L1, before S3FIFO hit ratios are read. The A/B keeps the 4M
  window in both S3FIFO arms (Q9, §12.3).
- **The fallback when reclaim falls short** evicts managed pages from the cold ends of the policy
  lists, not in native LRU order (§3.8.1). How large it will be is not yet known.
- **The callbacks run under `lru_lock`.**
- **Lists are per NUMA node**, not per memcg. This host has one node.

FIFO should make essentially the same decisions on both backends. S3FIFO may differ because of
the clock change.

## 7. Validation

### 7.1 Static (local, no host)

- Exact forward/reverse application on copies of F1 + C1 (`lruvec_l1.py check-patch`).
- Unit tests for the scripts, as for C1 (`scripts/tests/`).

### 7.2 Builds (tashi123, with approval)

- **Performance build:** the normal config.
- **Debug build** for torture only: `DEBUG_VM`, `PROVE_LOCKING`, `DEBUG_LIST`, `KASAN`. Never
  benchmarked.

### 7.3 Smoke (both backends, FIFO and S3FIFO)

- Attach, a short replay, detach.
- Invariants, checked by a debug-build walk at detach: Σ `nr_pages` equals the pages walked, no
  state word left set, `node_api_calls == 0`.
- The ported S3FIFO audit build (`S3FIFO_GHOST_FIFO=1`, `S3FIFO_SHADOW_AUDIT=1`) loads and runs on
  the lruvec backend, since the window recalibration needs it (§12.3).

**Result, 2026-12-10** (`results/l1_checks/smoke_s3`, performance kernel `-l1`, every case
started with the data files evicted): 5/5 PASS. FIFO and the ported S3FIFO on both backends, and
the audit build on the lruvec backend, loaded through the verifier, attached and detached. There
was no warning, BUG or KASAN line and no OOM kill, and `node_api_calls` stayed 0.

| Case | Policy calls | Pages reclaimed by the policy | Lruvec drain moved |
|---|---|---|---|
| FIFO, node | 32,942 | 527,072 | n/a |
| FIFO, lruvec | 32,942 | 527,072 | 62,747 |
| S3FIFO, node | 32,530 | 518,638 | n/a |
| S3FIFO, lruvec | 32,536 | 519,215 | 64,299 |
| S3FIFO audit, lruvec (one read pass) | 12,334 | 197,344 | 64,792 |

- FIFO made the same decisions on both backends. S3FIFO saw the same `shadow_hit` (257,792) on
  both.
- On lruvec, S3FIFO had one zero-return call, and the fallback reclaimed 1,958 pages for it.
- `l1_managed_pages` was 0 after every detach. The drain invariant needs the debug build
  (`tagged_left`), so torture checks it (§7.4).
- An earlier run, s2, also passed 5/5 but ran warm. Every case reads the same files, and a
  removed cgroup's page cache stays behind, charged to the offline memcg. Policy reclaim
  therefore fell with case order (527,072 down to 3,968 pages), and the node backend's walk
  skipped 248,676 folios that were off the LRU; s3 skipped none. The runner now evicts the data
  files before every case and checks that it did (`cold_start`).

### 7.4 Torture (debug build)

| Test | Pass condition |
|---|---|
| Truncate and `fadvise DONTNEED` during reclaim | No warning, list invariants hold |
| Compaction (`/proc/sys/vm/compact_memory`) and migration under replay | Same |
| `mlock` / `munlock` on an mmapped managed file | Pages return to their home lists |
| `rmdir` of a memcg with resident managed pages | No leak, no warning |
| Dirty pages and writeback rotation | Rotated pages land at the cold end |
| Attach/detach loop under reclaim | No orphaned page, no double list membership; reclaim during the drain reaches managed pages through the fallback (§3.8.1), no OOM |
| A test policy that adds pages but never evicts, near the memory limit | The §3.8.1 fallback keeps the cgroup out of OOM; `forced_pages` > 0 |
| A test policy that returns only part of each batch (e.g. 8 of 32) | The fallback runs on every shortfall; reclaim meets its goal; no OOM |
| A test policy that asks for 8 lists; more than 7 attach/detach cycles on one cgroup | The 8th `new_list` returns 0 and attach fails cleanly; ids reset at each attach and never run out |

No KASAN, lockdep or list-debug report in any test.

**Result, 2026-12-11 and 2026-12-14** (`results/l1_checks/torture_t1` and `torture_t2`, debug
kernel `-l1dbg`, one boot): all 10 cases pass. `t1` passed 9; its `lists_7_cycles` was invalid
and passed in the rerun `t2`. Every case started cold, no case had an OOM kill, and every drain
reported `tagged_left=0`.

- **Kernel log** (`dmesg.full.txt` of each run): no KASAN, lockdep, list-debug, BUG or WARNING
  line during torture, nor in the 1,371 lines logged after the `t1` dump. At boot,
  `systemd-udevd` triggered one "suspicious RCU usage" warning. It comes from
  F1's `filemap_get_pages` admission hook, which calls `mem_cgroup_from_task()` before
  `rcu_read_lock()`. That code predates C1 and L1. `debug_locks` stayed 1, so lockdep stayed on.
- **Never evicts:** every one of 19,984 calls returned nothing. The fallback reclaimed 459,632
  pages and the cgroup stayed out of OOM.
- **Partial batches:** the policy returned 8 of each 16-page request (159,872 of 319,744 pages),
  so every call was a short return. The fallback reclaimed 299,760 pages.
- **8 lists:** attach failed with exit 3, and the 8th `new_list` returned 0.
- **7 lists, 10 cycles:** `t1` was invalid. All cycles shared one loader log, so the runner saw
  cycle 1's attach line and interrupted cycles 2–10 before they attached (exit −2; one attach
  instead of ten). The runner was fixed, and a new check compares register lines with cycles.
  In `t2` all 10 cycles attached with 7 lists and exited 0, and each drain found nothing to
  move (`tagged_left=0`).
- **Truncate and `fadvise`, compaction, `mlock`/`munlock`, attach/detach loop:** clean. The loop
  ran 20 attaches and 20 drains in both runs. In `t1` the runner bug cut cycles 2–20 to about
  1.4 s attached each. In `t2` each cycle was attached a median 12.6 s, because the FIFO loader's
  attach line only reaches its log with the first 10 s stats print. That run's policy reclaimed
  12,746,807 pages in 1,199,164 calls, with 23 pages forced.
- **Dirty pages:** clean, but no page took the deferred path in this case. The deferred path
  ran during `truncate_fadvise` instead: 573 pages marked, 566 kept dirty, 7 under writeback.
- **`rmdir` with resident pages:** clean. The drain still ran (64,672 pages moved), because
  `rmdir` returned before the css went offline. The path where detach finds no memcg depends on
  timing and was not exercised.
- **Stack size:** the debug build adds one stack-frame warning in L1 code, KASAN only:
  `cache_ext_l1_reclaim` at 1,112 bytes. The node backend's `__cache_ext_isolate_and_reclaim`
  reaches 1,184 under KASAN and 1,040 in the performance build.

### 7.5 Equivalence (performance build, same boot)

FIFO on the node backend vs the lruvec backend, on hm_0, web_0 and src2_1. Device read bytes and
refaults should agree within about 1% (run-to-run noise in the settle runs).

### 7.6 Performance A/B (performance build, same boot)

- **Arms:** baseline; FIFO node; FIFO lruvec; S3FIFO node; S3FIFO lruvec. Both S3FIFO arms use
  the ported object with the same 4M window (Q9, §12.3).
- **Control:** the unported S3FIFO on the node backend vs the ported one, to show the accessors
  cost nothing measurable.
- **Rules:** alternating order, equal 15 s waits as in `run_settle_ab.sh`, at least 3
  uninstrumented pairs, no instrumentation.
- **Traces:** src2_1 (signal), hm_0, prxy_0 (no-regression object), and the four target traces
  prn_0, proj_3, src2_0, web_0.
- **Metrics:** CPU per request and extra CPU over the baseline, throughput, device reads,
  refaults, `forced_scanned`, `forced_pages`, and `forced_pages` as a share of evictions
  (compared with today's native shares in §3.8.1). For S3FIFO, also the `shadow_hit` share,
  `shadow_hit / (shadow_hit + shadow_far)`, from the loader's `[S3FIFO shadow]` line, as the
  measure of the clock effect (§12.3).
- **Pass** (Q9, §12.3):
  - FIFO: the lruvec backend has lower extra CPU than the node backend on every trace. FIFO
    doesn't read the ghost, so this is the one-factor test of the structure;
  - no regression on prxy_0.
- **Reported, not pass tests:**
  - S3FIFO node vs lruvec: extra CPU, together with the differences in the `shadow_hit` share,
    refaults and device reads. These arms differ in structure and clock, so the difference is not
    attributed to the structure alone.
  - Whether S3FIFO's extra CPU over the baseline falls by 44–58% from the node arm to the lruvec
    arm, the cut the four target traces need to become wins. This includes the clock effect and
    uses the untuned 4M window.
- **Runner** (`scripts/run_l1_ab.sh`, written 2026-12-14, not yet run): one run covers §7.5 and
  §7.6. Six arms per trace (baseline, FIFO node and lruvec, S3FIFO node and lruvec, and the
  unported S3FIFO on the node backend). Each cycle runs the arm list forward and back, so every
  arm has the same mean position and each node/lruvec pair stays adjacent. Even cycles start
  half-way round. Two cycles give 4 runs per arm, after one untimed baseline warm-up per trace.
  Every arm waits 15 s from the backing rewrite to the replay (`settle_monitor.py`). The cgroup is
  50% of the working set, capped at 12 GiB, as in the settle runs. The runner sets
  `cache_ext.backend` before each arm and saves the kernel log lines each arm produced.
- **How `scripts/analyze_l1_ab.py` reads the rules:**
  - *Structure:* FIFO lruvec has a lower mean CPU per request than FIFO node on every trace.
    Both share one baseline, so this is the same as lower extra CPU. Traces where the exact
    Mann–Whitney test on per-run CPU is not resolved (p ≥ 0.05) are listed.
  - *No regression on prxy_0:* neither lruvec arm is behind its node arm in throughput
    (Mann–Whitney, p < 0.05). With 4 runs per arm, that means every lruvec run is slower than
    every node run.
  - *Equivalence (§7.5):* FIFO node vs lruvec device reads and refaults within 1% on hm_0,
    web_0 and src2_1.
  - *Arm checks:* each arm is also checked: one attach with the right backend in the kernel log,
    a drain on the lruvec backend only, no warning or OOM, and `node_api_calls` 0 on the lruvec
    backend.
  - *Reported, not judged:* `forced_pages` shares are reported against
    `pgsteal + reclaimed_pages + forced_pages`. The fallback's pages appear in neither of the
    other two counters (§3.8.1).

### 7.7 Diagnostic (separate, instrumented)

`lru_lock` hold-time distribution during reclaim, with one and two workers. Not part of any
performance round.

## 8. Decision points

- **After torture:** if the integration can't be made clean within reasonable effort, stop and
  fall back to Option B (page_ext nodes), as Option A §10 says.
- **After the A/B:**
  - First check the signals in §12.3 for revisiting the Q9 decision. If S3FIFO misses the bar
    while FIFO passes, rerun the S3FIFO lruvec arm with a recalibrated window before deciding.
  - If the saving is below the bar, add `decide` verdicts and kernel access modes (M2/M3) as
    separate patches on top of L1.
  - If it clears the bar, recalibrate the S3FIFO window on L1 (§12.3) as its own step, then rerun
    the 26-trace set at 50% and 25% with the settle runner.
- **Watchdog.** Skipped for now (decided 2026-12-08; §12.2). If forced evictions dominate in
  the A/B, that is reported, not handled automatically.

## 9. Work order inside the one kernel patch

1. State word, per-lruvec lists, id bitmap, the list helpers (add/del branches, moves) and
   accounting, backend parameter, attach setup, detach drain.
2. Kfunc adapter: `new_list`, `add_tail`/`admit_tail`, `iterate_extended`, the callback view.
3. Reclaim: ctx wrapper and validation, the isolate sink (in-place isolation), keep-path bit, the
   policy-list fallback when reclaim falls short (§3.8.1).
4. Access, rotation and deactivation branches.
5. Migration, mlock, putback rules, THP tails.
6. The accessors; `-EOPNOTSUPP` for the list kfuncs that FIFO and S3FIFO don't call (§3.5).
   `list_sample` drops out of L1.
7. Policy patch (S3FIFO accessors), then the scripts and tests in §2.

## 10. Open questions

- **Q1 Putback after truncation.** Is "no mapping → native" enough for every path that re-adds
  a removed page? Check in the truncate torture test.
- **Q2 C1 clock. Decided 2026-12-08:** accept the shorter distances and recalibrate the window
  (§6). Managed-page accesses are not counted in `nonresident_age`. The options considered and
  the signals for revisiting are in §12.1.
- **Q3 `lru_lock` contention** with two or more workers (§7.7).
- **Q4 Metadata width.** Is 24 bits per field enough for the policies worth porting next? Bit 15
  is reserved.
- **Q5 Detach cost** on large cgroups (the drain walks every managed page once).
- **Q6 Backend selection.** A module parameter is simplest for the A/B. A per-attach flag from
  the loader would be cleaner long-term.
- **Q7 Fallback share.** Is the proportional split of the remaining budget enough, or should
  unmanaged pages be reclaimed first to protect the pages the policy manages? Decide from the
  measured `forced_pages`.
- **Q8 S3FIFO fallback order.** Take pages from each list in proportion to its `nr_pages`, or
  from the cold end of small first, as S3FIFO itself does?
- **Q9 S3FIFO window in the A/B. Decided 2026-12-08:** keep the same 4M window in both S3FIFO
  arms. FIFO is the pass test for the structure, the S3FIFO comparison is reported, and the
  window is recalibrated after the A/B. The options considered and the signals for revisiting
  are in §12.3.

## 11. Limits of this plan

- Line references come from the local F1 mirror; nothing has been compiled.
- The native-eviction shares in §3.8.1 come from F1 runs, not C1, and mix managed and unmanaged
  pages.
- The savings expected in Option A §9 and the review's §1.3 come from perf groups on older
  kernels. L1 removes the node lifecycle, the registry and list locks, part of the RCU work and
  the ready-node lookup. It keeps SRCU and a BPF call per hook, one callback per scanned page,
  and S3FIFO's repeated passes.

## 12. Decision log

Decisions taken on this plan, with the options considered, so they can be revisited if the
results are not what we hoped.

### 12.1 Q2: the C1 clock on the lruvec backend (decided 2026-12-08)

**The problem.** C1's ghost distances are measured on `nonresident_age`, which native code
advances on evictions and on activations. A page is activated when an inactive page that already
has `PG_referenced` is accessed again (`folio_mark_accessed`, `mm/swap.c:458`), and
`workingset_activation` then adds to the clock of the memcg and every ancestor. On L1, managed
pages must not be activated natively, because activation deletes the page and re-adds it at the
hot end of its policy list, which breaks FIFO order (§3.11). Skipping the activation raises the
question of whether the clock should still count those accesses.

**Options considered.**

| Option | What it means | For | Against |
|---|---|---|---|
| **A. Accept the shorter distances (chosen)** | For managed pages, skip `folio_activate`, `__lru_cache_activate_folio` and `workingset_activation`. The clock counts only evictions and refault activations, and the S3FIFO window is recalibrated on L1 | No work added to the access path, the path L1 is trying to make cheaper; no new counting rule to get right; the clock stays consistent within L1 | Distances are shorter than on C1, so the 4M window and the audit `c1_shadow_audit_20261127a` no longer apply on L1, and the window must be recalibrated. S3FIFO node and lruvec arms run on different clocks (Q9, §12.3) |
| B. Count accesses without moving the page | For managed pages, keep the clock update of `workingset_activation` but skip the move | Distances keep their C1 meaning, so the 4M window and the existing audit still apply; both S3FIFO arms share one clock | Managed pages never become active, so native's "count once per activation" doesn't carry over and a new counting rule is needed (for example, count when `PG_referenced` is found set, then clear it). Adds atomic updates, one per ancestor memcg, to those accesses |
| C. Keep native activation as today | Let managed pages be activated natively | No change to the clock or the access path | Activation moves the page to the hot end of its policy list on every promotion, so FIFO is no longer FIFO and the policy's order is lost |

**Decision.** Option A, by the user on 2026-12-08.

**What it changes in this plan.**

- §3.11: for managed pages, `folio_mark_accessed` only sets `PG_referenced`.
- §6: the window is recalibrated on L1 by repeating the audit's window analysis.
- Q9 (§12.3) follows from it: the two S3FIFO arms run on different clocks.

**When to revisit.**

1. **The clock costs hits** (signal 2 in §12.3): option C there is this decision's option B.
2. **Recalibration doesn't recover the loss.** With the recalibrated window, the S3FIFO lruvec arm
   still has clearly more device reads or refaults than the node arm, beyond run-to-run noise
   (about 1%). The shorter clock may be losing information that the accesses carried. Try B.
3. **No single window works.** The recalibrated window varies widely across traces or cgroup
   sizes, while the 4M window held up on C1. B restores the clock the existing audit measured.

### 12.2 Watchdog (decided 2026-12-08)

**The problem.** On L1, when the policy returns too few pages, the §3.8.1 fallback evicts from the
cold ends of the policy lists. That keeps the cgroup out of OOM, but nothing notices a policy that
fails persistently: it keeps costing callbacks and list walks under `lru_lock` with interrupts off
while the fallback does the evicting. `mm/vmscan.c:6882` has a TODO for a watchdog.

**Options considered.**

| Option | What it means | For | Against |
|---|---|---|---|
| **A. No watchdog for now (chosen)** | The fallback alone keeps reclaim moving; `forced_pages` is reported in the A/B | Each candidate stays one factor; no thresholds to guess before there is data; a watchdog firing during an A/B arm would make that arm meaningless; FIFO and S3FIFO don't need it | A buggy or stuck policy keeps its cost without automatic protection; outside experiments, someone has to notice it |
| B. Detaching watchdog, as a separate patch | Per memcg and time window, compare policy evictions with forced evictions. On a trigger, set a flag so reclaim skips the policy, and queue a work item that runs the §3.13 detach drain | Protects the system from a failing policy and removes its cost | The thresholds need data: some traces legitimately leave evictions to the kernel (up to 7.7% native share on hm_0 today), so tight thresholds would detach healthy policies; it must not race a user detach |
| C. Skipping watchdog | On a trigger, bypass the policy for a cool-down period, then try it again | Reversible and cheap | Pages stay on the policy lists, so the fallback keeps doing the work; the policy can flip between skipped and active |
| D. Watchdog inside the L1 patch | B or C, but in the same patch as L1 | One patch to build | Two factors in one candidate; a watchdog could hide exactly the regressions the A/B is meant to expose |

**Decision.** Option A, by the user on 2026-12-08.

**What it changes in this plan.**

- §1 and §8 list the watchdog as skipped; §3.8.1 describes the TODO without implementing it.
- §7.4: the "adds but never evicts" and "partial batch" torture tests must pass with the fallback
  alone, without an OOM kill.

**When to revisit.**

1. **Forced evictions are large in the A/B**, well above today's native share (median 0.6%,
   at most 7.7%). First find the cause, such as the link delay or the putback rules (§3.8.1). If a
   policy that keeps failing is the cause, consider B or C.
2. **The torture tests can't pass with the fallback alone**, for example because of long
   `lru_lock` holds or reclaim stalls under a policy that never evicts.
3. **L1 starts running policies beyond FIFO and S3FIFO**, such as newly ported ones, where a stuck
   policy is more likely.

### 12.3 Q9: the S3FIFO ghost window in the A/B (decided 2026-12-08)

**The problem.** After Q2, the S3FIFO node arm and lruvec arm differ in two ways:

- the structure, which the A/B is meant to measure;
- the C1 clock. On the node backend, managed pages are still activated natively, so
  `nonresident_age` counts their accesses. On the lruvec backend it doesn't (§3.11). The same
  refault therefore gets a shorter distance on L1, and the fixed 4M window sends more refaults to
  main.

FIFO never reads the ghost, so its node-vs-lruvec comparison changes only the structure.

**Options considered.**

| Option | What it means | For | Against |
|---|---|---|---|
| **A. Same window; FIFO decides (chosen)** | Both S3FIFO arms run the same ported object with the 4M window. FIFO node vs lruvec is the pass test for the structure. S3FIFO node vs lruvec is reported with the clock effect measured, not used as a pass test. The window is recalibrated as its own step after the A/B | Each comparison changes one factor; no instrumented run is needed before the A/B; the recalibration stays a separate change whose effect can be attributed | The S3FIFO lruvec arm runs with a window not tuned to its clock, so its hit ratio, device reads and extra CPU may understate what L1 can do. The 44–58% bar is read with that untuned window |
| B. Recalibrate first | Run the audit analysis on L1 before the A/B and give the lruvec arm the new window | The S3FIFO lruvec arm is closer to its best, and the bar is judged with a tuned window | The arms then differ in three ways (structure, clock, window); an instrumented L1 run delays the A/B; there is still no clean S3FIFO structure comparison |
| C. Revisit Q2 | On the lruvec backend, keep advancing `nonresident_age` for managed-page accesses without moving the page (option B in §12.1) | Both arms share one clock, so S3FIFO node vs lruvec changes one factor and the 4M window keeps its meaning | Ruled out by the Q2 decision (§12.1). It also needs a rule for which accesses count, since managed pages never become active, and adds the clock's atomic updates (one per ancestor memcg) to those accesses |
| D. Change the node backend's clock | Stop counting managed-page accesses on the node backend too | One clock for both arms, without touching L1's access path | The node arm no longer matches today's C1 kernel, so it stops being the reference; a second behaviour change in the same patch |

**Decision.** Option A, by the user on 2026-12-08.

**What it changes in this plan.**

- §7.6: FIFO node vs lruvec is the pass test for the structure. S3FIFO node vs lruvec is
  reported.
- §7.6 metrics: the clock effect is read from counters the C1 shadow build already has, which the
  loader prints on its `[S3FIFO shadow]` line. `shadow_hit` counts same-memcg refaults inside the
  window (sent to main) and `shadow_far` those beyond it. Refaults and device reads complete the
  picture. No extra instrumentation is added to performance rounds.
- §8: the window is recalibrated on L1 after the A/B and before the 26-trace rerun.
- **Recalibration method:** the audit build (`S3FIFO_GHOST_FIFO=1`, `S3FIFO_SHADOW_AUDIT=1`) on
  the lruvec backend, analysed as in `c1_shadow_audit_20261127a`. Its kernel ghost FIFO
  (`mm/cache_ext_ghost.c`) takes folios from the eviction hook's ctx, not from nodes, so it should
  run on L1 once the ported S3FIFO source builds in that mode. The smoke test (§7.3) checks that
  it loads.

**When to revisit.** Signals that option A was the wrong call:

1. **FIFO fails** the equivalence check (§7.5) or the structure pass test. Then the problem is the
   structure, not the clock, and Q9 doesn't matter until that is fixed.
2. **The clock costs hits.** The S3FIFO lruvec arm's `shadow_hit` share,
   `shadow_hit / (shadow_hit + shadow_far)`, is clearly higher than the node arm's, and its device
   reads or refaults are worse by more than run-to-run noise (about 1%). Move to B (recalibrate
   and rerun the S3FIFO arms) or reopen Q2 (C).
3. **S3FIFO misses the 44–58% bar while FIFO passes.** Before concluding that L1 isn't enough for
   S3FIFO, rerun the S3FIFO lruvec arm with the recalibrated window (B) to separate the window
   from the structure.
4. **The recalibrated window is far from 4M.** Then the A/B's S3FIFO numbers don't represent L1.
   Rerun the S3FIFO arms with the new window before the 26-trace rerun.

### 12.4 Reclaim: isolate in the walk, through an evict sink (decided 2026-12-09)

**The problem.** On L1 the walk runs under `lru_lock` (§3.8). When a callback returns EVICT, the
kernel can take the page off its list during the walk or later at the reclaim entry. It also has
to decide which code owns that step. The first L1 design isolated inline in the walker
(`ce_isolate`), which tied the walker to reclaim:

- the call struct mixed the BPF ctx, the walk target, reclaim's output list and the lock state;
- EVICT could only mean "isolate for reclaim";
- the fallback had to copy the isolation code or build a fake call struct;
- list accounting lived in two places (`ce_isolate` and the delete branch).

**Options considered.**

| Option | What it means | For | Against |
|---|---|---|---|
| A. Select in the walk, isolate later | On EVICT the kernel takes a reference and records A in `eviction_ctx`; A stays on its list. The reclaim entry takes `lru_lock` again, checks that A is still on the expected list, unlinks it, and passes the list to native reclaim; failed candidates drop their reference | The walker only selects; close to today's node-backend path | The check can't be done reliably: the home id stays in the state word when any isolator removes the page (§3.7), so only `PG_lru` proves ownership and the second lock hold just redoes isolation. In the gap, another reclaimer (kswapd and direct reclaim) can pick A again, wasting a slot and causing short returns and more fallback; A can also be moved or truncated. A reference held while A is still on the LRU makes compaction and migration fail on it. A second `lru_lock` hold per batch at least (today: one per candidate), while policy CPU per evicted page is the main loss. Per-candidate reference cleanup on every failure path |
| B. Isolate inline in the walker (first L1 design) | On EVICT the walker runs `folio_try_get`, `folio_test_clear_lru`, unlink, accounting, and appends to the call's isolated list | The decision and the ownership change happen in one lock hold; nothing to recheck; no second lock hold | The coupling listed above |
| **C. Isolate in the walk, through an evict sink (chosen)** | As B, but EVICT calls `ce_sink_take` on a sink that the reclaim entry owns. Four list helpers own the lists and their accounting | Keeps B's single lock hold. The walker has no reclaim code; one copy of the isolation protocol, shared with the fallback; accounting in one place; a later sink kind (for example, a move for policy switching) reuses the walker | One more struct and a switch per EVICT. Callbacks still run under `lru_lock` with IRQs off, and the per-CPU active call is still an implicit channel; both are also true of A and B |
| D. Hold `lru_lock` across all of `evict_folios` | Take the lock before calling the program; the walker only selects; isolate after the program returns, before unlocking | The walker only selects, and selection and isolation still share one lock hold | The whole BPF program runs under an IRQs-off lock, not just the walks; every kfunc it can call must follow the `lru_lock` deadlock rules; a policy that walks one list twice can pick a page twice |

**Decision.** Option C, by the user on 2026-12-09. The layers:

```text
layer          owns                                          doesn't know about
─────────────  ────────────────────────────────────────────  ───────────────────────────
list helpers   links, nr_pages, zone size (ce_lruvec_add,    BPF, reclaim
               ce_lruvec_del, ce_move, ce_to_native)
walker         walk order, max_iter, stop node, deferred     references, PG_lru, the
               bits, the view, ctx->folios_to_evict[]        reclaim list, scan_control
sink           what EVICT does to a page, under lru_lock     walk order, BPF
reclaim entry  the sink's list, the active call,             list internals
               reclaim_pages_with_stats
```

**What it changes in this plan.**

- §3.7: four helpers own list membership and accounting.
- §3.8: the call struct holds a sink instead of the isolated list (step 1); the walk saves the
  next page before each callback (step 3); EVICT goes to the sink, and the walker records only
  taken pages and refuses EVICT without a sink (step 4); the reclaim entry always passes its list
  to reclaim, whatever the program returned (step 5).
- §3.8.1: the fallback uses the same isolate sink, with no BPF call.
- §5 and §9: the new file holds the list helpers, the walker and the sink; work order updated.
- Proposal §4.5, §5.11, §5.12.2, §5.12.4, §5.13, §6, §7, §9 and §10 carry the code.

**When to revisit.**

1. **A sink kind needs more than a list operation.** Sinks run under `lru_lock` with IRQs off, so
   they can't sleep, allocate with `GFP_KERNEL` or take a lock that nests outside `lru_lock`. A
   kind that needs any of this must take the page under the lock and act after it is dropped,
   which is option A's shape and brings its problems back for that kind.
2. **The lock-hold diagnostic (§7.7) shows walks that are too long.** Shorten the walk or drop
   the lock between batches first. Taken pages are already off the list, so a lock break is safe
   with C. A doesn't help, because it walks under the same lock.
