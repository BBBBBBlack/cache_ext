# Option A L1：实现提案

2026-12-08。本文仅为提案：尚未实现、编译或运行。它将 [L1 计划](OPTION_A_L1_STRUCTURE_FIRST.md)落实为具体代码改动；已对照本地镜像中的 F1 源码（`linux/`、`policies/`）和 C1 补丁（`patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1.patch` 及其 `_policy.patch`）。范围、验证和决策仍以计划为准（计划 §7、§8、§12）；本文说明如何实现。

- **基线：**F1 + C1，版本 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1`。
- **拟议版本：**`6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1`。
- **行号：**对应 F1 镜像。C1 会改变 `mm/filemap.c` 中 `folio_added` 附近及 `mm/workingset.c` 的行号；实际补丁基于 F1 + C1。
- **代码块是草图：**它们确定名称、数据布局和锁规则，尚未编译，编写补丁时仍可能变化。§5.13 的 `mm/vmscan.c` 草图用于审阅；补丁块尚未编写。

## 1. 概述

- 按计划制作**一个内核补丁和一个策略补丁**。新增代码主要放在 `mm/cache_ext_lruvec.c`；现有文件增加小型入口；用户持有的 `mm/vmscan.c` 需要四处小修改及一次机械性重构（§5.13）。
- Lruvec 后端每页可省去：对进入 `cache_ext*` cgroup 的每页分配 node 并通过 RCU 释放；接纳、删除和迁移时的 registry 写锁；node pin/unpin 原子操作及每个回收候选的一次独立 `lru_lock` 获取；已接管页的原生活跃化和相关时钟更新（Q2）。
- 仍保留：每个钩子的 SRCU 和一次 BPF 调用、每个被扫描页一次回调、S3FIFO 的多轮遍历（计划 §11）。源码核对发现需要对计划作七项修正（§3）。

## 2. 当前 node 后端如何工作

### 2.1 哪些 cgroup 使用 cache_ext

`mem_cgroup_css_online` 只为名称以 `cache_ext` 开头的 cgroup 设置 `memcg->cache_ext_valid`（`mm/memcontrol.c:5710–5717`）。其他 cgroup 的 `get_cache_ext_ops` 返回 NULL（`:266`）；blocks 测试中的 `cache_ext_blocks_policy` 符合命名条件。在这样的 cgroup 中，`__filemap_add_folio` 会对**每个**新加入 page cache 的页调用 `valid_folios_add`（`mm/filemap.c:1003–1005`），无论是否已 attach 策略、策略是否需要该页。

### 2.2 一个页面在 node 后端的生命周期

| 事件 | 当前代码 | 锁、分配和原子操作 |
|---|---|---|
| 加入 page cache | `valid_folios_add`（`mm/memcontrol.c:339`）：分配 `cache_ext_list_node`，接入 `registry->all_nodes`，发布 `folio->cache_ext_node` | `kzalloc(GFP_NOWAIT)`、关中断的 registry 写锁、`all_nodes_lock` |
| 接纳（`folio_added`） | FIFO：`bpf_cache_ext_list_add_tail` → `cache_ext_ds_registry_get` → `__cache_ext_list_add_impl`（`mm/cache_ext_ds.c:385`）；S3FIFO：`bpf_cache_ext_list_admit_tail`（`:438`） | 句柄查找时的 registry 读锁，接链时的写锁 |
| 加入 LRU | `folio_add_lru` → per-CPU 批次 → `lru_add_fn`（`mm/swap.c:163`）→ 原生 inactive 链表 | 每批最多 15 页，共用一次 `lru_lock` |
| 访问 | S3FIFO：`folio_to_ready_node`，再原子增加 `node->metadata[0]`（`policies/cache_ext_s3fifo.bpf.c:364–381`）。原生路径在第二次访问时调用 `folio_activate`，继而 `workingset_activation` | node 缓存行；活跃化批次与 `lru_lock`；每级祖先 memcg 一次原子更新 |
| 选取被驱逐页 | `cache_ext_list_iterate_extended`（`mm/cache_ext_ds.c:775–986`）；EVICT pin node（`folio_try_get` 和 `pin_count`），并按 `evict_mode` 移动 | 最多遍历 4097 个回调期间持有关闭中断的 registry 写锁 |
| 隔离被驱逐页 | pin 循环（`mm/vmscan.c:6818–6860`），再调用 `cache_ext_isolate_pinned_folio`（`:6728–6770`） | 每候选获取一次 `lru_lock`；unpin 原子操作 |
| 回收 | `reclaim_pages_with_stats`（`mm/vmscan.c:3068`）→ `shrink_folio_list` | 与原生回收相同 |
| 从 page cache 删除 | `folios_evicted` 钩子，再进入 `valid_folios_del_begin`（`mm/memcontrol.c:389`） | registry 写锁、`all_nodes_lock`、`kfree_rcu` |
| 迁移 | 文件系统回调前后调用 `cache_ext_migration_begin/end`（`mm/migrate.c:955–985`、`mm/cache_ext_ds.c:173–308`） | 两次 registry 写锁 |

已接管页同时挂在策略链表和原生链表上，因此原生回收也可以按原生 LRU 顺序淘汰它们（计划 §3.8.1）。

## 3. 对计划的七项修正

1. **Registry 已限制链表数量。**`CACHE_EXT_REGISTRY_MAX_ENTRIES` 为 5（`include/linux/cache_ext.h:310`），由 `cache_ext_ds_registry_new_list`（`mm/cache_ext_ds.c:1672`）执行。计划 §3.2 说没有上限。Lruvec 后端若有 8 个槽位、7 个可用编号，其可容纳链表反而多于 node 后端。
2. **S3FIFO 不调用 `list_sample`。**`s3fifo_evict_folios` 调用基于 `list_iterate_extended` 的 `evict_small` 或 `evict_main_iter`（`policies/cache_ext_s3fifo.bpf.c:353–362`）；采样版 `evict_main`（`:202–220`）未使用。因此 L1 不需实现 `list_sample` / `list_sample_extended`，可在 lruvec 后端返回 `-EOPNOTSUPP`；相应缩减计划 §3.5 和实施顺序第 6 步。
3. **仅在 `__page_cache_release` 清除状态字会漏掉大部分释放。**回收页由 `shrink_folio_list` 释放，不经过它；批量释放经过 `release_pages`（`mm/swap.c:975`）。所有释放页都经过 `free_pages_prepare`（`mm/page_alloc.c:1075`），计划的文件清单需加入它（§5.6）。
4. **Detach 不能先拼接链表再遍历清状态。**若两步之间释放 `lru_lock`，并发 `lruvec_del_folio` 可能看到一个已在原生链表上的页仍有策略所属编号，进而破坏 `nr_pages`。必须每批移动页面，并在同一次持锁中清除各状态字（§5.11）。
5. **没有已发布策略时也要运行 fallback。**ops 已取消发布、drain 尚未完成时，仍有已接管页；但 `if (cache_ext_active)` 内的 SHORT 分支不会执行。只要 lruvec 仍有已接管页，就要运行计划 §3.8.1 的预算拆分（§5.13）。
6. **迁移事务不需修改 `mm/migrate.c`。**`cache_ext_migration_mapping_ready/begin/end` 读取 `src->cache_ext_node`（`mm/cache_ext_ds.c:173–308`）；经过格式标签检查（§5.12.1），状态字会被视为“没有 node”，这些步骤不执行。只需让 `folio_migrate_flags` 复制状态字。
7. **两项计划改动无需在原定位置写代码。**保留页通过 `lruvec_add_folio` 放回，其分支会清 `PG_active`，因此 `mm/vmscan.c` 不需另写“映射页活跃化规则”。drain 可从 `bpf_cache_ext_unreg`（`mm/cache_ext.c:199`）运行；`kernel/bpf/bpf_struct_ops.c` 已在 `synchronize_srcu`（`:936–942`）之后调用它，所以也无需修改该文件。

## 4. 数据结构

### 4.1 状态字

`struct page`（`include/linux/mm_types.h:196`）和 `struct folio`（`:332`）：

```c
union {
	struct cache_ext_list_node *cache_ext_node;	/* bit 0 clear: node backend */
	unsigned long cache_ext_state;			/* bit 0 set: lruvec backend */
};
```

`FOLIO_MATCH(cache_ext_node, cache_ext_node)`（`:388`）仍检查偏移。`include/linux/cache_ext.h` 中的字段宏对应计划 §3.3：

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

Lruvec 后端仅在 `CONFIG_64BIT` 下构建；另一项 `static_assert` 检查 `CE_META_SHIFT(1) + 24 == BITS_PER_LONG`。辅助函数：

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

**更新规则：**每次更新都使用 `try_cmpxchg` 循环，标签位清除时停止。更新绝不能生成无标签的非零字，否则 node 后端会把它当指针解引用。标记位也不使用普通 `set_bit`：若另一条路径刚把状态清零，设置位 12 就会留下形似 node 指针的 `0x1000`。所属编号只在接纳（页面进入任何 LRU 批次前，§5.12.3）、页面挂链时的 `lru_lock` 下，或清除状态字时变化。拥有页面 LRU 状态的代码在 `lru_lock` 下或 `free_pages_prepare` 中使用 `WRITE_ONCE(word, 0)` 清除；并发 `cmpxchg` 使用者随后针对零值失败并重试。

### 4.2 每个 lruvec

在 `struct lruvec` 末尾，即 `include/linux/mmzone.h:618–644` 的 `pgdat` 后增加：

```c
#define CE_NR_LISTS 8
struct cache_ext_lruvec {
	struct list_head lists[CE_NR_LISTS];	/* [0] unused; head = hot, tail = cold */
	unsigned long	 nr_pages[CE_NR_LISTS];
	bool		 enabled;		/* under lru_lock */
	u8		 epoch;			/* generation & 0xff; set before enabled */
};
```

约 200 字节。把 `epoch` 放在这里，使接链分支只需从已访问的 lruvec 结构读一次，而不必沿 lruvec → memcg → registry 查找。

### 4.3 Registry 字段

由 `cache_ext_ds_registry_from_memcg`（`mm/cache_ext_ds.c:1656`）返回、位于 `memcg->nodeinfo[0]` 的 registry 增加：

```c
	u8 backend;	/* CACHE_EXT_BACKEND_NODE (0) or _LRUVEC (1), from the last attach */
	u8 id_bitmap;	/* lruvec backend: ids handed out in this attach; bit 0 unused */
