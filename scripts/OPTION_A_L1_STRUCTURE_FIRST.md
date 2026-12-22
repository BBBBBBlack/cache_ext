# Option A 第一步 L1：在现有 kfunc API 背后使用 lruvec 链表

2026-12-08。本文仅是补丁计划：尚无代码实现，也未构建。它将 [Option A](OPTION_A_LRUVEC_BACKEND.md) 缩小到数据结构部分，遵循[后续分析](../results/analysis/architecture_overhead_review_20261124/followup_20261125.md) §3.2 的思路（“将结构与接口分开”）。

- **基线：**F1 + C1，版本 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1`。
- **拟议版本：**`6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1`。
- **行号引用：**基于本地 F1 源码镜像 `linux/`，C1 补丁以此为基线。策略行号对应 F1 的 `policies/`；C1 策略补丁会使其移动。
- **实现细节**（代码草图、锁规则、竞态）见[实现提案](OPTION_A_L1_PROPOSAL.md)。提案 §3 发现本计划有七处与源码不符，已在 2026-12-09 修正（§3.2、§3.3、§3.4、§3.5、§3.7、§3.8.1、§3.11–§3.13、§5、§9）。

## 1. L1 是什么

策略链表移入 `struct lruvec`，在 `lru_lock` 保护下通过 `folio->lru` 串接页面。每页状态放入现有的 `cache_ext_node` 字段。**所有决策仍由 BPF 作出：**`folio_added` 仍调用 `list_add_tail` / `list_admit_tail`，`evict_folios` 仍调用 `list_iterate_extended`，回调仍返回 `CACHE_EXT_EVICT_NODE`、`CONTINUE_ITER`、`RETRY_LATER`。变化只发生在这些 kfunc 背后的实现。

```text
同一 memcg
│
└─ lruvec（每个 NUMA node 一份）
    └─ lruvec->lru_lock
        ├─ 原生链表：未接管页（BPF 未将其加入策略链表）
        │   ├─ active
        │   └─ inactive
        └─ 策略链表：已接管页（编号 1–7，由 BPF 通过句柄选择）
            ├─ small ── folio->lru ⇄ folio->lru ⇄ …
            └─ main  ── folio->lru ⇄ folio->lru ⇄ …
