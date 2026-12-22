# L1 reclaim shortfall: ask the policy again, force only what is missing

2026-12-15. It is addressed to whoever owns the L1 patch on tashi123. It replaces the earlier
draft `L1_FORCED_CLOCK_PROPOSAL.en.md`, whose PG_referenced idea is kept as an option in §9.

**Status:** implemented locally as the l1s1 increment on L1, built as its own kernel `...-l1s1`.
- Files, local validation and the steps on tashi123 are in
  [results/analysis/lruvec_l1s1/README.en.md](../results/analysis/lruvec_l1s1/README.en.md).
- The L1 patch, the L1 record and the installed `-l1` kernel are unchanged.
- Nothing has been compiled or run.
- Where the implementation settled a detail differently, this text follows the implementation.

Revisions, same day:
- The capped walk takes lists in an order the policy sets, instead of a weighted random start.
- The order is set by one kfunc call, allowed only from the policy's `init` and only once per
  attach.
- The kfunc checks list handles in each backend's own format.
- Implementation:
  - the init window is tied to the attaching task;
  - S3FIFO declares the kfunc strongly and fails the attach if the call fails;
  - the kernel is a separate `-l1s1` build.

## 1. Problem

On the lruvec backend, the S3FIFO arms refault more than the node arms. Pilot2
(`results/blocks/l1_ab_pilot2`, 50% cgroups, 6 runs per arm, mean per run):

| Trace, policy | Refaults, node | Refaults, lruvec | Range, node | Range, lruvec |
|---|---|---|---|---|
| src2_0, S3FIFO | 26,312 | 28,115 (+6.9%) | 26,166–26,499 | 27,831–28,363 |
| prxy_0, S3FIFO | 23,125 | 24,077 (+4.1%) | 23,086–23,191 | 23,746–24,558 |
| src2_0, FIFO | 61,504 | 61,570 (+0.1%) | | |
| prxy_0, FIFO | 91,416 | 91,434 (0%) | | |

On src2_0 the extra refaults added 1,446 read I/Os per run (+1.4%). At about 31 µs of wait
per read, that is about 0.045 s per run, about half of the 0.089 s of CPU the lruvec backend
saves for S3FIFO on that trace.

The cause is the forced walk, `cache_ext_lruvec_fallback` (`mm/cache_ext_lruvec.c`). It has two
separate faults.

### 1.1 How a pass comes up short

In `shrink_lruvec` (cgroup reclaim, budget mode 1), the policy is asked for
`min(budget, remaining)`. Here `budget` is `nr[LRU_INACTIVE_FILE]` at the current priority and
`remaining` is what the reclaim call still needs. Let `k` be the policy's picks that reclaim kept
(almost all dirty: `keep_dirty_pages`).

- **Case A, budget >= remaining.** The policy is asked for `remaining`. The shortfall is `k`.
  The leftover budget is `budget - (remaining - k)`, which at lower priorities is much larger
  than `k`.
- **Case B, budget < remaining.** The policy is asked for `budget`. The leftover budget is `k`.
  The shortfall is `remaining - budget + k`. With `k = 0` nothing is left, and the forced walk does
  not run. These are most of the 8,801 short passes (`fallback_calls`) per run on src2_0.

When the leftover is not 0 and the pass is short, `cache_ext_l1_fallback_budget` calls the forced
walk:
- `nr_to_scan` is the leftover times managed/total. Nearly all file pages are managed on L1, so
  it is about the leftover.
- `goal` is the shortfall.

### 1.2 Fault 1: choice

The walk takes folios from the cold end of each policy list, in proportion to list size, with no
BPF call and no access check. The S3FIFO call just before it stopped at the same cold end, so the
walk evicts the folios S3FIFO would examine next, including ones it would keep:
- main-list folios with freq > 0;
- small-list folios with freq > 1.

On the node backend the native inactive-list scan fills the shortfall instead. It only reaches the
inactive tail, and the kernel's activation protects folios that were accessed twice or refaulted.
L1 turns that activation off for managed folios (the `mm/swap.c` hunk).

### 1.3 Fault 2: volume

