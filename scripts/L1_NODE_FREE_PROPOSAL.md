# L1s1nf 设计提案——移除 L1s1 的 node 后端，改用 folio 回调，强制扫描统一采用模式 1 的规则

2026-12-17 提出，2026-12-20 修订。L1s1 的模式 1 已通过验证，本提案拟移除模式 0（§5）。本文仅为提案，尚未修改任何补丁、脚本或记录。

- **基线**为 F1 + C1 + L1 + L1s1（内核版本 `…-c1-l1s1`），采用第 1 次修订后的 L1s1 记录。
- **拟议内核版本**为 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf`，调试版为 `…-l1s1nfdbg`。
- **行号**对应 `scripts/lruvec_l1s1.py` 构建时使用的 F1 + C1 + L1 + L1s1 源码。C1、L1 和 L1s1 均未修改 `kernel/bpf/verifier.c` 和 `include/linux/btf_ids.h`，这两个文件的行号直接取自 `linux/`。

## 0. L1s1 的实验结果与移除模式 0 的依据

所有实验都使用同一份 `-l1s1` 构建（`2a570b75…`）或其调试版。

| 验证项目 | 结果 |
|---|---|
| 冒烟测试 `s1m0`、`s1m1`、`s1m2`（`-l1s1`） | 每种模式的所有用例均通过 |
| 压力测试 `s1t_m2`（`-l1s1dbg`，模式 2） | 所有用例均通过，包括设置链表扫描顺序的函数探针 |
| A/B 实验 `shortfall1`（src2_0、prxy_0、proj_3，S3FIFO 模式 0、1、2，每臂运行 6 次） | 模式 1 相比模式 0，三条 trace 的 refault 次数依次下降 5.93%、3.95%、7.35%，设备读取次数依次下降 1.32%、0.80%、0.62%，差异均有统计显著性（p = 0.0022）。每次运行的强制回收页数分别从 5,688 降至 1,456、从 3,801 降至 1,602、从 26,630 降至 4,872。每请求 CPU 时间和吞吐量均未见显著差异。模式 2 相比模式 1，refault 次数未见显著差异，src2_0 的每请求 CPU 时间增加 0.83%（p = 0.041）。[分析报告](../results/analysis/l1_shortfall1_review/README.md) |
| A/B 实验 `l1s1_ab1`（7 条 trace，实验臂包括原生基线、FIFO node/lruvec、S3FIFO node、模式 0、模式 1 及 C1 node） | S3FIFO 模式 1 相比模式 0，refault 次数在 hm_0、prn_0、proj_3、prxy_0、src2_0 上分别显著下降 5.10%、35.69%、6.11%、7.59%、6.39%，在 src2_1 和 web_0 上保持不变。所有 trace 的每请求 CPU 时间均未见显著差异。分析器给出的总体结论为 `overall: pass`。[分析报告](../results/analysis/l1s1_ab1_review/README.md) |

两份报告均建议将模式 1 设为默认模式。还有两项对照尚未运行。

- **模式 1 下的 FIFO。** 上述两组 A/B 实验中，涉及 FIFO 的实验臂都只使用了模式 0。
- **按链表编号顺序扫描的对照臂**（`s3fifo_lruvec_cap_idorder`）。缺少这组对照，就无法区分模式 1 的收益有多少来自限制强制回收页数，有多少来自按策略指定的顺序扫描链表。

## 1. 目标

1. **彻底删除 node 后端。** 删除范围包括以下三部分。
   - 每个 folio 对应的 `struct cache_ext_list_node`，以及 registry 中的节点链表和哈希表。
   - `valid_folios_*`、节点 pin、节点迁移、节点采样和基于节点的回收循环。
   - `cache_ext.backend` 后端切换开关。

   所有使用 cache_ext 的 cgroup 都改用 L1 的 lruvec 链表。
2. **将 folio 本身传给链表遍历回调**，函数签名为 `int fn(int idx, struct folio *folio)`。策略只通过操作 folio 状态字的 metadata kfunc 读写每个 folio 的元数据。删除 L1 在每次回调前填充的每 CPU 临时 node 视图，以及回调结束后的差值写回逻辑（`ce_call_with_view`、`cache_ext_l1_view`）。
3. **同时移除 L1s1 对 node 的依赖。**
   - 设置强制扫描顺序的 kfunc（`bpf_cache_ext_list_set_forced_order`）只保留对 lruvec 链表句柄的校验。
   - 回收不足处理模式对所有 cache_ext cgroup 生效，无需判断后端类型。
4. **移除回收不足处理模式 0**（§5）。强制扫描取出的页数始终以实际回收缺口为上限。只要策略指定了链表顺序，就按该顺序扫描。将 §0 中已验证的模式 1 作为固定的兜底规则，模式 2 仍可显式启用。

## 2. 实现前需要权衡的取舍

1. **无法在同一次启动中对 node 和 lruvec 做 A/B 对照。** L1 保留 node 后端，是为了在同一次启动中使用相同的 loader 交替运行两种后端（计划 §1）。pilot1、pilot2、`shortfall1` 和 `l1s1_ab1`都采用这种方式与 node 后端对照。
   - 在 L1s1nf 上，`s3fifo_node`、`fifo_node` 和 `s3fifo_c1_node` 三个实验臂都无法运行。最后一个实验臂会调用 `folio_to_ready_node`。
   - 今后与 node 后端对照时，需要另外启动 `-l1s1` 内核运行 node 实验臂，进行跨启动比较。
   - L1s1nf 内部仍可比较模式 1 与模式 2、策略指定顺序与链表编号顺序。这些实验臂都使用 lruvec 后端，可以在同一次启动中完成。
2. **失去模式 0 这一对照。** 移除模式 0 后，L1s1nf 无法复现 L1 和 L1s1 模式 0 下不按回收缺口限制取页量的强制扫描。只有 `-l1` 和 `-l1s1` 仍能提供这一基线。
3. **依赖 node 专用 kfunc 的策略将无法加载。** `policies/` 中受影响的策略如下。

   | 策略 | 依赖的 node 专用接口 |
   |---|---|
   | `a_dispatcher`、`a_arc`、`a_lfu`、`a_lru`、`a_fifo`、`a_s3fifo`（多策略调度器系列） | `list_pop`、`list_sample`、`list_iterate_scan`、`folio_to_node`、`node->metadata` |
   | `cache_ext_lfu`、`cache_ext_lhd`、`cache_ext_sampling`、`cache_ext_get_scan` | `list_sample`、`folio_to_node`、`node->metadata`（LHD 还使用 `node_set_metadata`） |
   | `cache_ext_mglru` | `folio_to_node`、`node->metadata` |
   | `cache_ext_mru` | `list_move` |

   在现有 lruvec 后端上，这些 kfunc 已经会返回 `-EOPNOTSUPP` 或 NULL，因此这些策略在 L1 和 L1s1 的 lruvec 后端上也无法正常工作。删除 node 后端后，在实现 lruvec 版的 `list_sample`、`list_move` 和 `list_pop` 之前，这些策略将没有可用的后端。上述接口的移植不在本提案范围内。
   - **本次移植范围**包括 FIFO、S3FIFO（shadow 版、按链表编号顺序扫描的 id-order 版和审计版）以及压力测试策略。
   - **多策略调度器系列对运行时策略切换至关重要。** 如果采用 L1s1nf，后续工作的第一优先级是移植这一系列策略。
4. **保留状态字的第 0 位标签**（2026-12-08 的决定）。删除 node 指针后，该位用于标识状态字由 cache_ext 写入。状态字为 0 表示页面未接管，非零却没有标签则表示存在错误，触发 `WARN_ON_ONCE`。状态字布局以及 L1 和 L1s1 的所有辅助函数均保持不变。

## 3. 修改后的 BPF 接口

### 3.1 回调

```c
/* bpf_cache_ext_list_iterate{,_extended}(memcg, list, iter_fn, [opts,] ctx) */
int iter_fn(int idx, struct folio *folio);
/* returns CACHE_EXT_CONTINUE_ITER, CACHE_EXT_EVICT_NODE, CACHE_EXT_RETRY_LATER or
 * CACHE_EXT_STOP_ITER, unchanged (the EVICT_NODE name stays for source compatibility) */
