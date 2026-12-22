# L1s1nf: l1s1 without the node backend, with folio callbacks, mode 1 only

2026-12-17, revised 2026-12-20 (l1s1 mode 1 verified; mode 0 removed, §5). Implemented locally
2026-12-21: patches, helper, scripts, tests and record, nothing compiled or run. See
[results/analysis/lruvec_l1s1nf/README.en.md](../results/analysis/lruvec_l1s1nf/README.en.md).

- **Base:** F1 + C1 + L1 + L1s1 (release `…-c1-l1s1`), with the l1s1 record at revision 1.
- **Proposed release:** `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf`, debug
  `…-l1s1nfdbg`.
- **Line numbers** refer to the F1 + C1 + L1 + L1s1 sources, as `scripts/lruvec_l1s1.py` builds
  them. `kernel/bpf/verifier.c` and `include/linux/btf_ids.h` are not touched by C1, L1 or l1s1;
  their line numbers are from `linux/`.

## 0. What l1s1 showed (the reason mode 0 goes)

All runs used the same `-l1s1` build (`2a570b75…`) or its debug build.

| Check | Result |
|---|---|
| Smoke `s1m0`, `s1m1`, `s1m2` (`-l1s1`) | PASS, all cases, in every mode |
| Torture `s1t_m2` (`-l1s1dbg`, mode 2) | PASS, all cases, including the order-function probes |
| A/B `shortfall1` (src2_0, prxy_0, proj_3; S3FIFO modes 0, 1, 2; 6 runs per arm) | Mode 1 vs mode 0: refaults −5.93%, −3.95%, −7.35% and device reads −1.32%, −0.80%, −0.62%, every one resolved (p = 0.0022). Forced pages per run: 5,688 → 1,456, 3,801 → 1,602, 26,630 → 4,872. CPU per request and throughput not resolved. Mode 2 vs mode 1: refault differences not resolved; src2_0 CPU per request +0.83% (p = 0.041). [Review](../results/analysis/l1_shortfall1_review/README.md) |
| A/B `l1s1_ab1` (7 traces; base, FIFO node/lruvec, S3FIFO node, mode 0, mode 1, C1 node) | S3FIFO mode 1 vs mode 0: refaults −5.10% (hm_0), −35.69% (prn_0), −6.11% (proj_3), −7.59% (prxy_0), −6.39% (src2_0), all resolved lower; src2_1 and web_0 unchanged. CPU per request not resolved on any trace. Analyzer `overall: pass`. [Review](../results/analysis/l1s1_ab1_review/README.md) |

Both reviews recommend mode 1 as the default. Two things have never run:
- **FIFO in mode 1:** both A/Bs ran FIFO only in mode 0.
- **The id-order control** (`s3fifo_lruvec_cap_idorder`): without it, mode 1's gain can't be split
  between the cap and the policy's list order.

## 1. Goal

1. **Delete the node backend completely.** That covers:
   - the per-folio `struct cache_ext_list_node`, the registry's node lists and hash;
   - `valid_folios_*`, node pinning, node migration, node sampling and the node reclaim loop;
   - the `cache_ext.backend` switch.

   Every cache_ext cgroup uses the L1 lruvec lists.
2. **Pass the folio itself to the list-walk callback**: `int fn(int idx, struct folio *folio)`.
   Policies read and write their per-folio values only through metadata kfuncs on the folio's
   state word. The per-CPU view node that L1 fills before each callback, and the delta write-back
   after it (`ce_call_with_view`, `cache_ext_l1_view`), go away.
3. **Make l1s1 node-free as well:**
   - the order kfunc (`bpf_cache_ext_list_set_forced_order`) keeps only its lruvec handle check;
   - the shortfall switch applies to every cache_ext cgroup, without a backend test.
4. **Remove shortfall mode 0** (§5): the forced walk is always capped at the shortfall and always
   follows the policy's list order. Mode 1, verified in §0, becomes the fixed behaviour. Mode 2
   stays as an opt-in.

## 2. What this gives up (decide before it is built)