The walk works in batches of `min(nr_to_scan - scanned, 32)` and checks the goal only between
batches. In case A it takes up to 32 folios when `k` are missing. Pilot2, mean per run:

| Trace, policy | Policy picks reclaim kept (`k`) | Forced evictions | Ratio | Policy short returns |
|---|---|---|---|---|
| src2_0, S3FIFO | 2,216 | 6,325 | 2.9× | 0 |
| prxy_0, S3FIFO | 2,681 | 3,898 | 1.5× | 0 |
| src2_1, S3FIFO | 793 | 3,090 | 3.9× | 41 |
| src2_0, FIFO | 2,715 | 8,361 | 3.1× | 0 |
| prxy_0, FIFO | 3,682 | 6,537 | 1.8× | 0 |
| src2_1, FIFO | 484 | 1,168 | 2.4× | 0 |

- On src2_1, S3FIFO had 99 short passes per run and 3,090 forced evictions, so at least 31 per
  pass that ran the walk.
- The policy did not run out of candidates. Except for S3FIFO on src2_1 (41 short returns per
  run), every shortfall came from picks that reclaim kept.
- Overshoot does not change how many folios a run evicts. It frees pages early, and later
  reclaim calls then need fewer. What it changes is who picks: on src2_0, about 4,100 of the
  6,325 forced evictions per run are folios the policy would otherwise have chosen.

FIFO is the control. Its cold end is its own next victim, so forcing changes nothing for FIFO
refaults, whatever the volume.

## 2. Proposal

One switch, `cache_ext_shortfall_mode`, in `mm/vmscan.c` next to `cache_ext_budget_mode`:

| Mode | Behaviour |
|---|---|
| 0 (default) | Current code path |
| 1 | Cap the forced walk at the shortfall, taking from lists in the policy's order (§3) |
| 2 | Ask the policy once more, then the capped forced walk (§3, §4) |

Both changes act only on cgroups on the lruvec backend. The node backend is unchanged in every
mode. The policy interface gains one function, which a policy may call once, from `init`, to set
the order of its lists (§3.2).

```
shrink_lruvec, cgroup on the lruvec backend
  policy call 1: request min(budget, remaining)
    |
    +-- goal met ------------------------------------------> done (as now)
    +-- policy returned short -----------------------------> forced walk
    +-- policy returned all, reclaim kept k
          |
          mode 2: policy call 2: request min(shortfall, leftover, k)
          |   +-- goal met --------------------------------> done
          |   +-- still short -----------------------------> forced walk
          mode 0/1 ----------------------------------------> forced walk

forced walk: mode 0    batches of up to 32, lists in proportion to size
             modes 1/2 batches capped at the goal, lists in the policy's order
```

## 3. Change A: cap the forced walk (modes 1 and 2)

### 3.1 Batch

In `cache_ext_lruvec_fallback`, with a new `bool cap` argument:

```c
		unsigned long batch = min_t(unsigned long, nr_to_scan - scanned,
					    SWAP_CLUSTER_MAX);

		if (cap)
			batch = min(batch, goal - reclaimed);	/* > 0: loop condition */
```

L1 admits only order-0 folios, so folios and pages are the same count.

With the cap, a pass forces at most the missing pages:
- case A: at most `k`;
- case B: at most the leftover, which is `k`.

Over a run, forced evictions are at most the kept picks plus any policy short returns: at most
about 2,216 on src2_0 instead of 6,325.

If a forced folio is itself kept (dirty), the loop runs another batch, as now. It stops at
`nr_to_scan` scanned, at `goal` reclaimed, or when nothing was visited.

### 3.2 List order, set by the policy

The walk visits lists in id order. Mode 0 gives each list `DIV_ROUND_UP(batch * left[id], total)`,
which for a batch of 32 is close to proportional to list size. With the cap, batches are often 1 or
2 pages, and the first non-empty list gets every take. Ids are handed out lowest first
(`cache_ext_l1_new_list`), and S3FIFO creates its main list before its small list (line 295 of the
built source,
`results/analysis/lruvec_l1/policies_r2_w4000000/s3fifo_shadow_l1/policies/cache_ext_s3fifo.bpf.c`).
So without an order, a capped walk would always take from S3FIFO's main list.