```

两字段在 attach 和 `new_list` 时于 `registry->lock` 下写入；读取时与原本相同路径读取的 `generation` 一样，使用 `READ_ONCE`。

### 4.4 链表句柄

当前句柄是 `struct cache_ext_list` 的地址，每次链表 kfunc 都在 registry 读锁下通过哈希查找解析（`cache_ext_ds_registry_get`，`mm/cache_ext_ds.c:1692`）。Lruvec 后端的句柄改为编码 attach 代数及链表编号：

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

无需锁和哈希；旧 attach 的句柄因代数变化而失效，对应当前 `list->retired` 的效果。策略将句柄当不透明 `u64`（如 FIFO 的 `main_list`，S3FIFO 的 `main_list`、`small_list`），因此无需修改。代数来自整个启动周期的序列（`mm/cache_ext_ds.c:1617`），移位后仍有 61 位。

### 4.5 当前回收调用及回调视图

```c
struct cache_ext_l1_call {
	struct cache_ext_eviction_ctx ctx;	/* BPF sees &call->ctx */
	struct lruvec *lruvec;
	struct mem_cgroup *memcg;
	struct list_head isolated;
	unsigned long nr_isolated;		/* pages */
	bool in_walk;				/* a walker holds lru_lock */
};

DEFINE_PER_CPU(struct cache_ext_l1_call *, cache_ext_l1_active);
DEFINE_PER_CPU(struct cache_ext_list_node, cache_ext_l1_view);
DEFINE_PER_CPU(struct folio *, cache_ext_l1_adding);	/* §5.7, §5.12.3 */
```

**Ctx 验证：**回收入口在禁止迁移期间，围绕 `ops->evict_folios` 设置 `cache_ext_l1_active`（§5.13）。接收 ctx 的 lruvec 后端 kfunc 必须确认 `this_cpu_read(cache_ext_l1_active)` 指向包含该 ctx 的调用，否则返回 `-EINVAL`。这也涵盖经 `bpf_cache_ext_handle_to_ctx`（`mm/cache_ext_ds.c:1879`）重建的 ctx 和 NULL ctx；目前的 `iterate_extended` 在 EVICT 时会解引用 NULL。

**防死锁：**walker 持有 `lru_lock` 时设置 `in_walk`，从 walker 回调调用会拿同一锁的 kfunc（如 `list_del`）应返回 `-EDEADLK`。当前 `mm/cache_ext_ds.c:902` 的 TODO 也指出 registry 锁存在同类风险。

**视图：**回调收到的是视图而非真实 node。`folio` 和 `metadata[0..1]` 从页面读出并做符号扩展，其余字段清零。回调后将非零 metadata 差值饱和累加回状态字（§5.12.4）。

## 5. 按文件划分的改动

### 5.1 `include/linux/mm_types.h`

采用 §4.1 的 union。`struct cache_ext_eviction_ctx`（`:1392`）保持布局不变，策略的 BTF 因此不变。Lruvec 后端的 `nodes_to_evict[]` 保持 NULL。

### 5.2 `include/linux/mmzone.h`

在 `struct lruvec` 末尾增加 `struct cache_ext_lruvec` 和成员 `ce`（§4.2）。

### 5.3 `include/linux/cache_ext.h`

加入状态字宏和辅助函数（§4.1）、`enum { CACHE_EXT_BACKEND_NODE, _LRUVEC }`、registry 字段（§4.3）、`struct cache_ext_l1_call`（§4.5）及 `mm/cache_ext_lruvec.c` 的函数声明。

在 `CACHE_EXT_RECLAIM_STATS`（`:32–62`）中加入 `X(forced_scanned)` 和 `X(forced_pages)`；无需额外代码，它们就会出现在 `memory.cache_ext_reclaim_stat` 中（`mm/memcontrol.c:6925–6937`）。`node_api_calls` 在回收之外计数，因此采用每 memcg 一个 `atomic64_t`，在列表后输出，类似 `cache_ext_node_alloc_fail_folios`（`include/linux/memcontrol.h:384`）。

### 5.4 `include/linux/mm_inline.h`

在 `lruvec_add_folio`（`:318`）、`lruvec_add_folio_tail`（`:332`）、`lruvec_del_folio`（`:346`）顶部、`lru_gen_*` 调用之后增加分支：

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

**全部实现依赖的不变量：**挂在 LRU 链表上、可驱逐且所属编号非零的 folio，必定接在该 lruvec 编号对应的策略链表上。加入分支通过接链或清除状态字建立不变量；挂链期间只有在 `lru_lock` 下才能更改所属编号。6.6 中所有接链、摘链路径都经过上述两个函数，只有三个与此无冲突的例外：`isolate_lru_folios` 只扫描原生 `lruvec->lists[]`；node 后端自己的隔离只在 node 后端运行；THP 拆分的 `lru_add_page_tail` 将尾页接在头页旁，但加入分支拒绝大 folio（`folio_test_large`），所以已接管头页不会走到那里（§5.10）。计划 §7.3 的调试构建遍历检查这一不变量。

未接管页也会在全系统每次 LRU 加入和删除时多付出一次 `struct page` 读取和一次分支。

### 5.5 `mm/swap.c`

在 `folio_mark_accessed`（`:458`）的 BPF 钩子和 `lru_gen_enabled()` 检查之后加入：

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

此文件无需其他修改：`lru_add_fn`（`:163`）、`lru_move_tail_fn`（`:237`）、`lru_deactivate_file_fn`（`:576`）、`folio_activate_fn`、`release_pages`（`:975`）都经过 §5.4 的分支。

### 5.6 `mm/page_alloc.c`

在所有释放页都会经过的 `free_pages_prepare`（`:1075`）中加入：

```c
	/* cache_ext L1: a freed page must not carry a state word into its next use. */
	if (unlikely(READ_ONCE(page->cache_ext_state) & CE_TAG))
		page->cache_ext_state = 0;