1. **Same-boot node vs lruvec A/B.** L1 kept the node backend so one boot could alternate backends
   with the same loader (plan §1). That is how pilot1, pilot2, `shortfall1` and `l1s1_ab1`
   compare against the node backend.
   - On l1s1nf the `s3fifo_node`, `fifo_node` and `s3fifo_c1_node` arms can't run. The last one
     calls `folio_to_ready_node`.
   - Comparisons against the node backend move to the `-l1s1` kernel, across boots.
   - The comparisons that remain within l1s1nf (mode 1 vs mode 2, policy order vs id order) are
     all lruvec arms, so they still run on one boot.
2. **The mode-0 comparison point.** With mode 0 gone, l1s1nf can't reproduce the uncapped forced
   walk of L1 and l1s1 mode 0. That baseline exists only on `-l1` and `-l1s1`.
3. **Policies that use node-only kfuncs stop loading.** In `policies/`:

   | Policy | Node-only interface it uses |
   |---|---|
   | `a_dispatcher`, `a_arc`, `a_lfu`, `a_lru`, `a_fifo`, `a_s3fifo` (the multi-policy dispatcher family) | `list_pop`, `list_sample`, `list_iterate_scan`, `folio_to_node`, `node->metadata` |
   | `cache_ext_lfu`, `cache_ext_lhd`, `cache_ext_sampling`, `cache_ext_get_scan` | `list_sample`, `folio_to_node`, `node->metadata` (LHD also `node_set_metadata`) |
   | `cache_ext_mglru` | `folio_to_node`, `node->metadata` |
   | `cache_ext_mru` | `list_move` |

   On the lruvec backend these kfuncs already return `-EOPNOTSUPP` or NULL. So these policies
   don't work on L1 or l1s1 today either. Removing the node backend makes that permanent until
   lruvec versions of `list_sample`, `list_move` and `list_pop` exist (not part of this proposal).
   - **Ported here:** FIFO, S3FIFO (the shadow, id-order and audit builds) and the torture policy.
   - **The dispatcher family matters for the runtime-switching goal.** Porting it is the first
     follow-up if l1s1nf is adopted.
4. **The bit-0 tag stays in the state word** (decision of 2026-12-08). With no node pointers
   left, it marks "a word written by cache_ext": 0 is unmanaged, and an untagged nonzero value
   is a bug (`WARN_ON_ONCE`). The state-word layout and every L1 and l1s1 helper stay unchanged.

## 3. BPF interface after the change

### 3.1 Callback

```c
/* bpf_cache_ext_list_iterate{,_extended}(memcg, list, iter_fn, [opts,] ctx) */
int iter_fn(int idx, struct folio *folio);
/* returns CACHE_EXT_CONTINUE_ITER, CACHE_EXT_EVICT_NODE, CACHE_EXT_RETRY_LATER or
 * CACHE_EXT_STOP_ITER, unchanged (the EVICT_NODE name stays for source compatibility) */
```

- **What the program gets:** R2 is a trusted, non-NULL `struct folio *`.
  - It is valid only during the callback. The walker holds `lru_lock` and the folio is on this
    lruvec's policy list, so it can't be freed or move to another lruvec.
  - The program may read fields through BTF (`folio_test_dirty()` and friends in
    `cache_ext_lib.bpf.h`) and pass the pointer to kfuncs.
  - Writing folio fields is rejected: `struct folio` is not in cache_ext's `btf_struct_access`
    allow-list.
  - Storing the pointer is rejected: it is not a kptr.
- **What goes:** the callback no longer sees a node, so `a->folio` becomes `folio` and
  `a->metadata[i]` becomes the kfuncs in §3.2.
- **Sample callbacks** (`s64 score_fn(struct cache_ext_list_node *)`) are deleted together with
  `list_sample`.

### 3.2 Per-folio metadata (two signed 24-bit values in the state word, as in L1)

| Kfunc | Status |
|---|---|
| `int bpf_cache_ext_folio_meta_get(folio, idx, generation, s64 *val)` | Kept |
| `int bpf_cache_ext_folio_meta_set(folio, idx, value, generation)` | Kept |
| `int bpf_cache_ext_folio_meta_add(folio, idx, delta, cap, generation)` | Kept |
| `s64 bpf_cache_ext_folio_meta_add_return(folio, idx, delta, cap, generation)` | **New**. Returns the new value, or `CACHE_EXT_META_ERR` (`S64_MIN`) if `idx` is out of range or the folio is not this attach's. Five arguments, the kfunc limit. S3FIFO's main walk needs "decrement and test" in one step |
| `bpf_cache_ext_folio_set_metadata`, `bpf_cache_ext_folio_add_metadata`, `bpf_cache_ext_node_set_metadata`, `bpf_cache_ext_node_add_metadata` | Deleted (node-era interface) |