Only the policy knows which of its lists holds the folios it would evict next. So the policy sets
the order, once, in its `init` callback. The capped walk follows it strictly: it takes from the
first list in the order until one of these happens:
- the batch is done;
- the list is empty;
- the list's visit budget for this pass (`left[id]`) is used up.

It then moves to the next list.

**Interface.** One new kfunc, in the same set as `bpf_cache_ext_ds_registry_new_list`
(`cache_ext_registry_ops`), so the same programs can call it:

```c
/* Set the forced walk's list order for this attach: lists[0] is taken from
 * first, unnamed lists follow in id order. Only from the policy's init, and
 * only once per attach.
 */
__bpf_kfunc int bpf_cache_ext_list_set_forced_order(struct mem_cgroup *memcg,
						    const u64 *lists, u32 lists__sz);
```

The `__sz` suffix makes the verifier check that `lists` points to `lists__sz` readable bytes. The
kfunc then checks the array itself:
- `lists__sz` must be a multiple of 8;
- `n = lists__sz / 8` must be between 1 and `CE_NR_LISTS - 1`;
- no handle may repeat.

**Only during init, only once.** `bpf_cache_ext_reg` runs under `cgrp->bpf.cache_ext_sem`. It
calls `cache_ext_ds_registry_begin_generation`, then `ops->init`, and the ops pointer is published
after it returns. New fields in `struct cache_ext_ds_registry`, written under `reg->lock`:
- `struct task_struct *order_task`: the attaching task while `ops->init` runs, NULL otherwise.
  - Set by a new `cache_ext_ds_registry_open_init(memcg)` just before `ops->init`.
  - Cleared by `cache_ext_ds_registry_end_init(memcg)` as soon as `ops->init` returns, whether
    init succeeded or failed.
  - Also cleared by `begin_generation` and `del_all`.
  - Registry kfuncs are also open to tracing and syscall programs. Comparing with `current` keeps
    any of them from using up the policy's one call during the window.
- `bool order_called`: cleared by `begin_generation`, set by the first call.
- `u32 forced_order`: cleared by `begin_generation` and by `del_all`, together with `id_bitmap`. An
  order never carries over to the next policy's lists.

A call from any other task, or when no init is running, returns `-EPERM`. A call after the first
returns `-EALREADY`. The first call closes the window whether it succeeds or not, so a policy gets
exactly one attempt per attach.

**Handles differ by backend.** `bpf_cache_ext_ds_registry_new_list` returns a different kind of
handle on each backend, so the kfunc picks the check by `READ_ONCE(registry->backend)`, as
`new_list` and the iterate kfuncs already do.
- **lruvec:** `CE_HANDLE(generation, id)`. It is checked with `ce_handle_id()`, which verifies this
  attach's generation and that the id was handed out. That function is static in
  `mm/cache_ext_lruvec.c`, so the kfunc calls a new L1 helper,
  `cache_ext_l1_forced_order(reg, lists, n, &order)`, which checks every handle and builds the
  order.
- **node:** the address of a `struct cache_ext_list`. `ce_handle_id()` cannot check it, because it
  would read the pointer's low bits as an id and the rest as a generation. It is checked with
  `cache_ext_ds_registry_get(registry, handle)`, the hash lookup every node-backend kfunc uses.
  - The node backend has no forced walk, so nothing is stored.
  - The call still checks the handles and uses up the one attempt. The same policy code behaves the
    same on both backends, and a bad handle shows up on either.

**Steps in the kfunc:**
1. A NULL `memcg` returns `-EINVAL`.
2. Check the array and every handle without holding `reg->lock`, and remember the first error.
   - `cache_ext_ds_registry_get` takes `reg->lock` for reading itself. It would deadlock if called
     while the same CPU holds the lock for writing.
   - `ce_handle_id` reads the generation and `id_bitmap` with `READ_ONCE`.
3. Take `reg->lock` for writing, then check:
   - if `order_task` is not `current`, return `-EPERM`;
   - if `order_called` is set, return `-EALREADY`;
   - otherwise set `order_called`. From here on, the window is closed even if step 2 found an error.