```

Node 指针仍由现有 node 后端处理；L1 不管理尾页。

### 5.7 `mm/filemap.c`

在加入钩子处（F1 的 `:1003–1013`；C1 将调用改为 `folio_added(folio, refault_distance, refault_flags)`）：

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

删除路径（`:238–243`、`:412–413`）不变：`valid_folios_del*` 经格式标签检查后会看到“没有 node”。

### 5.8 `mm/memcontrol.c`

`valid_folios_add`（`:339`，已有 node 检查在 `:370`）、`valid_folios_del_begin`（`:389`、`:407`、`:415`、`:420`）、`valid_folios_del`（`:459`）和 `valid_folios_exists_unlocked`（`:485`）统一通过 `cache_ext_folio_node()` 读取字段。`cache_ext_reclaim_stat_show` 输出 `node_api_calls`（§5.3）。

### 5.9 `mm/migrate.c`

只在 `folio_migrate_mapping` 成功后运行的 `folio_migrate_flags`（`:555`）中加入：

```c
	if (READ_ONCE(folio->cache_ext_state) & CE_TAG)
		WRITE_ONCE(newfolio->cache_ext_state, READ_ONCE(folio->cache_ext_state));
```

目标页经正常放回路径进入所属链表。`move_to_new_folio`（`:955–985`）不变（§3 第 6 项）。如果复制后还有 metadata 更新到达源页，该更新会丢失；对 S3FIFO 而言，可能丢失迁移中页面的一次频率增量。

### 5.10 `mm/huge_memory.c`

在 `lru_add_page_tail`（`:2381`）加入 `VM_WARN_ON_ONCE(ce_home(READ_ONCE(page_folio(head)->cache_ext_state)));`。加入分支已拒绝大 folio，且此源码树中的 ext4 不创建大 page-cache folio，所以这是检查而非正常执行路径。尾页初始状态字为零，并始终未接管。

### 5.11 `mm/cache_ext.c`

**参数：**此文件编入内核，因此启动命令行使用 `cache_ext.backend=`，运行时接口为 `/sys/module/cache_ext/parameters/backend`：

```c
static unsigned int cache_ext_backend;	/* 0 node (default), 1 lruvec */
module_param_named(backend, cache_ext_backend, uint, 0644);
```

**Attach：**在 ops 指针发布之前运行的 `bpf_cache_ext_reg`（`:159`）中：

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

**Detach：**在 `bpf_cache_ext_unreg`（`:199`）中、`cache_ext_ds_registry_del_all`（`:220`）之前执行。它位于 `synchronize_srcu` 之后的进程上下文，可以在批次间睡眠：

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

					lruvec->ce.nr_pages[id] -= folio_nr_pages(folio);
					WRITE_ONCE(folio->cache_ext_state, 0);
					list_move(&folio->lru, &lruvec->lists[LRU_INACTIVE_FILE]);
				}
				more = !list_empty(&lruvec->ce.lists[id]);
				spin_unlock_irq(&lruvec->lru_lock);
				cond_resched();
			} while (more);
		}
	}
}
```