All of them are lock-free single-word `cmpxchg` loops on `folio->cache_ext_state`, safe under
`lru_lock`. The generation check compares the word's 8-bit epoch with the attach generation, as
L1 does now.

### 3.3 Other kfuncs

| Set | Kept | Deleted |
|---|---|---|
| list | `list_add`, `list_add_tail`, `list_admit_tail`, `list_del`, `list_iterate`, `list_iterate_extended` | `list_pop`, `list_move`, `list_iterate_scan`, `list_sample`, `list_sample_extended` |
| registry | `ds_registry_new_list`, `ds_registry_new_list_from_folio`, `policy_generation`, `list_set_forced_order` (l1s1) | — |
| handle | `folio_to_handle` and the other handle/memcg conversions, `admission_tracking_mask`, `folio_can_admit`, `folio_meta_*` | `folio_to_node`, `folio_to_ready_node`, the four node-era metadata kfuncs |
| map, ghost FIFO | All (`mm/cache_ext_ghost.c` has no node dependency) | — |

**`bpf_cache_ext_list_set_forced_order`** keeps its rules:
- only from the attaching task while `init` runs;
- once per attach;
- `-EPERM`, `-EALREADY`, `-EINVAL` and `-ENOENT` as in l1s1.

Every handle is now an lruvec handle, checked by `ce_handle_id()` through
`cache_ext_l1_forced_order()`. The node-handle branch and the "node backend stores nothing" case
go. With mode 0 removed (§5), a set order is always used by the forced walk.

**`struct cache_ext_eviction_ctx`** (`include/linux/mm_types.h`) loses `scores[32]` and
`nodes_to_evict[32]`, which only sampling and the node reclaim loop used. It keeps
`request_nr_folios_to_evict`, `nr_folios_to_evict` and `folios_to_evict[32]`. Policies access it
through CO-RE, so removing fields from the end needs no policy change.

## 4. Kernel changes by file (node removal and folio callbacks)