4. If step 2 found no error and the backend is lruvec, store the order with
   `WRITE_ONCE(reg->forced_order, order)`. The order holds all 7 ids, 4 bits each: the named lists
   first, in the given order, then the rest in id order. 0 means no order.
5. Release the lock. Return 0, or step 2's error.

Between steps 2 and 4 the handles cannot go stale. Lists are created only by the policy's init in
this window, and the window is held under `cache_ext_sem`.

Because the order is fixed at init, a policy cannot change it while attached. Changing it takes a
re-attach.

**S3FIFO**, in `init` after both lists exist:

```c
#if S3FIFO_FORCED_ORDER
  {
    /* Only from init, once per attach; a failure fails the attach. */
    u64 order[2] = { small_list, main_list };
    int order_ret = bpf_cache_ext_list_set_forced_order(memcg, order, sizeof(order));

    if (order_ret)
    {
      bpf_printk("cache_ext: init: set_forced_order failed: %d\n", order_ret);
      return order_ret;
    }
  }
#endif
```

- **Declaration:** the kfunc is declared with a plain `__ksym` in `cache_ext_lib.bpf.h`. An l1s1
  build therefore fails to load on a kernel without it, instead of silently running in id order.
  The runner also refuses an l1s1 build on the `-l1` kernel.
- **Make flag:** `S3FIFO_FORCED_ORDER` defaults to 1; set it to 0 to build without the call.
- **Failure:** a failed call fails the attach. A capped arm without its order would otherwise
  measure id order under the order's name.

**Walk**, in `cache_ext_lruvec_fallback`:

```c
	u32 order = cap && memcg ?
		READ_ONCE(cache_ext_ds_registry_from_memcg(memcg)->forced_order) : 0;
	...
		for (step = 0; step < CE_NR_LISTS - 1 && total && done < batch &&
		     visited < SWAP_CLUSTER_MAX; step++) {
			id = order ? (order >> (4 * step)) & 0xf : step + 1;
			want = order ? batch - done
				     : DIV_ROUND_UP(batch * left[id], total);
			/* rest of the body unchanged */
			if (order && !step)
				first_scanned += done;	/* this batch, first list */
		}
	...
	/* at the end, next to forced_scanned and forced_pages */
	atomic64_add(first_scanned, &memcg->cache_ext_reclaim_stats[
			 CACHE_EXT_RECLAIM_forced_first_scanned]);
```

- **Mode 0:** with the cap off, `order` is 0 and the loop is the current one, so a policy's order
  has no effect.
- **No order set:** a policy that sets no order gets id order under the cap, lowest id first. A
  policy with more than one list should set an order.
- **Cost:** one call to `cache_ext_ds_registry_from_memcg` and one load per forced walk, plus a
  shift per list visited. There is no random draw, no extra folio visit, and no change to how long
  the lock is held. The policy makes one kfunc call per attach.

### 3.3 Budget

`cache_ext_l1_fallback_budget` passes `cap` through. Its refund rule is unchanged:
- **goal met:** the full share is deducted, so the native loop is not restarted;
- **short:** only the scanned credit is deducted.

## 4. Change B: ask the policy again (mode 2)

### 4.1 Where and when

This goes in the C1 cache_ext block of `shrink_lruvec`, as a new hunk in the L1 patch. It sits
after the mode-1 deduction and before the "reclaim OK" early return. The second call is made only
if all of these hold:
- mode 2, and the cgroup is on the lruvec backend;
- the first call ran (`cache_ext_active`);
- the pass is still short (`nr_reclaimed < nr_to_reclaim`);
- the policy returned every page asked (`returned >= cache_ext_target`). If it returned short, it
  has nothing more to give in this pass;
- reclaim kept some of them (`returned > cache_ext_reclaimed`);
- budget is left (`nr[LRU_INACTIVE_FILE] > 0`).

The request is `min(nr_to_reclaim - nr_reclaimed, nr[LRU_INACTIVE_FILE], returned - reclaimed)`,
which is `k` in both case A and case B. The second call replaces exactly the picks reclaim
refused, inside the same scan budget. The budget-limited part of a case-B shortfall goes to the
next priority, as now.

### 4.2 Code

`cache_ext_isolate_and_reclaim` gets an out argument for the pages the policy returned. Its only
caller is `shrink_lruvec` (`mm/vmscan.c:7029`).