每次先取最冷页、逐页移到原生链表头部，可使移过去的页保持原策略顺序，并位于原生链表已有页面之前。两条链表都计入 `LRU_INACTIVE_FILE`，zone 计数不变。移动和清除状态字发生在同一次持锁中（§3 第 4 项）。Detach 后 `backend` 保持原值，因此 `mm/filemap.c` 仍跳过此 memcg 的 node 分配。

### 5.12 `mm/cache_ext_ds.c` 与新增的 `mm/cache_ext_lruvec.c`

`mm/Makefile:57` 增加 `cache_ext_lruvec.o`。

#### 5.12.1 Node 后端的读取路径

所有直接读取 `folio->cache_ext_node` 的代码都改用 `cache_ext_folio_node()`，使状态字表现为“没有 node”：`mm/cache_ext_ds.c` 中的迁移辅助函数（`:179`、`:203`、`:207`、`:233`、`:235`）、`cache_ext_folio_to_node_fast`（`:317`）和 `bpf_cache_ext_folio_to_node`（`:1943`）；`mm/memcontrol.c`（§5.8）及 `mm/vmscan.c` 的保留页路径（§5.13）。Detach 遍历（`mm/cache_ext_ds.c:1793`）和 pin 循环（`mm/vmscan.c:6839`）只与已知 node 比较，可保持原样。