```

- **程序收到的参数。** R2 为可信、非 NULL 的 `struct folio *`。
  - 指针仅在回调期间有效。遍历器持有 `lru_lock`，且 folio 挂在该 lruvec 的策略链表上，因此在回调期间不会被释放或移到其他 lruvec。
  - 程序可以通过 BTF 读取字段（例如使用 `cache_ext_lib.bpf.h` 中的 `folio_test_dirty()` 等函数），也可以将指针传给 kfunc。
  - 验证器会拒绝对 folio 字段的写入，因为 `struct folio` 未列入 cache_ext 的 `btf_struct_access` 允许清单。
  - 验证器会拒绝保存该指针，因为它不属于 kptr 类型。
- **移除 node 参数。** 回调直接使用 `folio` 取代 `a->folio`，通过 §3.2 中的 kfunc 取代对 `a->metadata[i]` 的直接访问。
- **采样回调**（`s64 score_fn(struct cache_ext_list_node *)`）随 `list_sample` 一并删除。

### 3.2 每个 folio 的元数据（沿用 L1 状态字中的两个有符号 24 位值）

| kfunc | 处理方式 |
|---|---|
| `int bpf_cache_ext_folio_meta_get(folio, idx, generation, s64 *val)` | 保留 |
| `int bpf_cache_ext_folio_meta_set(folio, idx, value, generation)` | 保留 |
| `int bpf_cache_ext_folio_meta_add(folio, idx, delta, cap, generation)` | 保留 |
| `s64 bpf_cache_ext_folio_meta_add_return(folio, idx, delta, cap, generation)` | **新增**。成功时返回更新后的值。如果 `idx` 越界或 folio 不属于本次策略接管（attach），则返回 `CACHE_EXT_META_ERR`（`S64_MIN`）。参数共 5 个，已达到 kfunc 的参数上限。S3FIFO 遍历 main 链表时，需要在一次操作中完成计数递减并取得新值用于判断 |
| `bpf_cache_ext_folio_set_metadata`、`bpf_cache_ext_folio_add_metadata`、`bpf_cache_ext_node_set_metadata`、`bpf_cache_ext_node_add_metadata` | 删除这些基于 node 的旧接口 |

上述保留和新增的接口均通过对 `folio->cache_ext_state` 这一个状态字执行无锁 `cmpxchg` 循环来操作元数据，可在持有 `lru_lock` 时安全调用。代数校验沿用 L1 的方式，将状态字中的 8 位 epoch 与本次 attach 的 generation 低 8 位比较。

### 3.3 其他 kfunc

| 类别 | 保留 | 删除 |
|---|---|---|
| 链表 | `list_add`、`list_add_tail`、`list_admit_tail`、`list_del`、`list_iterate`、`list_iterate_extended` | `list_pop`、`list_move`、`list_iterate_scan`、`list_sample`、`list_sample_extended` |
| registry | `ds_registry_new_list`、`ds_registry_new_list_from_folio`、`policy_generation`、`list_set_forced_order`（L1s1） | — |
| 句柄 | `folio_to_handle` 及其他句柄与 memcg 的转换接口、`admission_tracking_mask`、`folio_can_admit`、`folio_meta_*` | `folio_to_node`、`folio_to_ready_node` 以及 4 个基于 node 的旧元数据 kfunc |
| map、ghost FIFO | 全部保留（`mm/cache_ext_ghost.c` 不依赖 node） | — |

**`bpf_cache_ext_list_set_forced_order` 沿用原有调用规则。**

- 仅执行 attach 的任务可在 `init` 运行期间调用。
- 每次 attach 只允许调用一次。
- 错误码 `-EPERM`、`-EALREADY`、`-EINVAL` 和 `-ENOENT` 的含义与 L1s1 相同。

现在所有链表句柄都是 lruvec 句柄，由 `cache_ext_l1_forced_order()` 调用 `ce_handle_id()` 校验。删除校验 node 句柄的分支，以及 node 后端不保存扫描顺序的特殊处理。移除模式 0 后（§5），只要策略设置了顺序，强制扫描就始终采用该顺序。

**`struct cache_ext_eviction_ctx`**（`include/linux/mm_types.h`）删除 `scores[32]` 和 `nodes_to_evict[32]`。之前只有采样和 node 回收循环使用这两个字段。保留 `request_nr_folios_to_evict`、`nr_folios_to_evict` 及 `folios_to_evict[32]`。策略通过 CO-RE 访问该结构，因此删除末尾字段无需修改策略。

## 4. 各内核文件的改动（移除 node 与改用 folio 回调）

| 文件 | 改动 |
|---|---|
| `include/linux/btf_ids.h` | 第 259 行，将 `BTF_TRACING_TYPE(BTF_TRACING_TYPE_CACHE_EXT_LIST_NODE, cache_ext_list_node)` 改为 `BTF_TRACING_TYPE(BTF_TRACING_TYPE_FOLIO, folio)` |
| `kernel/bpf/verifier.c` | 在遍历回调的状态设置中（第 9235 行），将 R2 设为可信的 folio 指针（见下文代码）。删除 `set_cache_ext_list_sample_callback_state`（第 9269 行）及两处调用（约第 10715、11505 行） |
| `include/linux/mm_types.h` | 将 `struct page` 和 `struct folio` 中的联合体 `{ cache_ext_node; cache_ext_state; }` 改为单独的 `unsigned long cache_ext_state;`，同步调整 `FOLIO_MATCH`。删除 `cache_ext_list_node` 的前向声明。删除回收上下文中的两个字段（§3.3） |
| `include/linux/cache_ext.h` | 删除 `struct cache_ext_list_node` 及其状态标志、`struct cache_ext_list`、pin、迁移和删除上下文的相关声明、`struct sampling_options`、`cache_ext_folio_node()`、后端枚举及 `cache_ext_is_callback_calling_kfunc_sample`。精简后的 registry 结构见下文。保留 L1s1 的声明，包括 `cache_ext_l1_forced_order`、开启和结束 init 窗口的接口、计数器。`cache_ext_lruvec_fallback()` 删除 `bool cap` 参数（§5） |
| `include/linux/memcontrol.h` | 删除 `struct valid_folios_set`、`struct valid_folio`、`valid_folios_*` 的声明、`pn->valid_folios_set` 以及 `cache_ext_node_alloc_fail_folios` 和 `cache_ext_node_api_calls` 两个计数器 |
| `mm/memcontrol.c` | 删除 `valid_folios_*`（约第 318–520 行）、`add_cache_ext_structures()`（第 5514 行）、`free_mem_cgroup_per_node_info()` 中对应的释放操作，以及统计文件中上述两个计数器的输出行。保留 `memcg->cache_ext_valid`，供 `get_cache_ext_ops()` 识别使用 cache_ext 的 cgroup |
| `mm/filemap.c` | 删除 `__filemap_add_folio()` 中对 `valid_folios_add()` 的调用（第 1014 行）以及对 `valid_folios_del*()` 的调用（第 240、242、413 行）。两阶段删除机制（`__filemap_remove_folio_begin()` 和 `cache_ext_delete_ctx`）只用于推迟 node 的清理，因此可以合并回 `__filemap_remove_folio()` |
| `mm/vmscan.c`（**由用户维护，修改需获批准**） | 详见下文及 §5 |
| `mm/migrate.c` | 删除对 `cache_ext_migration_mapping_ready()`（第 411 行）、`cache_ext_migration_begin()`（第 968 行）和 `cache_ext_migration_end()`（第 990 行）的调用及这些函数的定义。保留 L1 在 `folio_migrate_flags()` 中复制状态字的逻辑（约第 568 行） |
| `mm/cache_ext.c` | 删除 `backend` 模块参数。attach 时始终准备 lruvec 链表，仍拒绝在启用 MGLRU 或非 64 位的环境中接管。保留 L1s1 在 `ops->init` 前后调用的 `open_init` 和 `end_init`。删除 `btf_struct_access` 中的 `cache_ext_list_node` 分支及对该类型的 BTF 查找 |
| `mm/cache_ext_ds.c` | 详见下文 |
| `mm/cache_ext_lruvec.c` | 删除 `cache_ext_l1_view` 和 `ce_call_with_view()`。`ce_walk()` 直接将 folio 传给 BPF 程序。删除 `cache_ext_folio_on_lruvec_backend()`。接纳路径和 `can_admit` 原先检查是否有上一次使用 node 后端时遗留的节点，现在改为在状态字非零且无标签时触发 `WARN_ON_ONCE`。保留 `cache_ext_l1_forced_order()`。强制扫描的改动见 §5 |
| `mm/cache_ext_ghost.c`、`mm/swap.c`、`include/linux/mm_inline.h`、`mm/huge_memory.c` | 保持不变。这些文件中的 L1 代码没有 node 分支 |

**`mm/vmscan.c` 中与移除 node 相关的改动**（由用户维护，修改需获批准）

1. `cache_ext_isolate_and_reclaim()`（第 6969 行）只调用 `cache_ext_l1_reclaim()`。删除第 6997 行的后端分派逻辑及 `__cache_ext_isolate_and_reclaim()`（第 6851 行，约 110 行的 node pin 循环）。保留 L1s1 的输出参数 `returned`。
2. 在回收时保留页面的路径中（约第 2334 行）删除 node 分支，只保留在状态字中设置延后回收标记的操作。
3. 在 `__remove_mapping()` 中删除 `cache_ext_delete_ctx` 和 `valid_folios_del_finish()`（第 1507–1540 行）。
4. 在 L1s1 第二次调用策略的条件中（第 7189 行）删除 `cache_ext_memcg_backend(...) == CACHE_EXT_BACKEND_LRUVEC`，同时从开关说明中去掉“lruvec 后端”的限定。

**`mm/cache_ext_ds.c` 的改动**

- 删除 node 链表实现（约第 28–1490 行），包括链表的分配与释放、节点的分配、释放和 pin、迁移、链表操作、遍历及采样。
- 删除基于 node 的旧 kfunc（约第 1983–2110 行），范围从 node API 注释及第 2004 行的 `bpf_cache_ext_folio_to_node` 一直到旧元数据 kfunc。
- 在 `bpf_cache_ext_list_set_forced_order`（第 1831 行）中删除读取后端类型的代码（第 1843 行）和遍历 node 句柄的循环（第 1857 行）。
- 所有保留的 kfunc 直接调用 L1 对应函数，省去 `cache_ext_folio_on_lruvec_backend()` 判断。
- 新增 `bpf_cache_ext_folio_meta_add_return`，并精简 BTF 集合（§3.3）。
- registry 的初始化、开始、关闭和 `del_all` 路径保留 generation、closing、`id_bitmap`、ghost FIFO 和 L1s1 的顺序控制字段。
- 预计从原来的 2,425 行中删除约 1,550 行。

**验证器对遍历回调的处理**（`kernel/bpf/verifier.c` 中的 `set_cache_ext_list_iterate_callback_state()`）

```c
	/* Set folio pointer: trusted for the callback, lru_lock held by the walker */
	callee->regs[BPF_REG_2].type = PTR_TO_BTF_ID | PTR_TRUSTED;
	__mark_reg_known_zero(&callee->regs[BPF_REG_2]);
	callee->regs[BPF_REG_2].btf = btf_vmlinux;
	callee->regs[BPF_REG_2].btf_id = btf_tracing_ids[BTF_TRACING_TYPE_FOLIO];