```c
static noinline unsigned long cache_ext_isolate_and_reclaim(struct lruvec* lruvec,
                                                            unsigned long nr_to_evict,
                                                            struct scan_control* sc,
                                                            bool* active,
                                                            unsigned long* returned)
  ...
  *returned = 0;			/* before the early return */
  ...
    *returned = stats.count[CACHE_EXT_RECLAIM_returned_pages];
```

The switch, next to `cache_ext_budget_mode`:

```c
static int cache_ext_shortfall_mode __read_mostly;
module_param(cache_ext_shortfall_mode, int, 0644);
MODULE_PARM_DESC(cache_ext_shortfall_mode,
                 "cache_ext lruvec backend shortfall: 0 legacy, 1 cap forced walk, 2 ask policy again then cap");
```

It appears as `/sys/module/vmscan/parameters/cache_ext_shortfall_mode`. Values other than 1 and 2
mean 0.

The second call:

```c
static unsigned long cache_ext_retry(struct lruvec* lruvec, struct scan_control* sc,
                                     unsigned long* budget, int budget_mode,
                                     unsigned long request)
{
  struct mem_cgroup* memcg = lruvec_memcg(lruvec);
  unsigned long reclaimed, returned;
  bool active;

  reclaimed = cache_ext_isolate_and_reclaim(lruvec, request, sc, &active, &returned);
  if (!active)
    return 0;
  if (budget_mode == 1 || budget_mode == 2)
    *budget -= min(*budget, reclaimed);
  atomic64_inc(&memcg->cache_ext_reclaim_stats[CACHE_EXT_RECLAIM_retry_calls]);
  atomic64_add(request, &memcg->cache_ext_reclaim_stats[CACHE_EXT_RECLAIM_retry_requested]);
  atomic64_add(reclaimed, &memcg->cache_ext_reclaim_stats[CACHE_EXT_RECLAIM_retry_pages]);
  return reclaimed;
}
```

In `shrink_lruvec`:

```c
  int shortfall_mode = READ_ONCE(cache_ext_shortfall_mode);
  unsigned long cache_ext_returned;
  ...
  cache_ext_reclaimed =
      cache_ext_isolate_and_reclaim(lruvec, cache_ext_target, sc,
                                    &cache_ext_active, &cache_ext_returned);
  if (cache_ext_active)
  {
    nr_to_reclaim = remaining_to_reclaim;
    nr_reclaimed += cache_ext_reclaimed;
    if (budget_mode == 1 || budget_mode == 2)
      nr[LRU_INACTIVE_FILE] -= min(nr[LRU_INACTIVE_FILE], cache_ext_reclaimed);

    /* cache_ext L1: picks that reclaim kept leave a shortfall. Ask the
     * policy once more, inside the same budget, before forcing.
     */
    if (shortfall_mode == 2 &&
        cache_ext_memcg_backend(lruvec_memcg(lruvec)) == CACHE_EXT_BACKEND_LRUVEC &&
        nr_reclaimed < nr_to_reclaim && nr[LRU_INACTIVE_FILE] &&
        cache_ext_returned >= cache_ext_target &&
        cache_ext_returned > cache_ext_reclaimed)
      nr_reclaimed += cache_ext_retry(lruvec, sc, &nr[LRU_INACTIVE_FILE], budget_mode,
                                      min3(nr_to_reclaim - nr_reclaimed,
                                           nr[LRU_INACTIVE_FILE],
                                           cache_ext_returned - cache_ext_reclaimed));

    if (!proportional_reclaim && nr_reclaimed >= nr_to_reclaim)
    ...	/* unchanged from here */
```

The fallback call at the end of the block passes `cap = shortfall_mode == 1 || shortfall_mode == 2`
into `cache_ext_l1_fallback_budget`. The forced walk runs only on lruvec-backend cgroups, so
the backend check is already implied there.

### 4.3 Counters

Add `X(forced_first_scanned) X(retry_calls) X(retry_requested) X(retry_pages)` after
`X(forced_pages)` in `include/linux/cache_ext.h`. They appear as new lines in
`memory.cache_ext_reclaim_stat`.