| File | Change |
|---|---|
| `include/linux/btf_ids.h` | Line 259: `BTF_TRACING_TYPE(BTF_TRACING_TYPE_CACHE_EXT_LIST_NODE, cache_ext_list_node)` becomes `BTF_TRACING_TYPE(BTF_TRACING_TYPE_FOLIO, folio)` |
| `kernel/bpf/verifier.c` | Iterate callback state (line 9235): R2 becomes the trusted folio (code below). Delete `set_cache_ext_list_sample_callback_state` (line 9269) and its two call sites (lines ~10715, ~11505) |
| `include/linux/mm_types.h` | In `struct page` and `struct folio`, the union `{ cache_ext_node; cache_ext_state; }` becomes the plain `unsigned long cache_ext_state;`, and `FOLIO_MATCH` follows. Forward declaration of `cache_ext_list_node` removed. The eviction ctx loses two fields (§3.3) |
| `include/linux/cache_ext.h` | Delete `struct cache_ext_list_node` and its state flags, `struct cache_ext_list`, the pin/migration/delete-ctx declarations, `struct sampling_options`, `cache_ext_folio_node()`, the backend enum and `cache_ext_is_callback_calling_kfunc_sample`. The registry struct is below. The l1s1 declarations (`cache_ext_l1_forced_order`, open/end init, counters) stay; `cache_ext_lruvec_fallback()` loses `bool cap` (§5) |
| `include/linux/memcontrol.h` | Delete `struct valid_folios_set`, `struct valid_folio`, the `valid_folios_*` declarations, `pn->valid_folios_set`, and the counters `cache_ext_node_alloc_fail_folios` and `cache_ext_node_api_calls` |
| `mm/memcontrol.c` | Delete `valid_folios_*` (lines ~318–520), `add_cache_ext_structures()` (line 5514) and the free in `free_mem_cgroup_per_node_info()`, and the two counter lines in the stat file. `memcg->cache_ext_valid` stays: it still marks a cache_ext cgroup for `get_cache_ext_ops()` |
| `mm/filemap.c` | Delete the `valid_folios_add()` call in `__filemap_add_folio()` (line 1014) and the `valid_folios_del*()` calls (lines 240, 242, 413). The delete-split split (`__filemap_remove_folio_begin()` and `cache_ext_delete_ctx`) only deferred node retirement, so it collapses to `__filemap_remove_folio()` |
| `mm/vmscan.c` (**user-owned; needs approval**) | Items below, and §5 |
| `mm/migrate.c` | Delete `cache_ext_migration_mapping_ready()` (line 411), `cache_ext_migration_begin()` (line 968) and `cache_ext_migration_end()` (line 990) and their definitions. L1's state-word copy in `folio_migrate_flags()` (line ~568) stays |
| `mm/cache_ext.c` | Delete the `backend` module parameter. Attach always prepares the lruvec lists; the MGLRU and 64-bit refusal stays. The l1s1 `open_init`/`end_init` around `ops->init` stay. Delete the `cache_ext_list_node` branch of `btf_struct_access` and the BTF lookup of that type |
| `mm/cache_ext_ds.c` | Items below |
| `mm/cache_ext_lruvec.c` | Delete `cache_ext_l1_view` and `ce_call_with_view()`. `ce_walk()` calls the program with the folio. Delete `cache_ext_folio_on_lruvec_backend()`. The "node left by a node-backend attach" checks in admit and `can_admit` become `WARN_ON_ONCE` (untagged nonzero word). `cache_ext_l1_forced_order()` stays; the forced walk changes in §5 |
| `mm/cache_ext_ghost.c`, `mm/swap.c`, `include/linux/mm_inline.h`, `mm/huge_memory.c` | No change. The L1 code there has no node branch |

**`mm/vmscan.c` items for node removal** (user-owned; need approval):
1. `cache_ext_isolate_and_reclaim()` (line 6969) calls `cache_ext_l1_reclaim()` only. The backend
   dispatch at line 6997 and `__cache_ext_isolate_and_reclaim()` (line 6851, the node pin loop,
   about 110 lines) are deleted. l1s1's `returned` out argument stays.
2. The keep path (line ~2334) loses its node branch. Only the state-word deferred mark remains.
3. `__remove_mapping()` drops `cache_ext_delete_ctx` and `valid_folios_del_finish()` (lines
   1507–1540).
4. l1s1's second-call condition (line 7189) drops
   `cache_ext_memcg_backend(...) == CACHE_EXT_BACKEND_LRUVEC`, and the switch's description
   drops "lruvec backend".

**`mm/cache_ext_ds.c` items:**
- Delete the node list implementation (lines ~28–1490: list alloc/free, node alloc/free/pin,
  migration, list ops, iterate, sample).
- Delete the node-era kfuncs (lines ~1983–2110, from the node-API comment and
  `bpf_cache_ext_folio_to_node` at 2004 to the old metadata kfuncs).
- In `bpf_cache_ext_list_set_forced_order` (line 1831), delete the backend read (line 1843) and
  the node-handle loop (line 1857).
- Every kept kfunc calls the L1 function directly, without the
  `cache_ext_folio_on_lruvec_backend()` test.
- Add `bpf_cache_ext_folio_meta_add_return` and trim the BTF sets (§3.3).
- Registry init, begin, close and `del_all` keep the generation, closing, `id_bitmap`, the ghost
  FIFO and the l1s1 order fields.
- About 1,550 of 2,425 lines go.

**Verifier, iterate callback** (`kernel/bpf/verifier.c`, `set_cache_ext_list_iterate_callback_state()`):

```c
	/* Set folio pointer: trusted for the callback, lru_lock held by the walker */
	callee->regs[BPF_REG_2].type = PTR_TO_BTF_ID | PTR_TRUSTED;
	__mark_reg_known_zero(&callee->regs[BPF_REG_2]);
	callee->regs[BPF_REG_2].btf = btf_vmlinux;
	callee->regs[BPF_REG_2].btf_id = btf_tracing_ids[BTF_TRACING_TYPE_FOLIO];
```