```

| L1 包含 | 留给后续里程碑 |
|---|---|
| `struct lruvec` 中的策略链表、现有字段中的状态字、加入/删除/放回/迁移/mlock 衔接 | `classify` / `decide` 判定结果及 `decide_batch`（Option A M2/M3） |
| 在这些链表上重新实现现有 kfunc；回调不变 | 内核访问模式 COUNT/STAMP：`folio_accessed` 仍通过 SRCU 调用 BPF |
| 每次 attach 选择后端，同次启动可运行两种后端 | shadow 标签和 `evict_clock`；ghost 继续使用 C1 解码 |
| 回收时原地隔离；回收不足时对策略链表运行内核 fallback（§3.8.1） | 双 owner 切换、`bpf_ce_move`/`splice`、路由（M4）；自动 detach 的 watchdog 暂缓（§12.2） |
| 在空 cgroup 上 attach，detach 时排空 | attach 时接管已驻留页面 |
| FIFO 不变；C1 shadow 版 S3FIFO 小幅修改访问器 | 访问时 `list_move`（E4）、大 folio、其他策略 |

**实施顺序：**相同策略程序作出相同决策，只改变底层结构；保留 node 后端并在 attach 时选择，使同次启动能用同一 loader 二进制交替做 A/B。内存管理集成是 Option A 的关键可行性关口（M1）；之后将决策移入内核可作为较小的增量补丁。

## 2. 交付物、版本身份与批准要求

| 项目 | 说明 |
|---|---|
| `patches/<release>.patch` | 一个内核补丁，基于 F1 + C1 用 `patch -p1 --fuzz=0` 应用；像 `native_shadow_c1.py check-patch` 一样，在副本上验证正向应用与反向撤销 |
| `patches/<release>_policy.patch` | S3FIFO 访问器改动（§4）；FIFO 无需修改 |
| `scripts/lruvec_l1.py` | `check-patch`、`apply-kernel`、`revert-kernel`、`check-source`、`build-policies`、`verify`；参考 `native_shadow_c1.py` |
| `scripts/build_install_lruvec_l1.sh` | 参考 `build_install_native_shadow_c1.sh`：拒绝覆盖归档或已安装版本，持有 blocks 运行锁，之后恢复 F1 源码树；不负责重启 |
| `scripts/run_l1_torture.sh`、`scripts/run_l1_ab.sh`、`scripts/analyze_l1_ab.py`、`scripts/tests/` 中的测试 | 见 §7；默认预演，须传入 `--execute` 才执行；只创建新实验目录 |

**原文列出的批准要求：**`mm/vmscan.c` 是用户持有的文件。L1 必须修改回收入口、保留页路径、回收不足时的 fallback（§3.8、§3.8.1），另需导出函数和一次机械性重构。提案 §5.13 以约 40–60 行草图说明。改动将只放在补丁文件，不直接编辑镜像中的 `linux/mm/vmscan.c`；原计划要求明确批准后才编写该部分。原计划还要求在 tashi123 上构建、安装、重启及执行每轮实验前获得批准；WSL 无编译器，首次编译检查需在那里完成。

## 3. 内核设计

### 3.1 每次 attach 选择后端

`bpf_cache_ext_reg`（`mm/cache_ext.c:159`）读取一次 `cache_ext.backend` 参数（0 = 现有 node 后端，默认；1 = lruvec），保存在 memcg 中。之后改参数只影响后续 attach。启用 MGLRU 时拒绝后端 1，因为它依赖经典 LRU 钩子。两种后端实现 §3.5 的所有 kfunc；同一个 FIFO 对象及移植后的同一个 S3FIFO 对象都能在两种后端加载。

### 3.2 每个 lruvec 的结构

在 `struct lruvec`（`include/linux/mmzone.h:618`）末尾增加以下结构，避免移动 `lru_lock` 和原生链表头，使它们落入不同的缓存行：

```c
#define CE_NR_LISTS 8                       /* id 0 = 未接管；1–7 可用 */
struct cache_ext_lruvec {
    struct list_head lists[CE_NR_LISTS];   /* 头部 = 热端，尾部 = 冷端（原生方向） */
    unsigned long    nr_pages[CE_NR_LISTS];
    bool             enabled;              /* 在 lru_lock 下写入 */
};
```

**方向：**当前 cache_ext 从链表头部遍历，`list_add_tail` 将最新页插入尾部，故当前头部是冷端、尾部是热端。适配层转换语义：`*_add_tail`、`ITERATE_TAIL` 表示热端；`list_add`、`ITERATE_HEAD` 表示冷端；遍历从冷端开始。

**链表数量：**仓库中没有策略使用超过 4 条链表：`cache_ext_mglru` 使用 4 条（`MAX_NR_GENS`）；`cache_ext_s3fifo`、`a_s3fifo`、`cache_ext_get_scan` 各用 2 条；其余用 1 条。L1 中 FIFO 需要 1 条，S3FIFO 需要 2 条。改用 8 个槽位，结构由 392 字节缩至 200 字节；每 memcg、每 NUMA node 一份，总节省仅数十 KiB。状态字的链表编号从 4 位缩为 3 位（§3.3）。字段宽度由 `CE_NR_LISTS` 推导并用 `BUILD_BUG_ON` 检查，日后提高上限只需改这个常量。

**编号：**当前 registry 使用链表指针作句柄，并已将每策略链表上限设为 `CACHE_EXT_REGISTRY_MAX_ENTRIES` = 5（`include/linux/cache_ext.h:310`，`mm/cache_ext_ds.c:1672` 执行）。Lruvec 后端可用 7 个编号，反而比 node 后端多。每次 attach 在 memcg 中维护编号位图：attach 时重置；`ds_registry_new_list` 从 1–7 分配空闲编号，耗尽时返回 0；策略已将 0 视为初始化失败，attach 可正常报错；反复 attach/detach 不会耗尽编号。句柄编码 attach 代数和编号，因此 registry 不需要句柄到编号的映射表，旧 attach 的句柄会失效（提案 §4.4）。链表头位于该 memcg 的各 lruvec。

### 3.3 每个 folio 的状态字

`cache_ext_node` 字段（`struct page` 中的 `include/linux/mm_types.h:196`、`struct folio` 中的 `:332`）改为 node 指针与 `unsigned long` 状态字的 union。位 0 区分两种格式；node 指针按 8 字节对齐。

| 位 | 字段 | 写入者 |
|---|---|---|
| 0 | 格式标签 = 1 | 内核 |
| 1–3 | 所属链表编号，0 = 未接管；宽度由 `CE_NR_LISTS` 推导（§3.2） | 内核：接纳时 folio 尚未共享，之后在 `lru_lock` 下 |
| 4–11 | epoch = 策略代数低 8 位 | 内核，接纳时 |
| 12 | 回收暂缓，当前的 `CACHE_EXT_NODE_RECLAIM_DEFERRED` | 内核，回收保留页路径 |
| 13 | 最近暂缓，当前的 `CACHE_EXT_NODE_RECENT_DEFERRED` | 内核 |
| 14 | 插入冷端（`list_add`），接链时消费 | 内核 |
| 15 | 保留 | — |
| 16–39 | `metadata[0]`，有符号 24 位，饱和处理 | BPF，经视图（§3.9）或访问器（§3.10） |
| 40–63 | `metadata[1]`，有符号 24 位，饱和处理 | 同上 |

补丁通过具名字段宏访问每一位，不直接写位号；用 `BUILD_BUG_ON` 检查全部字段能放进 64 位。后端 1 要求 64 位 `unsigned long`，不提供给 32 位配置。每次更新均对整个字执行 `cmpxchg`，类似 `folio_inc_refs` 对 `folio->flags` 的操作，使并发 metadata 更新不会覆盖链表编号变化。24 位足够 FIFO（不用 metadata）和 S3FIFO（上限 3 的计数及 main 标记）；需要完整 64 位 metadata 的策略，如宽计数 LFU、LHD 时间戳，仍使用 node 后端。

**格式标签：**同一内核保留两种后端时，这个字段可能放 node 指针，也可能放状态字。`folio_migrate_flags`、`free_pages_prepare`、`lru_add_page_tail` 等路径没有现成的 memcg 信息；同一 memcg 中还可能留有上次另一后端 attach 的页面，例如 node 后端 detach 时会保留一些 node（`CACHE_EXT_NODE_DETACH_PRESERVE`，`mm/cache_ext_ds.c:1787–1790`）。位 0 使字段自带类型信息，只多一次已读取字的位检查。所有读取非零字段的路径先查位 0；node 后端看到带标签的字时须在解引用前将其视为“没有 node”：`valid_folios_add`、`valid_folios_del_begin`、`valid_folios_exists_unlocked`（`mm/memcontrol.c:370`、`:407`、`:485`），`cache_ext_folio_to_node_fast`（`mm/cache_ext_ds.c:317`）、迁移事务（`:179–291`，因而无其他迁移改动，§3.12）和保留页路径（`mm/vmscan.c:2333`）。Lruvec 后端看到无标签的非零字时，将其视为不属于自己的 node 指针。

### 3.4 计数

通过 `update_lru_size` 将已接管页计作 `LRU_INACTIVE_FILE`，接链时清 `PG_active`。`get_scan_count`、预算 mode 和 shadow shrinker 的规模计算 `count_shadow_nodes` 因此看到与当前相同的总量。原生 inactive-file 链表实际只放未接管页；`isolate_lru_folios` 已能处理链表实际长度小于其计数。Detach 可在不改变计数的情况下将已接管页移入 `LRU_INACTIVE_FILE`（§3.13）。

### 3.5 lruvec 后端中的 kfunc

| Kfunc（使用方） | Lruvec 后端的实现 |
|---|---|
| `ds_registry_new_list`（两种策略） | 从本次 attach 的位图分配编号 1–7，在每个 lruvec 初始化对应链表；用尽时返回 0（§3.2） |
| `list_add_tail`（FIFO）、`list_admit_tail`（S3FIFO）、`list_add` | `folio_added` 在 `folio_add_lru` 前调用，向状态字写链表编号、插入端、epoch 和 metadata；此时 folio 尚未共享，无需锁；`lru_add_fn` 完成接链（§3.6） |
| `list_iterate_extended`（两种策略）、`list_iterate` | 在 ctx 对应的 `lru_lock` 下从冷端扫描（§3.8） |
| `folio_to_node`、`folio_to_ready_node` | 返回 NULL，累计新增的 `node_api_calls` 统计；smoke 要求为 0 |
| 新增 `folio_meta_get` / `folio_meta_add` / `folio_meta_set` | §3.10 |
| `list_del` | 在 `lru_lock` 下摘链，再移到原生 inactive 链表（`PG_lru` 仍设置，必须留在某条链表），清状态字 |
| `list_sample`、`list_sample_extended`、`list_iterate_scan`、`list_move`、`list_pop` | L1 中返回 `-EOPNOTSUPP`。FIFO、S3FIFO 都不调用：S3FIFO 的 `evict_folios` 调用基于 `list_iterate_extended` 的 `evict_small` 或 `evict_main_iter`（`policies/cache_ext_s3fifo.bpf.c:353–362`）；采样版 `evict_main`（`:202–220`）未使用。访问时的 `list_move` 需 per-CPU 延迟批次（E4） |

### 3.6 加入页面

1. `__filemap_add_folio`（`mm/filemap.c:1003–1013`）：lruvec 后端跳过 `valid_folios_add`（`:1004–1005`），因为没有 node；`folio_added` 钩子照常运行并接收 C1 refault 参数。
2. `folio_add_lru`（`mm/swap.c:516`）→ per-CPU 批次 → `lru_add_fn`（`mm/swap.c:163`）→ `lruvec_add_folio`（`include/linux/mm_inline.h:318`）或 `lruvec_add_folio_tail`（`:332`）。在 `lru_gen_add_folio` 前增加分支；仅当 lruvec `enabled`、页面为可回收的有 mapping 文件页、所属编号有效且 epoch 为当前代数时，才接入所属策略链表。默认接到热端；经 `_tail` 或带插入冷端位时接到冷端。增加 `nr_pages`，按 `LRU_INACTIVE_FILE` 更新 zone 计数，清 `PG_active`。否则进入原生链表并清掉过期状态字。
3. **接链延迟：**页面在 per-CPU 批次排空时才进入链表（最多 15 页），而非调用 `list_add_tail` 时立即接链。单 worker 下插入顺序不变。

### 3.7 删除、隔离、放回

`lruvec_del_folio`（`include/linux/mm_inline.h:346`）对有所属链表的页面摘链，扣减 `nr_pages` 和 zone 计数，但在状态字中保留所属编号。此分支覆盖所有隔离者：迁移与内存压实、mlock、`folio_isolate_lru`、最终释放（`__page_cache_release`，`mm/swap.c:81`，以及批量 `release_pages`，`:975`）。**放回**通过 `lru_add_fn` 将页接回所属链表热端；目前失败的驱逐会让页停在 `evict_mode` 移到的位置（FIFO、S3FIFO 均为 `ITERATE_TAIL`，即热端），因此位置一致。**不可驱逐**页进入原生 unevictable 链表，但保留所属编号，以便之后归位。

**从 page cache 删除**（`mm/filemap.c:221–242`，批量 `:363–413`）：lruvec 后端不做 node 清理；`folios_evicted` 仍照常运行。删除时不清状态字，以便已删除但仍挂链的页准确计入 `nr_pages`。被截断时处于隔离状态的页在放回时没有 mapping，会进入原生链表。**释放：**所有页都会经过 `free_pages_prepare`（`mm/page_alloc.c:1075`），在那里若位 0 已设置就清状态字。只在 `__page_cache_release` 清理会漏掉大部分释放：`shrink_folio_list` 通过 `free_unref_page_list`（`mm/vmscan.c:2389`）释放回收页，`release_pages`（`mm/swap.c:975`）自行批量摘链和释放。

### 3.8 回收

Lruvec 后端中的 `__cache_ext_isolate_and_reclaim`（`mm/vmscan.c:6772`）：

1. 内核以私有结构包装 `ctx`、lruvec、已隔离页链表和页数；与当前一样每批调用 `evict_folios` 选 32 个候选，不改 `cache_ext_eviction_ctx` 的 BTF。
2. **Ctx 验证：**iterate kfunc 没有 `KF_TRUSTED_ARGS`，`handle_to_ctx` 可将句柄转回 ctx 指针。内核在 `evict_folios` 调用期间禁止迁移并设置 per-CPU“当前调用”指针；kfunc 在使用 `container_of` 前验证 ctx 匹配，否则返回 `-EINVAL`。
3. **Iterate：**当前位于 `mm/cache_ext_ds.c:775–986`，改为获取 `spin_lock_irq(&lruvec->lru_lock)`，不再取 registry 写锁。从冷端扫描，保留 `max_iter` 4096 和 stop-node 规则。continue、retry、deferred 移动映射到热/冷端（§3.2）；跨链表移动同时更新所属编号。S3FIFO 的 small 遍历会将保留页放到 main 热端。deferred 检查读取回收暂缓位（§3.3）。迁移中的页不挂链，因此无需迁移 node 检查。
4. **EVICT 原地隔离：**`folio_try_get` → `folio_test_clear_lru` → 摘链 → `nr_pages--` → 加入私有链表。仍填写 `ctx->folios_to_evict[]` 和 `nr_folios_to_evict`，让策略计数继续工作。
5. `evict_folios` 返回后，将私有链表交给现有 `reclaim_pages_with_stats`（`mm/vmscan.c:3068`，当前调用点 `:6868`），替代 pin 校验循环（`:6821–6860`）及 `cache_ext_isolate_pinned_folio`（`:6728–6770`）。
6. **保留页路径**（`mm/vmscan.c:2331–2343`）：设置回收暂缓位（§3.3），替代 node 标记。
7. **回收不足：**执行 §3.8.1；`shrink_lruvec` 的预算 mode（`mm/vmscan.c:7015–7067`）不变。
8. **持锁时间：**与当前一样，最多在关闭中断时运行 4096 次回调，但锁改为 `lru_lock`；per-CPU `lru_add` 排空和原生链表操作也使用该锁。另做诊断（§7.7）。

#### 3.8.1 cache_ext 回收不足时的 fallback

**现状**（`mm/vmscan.c:7015–7067`）：`shrink_lruvec` 以 32 页为批次，要求 cache_ext 回收 `min(inactive-file 扫描预算, 剩余目标)` 页。即使一批什么也没返回，仍消耗其份额，因此调用有界。回收不足时，SHORT 分支（`:7058–7067`）以剩余预算进入原生循环；预算 mode 1 先从 `nr[LRU_INACTIVE_FILE]` 扣掉策略实际回收量。Node 后端的已接管页也挂在原生 inactive 链表，因此原生循环可按原生 LRU 顺序驱逐它们。

**若 L1 不作调整：**已接管页计入 inactive-file 大小（§3.4），但不在原生链表。原生循环花掉预算，却只能找到未接管页；回收提高优先级，再次请求策略。如果策略一直不返回页面，cgroup 最终可能触发 OOM kill。

**设计：**

1. **触发：回收目标未达成，且 lruvec 中仍有已接管页。**在 `shrink_lruvec` 的 cache_ext 段之后、原生循环之前运行。策略已发布时等价于当前 SHORT 分支；但还必须覆盖策略已取消发布、detach 尚未排空的阶段。此时已接管页仍在，位于 `if (cache_ext_active)` 内的 SHORT 分支却到不了，因此检查必须放在该块外。不能用“一批完全没有隔离页”作条件：每批只返回 10/32 的策略始终不足，却永远不触发这个条件。
2. **按比例拆分剩余预算。**令 `M` 为 lruvec 中 Σ `nr_pages`，`T` 为包含已接管页的 `LRU_INACTIVE_FILE` 大小。策略链表份额为 `nr[LRU_INACTIVE_FILE] × M / T`，从 `nr[LRU_INACTIVE_FILE]` 扣去，交给新增 `cache_ext_lruvec_fallback()`；其余交原生循环回收未接管页。这近似原生循环扫描混合链表时的比例。预算来自 `get_scan_count`，默认优先级下较小，只随回收升级而增加，不新增调参项。
3. **从冷端隔离。**持有 `lru_lock`，按各链表 `nr_pages` 比例、每批最多 `SWAP_CLUSTER_MAX`（32）页，从各链表冷端取页。`folio_try_get` 或 `folio_test_clear_lru` 失败则跳过；不修改 `isolate_lru_folios`。
4. **按原生规则回收。**隔离页送入 `reclaim_pages_with_stats`（`:3068`），最终进入不忽略引用的 `shrink_folio_list`。脏页、写回页及仍被引用的映射页按原生规则处理；保留页按 §3.7 放回所属链表热端；从 page cache 删除仍触发 `folios_evicted`，策略可观察；达成回收目标即停止。
5. **统计：**新增 `forced_scanned`、`forced_pages`（扫描和实际回收页数），与 `fallback_calls` 一起记入 `cache_ext_reclaim_stats`。
6. **为什么取冷端：**对 FIFO，冷端正是下一批候选；对 S3FIFO，这会忽略频率位，但当前原生 fallback 完全忽略策略，按原生 LRU 顺序驱逐，因此至少不比当前更偏离策略。

**不采用：**每逢不足就把已接管页移回原生链表，会永久破坏策略顺序，且耗时与链表长度成正比；循环再次调用 `evict_folios`，策略已表示无候选，不会解决问题。

**暂不做 watchdog**（2026-12-08 决定，§12.2）。`mm/vmscan.c:6882` 留有 TODO：若一个时间窗内强制驱逐占主导，可在 workqueue 中异步 detach 策略，复用 §3.13 的排空。但本阶段不实现。因此上述 fallback 必须独立通过 §7.4“只接纳、不驱逐”压力测试，且不触发 OOM kill。

**现有数据的局限：**当前策略实验中，原生回收占驱逐量中位数 0.6%，最高 7.7%（FIFO hm_0）；S3FIFO 中位数 0.5%，最高 2.7%。这些值按 `msr_filled_f1_w1c1_20261125T073230Z` 的 `pgsteal / (pgsteal + reclaimed_pages)` 计算。`pgsteal` 混合已接管和未接管页，数据来自 F1 而非 C1，因此 L1 的 `forced_pages` 须实测。若远高于这些比例，L1 可能因接链延迟或放回规则等改变了策略行为。

### 3.9 回调视图

回调仍接收 `struct cache_ext_list_node *`。内核传入 per-CPU 视图，其中 `folio` 和 `metadata[2]` 从状态字解码，其余字段置零。回调结束后用 `cmpxchg` 写回 metadata 差值，避免覆盖并发 `folio_accessed` 增量。FIFO 仅读取 `a->folio`。

### 3.10 Metadata 访问器（两种后端新增 kfunc）

`bpf_cache_ext_folio_meta_get(folio, idx, generation)`、`bpf_cache_ext_folio_meta_add(folio, idx, delta, cap, generation)`、`bpf_cache_ext_folio_meta_set(folio, idx, value, generation)`。Node 后端使用现有 ready-node 检查和 `node->metadata[idx]`；lruvec 后端检查 epoch 并访问状态字。未接管或未 ready 的页面返回 `-ENOENT`，对应当前 `folio_to_ready_node` 返回 NULL。带上限的 `meta_add` 原子完成 S3FIFO 在 `folio_accessed` 中的饱和递增，替代当前“原子加后普通写钳制”。

### 3.11 访问、轮转和停用

- `folio_mark_accessed`（`mm/swap.c:458`）：BPF `folio_accessed` 钩子仍运行。对已接管页，原生部分只设置 `PG_referenced`；跳过 `folio_activate`（`mm/swap.c:352/371`）、`__lru_cache_activate_folio` 和 `workingset_activation`。原生活跃化会摘页再接到策略链表热端，改变 FIFO 顺序；跳过 `workingset_activation` 也使 C1 时钟不计入这些访问（§6）。
- `lru_move_tail_fn`（`mm/swap.c:237`，写回后轮转）摘链再接到尾部；经 §3.6/§3.7 的分支，它会如原生实现一样把页放到所属链表冷端，无需额外修改。
- `lru_deactivate_file_fn`（`mm/swap.c:576`，fadvise 和 invalidate）也通过这些分支：干净页放冷端，脏页或写回页带 `PG_reclaim` 放热端，与原生行为相同。
- `shrink_folio_list` 想活跃化的映射页在清 `PG_active` 后放回热端；`mm/vmscan.c` 无需专门处理，因为保留页经 `lruvec_add_folio` 放回，该分支已清 `PG_active`（§3.6）。

### 3.12 迁移和大 folio

`folio_migrate_flags`（`mm/migrate.c:555`）复制状态字，这是 `mm/migrate.c` 唯一改动。迁移事务（`:955–985`）和 mapping-ready 检查（`:411`）无需修改：`cache_ext_migration_mapping_ready/begin/end`（`mm/cache_ext_ds.c:173–308`）经格式标签检查（§3.3）看到“没有 node”后不执行。目标页经正常放回接链。复制后到达源页的 metadata 更新会丢失；对 S3FIFO 可能是迁移时的一次频率增量。此源码树中的 ext4 不创建大 page-cache folio；`lru_add_page_tail`（`mm/huge_memory.c:2381`）对已接管头页加入 `VM_WARN_ON_ONCE`；尾页在 L1 保持未接管。

### 3.13 Attach 和 detach

**Attach**（`mm/cache_ext.c:159`）：后端 1 在各 lruvec 的 `lru_lock` 下初始化链表，再设置 `enabled`。已计入 cgroup 的页面仍在原生链表；实验框架在 replay 前 attach。

**Detach：**从 `bpf_cache_ext_unreg`（`mm/cache_ext.c:199`）运行 drain，位于 `cache_ext_ds_registry_del_all` 之前。`kernel/bpf/bpf_struct_ops.c` 已在 `synchronize_srcu`（`:936–942`）后调用它，因此无需改该文件。每个 lruvec：在 `lru_lock` 下清 `enabled`，使新加入和放回页走原生链表；然后对每条策略链表，每批最多 256 页，在同一次持锁中取最冷页、清状态字、移到 `LRU_INACTIVE_FILE` 头部（计数不变）；批次之间释放锁并 `cond_resched()`。移过去的页保留原策略顺序，位于原生链表已有页之前。

不能先拼接再清状态字：两步之间若释放 `lru_lock`，并发 `lruvec_del_folio` 可能发现原生链表上的页仍带策略所属编号，破坏 `nr_pages`。排空期间已隔离的页放回时看到 `enabled == false`，清状态字并走原生链表。排空期间的回收通过 §3.8.1 到达已接管页，即使策略已取消发布。

## 4. 策略改动

- **FIFO**（`policies/cache_ext_fifo.bpf.c`）：无需修改。它使用 `ds_registry_new_list`、`list_add_tail`、`list_iterate_extended`，回调仅读取 `a->folio`；同一个对象运行在两种后端。
- **S3FIFO**，C1 shadow 版本（`S3FIFO_GHOST_FIFO=2`）：将回调之外的 node 访问换为访问器。`folio_added` 在 F1 第 460 行读取 `bpf_cache_ext_folio_to_node(folio)`；`folio_accessed`（`:364–381`）经 `folio_to_ready_node` 对 `metadata[0]` 做上限为 3 的递增；`folios_evicted`（`:384–431`）经 `folio_to_ready_node` 读取。回调中的 `a->metadata[...]` 保持不变；lruvec 后端给它视图。ghost 来自 C1 的 `folio_added` 参数，不涉及内核 ghost。
- **其他策略**继续使用 node 后端。

## 5. 内核补丁涉及的文件

`kernel/bpf/bpf_struct_ops.c` 无需修改：它已在 `synchronize_srcu` 后调用 `bpf_cache_ext_unreg`，drain 在后者运行（§3.13）。

| 文件 | 改动 |
|---|---|
| `include/linux/mm_types.h` | `cache_ext_node` 与状态字组成 union（`:196`、`:332`）；per-CPU 当前调用类型 |
| `include/linux/mmzone.h` | 在 `struct lruvec` 末尾加入 `struct cache_ext_lruvec`（`:618`） |
| `include/linux/mm_inline.h` | 在 `lruvec_add_folio`、`lruvec_add_folio_tail`、`lruvec_del_folio` 加入分支（`:318`、`:332`、`:346`） |
| `include/linux/cache_ext.h` | 状态字字段宏与 `BUILD_BUG_ON`、后端枚举、registry 的 `backend` 与 `id_bitmap`、`forced_scanned` / `forced_pages` 与 `node_api_calls` 统计 |
| `mm/swap.c` | `folio_mark_accessed` 的已接管页分支，不活跃化、不调用 `workingset_activation` |
| `mm/page_alloc.c` | 在所有释放页经过的 `free_pages_prepare`（`:1075`）中清带标签的状态字（§3.7） |
| `mm/filemap.c` | Lruvec 后端跳过 `valid_folios_add` 分配；围绕 `folio_added` 标记正在加入的 folio，确保只在此处接纳（提案 §5.7）。删除路径不变，`valid_folios_del*` 经标签检查看到“没有 node” |
| `mm/vmscan.c`（**原计划标为用户持有、需批准**） | 在 `cache_ext_isolate_and_reclaim` 分派到 lruvec 回收；保留页位；在 `shrink_lruvec` 原生循环前、`if (cache_ext_active)` 外调用 `cache_ext_lruvec_fallback()`（§3.8.1）；导出 `reclaim_pages_with_stats`；将脏页/写回反馈段移入供两种后端调用的辅助函数（提案 §5.13）。映射页活跃化规则无需另写代码（§3.11） |
| `mm/migrate.c` | 仅在 `folio_migrate_flags` 中复制状态字；迁移事务不变（§3.12） |
| `mm/huge_memory.c` | 在 `lru_add_page_tail` 中警告已接管头页，尾页保持未接管 |
| `mm/cache_ext.c` | 后端参数、attach 链表初始化（含编号位图重置）、在 `bpf_cache_ext_unreg` 中 drain（§3.13） |
| `mm/cache_ext_ds.c`、新增 `mm/cache_ext_lruvec.c`、`mm/Makefile` | 现有文件中进行后端分派及带标签检查的 node 读取；新文件实现 §3.5 的 lruvec kfunc、视图、访问器、回收、fallback、drain（提案 §5.12） |
| `mm/memcontrol.c` | `valid_folios_*` 中带标签检查的读取（§3.3）；`cache_ext_reclaim_stat` 新统计 |

## 6. 即使决策相同也可能出现的差异

- **接链延迟：**每个 per-CPU 批次最多延迟 15 页（§3.6）。
- **已接管页不再原生活跃化：**C1 的 `nonresident_age` 此后只计驱逐和 refault 活跃化。距离缩短，S3FIFO 固定 400 万页窗口会比 C1 接纳更多 refault 页进入 main。按 Q2（§12.1）接受新时钟；在解释 S3FIFO 命中率之前，应在 L1 重做 `c1_shadow_audit_20261127a` 的窗口分析并重新校准。A/B 中两个 S3FIFO 臂仍都使用 400 万窗口（Q9，§12.3）。
- **回收不足时的 fallback**从策略链表冷端驱逐已接管页，而非按原生 LRU 顺序（§3.8.1）；实际规模尚未知。
- **回调在 `lru_lock` 下运行。**
- **链表按 NUMA node 分布**，不是每个 memcg 只有一套；此主机只有一个 node。

两种后端上的 FIFO 理应基本做出相同决策。S3FIFO 可能因时钟变化而不同。

## 7. 验证

### 7.1 静态检查（本地，无需实验主机）

在 F1 + C1 副本上精确验证补丁正向应用和反向撤销（`lruvec_l1.py check-patch`）；仿照 C1 为脚本编写 `scripts/tests/` 单元测试。

### 7.2 构建（tashi123，原计划要求批准）

性能构建使用正常配置；仅用于压力测试的调试构建启用 `DEBUG_VM`、`PROVE_LOCKING`、`DEBUG_LIST`、`KASAN`，不用于性能测试。

### 7.3 Smoke（两种后端、FIFO 与 S3FIFO）

执行 attach → 短时 replay → detach。调试构建在 detach 时遍历检查 Σ `nr_pages` 等于遍历页数、没有残留状态字、`node_api_calls == 0`。移植后的 S3FIFO 审计构建（`S3FIFO_GHOST_FIFO=1`、`S3FIFO_SHADOW_AUDIT=1`）须能在 lruvec 后端加载运行，因为窗口再校准依赖它（§12.3）。

### 7.4 压力测试（调试构建）

| 测试 | 通过条件 |
|---|---|
| 回收期间执行 truncate 和 `fadvise DONTNEED` | 无警告，链表不变量成立 |
| replay 期间执行内存压实（`/proc/sys/vm/compact_memory`）和迁移 | 同上 |
| 对已接管的 mmap 文件执行 `mlock` / `munlock` | 页面返回所属链表 |
| cgroup 中仍有已接管驻留页时执行 `rmdir` | 无泄漏、无警告 |
| 脏页和写回轮转 | 轮转页落在冷端 |
| 回收期间循环 attach/detach | 无孤立页、无双重链表成员关系；drain 期间经 fallback 到达已接管页（§3.8.1），不 OOM |
| 接纳页面但从不驱逐的测试策略，接近内存上限 | §3.8.1 fallback 避免 cgroup OOM，且 `forced_pages` > 0 |
| 每批只返回部分候选的策略，如 32 页中返回 8 页 | 每次缺口都触发 fallback，回收达成目标，不 OOM |
| 要求 8 条链表的测试策略；同一 cgroup 上 attach/detach 超过 7 轮 | 第 8 次 `new_list` 返回 0、attach 正常失败；每次 attach 重置编号，不会耗尽 |

任何测试都不应出现 KASAN、lockdep 或链表调试报告。

### 7.5 等价性（性能构建，同次启动）

在 hm_0、web_0、src2_1 比较 FIFO node 与 FIFO lruvec 后端。设备读取字节数和 refault 数应在约 1% 范围内一致（settle 实验轮间噪声）。

### 7.6 性能 A/B（性能构建，同次启动）

- **实验臂：**baseline、FIFO node、FIFO lruvec、S3FIFO node、S3FIFO lruvec。两个 S3FIFO 臂使用同一个移植后的对象和同样的 400 万窗口（Q9，§12.3）。
- **访问器对照：**node 后端上未移植的 S3FIFO 与已移植版本，确认访问器没有可测成本。
- **规则：**交错顺序；与 `run_settle_ab.sh` 一样等待 15 秒；至少 3 对无探针实验。
- **Trace：**src2_1（信号）、hm_0、prxy_0（无退化目标），及四条目标 prn_0、proj_3、src2_0、web_0。
- **指标：**每请求 CPU、相对 baseline 的额外 CPU、吞吐、设备读取量、refault、`forced_scanned`、`forced_pages`，及 `forced_pages` 占驱逐量比例（与 §3.8.1 当前原生回收占比比较）。S3FIFO 还统计 loader 输出 `[S3FIFO shadow]` 中的命中比例 `shadow_hit / (shadow_hit + shadow_far)`，作为时钟影响的指标（§12.3）。
- **通过条件**（Q9，§12.3）：FIFO 在每条 trace 上的 lruvec 额外 CPU 低于 node；FIFO 不查 ghost，因此它是结构变化的单因素检验；prxy_0 不退化。
- **只报告、不作为通过条件：**S3FIFO node 与 lruvec 的额外 CPU、shadow 命中比例、refault 和设备读取量差异。两臂同时改变结构和时钟，不能将差异全归因于结构。另报告相对 baseline 的 S3FIFO 额外 CPU 从 node 到 lruvec 是否下降 44–58%；这是四条目标 trace 转为收益所需的降幅，但包含时钟效应，且使用未经调优的 400 万窗口。

### 7.7 诊断（单独运行，带探针）

分别以 1 个、2 个 worker 测量回收期间 `lru_lock` 持锁时间分布；不纳入性能轮次。

## 8. 决策点

- **压力测试后：**若无法在合理工作量内正确集成，则按 Option A §10 停止并转向 Option B（page_ext node）。
- **A/B 后：**先检查 §12.3 中要求重新审议 Q9 的信号。若 FIFO 通过但 S3FIFO 未达降本目标，在下结论前用重新校准的窗口重跑 S3FIFO lruvec 臂。若降本仍不足，以独立补丁加入 `decide` 判定结果和内核访问模式（M2/M3）。若达到目标，先在 L1 单独重新校准 S3FIFO 窗口（§12.3），再以 settle runner 在 50% 和 25% 容量下重跑 26 条 trace。
- **Watchdog：**当前暂缓（2026-12-08 决定，§12.2）。A/B 中若强制驱逐占主导，只报告，不自动处理。

## 9. 单个内核补丁内的实施顺序

1. 状态字、每 lruvec 链表、编号位图、加入/删除分支、计数、后端参数、attach 初始化、detach 排空。
2. Kfunc 适配层：`new_list`、`add_tail` / `admit_tail`、`iterate_extended`、回调视图。
3. 回收：ctx 包装与验证、原地隔离、保留页位、回收不足时的策略链表 fallback（§3.8.1）。
4. 访问、轮转与停用分支。
5. 迁移、mlock、放回规则、THP 尾页。
6. 访问器；FIFO、S3FIFO 不调用的链表 kfunc 返回 `-EOPNOTSUPP`（§3.5）。L1 不再实现 `list_sample`。
7. 策略补丁（S3FIFO 访问器），然后完成 §2 的脚本与测试。

## 10. 未决问题

- **Q1 截断后的放回：**“没有 mapping → 原生链表”是否覆盖重新加入已删除页面的所有路径？在 truncate 压力测试中核对。
- **Q2 C1 时钟，2026-12-08 已决定：**接受较短距离并重新校准窗口（§6）。已接管页访问不计入 `nonresident_age`。备选及重审条件见 §12.1。
- **Q3 `lru_lock` 竞争：**两个及以上 worker 的影响（§7.7）。
- **Q4 Metadata 宽度：**每字段 24 位是否足以支持下一批值得移植的策略？位 15 保留。
- **Q5 Detach 成本：**大 cgroup 排空须遍历每个已接管页。
- **Q6 后端选择：**模块参数适合 A/B；长期由 loader 为每次 attach 提供选项更清晰。
- **Q7 Fallback 份额：**按比例拆分剩余预算是否足够，还是应先回收未接管页以保护策略页？依据 `forced_pages` 实测决定。
- **Q8 S3FIFO fallback 顺序：**按各链表 `nr_pages` 比例取页，还是如 S3FIFO 一样先从 small 冷端取页？
- **Q9 S3FIFO A/B 窗口，2026-12-08 已决定：**两个 S3FIFO 臂都保留 400 万窗口。FIFO 作为结构的通过测试，S3FIFO 对照只报告；A/B 之后重新校准窗口。备选及重审条件见 §12.3。

## 11. 本计划的限制

行号来自本地 F1 镜像，尚未编译。§3.8.1 的原生驱逐比例来自 F1 而非 C1，混合已接管与未接管页。Option A §9 和评估报告 §1.3 的预期收益来自旧内核 perf 分组。L1 去掉 node 生命周期、registry 和链表锁、部分 RCU 成本及 ready-node 查询；仍保留 SRCU、每钩子一次 BPF 调用、每扫描页一次回调和 S3FIFO 多轮遍历。

## 12. 决策记录

记录本计划已作出的决定及备选方案，以便结果不符合预期时重新审议。

### 12.1 Q2：lruvec 后端的 C1 时钟（2026-12-08 决定）

**问题：**C1 的 ghost 距离以 `nonresident_age` 衡量；原生代码在驱逐和活跃化时推进它。当已有 `PG_referenced` 的 inactive 页再次被访问，`folio_mark_accessed`（`mm/swap.c:458`）使其活跃化，随后 `workingset_activation` 推进该 memcg 及所有祖先的时钟。L1 中已接管页不能原生活跃化，因为活跃化会摘页并重新接到策略链表热端，破坏 FIFO 顺序（§3.11）。因此必须决定：跳过移动时，时钟是否仍计入这些访问？

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 接受较短距离（已选）** | 已接管页跳过 `folio_activate`、`__lru_cache_activate_folio` 和 `workingset_activation`；时钟只计驱逐和 refault 活跃化，S3FIFO 窗口在 L1 重新校准 | 不给 L1 希望降本的访问路径增加工作；无需制定新计数规则；L1 内部时钟一致 | 距离比 C1 短，原 400 万窗口和 `c1_shadow_audit_20261127a` 不再直接适用；必须重校准。S3FIFO 的 node 与 lruvec 臂使用不同的时钟（Q9，§12.3） |
| B. 计入访问，但不移动页面 | 已接管页保留 `workingset_activation` 的时钟更新，跳过链表移动 | 距离保持 C1 含义，原 400 万窗口和审计仍可用；S3FIFO 两臂共用同一时钟 | 页面永远不会成为原生 active，原生“一次活跃化计一次”的规则不能照搬。须新增规则，例如发现 `PG_referenced` 已设置时计一次再清除；相关访问要沿每级祖先 memcg 执行原子更新 |
| C. 保留当前原生活跃化 | 允许已接管页走原生活跃化 | 时钟和访问路径不变 | 每次晋升都把页移到策略链表热端，FIFO 不再是 FIFO，策略顺序丢失 |

**决定：**用户于 2026-12-08 选择 A。因此 §3.11 中已接管页的 `folio_mark_accessed` 只设置 `PG_referenced`；§6 在 L1 重做审计窗口分析并重新校准；Q9（§12.3）由此产生，因为两种 S3FIFO 后端使用不同的时钟。

**重新审议的条件：**

1. **时钟导致命中损失**（§12.3 的信号 2）：其中的方案 C 即本节方案 B。
2. **重校准仍未恢复结果：**改用校准窗口后，S3FIFO lruvec 的设备读取或 refault 仍明显高于 node，超出约 1% 的轮间噪声；较短时钟可能丢失了访问携带的信息，可试方案 B。
3. **不存在通用窗口：**重校准窗口随 trace 或 cgroup 容量大幅变化，而 C1 的 400 万窗口表现稳定；方案 B 可恢复先前审计测量的时钟。

### 12.2 Watchdog（2026-12-08 决定）

**问题：**L1 中策略返回页数不足时，§3.8.1 的 fallback 从策略链表冷端驱逐，可避免 cgroup OOM；但若策略长期失效，没有机制发现它。该策略仍会在关中断的 `lru_lock` 下消耗回调和遍历成本，真正驱逐却由 fallback 完成。`mm/vmscan.c:6882` 有 watchdog TODO。

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 暂不做 watchdog（已选）** | 只靠 fallback 保持回收进展；A/B 报告 `forced_pages` | 每个候选只改一个因素；实测前无需猜阈值；A/B 中 watchdog 若触发会让实验臂失去意义；FIFO、S3FIFO 不需要它 | 有 bug 或卡住的策略仍持续消耗成本，实验之外需要有人发现 |
| B. 自动 detach 的 watchdog，独立补丁 | 每 memcg、每时间窗比较策略驱逐与强制驱逐；达到阈值先设标记让回收跳过策略，再排入 workqueue 执行 §3.13 detach drain | 保护系统并消除失效策略的成本 | 阈值需数据；部分 trace 正常地留给内核驱逐（当前 hm_0 原生份额最高 7.7%），过紧阈值会错误 detach；须避免与用户发起的 detach 竞态 |
| C. 暂时跳过策略 | 触发后在冷却期绕过策略，再尝试恢复 | 可逆、成本较低 | 页面仍在策略链表，fallback 继续承担工作；策略可能在跳过与启用之间来回切换 |
| D. 将 watchdog 放进 L1 补丁 | 与 L1 同时做 B 或 C | 只需构建一个补丁 | 一个候选混入两个因素；watchdog 可能掩盖 A/B 想发现的退化 |

**决定：**用户于 2026-12-08 选择 A。§1、§8 标记 watchdog 暂缓；§3.8.1 只描述 TODO，不实现。§7.4 的“只接纳不驱逐”和“每批只返回部分候选”压力测试必须仅靠 fallback 通过，不触发 OOM kill。

**重新审议的条件：**

1. A/B 中强制驱逐比例很高，明显高于当前原生回收占比（中位数 0.6%、最高 7.7%）。先查接链延迟、放回规则等原因（§3.8.1）；若确是策略长期失效，再考虑 B 或 C。
2. Fallback 独立无法通过压力测试，例如不驱逐策略导致长时间持有 `lru_lock` 或回收停顿。
3. L1 开始运行 FIFO、S3FIFO 之外的新移植策略，遇到卡住策略的可能性增加。

### 12.3 Q9：S3FIFO 在 A/B 中的 ghost 窗口（2026-12-08 决定）

**问题：**Q2 确定后，S3FIFO 的 node 与 lruvec 两臂同时有两项不同：原本要测的结构，以及 C1 时钟。Node 后端仍对已接管页执行原生活跃化，`nonresident_age` 计入相应访问；lruvec 后端不计（§3.11）。同一次 refault 在 L1 得到的距离较短，固定 400 万窗口可能使更多页进入 main。FIFO 不读 ghost，故其 node/lruvec 对照只改变结构。

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| **A. 相同窗口，以 FIFO 判断结构（已选）** | S3FIFO 两臂用同一个移植对象和 400 万窗口。FIFO node/lruvec 为结构通过测试；S3FIFO 对照报告时钟影响，不作通过条件。A/B 后单独重校准窗口 | 各项决策分开；A/B 前无需带探针实验；校准是独立改动，可归因 | S3FIFO lruvec 使用尚未适配其时钟的窗口，命中率、设备读取及额外 CPU 可能低估 L1 的潜力；44–58% 目标也以未调窗口判断 |
| B. 先校准 | 在 A/B 前于 L1 重做审计，为 lruvec 臂使用新窗口 | Lruvec 臂更接近最佳状态，以已调窗口判断降本目标 | 两臂此时有结构、时钟、窗口三项不同；先做带探针的 L1 实验会延迟 A/B；仍无法干净测得 S3FIFO 的结构收益 |
| C. 重审 Q2 | Lruvec 后端对已接管页访问继续推进 `nonresident_age`，但不移动页面（§12.1 方案 B） | 两臂共用时钟，S3FIFO node/lruvec 只改结构；400 万窗口含义不变 | 已被 Q2 决定排除；已接管页不再成为原生 active，需另定哪些访问计数，并沿每级祖先 memcg 做原子更新 |
| D. 改 node 后端时钟 | Node 后端也不计已接管页访问 | 两臂共用时钟，L1 访问路径不变 | Node 臂不再等同当前 C1 内核，失去参考意义；同一补丁又引入一项行为变化 |

**决定：**用户于 2026-12-08 选择 A。§7.6 以 FIFO node/lruvec 为结构通过测试，S3FIFO 对照只报告。§7.6 从现有 C1 shadow 构建的 loader `[S3FIFO shadow]` 输出中读取时钟影响，不给性能轮次加探针：`shadow_hit` 统计同 memcg 且在窗口内的 refault（送 main），`shadow_far` 统计窗口外的 refault；结合 refault 和设备读取分析。§8 在 A/B 后、26 trace 复测前于 L1 重校准窗口。

**校准方法：**在 lruvec 后端使用审计构建（`S3FIFO_GHOST_FIFO=1`、`S3FIFO_SHADOW_AUDIT=1`），按 `c1_shadow_audit_20261127a` 的方法分析。它的内核 ghost FIFO（`mm/cache_ext_ghost.c`）通过驱逐钩子 ctx 取得 folio，不依赖 node；移植后的 S3FIFO 源码若能以此模式构建，理论上应能在 L1 运行。§7.3 的 smoke 测试检查加载。

**重新审议的信号：**

1. **FIFO 未通过**等价性检查（§7.5）或结构通过测试：问题在结构，须先修复，再谈 Q9。
2. **时钟带来不利的命中变化：**S3FIFO lruvec 的 `shadow_hit / (shadow_hit + shadow_far)` 明显高于 node，且设备读取或 refault 比 node 差超过约 1% 的轮间噪声。可转向 B（校准并重跑 S3FIFO 臂）或重审 Q2（C）。
3. **FIFO 通过，但 S3FIFO 未达到 44–58% 目标：**先以重校准窗口重跑 S3FIFO lruvec 臂（B），把窗口影响与结构影响分开，再判断 L1 是否不足。
4. **重校准窗口远离 400 万：**原 A/B 的 S3FIFO 数值不能代表 L1；在 26 trace 复测前以新窗口重跑 S3FIFO 臂。