`forced_first_scanned` is the part of `forced_scanned` that came from the first list of a set
order (§3.2): for S3FIFO, the small list. Pilot2 has no record of which list forced folios came
from.

The existing per-call counters include the second call:
- `calls`, `requested_pages`, `returned_*`, `submitted_*`, `reclaimed_pages` and `keep_*`. Subtract
  `retry_*` to get first-call figures.
- `fallback_calls` counts passes still short after the second call.
- `retry_requested - retry_pages` is what the second call failed to reclaim, mostly picks that were
  dirty again.

## 5. Bounds and what does not change

- **Mode 0** is the current code path, on both backends. It ignores any list order a policy has
  set.
- **Node backend:** unchanged in every mode.
- **BPF interface:** one kfunc is added (§3.2), callable only from `init` and only once per
  attach. Existing policies load and behave as before; under the cap they get id order. The second
  call is an ordinary `evict_folios` call with a smaller request.
- **S3FIFO's size counters:** taking from small first keeps them right. Forced evictions go through
  S3FIFO's `folios_evicted` callback like any other eviction, and the callback debits main or small
  by the folio's promotion flag.
- **Calls per pass:** at most one extra policy call per `shrink_lruvec` pass. Its request is at
  most `k`, which is at most the first request.
- **Budget:** both calls are deducted from the same `nr[LRU_INACTIVE_FILE]`. The forced walk gets
  what is left, as now.
- **Kept picks are not offered again.** S3FIFO uses `evict_mode = CACHE_EXT_ITERATE_TAIL`, so the
  L1 walker records the hot end of the same list for each pick, and a kept pick goes back there.
  The second call starts from the cold end, past them. Bit 12 also marks them for the next walk.
- **S3FIFO state:** the second call decrements freq on the main-list folios it visits, like any
  call. S3FIFO's own design is to keep walking until it has enough victims, so this is closer to
  the algorithm than forcing.
- **Writeback feedback:** each call runs `cache_ext_reclaim_feedback`. With cgroup v2 and
  `CONFIG_CGROUP_WRITEBACK=y` (`linux/.config:197`), `writeback_throttling_sane()` is true, so
  the feedback only wakes the flusher. A second call in a pass adds no throttling sleep.
- **Detach drain:** with no published policy the second call does not run. The capped forced walk
  works as in mode 1. The drain runs before `del_all`, while the list ids still mean the same
  lists, so a forced walk during the drain still uses the policy's order. `del_all` then clears
  it together with `id_bitmap`.

## 6. Risks

1. **CPU of the second call.**
   - On src2_0, S3FIFO lruvec costs 0.078 µs per request above the base kernel, which is
     122 ms per run over 17,227 calls.
   - Even if all of it were eviction work (it also includes the access hooks), an average call
     costs at most about 7 µs.
   - At most 2,216 second calls per run (one per pass with kept picks) gives at most about 16 ms
     per run. Compare the 89 ms lruvec saves against node.
   - The 4,100 overshoot folios per run move to ordinary policy calls, about 130 more calls of 32.
   - Measured by CPU per request.
2. **The second call picks dirty folios again.** With the dirty penalty, S3FIFO's small list
   still evicts dirty folios with freq 0 (freq + 1 = 1, not > 1). On write-heavy src2_0 some of
   the second call's picks will be kept too. The forced walk then covers that part, capped.
   Measured by `retry_requested - retry_pages`.
3. **The list order is a new eviction rule.** Mode 0 splits forced takes by list size. For S3FIFO,
   small first:
   - **should help:** S3FIFO evicts mostly from small, where most folios have been seen only once.
     Main holds folios that were accessed again;
   - **forces out folios S3FIFO would promote:** small-list folios with freq ≥ 2 are ones S3FIFO
     would move to main;
   - **shifts S3FIFO's balance:** draining small lowers `small_list_size`, so S3FIFO's own walk
     chooses main more often (`small >= cache/15 || main <= 2 * small` picks small);
   - **is unmeasured:** `forced_first_scanned` will show where forced folios came from;
   - **default:** a policy with more than one list that sets no order gets id order under the cap,
     lowest id first.