#### 5.12.2 分派

各链表 kfunc 对本来就要查找的 registry 先检查后端：

```c
	reg = cache_ext_ds_registry_from_memcg(memcg);	/* or folio_memcg(folio) */
	if (READ_ONCE(reg->backend) == CACHE_EXT_BACKEND_LRUVEC)
		return ce_l1_<op>(...);
```

| Kfunc | Lruvec 后端 |
|---|---|
| `ds_registry_new_list`、`_from_folio` | 在 `registry->lock` 下：若 `closing` 则拒绝；从 `id_bitmap` 取最低的空闲编号 1–7；返回 `CE_HANDLE(generation, id)`，用完返回 0 |
| `policy_generation` | 不变 |
| `list_add`、`list_add_tail` | `ce_l1_admit(folio, handle, cold, 0, 0)`（§5.12.3） |
| `list_admit_tail` | 验证 `generation == reg->generation`，再调用 `ce_l1_admit(folio, handle, false, m0, m1)` |
| `list_iterate_extended` | 使用遍历器（§5.12.4） |
| `list_iterate` | 所有模式均为 `SKIP` 的遍历器 |
| `list_iterate_scan`、`list_sample`、`list_sample_extended`、`list_move`、`list_pop` | 返回 `-EOPNOTSUPP`；FIFO、S3FIFO 都不调用（§3 第 2 项） |
| `list_del` | 在 folio 的 `lru_lock` 下处理；若由遍历器回调调用则返回 `-EDEADLK`。若已挂链，将页移到原生 inactive 链表，再清除状态字 |
| `folio_to_node`、`folio_to_ready_node` | 返回 NULL，累计 `node_api_calls` |
| 现有的 `folio_set_metadata`、`folio_add_metadata` | 含义不变，经状态字实现 |
| 现有的 `node_set_metadata`、`node_add_metadata` | 不变；回调中的指针是视图，视图改动会合并回状态字 |
| 新增 `folio_meta_get/add/set`、`folio_can_admit` | 见 §5.12.5 |
| `ghost_fifo_*`（`mm/cache_ext_ghost.c`） | 不变；操作的是 folio，不是 node |

`list_del` 必须给页面安排一个去处，因为其 `PG_lru` 仍设置、仍在某条 LRU 链表上。移到原生 inactive 链表可维护 §5.4 的不变量，也补全计划中“摘链、所属编号归零”的动作。

#### 5.12.3 接纳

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

**为何只允许从 `folio_added` 接纳：**`lru_add_fn` 在 `lru_lock` 下只读取一次状态字以决定目标链表。若策略可随时接纳，接纳可能发生在这次判断之后，使仍在原生链表上的页带有策略所属编号，破坏 §5.4 不变量。`folio_added` 运行于 `__filemap_add_folio`，同一线程在它返回后才调用 `folio_add_lru`（`mm/filemap.c:1035–1050`），故接链必能看到之前写入的状态字。per-CPU 标记 `cache_ext_l1_adding`（§5.7）保证该规则。FIFO 和 S3FIFO 都只在 `folio_added` 中接纳。

#### 5.12.4 遍历器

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
			if (!ce_isolate(call, folio, id))
				break;			/* someone else is isolating it */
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

- **保持当前契约**（`mm/cache_ext_ds.c:775–986`）：`max_iter` 4096、stop-node、回调前的 deferred 检查、相同的输出计数和返回码。
- **方向**（计划 §3.2）：当前的 `ITERATE_TAIL` 是热端，对应 `list_move` 到头部；`ITERATE_HEAD` 对应 `list_move_tail`；`SKIP` 不移动。跨链表的 `ce_move` 同时转移 `nr_pages`，并在 `lru_lock` 下用 `cmpxchg` 改写所属编号。S3FIFO small 轮次以此将保留页送到 `main_list` 热端。
- **忽略 `evict_mode`：**被驱逐页原地隔离而不移动。若回收保留该页，放回会将其放到热端，与当前 `ITERATE_TAIL` 的位置相同。
- **`ce_isolate`：**执行原生隔离步骤：`folio_try_get`、`folio_test_clear_lru`、`list_del`、扣减 `nr_pages[id]` 和 `update_lru_size(..., -nr)`，再加入 `call->isolated`；填写 `ctx->folios_to_evict[n]`，使策略计数继续工作。与当前 `cache_ext_isolate_pinned_folio` 一样，不操作 `NR_ISOLATED_FILE`。
- **`ce_consume_deferred`：**在位 12、13 上复现 `cache_ext_list_node_consume_reclaim_deferred`（`mm/cache_ext_ds.c:325–383`）及其统计。
- **`ce_call_with_view`：**填充 per-CPU 视图，调用 `fn`；若 `metadata[i]` 变化，则将差值饱和累加到 24 位状态字。FIFO 回调仅读取 `a->folio`，不会触发写回。
- **反向安全遍历为何可行：**`list_for_each_entry_safe_reverse` 在回调前保存下一个更热的邻居。移动当前页到任一端、别的链表或链表外都不影响这个邻居；持有 `lru_lock` 时其他 CPU 也不能修改链表。

