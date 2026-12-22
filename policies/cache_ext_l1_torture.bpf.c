/*
 * cache_ext L1 torture policy (plan scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md §7.4).
 * FIFO admission and FIFO eviction, with three deliberately bad behaviours,
 * chosen by the loader before load (rodata):
 *
 *   mode 0 (never)    admits every watched folio, never evicts: the kernel
 *                     fallback must keep the cgroup out of OOM (forced_pages > 0)
 *   mode 1 (partial)  returns at most partial_limit folios per evict_folios call
 *                     (e.g. 8 of 32): the fallback runs on every shortfall
 *   mode 2 (lists)    init asks for nr_lists lists; with 8 the 8th new_list
 *                     returns 0 and attach must fail cleanly; with 7 repeated
 *                     attach/detach cycles must never run out of ids
 *
 * Test-only. Not an experiment policy.
 */
#include "vmlinux.h"
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>

#include "cache_ext_lib.bpf.h"
#include "dir_watcher.bpf.h"

char _license[] SEC("license") = "GPL";

#define L1T_MODE_NEVER 0
#define L1T_MODE_PARTIAL 1
#define L1T_MODE_LISTS 2
#define L1T_MAX_LISTS 8

const volatile __u32 torture_mode = L1T_MODE_NEVER;
const volatile __u32 partial_limit = 8;
const volatile __u32 nr_lists = 1;

static u64 main_list;

/* Read by the loader; plain increments are fine for a test. */
u64 t_init_calls;
u64 t_lists_created;
u64 t_first_failed_list; /* 1-based index of the first new_list returning 0 */
u64 t_added;
u64 t_add_failed;
u64 t_evict_calls;
u64 t_requested;
u64 t_returned;
u64 t_iter_errors;

static inline bool is_folio_relevant(struct folio* folio)
{
  if (!folio || !folio->mapping || !folio->mapping->host)
    return false;

  return inode_in_watchlist(folio->mapping->host->i_ino);
}

s32 BPF_STRUCT_OPS_SLEEPABLE(l1t_init, struct mem_cgroup* memcg)
{
  u32 want = torture_mode == L1T_MODE_LISTS ? nr_lists : 1;
  u32 i;

  t_init_calls++;
  if (want > L1T_MAX_LISTS)
    want = L1T_MAX_LISTS;
  for (i = 0; i < L1T_MAX_LISTS; i++)
  {
    u64 list;

    if (i >= want)
      break;
    list = bpf_cache_ext_ds_registry_new_list(memcg);
    if (!list)
    {
      t_first_failed_list = i + 1;
      return -1;
    }
    t_lists_created++;
    if (i == 0)
      main_list = list;
  }
  return 0;
}

static int l1t_evict_cb(int idx, struct cache_ext_list_node* a)
{
  if (!folio_test_uptodate(a->folio) || !folio_test_lru(a->folio) ||
      folio_test_writeback(a->folio))
    return CACHE_EXT_CONTINUE_ITER;
  return CACHE_EXT_EVICT_NODE;
}

void BPF_STRUCT_OPS(l1t_evict_folios, struct cache_ext_eviction_ctx* eviction_ctx,
                    struct mem_cgroup* memcg)
{
  struct cache_ext_iterate_opts opts = {
      .continue_list = CACHE_EXT_ITERATE_SELF,
      .continue_mode = CACHE_EXT_ITERATE_SKIP,
      .evict_list = CACHE_EXT_ITERATE_SELF,
      .evict_mode = CACHE_EXT_ITERATE_TAIL,
      .deferred_list = CACHE_EXT_ITERATE_SELF,
      .deferred_mode = CACHE_EXT_ITERATE_TAIL,
  };

  t_evict_calls++;
  t_requested += eviction_ctx->request_nr_folios_to_evict;
  if (torture_mode == L1T_MODE_NEVER)
    return;
  /* Partial: lower the request the walk stops at (eviction_ctx is writable). */
  if (torture_mode == L1T_MODE_PARTIAL &&
      eviction_ctx->request_nr_folios_to_evict > partial_limit)
    eviction_ctx->request_nr_folios_to_evict = partial_limit;
  if (bpf_cache_ext_list_iterate_extended(memcg, main_list, l1t_evict_cb, &opts, eviction_ctx) < 0)
    t_iter_errors++;
  t_returned += eviction_ctx->nr_folios_to_evict;
}

void BPF_STRUCT_OPS(l1t_folios_evicted, struct cache_ext_evicted_ctx* ectx)
{
}

void BPF_STRUCT_OPS(l1t_folio_added, struct folio* folio)
{
  if (!is_folio_relevant(folio))
    return;
  if (bpf_cache_ext_list_add_tail(main_list, folio))
    t_add_failed++;
  else
    t_added++;
}

SEC(".struct_ops.link")
struct cache_ext_ops l1t_ops = {
    .init = (void*)l1t_init,
    .evict_folios = (void*)l1t_evict_folios,
    .folios_evicted = (void*)l1t_folios_evicted,
    .folio_added = (void*)l1t_folio_added,
};