```

R1（标量索引）、R3–R5（未初始化）以及返回值范围 0..3 均保持不变。

**链表遍历器**（`mm/cache_ext_lruvec.c` 中的 `ce_walk()`）

```c
		cb_ret = fn(iter, (u64)(unsigned long)folio, 0, 0, 0);	/* was ce_call_with_view() */
		iter++;
```

**精简后的 registry**（`include/linux/cache_ext.h`）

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

**新增 kfunc**（`mm/cache_ext_ds.c`）。在 `cache_ext_l1_meta_add()` 的 `oldv` 旁增加输出参数 `s64 *newv`，直接返回限幅后的新值，避免重复计算。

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

## 5. 移除回收不足处理模式 0

L1s1 目前有三种处理模式。

- **模式 0** 按各链表大小的比例分配强制扫描量，不按实际缺口限制取页量，也不采用策略指定的链表顺序。
- **模式 1** 按策略指定的顺序扫描，取页量以实际回收缺口为上限。
- **模式 2** 先额外调用一次策略，再按模式 1 的规则处理。

改动后，强制扫描统一采用有上限、按顺序取页的规则。模式开关只决定是否第二次调用策略。

### 5.1 `mm/vmscan.c`（由用户维护，修改需获批准）

**模式开关**默认值为 1，只接受 1 和 2。旧脚本若仍写入 0，会收到 `-EINVAL`，避免在未察觉的情况下运行其他模式。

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

**`shrink_lruvec()` 的改动**

- 读取 `shortfall_mode` 仅用于判断是否第二次调用策略（`== 2`）。第 7189 行的条件也去掉后端检查（§4）。
- 调用强制扫描时（第 7227 行），去掉最后一个参数。

```c
  if (nr[LRU_INACTIVE_FILE] && nr_reclaimed < remaining_to_reclaim)
    nr_reclaimed += cache_ext_l1_fallback_budget(lruvec, sc, &nr[LRU_INACTIVE_FILE],
                                                 remaining_to_reclaim - nr_reclaimed);