#### 5.12.5 两种后端的访问器

```c
__bpf_kfunc int bpf_cache_ext_folio_meta_get(struct folio *folio, u32 idx, u64 generation,
					     s64 *val);
__bpf_kfunc int bpf_cache_ext_folio_meta_add(struct folio *folio, u32 idx, s64 delta, s64 cap,
					     u64 generation);
__bpf_kfunc int bpf_cache_ext_folio_meta_set(struct folio *folio, u32 idx, s64 value,
					     u64 generation);
__bpf_kfunc int bpf_cache_ext_folio_can_admit(struct folio *folio);
```

未由本次 attach 接管的页返回 `-ENOENT`，成功返回 0：node 后端对应 `folio_to_ready_node(folio, generation)` 返回 NULL；lruvec 后端检查所属编号非零、epoch 为 `generation & 0xff`。带上限的 `meta_add` 在一个 `cmpxchg` 循环中向 `min(cap, CE_META_MAX)`、`CE_META_MIN` 饱和，node 后端同样采用此规则，替代 S3FIFO 当前的原子加后普通写钳制（`policies/cache_ext_s3fifo.bpf.c:380–381`）。`folio_can_admit` 取代 S3FIFO 的加入前 node 检查：node 后端要求 node 存在且尚未接纳；lruvec 后端要求从该页的 `folio_added` 调用，并且状态字为零或 epoch 已过期。不设置 `KF_TRUSTED_ARGS`：S3FIFO 在 `folios_evicted` 中会传入从 `ectx->folios[]` 读取的 folio，与当前 `folio_to_ready_node` 的信任级别相同。

### 5.13 `mm/vmscan.c`（用户持有，需批准）

主要逻辑放在 `mm/cache_ext_lruvec.c`；`mm/vmscan.c` 只需四处小修改及一次机械性重构：

1. **导出辅助函数。**`reclaim_pages_with_stats`（`:3068`）不再是 `static`，在 `mm/internal.h` 的 `reclaim_pages`（`:807`）旁声明。
2. **重构但不改变行为。**回收循环后的脏页/写回反馈（`free:` 段，`:6883–6905`）移入供两种后端调用的辅助函数，因为 `writeback_throttling_sane` 是本文件的静态函数。
3. **分派：**在 `cache_ext_isolate_and_reclaim`（`:6908`，调用点 `:6932`）中：

   ```c
   	if (cache_ext_memcg_backend(memcg) == CACHE_EXT_BACKEND_LRUVEC)
   		reclaimed = cache_ext_l1_reclaim(lruvec, nr_to_evict, pcext_ops, &stats, sc);
   	else
   		reclaimed = __cache_ext_isolate_and_reclaim(lruvec, nr_to_evict, pcext_ops,
   							    &stats, sc);
   ```

4. **保留页路径**（`:2331–2343`）：带标签的状态字通过 `cmpxchg` 辅助函数设置回收暂缓位；node 路径通过 `cache_ext_folio_node()` 读取。
5. **Fallback：**在 `shrink_lruvec`（`:6972`）的 cache_ext 段之后、原生循环之前，且位于 `if (cache_ext_active)` 之外（§3 第 5 项）：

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

预计修改 40–60 行，另有移动后的反馈代码块。上述调用的两个函数位于 `mm/cache_ext_lruvec.c`：

```c
unsigned long cache_ext_l1_reclaim(struct lruvec *lruvec, long request, struct cache_ext_ops *ops,
				   struct cache_ext_reclaim_stats *stats, struct scan_control *sc)
{
	struct cache_ext_l1_call call = { .lruvec = lruvec, .memcg = lruvec_memcg(lruvec) };
	struct reclaim_stat rstat = {};
	unsigned long reclaimed = 0, taken = 0;

	while (request > 0) {
		long batch = min(32L, request);

		memset(&call.ctx, 0, sizeof(call.ctx));
		call.ctx.request_nr_folios_to_evict = batch;
		INIT_LIST_HEAD(&call.isolated);
		call.nr_isolated = 0;

		migrate_disable();
		this_cpu_write(cache_ext_l1_active, &call);
		ops->evict_folios(&call.ctx, call.memcg);
		this_cpu_write(cache_ext_l1_active, NULL);
		migrate_enable();

		/* requested / returned / short / zero stats as today (mm/vmscan.c:6793-6816) */
		taken += call.nr_isolated;
		reclaimed += reclaim_pages_with_stats(&call.isolated, stats, sc, &rstat);
		request -= batch;
	}
	cache_ext_reclaim_feedback(lruvec, sc, taken, &rstat);	/* item 2 */
	return reclaimed;
}

unsigned long cache_ext_lruvec_fallback(struct lruvec *lruvec, unsigned long nr_to_scan,
					unsigned long goal, struct scan_control *sc)
{
	/*
	 * Loop: under lru_lock, take up to SWAP_CLUSTER_MAX pages from the cold ends of
	 * lists 1-7 in proportion to nr_pages[id] (plan Q8 default), isolating each as
	 * ce_isolate() does; drop the lock; reclaim_pages_with_stats(); stop at nr_to_scan
	 * pages scanned or `goal` pages reclaimed. Pages that fail isolation count as
	 * scanned, so the loop is bounded. Count forced_scanned and forced_pages.
	 */
}
```