4. **FIFO.** For FIFO the second call picks the same folios the forced walk would, so mode 2 only
   adds calls, and mode 1 changes only how many are forced. Keep FIFO arms in mode 0 for the
   structure and equivalence verdicts unless the mode is being tested.

## 7. Expected results

| Trace | Forced evictions, mode 0 | Mode 1 | Mode 2 | Refaults, mode 2 |
|---|---|---|---|---|
| src2_0 | 6,325 | ≤ about 2,200 | well below mode 1 | in or below the node range (26,166–26,499) |
| prxy_0 | 3,898 | ≤ about 2,700 | well below mode 1 | in or below the node range (23,086–23,191) |
| proj_3 | not in pilot2 | | | main check: CPU per request not higher |

- **Mode 2 refaults:** they can fall below node, because node still evicts 3,074 (src2_0) and
  4,881 (prxy_0) folios per run without the policy choosing them.
- **Mode 1 refaults:** fewer forced evictions, chosen by list order instead of by the policy's
  rule. Expect part of the gap closed. For S3FIFO, mode 1 combines the cap with small first. The
  four main arms cannot separate the two; the optional arm in §8 can.
- **`retry_calls`:** at most the kept count (about 2,200 on src2_0, about 2,700 on prxy_0).
- **Elapsed:** better by at most about 0.5% on src2_0, below the noise. Judge by refaults and read
  I/Os.

**Adopt mode 2 if:**
- S3FIFO lruvec in mode 2 has fewer refaults and read I/Os than in mode 0, on src2_0 and prxy_0
  (6 vs 6 runs, exact Mann–Whitney);
- CPU per request in mode 2 is not resolved higher than in mode 0 on any trace, proj_3 included;
- the smoke suite passes in modes 1 and 2.

If mode 2 fails only on CPU, adopt mode 1 if it resolves fewer refaults than mode 0 and its CPU
per request is not resolved higher.

## 8. Test plan

1. Build the kernel with the switch (default 0) and the kfunc, as its own release `...-l1s1`
   (`scripts/build_install_lruvec_l1s1.sh`).
   - `build_install_lruvec_l1.sh` refuses to overwrite the existing `-l1` archive and install, so
     a same-named build is not possible.
   - Keeping `-l1` installed also keeps pilot2's kernel bootable.
2. Build the policies with `scripts/lruvec_l1s1.py build-policies` into a new directory, for
   example `results/analysis/lruvec_l1s1/policies_w4000000`. Leave `policies_r2_w4000000`
   unchanged.
   - `s3fifo_shadow_l1` keeps its name and make arguments, so the node and lruvec arms still use
     one object.
   - Check that `s3fifo_lruvec` in mode 0 on `-l1s1` matches pilot2 within its run-to-run spread.
     Mode 0 ignores the order, so it should.
3. Check the kfunc's rules before any A/B run:
   - **Unit tests,** in the style of the L1r1 tests (C functions extracted from the patched source,
     with stubbed locks). Cases:
     - a call outside init returns `-EPERM`;
     - a second call returns `-EALREADY`;
     - a bad, repeated or wrong-backend handle returns an error and still closes the window;
     - a node-backend call stores nothing;
     - the ordered walk takes from the first list until the batch, the list or `left[id]` runs
       out.
   - **On the kernel:** the torture policy can call the kfunc twice in `init` and once from
     `evict_folios`, and count the return codes. Expected: 0, `-EALREADY`, `-EPERM`.
4. Run the smoke suite in modes 0, 1 and 2 (`l1_checks.py smoke --shortfall-mode N`), and the
   torture suite on `-l1s1dbg`.
   - `forced_pages_gt_0` holds in every mode. Its case uses a policy that returns nothing or
     returns short, and the second call runs only when the policy returned everything asked.