```

**`cache_ext_l1_fallback_budget()`** 删除 `bool cap` 参数，改为调用 `cache_ext_lruvec_fallback(lruvec, share, goal, sc, &scanned)`。未用扫描预算的返还规则不变。

### 5.2 `mm/cache_ext_lruvec.c` 中的 `cache_ext_lruvec_fallback()`

删除 `cap` 参数。原先由该参数控制的两处逻辑改为始终执行。

```c
	/* Set once at init and cleared at detach, so one read per call. */
	u32 order = memcg ? READ_ONCE(cache_ext_ds_registry_from_memcg(memcg)->forced_order) : 0;
	...
		batch = min(batch, goal - reclaimed);	/* > 0: loop condition */
```

- **已指定顺序时**（S3FIFO 设置 `S3FIFO_FORCED_ORDER=1`），严格按指定的链表顺序取页，与模式 1 一致。
- **未指定顺序时**（FIFO、id-order 构建及其他未设置顺序的策略），仍按链表大小的比例分配取页量，但每批取页量都受剩余缺口限制。FIFO 只有一条链表，直接从其冷端取出补足缺口所需的页面。
- **更新注释。** 原注释中有关 `@cap` 和“回收不足处理模式 1、2”的说明改为明确强制扫描始终受缺口限制。
- **detach 排空期间**，此前只有模式 1 和 2 会限制强制扫描的取页量。改动后，排空期间也始终采用这一上限。

### 5.3 `include/linux/cache_ext.h`

从 `cache_ext_lruvec_fallback()` 的声明中移除 `bool cap` 参数。

### 5.4 行为变化

- **S3FIFO** 相比已经验证的模式 1 没有变化，走的是同一条代码路径。
- **FIFO** 的强制扫描现在也受回收缺口限制。这种配置尚未运行过。
  - FIFO 自己下一步要淘汰的就是冷端页面，因此选页顺序不变。
  - 取消超出缺口的取页后，更多淘汰将由 FIFO 自身的策略调用完成。
  - 预计 refault 次数和设备读取次数持平，强制回收页数减少。见 §7。
- **压力测试 `never_evict`** 中，策略不淘汰任何页面，全部回收工作由强制扫描完成。即使取页量受限，每轮仍应能达到回收目标，`forced_pages_gt_0` 仍应成立。

## 6. 策略改动

在依次应用 C1、L1 和 L1s1 的策略补丁后，再应用 L1s1nf 的策略补丁。

**`cache_ext_lib.bpf.h` 的改动**

- 链表 kfunc 声明中的遍历回调类型改为 `int (*iter_fn)(int idx, struct folio *folio)`。
- 新增 `bpf_cache_ext_folio_meta_add_return` 和 `#define CACHE_EXT_META_ERR (-9223372036854775807LL - 1)`。
- 删除不再提供的 kfunc 声明。