Fallback 选出的页与策略驱逐页一样经 `shrink_folio_list` 处理，不忽略引用；脏页、写回页和仍被引用的映射页按原生回收规则处理，保留的页返回所属链表热端。

### 5.14 策略

- **`policies/cache_ext_lib.bpf.h`：**声明四个新增 kfunc。
- **`policies/cache_ext_s3fifo.bpf.c`：**shadow、内核 ghost、审计构建共用这一份源码。`folio_added`（F1 行号 `:460–465`）将 `bpf_cache_ext_folio_to_node` 检查改为 `if (bpf_cache_ext_folio_can_admit(folio) <= 0)`，保留 `diag_pre_add_node_missing` 计数。`folio_accessed`（`:364–381`）改为 `if (bpf_cache_ext_folio_meta_add(folio, 0, 1, 3, policy_generation))`，失败后继续执行现有 missing-node 诊断。`folios_evicted`（`:396–399`、`:432`）通过 `bpf_cache_ext_folio_meta_get(folio, 1, policy_generation, &in_main)` 读取 `in_main`；失败时像当前 node 为 NULL 一样执行 `continue`。回调本身不变；lruvec 后端向其传入视图。
- **`policies/cache_ext_fifo.bpf.c`：**不修改。

在 node 后端，移植只改变一件事：频率上限现在由单次原子操作处理。计划 §7.6 的访问器对照臂用于测量它。

## 6. 锁与顺序

| 数据 | 写入者 | 保护方式 |
|---|---|---|
| 策略链表成员关系、`nr_pages`、`enabled`、`epoch` | §5.4 分支、遍历器、fallback、`list_del`、attach、drain | 关闭中断时持有 `lruvec->lru_lock` |
| 状态字中的所属编号、插入冷端位、epoch | 接纳（仅从 `folio_added`，在任何 LRU 批次前）、跨链表移动（在 `lru_lock` 下）、清除 | `try_cmpxchg`；接链判断在 `lru_lock` 下读取状态字 |
| Deferred 位 12、13 | 保留页路径（folio 已隔离）、遍历器（持有 `lru_lock`） | `try_cmpxchg` |
| Metadata | 任意上下文的访问器、持有 `lru_lock` 的视图写回 | 带饱和处理的 `try_cmpxchg` |
| `backend`、`id_bitmap`、`generation` | attach、`new_list`、close | `registry->lock`；读取端使用 `READ_ONCE` |

L1 中 `lru_lock` 是最内层锁：持有它时不再获取 `registry->lock` 或其他锁。BPF 回调在该锁下运行，只能调用无锁 kfunc；会获取 `lru_lock` 的 `list_del` 在此场景返回 `-EDEADLK`（§4.5）。未来策略若从遍历回调调用 ghost-FIFO kfunc，顺序将是 `lru_lock` → ghost 锁；ghost 锁持有期间不会获取 `lru_lock`，所以没有反向锁序。FIFO 和 S3FIFO 不这样调用。回收、attach、drain 在进程上下文中按原生做法用 `spin_lock_irq` 获取 `lru_lock`。

## 7. 并发竞态

| 场景 | 处理方式 |
|---|---|
| 接纳与接链 | 仅在 `folio_added` 接纳；同一线程之后才调用 `folio_add_lru`，所以 `lru_add_fn` 读到最终状态字（§5.12.3） |
| 访问与遍历器写回 | 都用 `cmpxchg`；遍历器累加差值，不丢失任何一次更新 |
| 遍历器与其他隔离者（内存压实、迁移、`folio_isolate_lru`） | `folio_test_clear_lru` 决定胜负；失败方跳过。胜者经 `lruvec_del_folio` 在 `lru_lock` 下摘链（内存压实位置 `mm/compaction.c:1166`） |
| 挂链时截断 | `folios_evicted` 运行时状态字仍在，访问器可用；页面保持挂链到最后一个引用消失，再由 `lruvec_del_folio` 摘链、`free_pages_prepare` 清字 |
| 本后端回收隔离后截断 | 放回时加入分支发现没有 mapping，清状态字并送入原生链表 |
| 迁移 | 源页经删除分支隔离，状态字复制，目标页放回时进入所属链表热端 |
| `mlock` / `munlock` | 页进入原生 unevictable 链表并保留所属编号；`munlock` 后返回所属链表热端 |
| 回收时 detach | `synchronize_srcu` 等待 `evict_folios` 调用；drain 每批在 `lru_lock` 下移动页面；当时已隔离的页放回时看到 `enabled == false`，清状态字并进原生链表 |
| 上一次 attach 的页仍隔离时再次 attach | epoch 已过期，放回时加入分支清状态字 |
| 同一 lruvec 的 fallback 与遍历器 | 两者修改链表时都持有 `lru_lock`，因此顺序执行 |
| 对其他线程正在隔离的页返回 EVICT | `folio_test_clear_lru` 失败；跳过该页且不计数 |