R1 (scalar index), R3–R5 (not initialised) and the return range 0..3 are unchanged.

**Walker** (`mm/cache_ext_lruvec.c`, `ce_walk()`):

```c
		cb_ret = fn(iter, (u64)(unsigned long)folio, 0, 0, 0);	/* was ce_call_with_view() */
		iter++;
```

**Registry** (`include/linux/cache_ext.h`):

```c
struct cache_ext_ds_registry {
	rwlock_t lock;
	u64 generation;			/* nonzero, boot-unique attach identity */
	bool closing;
	struct cache_ext_ghost_fifo __rcu *ghost_fifo;
	u8 id_bitmap;			/* list ids handed out in this attach */
	/* l1s1: forced-walk list order, settable once from init */
	struct task_struct* order_task;
	bool order_called;
	u32 forced_order;
};
```

**New kfunc** (`mm/cache_ext_ds.c`). `cache_ext_l1_meta_add()` gains an `s64 *newv` out argument
next to `oldv`, so the clamp is not repeated:

```c
#define CACHE_EXT_META_ERR S64_MIN
__bpf_kfunc s64 bpf_cache_ext_folio_meta_add_return(struct folio *folio, u32 idx, s64 delta,
						    s64 cap, u64 generation)
{
	s64 v;

	if (!folio || cache_ext_l1_meta_add(folio, idx, delta, cap, true, generation, NULL, &v))
		return CACHE_EXT_META_ERR;
	return v;
}
```

## 5. Removing shortfall mode 0

**Today in l1s1:**
- **mode 0:** the uncapped forced walk, with lists taken in proportion to size and any policy order
  ignored;
- **mode 1:** capped at the shortfall, in the policy's order;
- **mode 2:** mode 1 after one more policy call.

After this change, the capped, ordered walk is the only forced walk, and the switch only chooses
whether the second policy call runs.

### 5.1 `mm/vmscan.c` (user-owned; needs approval)

**The switch.** Default 1, only 1 and 2 accepted. A script that still writes 0 now fails with
`-EINVAL` instead of silently running something else:

```c
/* cache_ext shortfall: 1 (default) the forced walk takes at most what is still missing, from the
 * lists in the policy's order; 2 as 1, after asking the policy once more for the picks reclaim
 * kept. /sys/module/vmscan/parameters/cache_ext_shortfall_mode.
 */
static int cache_ext_shortfall_mode __read_mostly = 1;

static int cache_ext_shortfall_mode_set(const char *val, const struct kernel_param *kp)
{
	int v, ret = kstrtoint(val, 0, &v);

	if (ret)
		return ret;
	if (v != 1 && v != 2)
		return -EINVAL;
	WRITE_ONCE(cache_ext_shortfall_mode, v);
	return 0;
}

static const struct kernel_param_ops cache_ext_shortfall_mode_ops = {
	.set = cache_ext_shortfall_mode_set,
	.get = param_get_int,
};
module_param_cb(cache_ext_shortfall_mode, &cache_ext_shortfall_mode_ops,
		&cache_ext_shortfall_mode, 0644);
```

**`shrink_lruvec()`:**
- `shortfall_mode` is read only for the second call (`== 2`). The condition at line 7189 loses its
  backend test as well (§4).
- The forced-walk call (line 7227) drops its last argument:

```c
  if (nr[LRU_INACTIVE_FILE] && nr_reclaimed < remaining_to_reclaim)
    nr_reclaimed += cache_ext_l1_fallback_budget(lruvec, sc, &nr[LRU_INACTIVE_FILE],
                                                 remaining_to_reclaim - nr_reclaimed);
```

**`cache_ext_l1_fallback_budget()`** loses `bool cap` and calls
`cache_ext_lruvec_fallback(lruvec, share, goal, sc, &scanned)`. Its refund rule is unchanged.

### 5.2 `mm/cache_ext_lruvec.c`, `cache_ext_lruvec_fallback()`

The `cap` argument goes, and the two places that tested it now always apply:

```c
	/* Set once at init and cleared at detach, so one read per call. */
	u32 order = memcg ? READ_ONCE(cache_ext_ds_registry_from_memcg(memcg)->forced_order) : 0;
	...
		batch = min(batch, goal - reclaimed);	/* > 0: loop condition */
```

- **With an order set** (S3FIFO with `S3FIFO_FORCED_ORDER=1`): lists are taken strictly in that
  order, as in mode 1.
- **Without one** (FIFO, the id-order build, any policy that sets none): the proportional split by
  list size stays, now on capped batches. With one list, as for FIFO, it simply takes the missing
  pages from that list's cold end.
- **The comment** describing `@cap` and "shortfall modes 1 and 2" is rewritten to say the walk is
  always capped.
- **The detach drain:** a forced walk during the drain was capped only when the mode was 1 or 2.
  It is now always capped.

### 5.3 `include/linux/cache_ext.h`

`cache_ext_lruvec_fallback()` is declared without `bool cap`.

### 5.4 What it changes in behaviour

- **S3FIFO:** nothing against verified mode 1. It is the same code path.
- **FIFO:** its forced walk is now capped. That has never been run:
  - FIFO's cold end is its own next victim, so the choice of folios doesn't change;
  - only the overshoot goes, so more of FIFO's evictions come from its own policy calls;
  - expect equal refaults and device reads, and fewer forced pages. §7 checks it.
- **Torture `never_evict`:** the policy evicts nothing, so the forced walk does all reclaim, now
  capped. Every pass still meets its goal, and `forced_pages_gt_0` still holds.

## 6. Policy changes

The l1s1nf policy patch applies on top of the C1, L1 and l1s1 policy patches.

**`cache_ext_lib.bpf.h`:**
- the list kfunc declarations take `int (*iter_fn)(int idx, struct folio *folio)`;
- add `bpf_cache_ext_folio_meta_add_return` and
  `#define CACHE_EXT_META_ERR (-9223372036854775807LL - 1)`;
- delete the declarations of the removed kfuncs.

**FIFO and torture:** only the callback signature changes. The torture policy keeps l1s1's
order-function probes.

```c
static int bpf_fifo_evict_cb(int idx, struct folio *folio)
{
	if (!folio_test_uptodate(folio) || !folio_test_lru(folio) || folio_test_writeback(folio))
		return CACHE_EXT_CONTINUE_ITER;
	return CACHE_EXT_EVICT_NODE;
}
```

**S3FIFO.** l1s1's order call in `init` (small, then main; `S3FIFO_FORCED_ORDER`) stays, and
`policy_generation` is the global the policy already reads in `init`.
- Delete `evict_main()` and `bpf_s3fifo_score_main_fn()`. They are the unused `list_sample` path;
  every build already warns that `evict_main` is unused.

```c
static int bpf_s3fifo_score_small_fn(int idx, struct folio *folio)
{
	s64 freq;

	if (!folio_test_uptodate(folio) || !folio_test_lru(folio) || folio_test_writeback(folio))
		return CACHE_EXT_RETRY_LATER;
	if (bpf_cache_ext_folio_meta_get(folio, 0, policy_generation, &freq))
		return CACHE_EXT_RETRY_LATER;		/* not this attach's: leave it */
	if (folio_test_dirty(folio))
		freq += S3FIFO_DIRTY_FREQ_PENALTY;
	if (freq > 1) {
		bpf_cache_ext_folio_meta_set(folio, 1, 1, policy_generation);	/* promoted */
		return CACHE_EXT_CONTINUE_ITER;
	}
	return CACHE_EXT_EVICT_NODE;
}

#define MAIN_ITER_FN(id)                                                              \
  static int bpf_s3fifo_score_main_iter_fn_##id(int idx, struct folio *folio)         \
  {                                                                                   \
    s64 freq;                                                                         \
    if (!folio_test_uptodate(folio) || !folio_test_lru(folio) ||                      \
        folio_test_writeback(folio))                                                  \
      return CACHE_EXT_RETRY_LATER;                                                   \
    freq = bpf_cache_ext_folio_meta_add_return(folio, 0, -1, S3FIFO_META_MAX,         \
                                               policy_generation);                    \
    if (freq == CACHE_EXT_META_ERR)                                                   \
      return CACHE_EXT_RETRY_LATER;                                                   \
    if (folio_test_dirty(folio))                                                      \
      freq += S3FIFO_DIRTY_FREQ_PENALTY;                                              \
    return freq < id ? CACHE_EXT_EVICT_NODE : CACHE_EXT_CONTINUE_ITER;                \
  }
```