**FIFO 和压力测试策略**只改回调签名。压力测试策略保留 L1s1 用于检查扫描顺序设置接口的探针。

```c
static int bpf_fifo_evict_cb(int idx, struct folio *folio)
{
	if (!folio_test_uptodate(folio) || !folio_test_lru(folio) || folio_test_writeback(folio))
		return CACHE_EXT_CONTINUE_ITER;
	return CACHE_EXT_EVICT_NODE;
}
```

**S3FIFO** 保留 L1s1 在 `init` 中设置扫描顺序的调用（先 small，后 main，由 `S3FIFO_FORCED_ORDER` 控制）。`policy_generation` 沿用策略在 `init` 中已读取的全局变量。

- 删除 `evict_main()` 和 `bpf_s3fifo_score_main_fn()`。它们属于未使用的 `list_sample` 路径。现有构建每次都会报告 `evict_main` 未被使用的警告。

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

- **`S3FIFO_META_MAX`** 为有符号 24 位整数的最大值（`(1 << 23) - 1`）。递减操作不会触及该上限，这里只用它限定调用的取值范围。
- **错误处理。** 现有的临时视图将状态字中读出的值直接交给回调。attach 时所有链表均为空，因此随后挂入链表的每个 folio 都应带有本次 attach 的 epoch。理论上不会出现因 `-ENOENT` 而返回 `RETRY_LATER` 的情况。压力测试会统计这种情况的发生次数。
- **保持不变的回调**包括 `folio_accessed`（`meta_add`，上限为 3）、`folios_evicted`（`meta_get` 读取索引 1）和 `folio_added`（`can_admit`、`admit_tail`）。