## 8. 各事件改动前后的成本

| 事件 | 当前 node 后端 | Lruvec 后端 |
|---|---|---|
| 加入 | `kzalloc`、registry 写锁、`all_nodes_lock`；接纳时在读锁下查哈希，再取写锁 | folio 状态字一次 `cmpxchg`；接链复用现有 `lru_add` 批次 |
| 访问（S3FIFO） | 追 node 指针、原子加、普通写；原生活跃化（批次、`lru_lock`）和沿 memcg 祖先链的时钟原子更新 | 状态字一次 `cmpxchg` 和设置 `PG_referenced` |
| 选择候选 | 关闭中断时持有 registry 写锁；对 node 运行回调；每候选 pin 一次 | 关闭中断时持有 `lru_lock`；对 per-CPU 视图运行回调，每页解码、少量写回 |
| 隔离候选 | 每候选获取一次 `lru_lock` | 在遍历中完成 |
| 从 page cache 删除 | registry 写锁、`all_nodes_lock`、`kfree_rcu` | 无额外操作 |
| 释放 | 无额外操作 | 在 `free_pages_prepare` 中检查一次标签 |
| 迁移 | 两次 registry 写锁 | 复制一次状态字 |

**全系统新增成本：**每个页（无论是否已接管）在 `lruvec_add_folio`、`lruvec_del_folio`、`free_pages_prepare` 都多一次读取和分支。A/B 的 baseline 臂也在同一 L1 内核上，因此包含这些成本。可粗略与早期 C1 内核的 baseline 比较，但需考虑它们来自另一次启动。目前没有实测；计划 §7.6 的 A/B 才能衡量相对 44–58% 目标的净收益。

## 9. 补丁布局与实施顺序

预计新增行数，仅为粗估：

| 文件 | 行数 |
|---|---:|
| `mm/cache_ext_lruvec.c`（新增） | 600 |
| `include/linux/cache_ext.h` | 120 |
| `mm/cache_ext_ds.c` | 120 |
| `include/linux/mm_inline.h` | 50 |
| `mm/vmscan.c` | 40–60，另有移动的反馈代码块 |
| `mm/cache_ext.c` | 40 |
| `mm/memcontrol.c` | 15 |
| `include/linux/mmzone.h` | 12 |
| `mm/swap.c`、`mm/filemap.c` | 各 10 |
| `include/linux/mm_types.h` | 6 |
| `mm/page_alloc.c`、`mm/migrate.c`、`mm/huge_memory.c`、`mm/Makefile` | 各 1–4 |
| **合计** | **约 1050** |

策略补丁约 40 行。单个内核补丁内的工作顺序（修订计划 §9）：

1. 状态字、union、辅助函数；`struct cache_ext_lruvec`；registry 字段；§5.4 分支；`free_pages_prepare`；node 读取保护（§5.12.1）。
2. 后端参数、attach、drain；`new_list`、句柄、接纳、`folio_added` 标记。
3. 遍历器、视图、ctx 验证；`cache_ext_l1_reclaim`；保留页路径；fallback。
4. `folio_mark_accessed`；迁移复制；THP 警告。
5. 两种后端的访问器及 `folio_can_admit`；`list_del`；返回 `-EOPNOTSUPP` 的占位实现。
6. 策略补丁；计划 §2 的脚本和测试。

`list_sample` 从实施顺序中移除（§3 第 2 项）。

## 10. 风险

- **§5.4 的不变量是核心。**若存在不经 `lruvec_add_folio` / `lruvec_del_folio` 就挂接或摘除 LRU folio 的路径，不变量会失效。此源码树中列出的例外只有只遍历原生链表的 `isolate_lru_folios` 和 node 后端自己的隔离。调试构建遍历及压力测试（计划 §7.3、§7.4）用来核对。
- **Zone 计数。**每条分支都须正确配对 `update_lru_size`；`DEBUG_VM` 可发现负数计数。
- **关中断时间。**与目前在 registry 锁下一样，回调可能在关中断的 `lru_lock` 下运行最多 4097 次；用持锁诊断（计划 §7.7）测量。
- **全系统分支。**LRU 加入/删除及页面释放路径都新增分支（§8）。
- **同一 memcg 切换后端。**若较早一次 node 后端 attach 留下 node，接纳返回 `-EBUSY`，相关页保持未接管。Blocks 测试每次运行创建新 cgroup。
- **写入视图。**除 metadata 外的视图字段修改会被忽略；现有策略不写这些字段。
- **24 位 metadata**采用饱和处理（计划 Q4）。

## 11. 需要你批准或决定的事项

1. §5.13 的 `mm/vmscan.c` 改动：四处小改动及反馈代码块重构，只写入补丁文件。
2. 是否将 §3 的七项修正合入计划。
3. 之后按计划 §2，在 tashi123 上构建、安装性能与调试内核、重启，以及执行每轮实验。