- **`S3FIFO_META_MAX`** is the 24-bit maximum (`(1 << 23) - 1`). The decrement never reaches the
  cap, so it only bounds the call.
- **Error handling:** today the view hands the callback whatever the word holds. Lists are empty at
  attach, so every folio on them has this attach's epoch, and `RETRY_LATER` on `-ENOENT` should
  never happen. The torture checks count it.
- **Unchanged:** `folio_accessed` (`meta_add`, cap 3), `folios_evicted` (`meta_get` of index 1)
  and `folio_added` (`can_admit`, `admit_tail`).

**Builds** (as in `lruvec_l1s1.py build-policies`):
- kept: `s3fifo_shadow_l1`, `s3fifo_shadow_l1_idorder`, `s3fifo_audit_l1`, `fifo`, `torture` and
  the torture wrappers;
- dropped: `s3fifo_shadow_c1` (§2.1).

## 7. Expected behaviour against l1s1 mode 1

- **Decisions:** identical for S3FIFO in mode 1 and mode 2.
  - The callback reads and changes the same values.
  - Concurrent `folio_accessed` increments are kept in both versions: l1s1 adds the view's delta
    back; l1s1nf changes the word atomically per call.
- **FIFO:** the forced volume changes from mode 0 to the capped walk (§5.4). FIFO's choice of
  folios doesn't.
- **CPU per callback:**
  - l1s1: a 64-byte `memset` of the per-CPU view, two field extractions, and a `cmpxchg`
    write-back when a value changed.
  - l1s1nf: one or two kfunc calls, each a load or a `cmpxchg` on the same word.
  - Expected roughly neutral, possibly slightly lower; it has to be measured.
  - The page-cache add and delete paths lose their node-binding branch, a small saving per folio.
- **Memory:** unchanged for cache_ext cgroups (L1 allocates no nodes). The registry shrinks.

## 8. Validation

**Before l1s1nf, on the running `-l1s1`.** These answer the two gaps in §0 and give the reference
the l1s1nf runs are compared with:
- **FIFO in mode 1:** add a `fifo_lruvec_cap` arm (FIFO object, backend 1, mode 1) to
  `run_l1_ab.sh` and run it against `fifo_lruvec` (mode 0) on hm_0, web_0 and src2_1. Expect
  equal refaults and device reads, and fewer forced pages.
- **The id-order control:** `s3fifo_lruvec_cap_idorder` against `s3fifo_lruvec_cap` on src2_0,
  prxy_0 and proj_3. This splits mode 1's gain between the cap and the policy order. The order
  stays in l1s1nf either way. The result decides whether the order kfunc earns its place, or
  whether the cap alone is enough.

**Local** (no host):
- exact forward and reverse patch check on copies, on top of the l1s1 stack;
- unit tests: a copy of `test_l1s1_reclaim` for the l1s1nf sources, covering:
  - the walker calling a stub callback with the folio;
  - `meta_add_return` values and errors;
  - the admit `WARN` on an untagged word;
  - the order kfunc with lruvec handles only;
  - the forced walk with no `cap` argument (the old mode-0 cases now expect capped batches);
  - the switch setter rejecting 0 and 3.

**tashi123** (each step approved and run by the user):
1. **Object compile** of the changed files, then the full build of `-l1s1nf` and `-l1s1nfdbg`.
2. **Policy build and verifier load.** The verifier change is the main risk.
   - Smoke loads FIFO, S3FIFO shadow, S3FIFO id-order and S3FIFO audit.
   - Add a negative object, `l1s1nf_reject.bpf.o`, whose callback writes `folio->flags`. Its
     loader must report a verifier rejection.
3. **Smoke and torture**, with `--shortfall-mode 1` and `2`:
   - the `b1` smoke cases;
   - the torture suite on `-l1s1nfdbg`, without the backend-0 cases;
   - the torture order probes still expect 0, -114, -1;
   - check that writing `0` to the switch is refused.