5. A/B at 50%, where the penalty was measured:
   - arms:
     - `s3fifo_node`;
     - `s3fifo_lruvec` (mode 0);
     - `s3fifo_lruvec_cap` (mode 1);
     - `s3fifo_lruvec_retry` (mode 2);
     - optional: `s3fifo_lruvec_cap_idorder` (mode 1, built with `S3FIFO_FORCED_ORDER=0`, so main
       first). Against `s3fifo_lruvec_cap`, it shows what the order adds over the cap alone;
   - traces: src2_0, prxy_0, proj_3. proj_3 is a target trace, read-heavy (87% of bytes), not in
     pilot2. On the node backend in the C1 50% runs, its fallback evicted about 25,000 folios per
     run;
   - 3 cycles.

   Done locally:
   - `run_l1_ab.sh`:
     - on `-l1s1` it sets `cache_ext_shortfall_mode` per arm, records it in the verify record
       and checks it, as it does for `backend`;
     - node arms run in mode 0;
     - the optional arm uses the `s3fifo_shadow_l1_idorder` variant of the same build.
   - `analyze_l1_ab.py`:
     - the new arms, compared against `s3fifo_lruvec` and `s3fifo_node`, with Mann–Whitney tests
       on refaults and device reads;
     - the mode and order checks;
     - the §7 adopt rule as a reported `shortfall` verdict.
   - `l1_checks.py`: `--shortfall-mode`, and the torture order probes.
   - The S3FIFO and torture calls are in a separate l1s1 policy patch on top of the L1 one.
   - `scripts/tests`: `test_l1s1.py` and `test_l1s1_reclaim.py` (`.c`) for step 3.

   ```bash
   bash scripts/run_l1_ab.sh --run-id shortfall1 --policy-build results/analysis/lruvec_l1s1/policies_w4000000 --traces src2_0,prxy_0,proj_3 --arms s3fifo_node,s3fifo_lruvec,s3fifo_lruvec_cap,s3fifo_lruvec_retry --cycles 3 --execute
   ```

## 9. Alternatives considered

- **Weighted random start for the capped walk.** Each batch starts at a list drawn with probability
  `left[id] / total`, then goes round the ids.
  - On average it keeps mode 0's split by list size, so mode 1 would change only how many folios
    are forced.
  - It needs no interface change. The draw costs tens of nanoseconds per batch, and it can be taken
    before the lock.
  - It knows nothing about what the lists mean. The policy-set order replaces it, because the
    policy knows which list holds the folios it would evict next.
- **A per-list rank, settable at any time.** This was the first version of the order interface.
  - It needs one call per list, and the order could change while a forced walk reads it.
  - Setting the whole order in one call, only during init, keeps it fixed for the whole attach.
  - It also leaves one moment where the handles must be valid: the init window, under
    `cache_ext_sem`.

- **PG_referenced second chance in the forced walk** (the earlier draft). When the forced walk
  meets a folio with `PG_referenced` set, it clears the bit and moves the folio to the hot end
  instead of taking it.
  - Facts that still hold:
    - buffered reads set the bit (`mm/filemap.c:2875,2888`) right after the cache_ext
      `folio_accessed` hook;
    - buffered writes do not (`FGP_WRITEBEGIN` has no `FGP_ACCESSED`,
      `include/linux/pagemap.h:594`);
    - on the L1 path only `folio_check_references` (`mm/vmscan.c:1629`) clears it, so it means
      "read since admission";
    - for a clean folio, S3FIFO's first-round keep implies the bit is set, but not the reverse.
  - It needs no BPF call. It protects more folios than S3FIFO would, it doesn't reduce the
    volume, it forces CLOCK order on every policy, and it costs rotations on read-heavy traces.
  - It can be added later inside the capped walk, if mode 2 still leaves a measurable forced
    volume.
- **Deferred bits 12 and 13.** Reclaim sets these when it keeps a dirty or writeback folio.
  - They say nothing about access, so using them cannot reduce refaults.
  - Skipping marked folios in the forced walk (read without clearing, counted as scanned) would
    only save repeated takes of folios reclaim keeps. That is at most `forced_scanned -
    forced_pages`, about 1,160 per run on src2_0 in mode 0.
- **Reading the policy's metadata in the kernel.** In S3FIFO, `metadata[0]` is the access count
  (0 to 3) and `metadata[1]` marks promotion to main. FIFO uses neither.
  - Their meaning is private to the policy. A generic rule would need a new BPF interface.
  - The kernel cannot age them without changing the policy's own state.
  - Asking the policy (mode 2) gets the same decision through the existing interface.