**构建版本**沿用 `lruvec_l1s1.py build-policies` 的分类。

- 保留 `s3fifo_shadow_l1`、`s3fifo_shadow_l1_idorder`、`s3fifo_audit_l1`、`fifo`、`torture` 及压力测试包装脚本。
- 移除 `s3fifo_shadow_c1`（§2.1）。

## 7. 相对 L1s1 模式 1 的预期行为

- **S3FIFO 的策略决策。** 在模式 1 和模式 2 下，预计均与 L1s1 的对应模式一致。
  - 回调读取和修改的值相同。
  - 两个版本都会保留并发 `folio_accessed` 带来的计数增量。L1s1 将临时视图中的变化量累加回状态字，L1s1nf 则在每次调用时原子更新状态字。
- **FIFO** 从模式 0 改为按缺口限制强制扫描取页量后，强制回收页数会变化（§5.4），FIFO 选择的 folio 不变。
- **每次回调的 CPU 开销**
  - L1s1 对每 CPU 临时视图执行一次 64 字节的 `memset`，提取两个字段。若数值发生变化，再通过 `cmpxchg` 写回。
  - L1s1nf 调用一到两个 kfunc，每次调用都对同一状态字执行一次读取或 `cmpxchg` 操作。
  - 预计总体开销大致持平，也可能略有下降，需要实测。
  - page cache 的添加和删除路径去掉了 node 绑定分支，每个 folio 可节省少量开销。