4. **Equivalence against l1s1 mode 1, across boots:** S3FIFO lruvec on `-l1s1` in mode 1 against
   `-l1s1nf`, and FIFO against the `fifo_lruvec_cap` reference from the first step.
   - Traces src2_1, hm_0 and web_0, with the settle runner's conditions.
   - Device reads and refaults within 1%.
   - CPU per request reported. Cross-boot drift is larger than same-boot drift, so use at least
     4 runs per arm per boot.
5. **Same-boot arms on `-l1s1nf`:** `s3fifo_lruvec` (mode 1), `s3fifo_lruvec_retry` (mode 2) and
   `s3fifo_lruvec_cap_idorder`.
   - They should reproduce the matching `-l1s1` results.
   - The node arms of `l1s1_ab1` are the node reference (cross-boot, reported only).

## 9. Scripts (shared files need the owner's agreement)

- **New `scripts/lruvec_l1s1nf.py` and `scripts/build_install_lruvec_l1s1nf.sh`**, modelled on the
  l1s1 ones.
  - The stack is C1, L1, l1s1, l1s1nf.
  - `shortfall --set` accepts 1 and 2; `verify` reports the mode, expecting 1 unless an arm sets 2.
  - The `backend` command goes, and `verify` runs without the backend parameter, which no longer
    exists in `/sys/module/cache_ext/parameters/`.
  - A record in `results/analysis/lruvec_l1s1nf/`.
- **`run_l1_ab.sh`:**
  - on `-l1s1nf`, the arms are `base`, `fifo_lruvec`, `s3fifo_lruvec`, `s3fifo_lruvec_retry` and
    `s3fifo_lruvec_cap_idorder`;
  - every arm runs in mode 1 except `s3fifo_lruvec_retry` (mode 2);
  - `s3fifo_lruvec_cap` is the same as `s3fifo_lruvec` there, so it is dropped on that kernel;
  - no backend setting; `same_kernel` without the backend field;
  - the manifest check also requires the l1s1nf policy patch.
- **`analyze_l1_ab.py`:**
  - on `-l1s1nf`, the per-arm mode table follows the runner;
  - `s3fifo_lruvec` joins the arms whose forced walk must take from the first list;
  - the l1s1 "against mode 0" shortfall verdict doesn't apply; the comparisons are mode 2 vs
    mode 1 and policy order vs id order;
  - backend 1 implied, and `node_api_calls` absent (already read with default 0).
- **`l1_checks.py`:**
  - on `-l1s1nf`, `--shortfall-mode` accepts 1 and 2 (default 1);
  - the mode-0 check `no_forced_first_scanned` goes;
  - drop the `b0` smoke cases and skip the backend write in `run_case()`.
- **For the first step of §8 on `-l1s1`:** the `fifo_lruvec_cap` arm (one entry in each of the
  runner's and analyzer's arm tables).

## 10. Order and approvals

1. **One kernel patch on F1 + C1 + L1 + L1s1, in this order:**
   1. the interface (verifier, walker, `meta_add_return`, policies);
   2. the deletions (node DS, `valid_folios`, migration hooks, node reclaim, backend switch, the
      l1s1 node branches);
   3. the mode-0 removal (§5);
   4. the eviction-ctx trim.

   Plus one policy patch, with record, helper and tests as for l1s1.
2. **Approvals:**
   - the `mm/vmscan.c` items in §4 and §5.1;
   - building, installing, rebooting and every run on tashi123.
3. **Mode 2** stays as an opt-in because it was adopted against mode 0 but showed no resolved gain
   over mode 1, at +0.83% CPU per request on src2_0. Removing it too would delete:
   - the second policy call;
   - the `returned` out argument;
   - the `retry_*` counters;
   - the switch itself.

   That is a separate decision.
4. **Follow-ups not in this proposal:**
   - lruvec versions of `list_sample`, `list_move` and `list_pop`;
   - porting the dispatcher family (`a_*`) and the sampling policies;
   - the `lru_lock` plan, if the measurement in plan §7.7
     ([OPTION_A_L1_STRUCTURE_FIRST.en.md](OPTION_A_L1_STRUCTURE_FIRST.en.md)) calls for it,
     with callbacks unchanged.