- **内存占用。** 使用 cache_ext 的 cgroup 在每个 folio 上的内存开销不变，因为 L1 的 lruvec 后端已经无需分配 node。registry 结构会缩小。

## 8. 验证

**实施 L1s1nf 前，先在当前运行的 `-l1s1` 上补做对照。** 这两项实验将补齐 §0 中缺少的证据，并为 L1s1nf 提供参照。

- **模式 1 下的 FIFO。** 在 `run_l1_ab.sh` 中新增 `fifo_lruvec_cap` 实验臂（FIFO 对象、后端 1、模式 1），在 hm_0、web_0 和 src2_1 上与 `fifo_lruvec`（模式 0）对照。预计 refault 次数和设备读取次数持平，强制回收页数减少。
- **按链表编号顺序扫描的对照。** 在 src2_0、prxy_0 和 proj_3 上比较 `s3fifo_lruvec_cap_idorder` 和 `s3fifo_lruvec_cap`，区分限制取页量和按策略顺序扫描各自带来的收益。无论结果如何，L1s1nf 都先保留顺序设置功能。实验结果将用于判断是否值得保留设置顺序的 kfunc，还是仅限制取页量就已足够。

**本地验证**（无需使用实验主机）

- 在 L1s1 补丁栈的源码副本上，验证补丁正向应用和反向撤销后的内容是否与预期完全一致。
- 复制并改写 `test_l1s1_reclaim`，针对 L1s1nf 源码做单元测试，覆盖以下情况。
  - 遍历器将 folio 传给测试用的桩回调。
  - `meta_add_return` 的返回值和错误处理。
  - 接纳时遇到非零且没有标签的状态字，触发 `WARN`。
  - 只使用 lruvec 句柄测试设置扫描顺序的 kfunc。
  - 测试不再接收 `cap` 参数的强制扫描，原模式 0 的用例现在也应检查每批取页量是否受缺口限制。
  - 检查模式开关的设置函数是否拒绝 0 和 3。

**在 tashi123 上验证**（由用户逐步批准并执行）

1. **编译内核对象文件。** 先编译各修改文件对应的对象，再完整构建 `-l1s1nf` 和 `-l1s1nfdbg` 两个内核。
2. **编译策略并通过验证器加载。** 验证器改动是主要风险。
   - 在冒烟测试中加载 FIFO、S3FIFO shadow 版、S3FIFO id-order 版和 S3FIFO 审计版。
   - 新增反向测试对象 `l1s1nf_reject.bpf.o`，让其回调尝试写入 `folio->flags`。loader 必须报告验证器拒绝加载。
3. **冒烟测试和压力测试。** 分别使用 `--shortfall-mode 1` 和 `2` 运行。
   - 运行 `b1` 冒烟测试用例。
   - 在 `-l1s1nfdbg` 上运行压力测试套件，排除后端 0 的用例。
   - 压力测试中，扫描顺序探针的预期返回值仍依次为 0、-114、-1。
   - 检查向模式开关写入 `0` 是否被拒绝。
4. **跨启动验证与 L1s1 模式 1 的等价性。** 将 `-l1s1` 上模式 1 的 S3FIFO lruvec 实验臂与 `-l1s1nf` 上的对应实验臂比较。FIFO 则使用第一步得到的 `fifo_lruvec_cap` 结果作参照。
   - 选用 src2_1、hm_0 和 web_0 三条 trace，沿用 settle 实验脚本的运行条件。
   - 设备读取和 refault 两项指标的差异均应控制在 1% 以内。
   - 报告每请求 CPU 时间。跨启动漂移大于同一次启动内的漂移，因此每次启动后，每个实验臂至少运行 4 次。
5. **在同一次启动的 `-l1s1nf` 上运行对照。** 实验臂包括 `s3fifo_lruvec`（模式 1）、`s3fifo_lruvec_retry`（模式 2）和 `s3fifo_lruvec_cap_idorder`。
   - 各臂应能复现 `-l1s1` 上对应的结果。
   - 以 `l1s1_ab1` 的 node 实验臂为 node 后端参照。跨启动对照结果仅作报告。

## 9. 脚本改动（修改共享文件需征得维护者同意）

- **新增 `scripts/lruvec_l1s1nf.py` 和 `scripts/build_install_lruvec_l1s1nf.sh`**，参照 L1s1 的对应脚本编写。
  - 补丁依次为 C1、L1、L1s1、L1s1nf。
  - `shortfall --set` 接受 1 和 2。`verify` 报告当前模式，除非实验臂显式设置为 2，否则预期为 1。
  - 删除 `backend` 命令。`verify` 不再核验后端参数，因为 `/sys/module/cache_ext/parameters/` 下已无该参数。
  - 在 `results/analysis/lruvec_l1s1nf/` 中保存记录。
- **`run_l1_ab.sh`**
  - 在 `-l1s1nf` 上运行 `base`、`fifo_lruvec`、`s3fifo_lruvec`、`s3fifo_lruvec_retry` 和 `s3fifo_lruvec_cap_idorder` 实验臂。
  - 除 `s3fifo_lruvec_retry` 使用模式 2 外，其余实验臂均使用模式 1。
  - 在该内核上，`s3fifo_lruvec_cap` 和 `s3fifo_lruvec` 行为相同，因此去掉前者。
  - 不再设置后端，`same_kernel` 比较时去掉后端字段。
  - 校验构建清单时，还必须检查 L1s1nf 策略补丁。
- **`analyze_l1_ab.py`**
  - 在 `-l1s1nf` 上，各实验臂的模式表与运行脚本保持一致。
  - 将 `s3fifo_lruvec` 加入需要检查强制扫描是否从第一条链表取页的实验臂。
  - L1s1 中以模式 0 为参照的回收不足判据不再适用。改为比较模式 2 与模式 1、策略指定顺序与链表编号顺序。
  - 默认按后端 1 分析。`node_api_calls` 字段不再存在，现有读取逻辑已在缺失时默认取 0。
- **`l1_checks.py`**
  - 在 `-l1s1nf` 上，`--shortfall-mode` 接受 1 和 2，默认为 1。
  - 删除模式 0 的检查项 `no_forced_first_scanned`。
  - 去掉 `b0` 冒烟测试用例，跳过 `run_case()` 中写入后端参数的步骤。
- **为 §8 中在 `-l1s1` 上执行的第一步验证**增加 `fifo_lruvec_cap` 实验臂，在运行脚本和分析器的实验臂表中各增加一项。

## 10. 实施顺序和审批事项

1. **以 F1 + C1 + L1 + L1s1 为基线制作一份内核补丁。** 按以下顺序实施。
   1. 修改接口，包括验证器、遍历器、`meta_add_return` 和策略。
   2. 删除 node 数据结构、`valid_folios`、迁移钩子、node 回收逻辑、后端开关和 L1s1 中的 node 分支。
   3. 移除模式 0（§5）。
   4. 精简回收上下文。

   另制作一份策略补丁，参照 L1s1 配套提供记录、辅助脚本和测试。
2. **需获批准的事项**
   - §4 和 §5.1 中对 `mm/vmscan.c` 的改动。
   - 在 tashi123 上编译、安装、重启及每次运行实验。
3. **模式 2** 保留为可选项。它在与模式 0 的对照中达到了采用标准，但与模式 1 相比未见显著收益，且在 src2_0 上每请求 CPU 时间增加了 0.83%。若同时移除模式 2，还可删除以下内容。
   - 第二次调用策略的逻辑。
   - `returned` 输出参数。
   - `retry_*` 计数器。
   - 模式开关本身。

   是否移除模式 2 需要单独决定。
4. **本提案范围之外的后续工作**
   - 实现 lruvec 版的 `list_sample`、`list_move` 和 `list_pop`。
   - 移植多策略调度器系列（`a_*`）及采样类策略。
   - 若[设计计划](OPTION_A_L1_STRUCTURE_FIRST.en.md) §7.7 的测量结果表明有必要，则在保持回调不变的前提下实施 `lru_lock` 方案。
