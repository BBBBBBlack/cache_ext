# 多 workers：从目标确定到锁机制诊断的新会话交接（塔式 123 本地版）

> 状态截至：2026-11-13  
> 当前阶段：**严格性能对照、跨层热点复现、filemap 精确测量和锁等待者八臂均已完成；正在准备“实际 holder＋持锁区间＋与 replay 等待重叠”的新诊断覆盖层。新采集器尚未实现，尚未运行任何 holder integration，更未开始优化候选。**
>
> 使用位置：塔式 123 本机新会话，项目根目录为 `/root/cache_ext`。本版不依赖 Windows 工作区。

## 0. 新会话先读什么

按以下顺序即可恢复主线，不必先读全部历史对话：

1. `handoff_multiworkers/reference/replay与多核执行_可行性与必要性大纲.md`：主问题、判据、完整进度和证据索引。
2. `handoff_multiworkers/reference/mode1_four_20261110/analysis_three_rounds.json`：三轮严格无插桩对照的全量结果。
3. `handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261111T121544Z/复测对比结论.md`：filemap 与共享／策略路径的复测结论。
4. `handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/八臂锁等待者分析结论.md`：最新完成的八臂分析。
5. 本文第 12 节：当前 holder 诊断的真实完成度和下一步，避免误把设计当成已实现。

如果只需要一句话：

> 多 workers 的目的，是给单核下可能受 CPU 容量限制的策略更多资源；现在已证明它不是全局默认收益，只有 `prxy_0` 显示稳定的局部净收益。`mds_1／stg_1` 有真实 CPU 需求，但新增资源被 replay、cache_ext 共享路径和 S3FIFO 特有增量抵消。当前已将 `stg_1` 的重要放大点定位到页缓存 `i_pages.xa_lock` 慢路，且主要是单次慢路成本增加；下一步必须识别实际 holder 和持锁／等待重叠，才能决定优化还是退出，不能直接改 ghost、SRCU、readahead 或 Linux 锁。

---

## 1. 环境与工作约束

### 1.1 路径

本文件位于：

```text
/root/cache_ext/scripts/handover/多workers全流程交接.md
```

塔式 123 本机目录：

```text
项目根目录：/root/cache_ext
交接材料：/root/cache_ext/handoff_multiworkers/reference
EXP=/root/cache_ext/results/analysis/budget_mode_20261107T112718Z
近期预算与严格多 worker 实验内核：6.6.8-cache-ext-budgetmode1
近期实验内核 build ID：bae547f2cda226ae8ce677e552ed91478c3f57e0
2026-11-13 当前运行内核：6.6.8-cache-ext-cache-ext-before-nodepub
当前运行内核 build ID：b65afb1a60a9b2bd455296aaab9b0d7decaf34e9
当前运行内核符号文件：/root/cache_ext/backups/6.6.8-cache-ext-cache-ext-before-nodepub/vmlinux
```

本文相对路径均以 `/root/cache_ext` 为基准。`handoff_multiworkers/reference/` 保存从原分析工作区上传的报告、补丁、汇总和复算脚本；原始实验数据仍使用 `$EXP` 下的远端副本，不重复复制。三轮性能参考目录中的 `arms` 和 `meta` 是指向 `$EXP` 对应目录的符号链接，因此可直接重新生成不依赖原工作区路径的索引。

2026-11-13 07:11:29 UTC 机器重新启动并进入旧的 `before-nodepub` 内核，当前不存在 `/sys/module/vmscan/parameters/cache_ext_budget_mode`。预算补丁并非从未安装：`/boot/vmlinuz-6.6.8-cache-ext-budgetmode1` 和 `/root/cache_ext/backups/6.6.8-cache-ext-budgetmode1/vmlinux` 均在，近期实验元数据也明确记录预算内核。磁盘 `/root/cache_ext/linux/vmlinux` 的 build ID 是 `bae547f2…`，对应近期实验内核，不对应现在运行的内核。当前源码、磁盘符号文件和运行内核必须分别核验，不能互相代替。

实验结果的一般布局：

```text
$EXP/arms/blocks/<RUN_LABEL>       各臂原始结果
$EXP/analysis/<RUN_LABEL>          汇总与派生分析
$EXP/meta/blocks/<RUN_LABEL>       每臂身份、命令和生命周期
$EXP/meta/seed_blocks/<RUN_LABEL>  seed 创建／恢复及最终身份
```

### 1.2 不可破坏的实验边界

- 安装内核和重启必须先获得用户明确批准。
- 不为了得到正收益改变 trace、工作负载、readahead 或计量口径，不隐藏负面结果。
- 性能轮不插桩；插桩轮只作机制归因，不与无插桩轮直接比较吞吐。
- 候选优化一次只改一个因素，至多三项；每项至少三组独立无插桩配对。
- 候选必须报告相对各自 baseline 的吞吐、CPU/op、IO/op、PSI、回收指标和运行间波动；收益须能与波动区分，正确性通过且无明确回归，否则撤销。
- `prxy_0` 是后续修改的正向防回归对象。
- 本文所说的 runner 修改是实验公平性准备，不是策略优化收益。

---

## 2. 目标是如何确定的

### 2.1 初始问题

Direct S3FIFO 在某些 trace 上能减少读 IO 或 refault，但吞吐不一定提高，甚至下降。单核下策略维护成本可能高于 Linux baseline，策略可能更早遇到 CPU 容量限制，因此提出：

> 能否通过多 worker／多 CPU 增加可用 CPU 资源，缓解策略 CPU 瓶颈，使缓存策略收益转化为吞吐？

### 2.2 随后发现的关键矛盾

多核确实增加了 CPU 资源，但也引入了额外成本：

- replay 异步调度、提交／完成、队列、唤醒和每请求状态维护；
- cache_ext 公共钩子、registry／list、node、公共回收路径及共享锁；
- S3FIFO 的 ghost、队列、频率更新和策略自有路径；
- 页缓存、readahead、XArray 等 Linux 共享路径在并发下的锁等待；
- IO、refault、回收和写路径行为也可能随配置改变。

因此主线被修正为两个不可分割的问题：

1. **多核是否真的有 CPU 需求和足够的净收益，是否值得保留？**
2. **如果有潜在价值，哪些可分离的增量成本掩盖了资源收益，能否优化？**

多核只是候选手段，不是预设必须保留的结论。当前净收益为负可以否定“直接采用”，但不能自动否定“先定位可分离成本再复判”的研究路线；反之，也不能用“可能还有其他问题”为理由无限实验。

### 2.3 比较口径

- `baseline → S3FIFO`：策略净效果。
- `w1 → w2`：执行宽度变化；只有固定其他关键配置后才可讨论 worker／CPU 效应。
- `mode0 → mode1`：回收预算机制影响，不能冒充策略效果。
- mode1 按实际 reclaimed 扣减原生 inactive-file 预算；`fallback_calls` 非零不等于完全退回 Linux，`fallback_scan_pages` 也不是实际原生扫描量。
- CPU 秒／秒增加是使用更多资源的预期现象，不等于额外开销；额外成本主要看 CPU/op、等待/op、吞吐和策略相对同宽度 baseline 的差距。
- 所有百分比都必须连同比较对象阅读；运行范围不是置信区间。

### 2.4 多核之前：先修复原生 fallback 稀释策略回收控制权

多 worker 实验不是直接在旧回收语义上开始的。此前先发现：`shrink_lruvec` 没有从原生 inactive-file 回收预算中扣除 cache_ext 的实际回收量。当 cache_ext 未完成整个 `nr_to_reclaim` 时，原生 LRU 又按完整预算扫描，使策略已经回收的页没有相应减少原生扫描，策略对回收决策的控制权被原生 fallback 稀释。

这不是策略加载失败、detach 或完全退回 Linux。修复前，kswapd／全局回收的多个 trace 原生回收占比约为 0.50，小 cgroup 和部分 Twitter 场景约为 0.3～0.5；若直接在这种语义下比较单核／多核，测到的就不只是策略与执行宽度的效果。

已完成的前置修复：

- 预算补丁：`/root/cache_ext/patches/cache_ext_reclaim_budget_mode_v1.patch`，只改 `mm/vmscan.c`，SHA-256 为 `275003c9e005f477cc5665013a537cd896a318063c7c12b58656abdff7b1c5d8`。
- 新增运行时开关 `/sys/module/vmscan/parameters/cache_ext_budget_mode`，允许同一内核、同一二进制做 `0→1→1→0` 对照，并保留旧计数语义；没有恢复旧版重复回收计数或 80% 提前返回。
- mode0：legacy，不扣减；mode1：按 cache_ext **实际 reclaimed** 扣减原生 inactive-file 预算；mode2：在 mode1 基础上，小预算时把 cache_ext 目标提高到 `min(remaining, SWAP_CLUSTER_MAX)`。
- 后续严格多 worker 对照统一使用 **mode1**，不是 mode0，也没有默认使用 mode2。
- 按实际回收量而不是提交量扣减，是因为 dirty、writeback、引用等会使部分候选页未真正回收；仍需保留有界 fallback 保证回收进展，不能把它描述成“彻底删除 fallback”。
- 补丁位于 `/root/cache_ext/patches/cache_ext_reclaim_budget_mode_v1.patch`，可直接审查；但当前源码包含补丁不代表当前运行内核包含该功能。

修复后的 12 个完整 blocks ABBA 块中，native share 均显著下降，SHORT 日志中的扣减关系正确，未见 OOM 或新增内核告警。例如：

| 配对块 | 原生回收占比：修复前 → 修复后 |
|---|---:|
| `global/mds_1_fifo` | 约 0.500 → 0.00038 |
| `global/stg_1_fifo` | 约 0.500 → 0.00055 |
| `small/prxy_0_s3fifo_recovery` | 约 0.446 → 0.0122 |

**机制修复不等于普遍性能收益。** 部分 trace 的吞吐下降或结果不确定；例如 `small/web-vm_s3fifo` 的 mode1 相对 mode0 吞吐为 −6.38%、CPU/op 为＋6.093%、读量为＋36.077%、refault 为＋85.511%、PSI 为＋2.345 pp。前置修复的意义是让后续策略比较具备正确的回收语义，不是预先证明策略或多核更快，也不能隐藏这些负面结果。

---

## 3. 全流程总览

| 阶段 | 做了什么 | 得到什么 | 当前状态 |
|---|---|---|---|
| 前置：回收预算与控制权修复 | 用 `cache_ext_reclaim_budget_mode_v1` 修复原生预算未扣减问题，严格对照统一 mode1 | 原生回收占比显著下降，后续策略比较具备语义前提；机制成立但不保证吞吐收益 | 已完成 |
| 1. 历史结果整理 | 重新分析 `results/blocks` 的 MSR 28 条、FIU 11 条真实策略四格 | 共享基础成本与 S3FIFO 额外成本并存；历史 w1／w2 配置混杂，FIU 首先是通用 replay 扩展问题 | 已完成，仅用于选对象 |
| 2. 当前 w2 基线与诊断 | 做当前 w2 无插桩配对、`mds_1` 同窗口 ABBA、`prxy_0／stg_1` IO 诊断 | 明确 system CPU、页缓存锁、ghost、IO 和写路径不能混为一个根因 | 已完成 |
| 3. 公平 runner | 最小实现 `async-single`，固定总 outstanding＝64 | w1 与 w2 可使用相同异步语义；真实 integration 后冻结 runner | 已完成 |
| 4. 严格三轮四格 | 四条 MSR、双策略、各自独立 baseline、三轮反向复测 | 96 臂、3000 项检查；得到局部收益、稳定退化和不确定对象，以及 H1／H2／H3 | 已完成 |
| 5. `stg_1` 跨层诊断 | 两轮八臂 on-CPU／off-CPU／块层汇总 | filemap、registry／list 等热点复现；ghost 不再是最大项，SRCU 未复现 | 已完成 |
| 6. filemap 精确测量 | 新增 fentry／fexit＋每 CPU cycles，做 integration 和两轮八臂 | H3 主要由单次慢路成本增加构成；H1／H2 是次数与单次成本共同增加 | 已完成 |
| 7. contention 等待者诊断 | 增加锁地址／TID／CPU／readahead 分组，做 integration 和八臂 | 单锁集中是所有臂共性；无双 worker／CPU 倾斜；仍不知道 holder | 已完成 |
| 8. holder 区间诊断 | 设计实际持锁开始／结束及等待重叠采集 | 只完成符号预检、设计和实验脚本备份；**代码与实验均未完成** | 当前唯一下一步 |
| 9. 单因素优化与存废复判 | 根据 holder 证据选候选或证伪 | 尚未开始；没有任何本主线候选优化收益结论 | 未开始 |

---

## 4. 阶段 1：历史 28 条 MSR＋11 条 FIU 整理

### 4.1 为什么先做历史整理

早期曾误以为部分多 CPU 专项全是 baseline。重新核对后，`results/blocks` 中存在真实策略配对，可以直接用于描述性分析：

- MSR 28 条、FIU 11 条；
- 每条包含 baseline、FIFO、S3FIFO、LFU 的 w1c1／w2c2；
- 共 312 个臂、117 个策略四格。

主报告：

```text
handoff_multiworkers/reference/analysis_multicpu/w1_w2_cross_trace_report.md
```

复算与明细：

```text
handoff_multiworkers/reference/analysis_multicpu/analyze_w1_w2_policy_effects.py
handoff_multiworkers/reference/analysis_multicpu/render_w1_w2_report.py
handoff_multiworkers/reference/analysis_multicpu/w1_w2_policy_effects.csv
handoff_multiworkers/reference/analysis_multicpu/w1_w2_framework_algorithm.csv
handoff_multiworkers/reference/analysis_multicpu/w1_w2_summary.json
handoff_multiworkers/reference/analysis_multicpu/w1_w2_validation.json
```

### 4.2 主要发现

- MSR 三种策略都有共享 CPU 基础成本；多数 trace 的 CPU 配置交互为正。
- 筛查后的 MSR S3FIFO CPU 增量中位数为 1.153→2.054 µs/op，配置交互为＋0.588 µs/op，主要增量在 system 路径。
- FIFO 代理与 S3FIFO 相对 FIFO 的额外部分都存在放大，不能把所有成本归给 ghost。
- FIU baseline 的 w2/w1 吞吐比中位数只有 0.6137，S3FIFO 为 0.6176；`web-vm` baseline 仅约 0.637。FIU 首先要解决通用 replay 扩展，而不是先改策略。
- `mds_1` 是 CPU＋IO 负对照；`hm_0` 有 IO 收益但吞吐未改善；`prxy_0` 有 IO 收益且无显著策略 CPU 放大；`stg_1` 适合观察共享和大项成本。

### 4.3 历史数据不能证明什么

历史 w1 为 inline、batch=1、outstanding=1、serial；w2 为 async、batch=32、总 outstanding=64、page-write-dependencies。worker／CPU、dispatch、batch、outstanding 和 ordering 同时改变，而且每臂仅一次。

因此只能称“配置交互”，不能称纯 worker 因果效应，不能估计波动，也不能把旧内核绝对成本直接套到当前内核。这直接促成了公平 runner 和三轮严格对照。

---

## 5. 阶段 2：当前 w2 基线和早期同窗口诊断

### 5.1 当前 w2 无插桩配对

报告：

```text
handoff_multiworkers/reference/stage1_final/stage1_w2c2_20261109T082003Z/report.md
```

配置为 mode0、w2c2、async、总 outstanding=64，三组独立配对。代表性结果：

| trace | 吞吐 | CPU/op | read bytes/op | refault/op | 判读 |
|---|---:|---:|---:|---:|---|
| `hm_0` | −4.06% | ＋9.56% | −5.13% | −11.22% | IO 收益被 system CPU／PSI 等成本抵消 |
| `prxy_0` | ＋0.51% | ＋0.91% | −17.00% | −6.42% | 吞吐改善低于 1.26% 波动下限，不是大 CPU 开销案例 |
| `mds_1` | −38.64% | ＋61.84% | ＋271.61% | ＋49.68% | 明确负对照，不能称为“IO 收益被抵消” |

这组结果用于理解当前 w2 和波动，没有当前 w1 对照，不能回答 w1→w2 扩展效果。

### 5.2 `mds_1` 同窗口 ABBA

报告：

```text
handoff_multiworkers/reference/mds1_diag_integration/abba_20261109T124409Z/ABBA归因报告.md
```

四臂为 baseline→S3FIFO→S3FIFO→baseline，主要结论：

- 吞吐 −36.43%，CPU/op＋56.11%，增量几乎全部来自 system CPU；
- read bytes/op＋272.65%，refault/op＋56.70%，没有策略 IO 收益；
- `native_queued_spin_lock_slowpath` 的操作数归一化样本显著增加；
- 页缓存插入路径的自旋多于 ghost 自旋，不能把全部锁成本归给 ghost；
- read-folio 等待增加，但写回／jbd2 等待下降；
- feeder 和 direct-reclaim stall 不是主要解释。

它是一组插桩诊断，不证明统计显著、多核可行性或任何优化有效。

### 5.3 `prxy_0／stg_1` IO 诊断的意义

相关索引和分析：

```text
handoff_multiworkers/reference/cache_ext_优化大纲.md
handoff_multiworkers/reference/io_diag_20261108T190544Z/derived/paired_comparison.csv
handoff_multiworkers/reference/io_diag_20261108T190544Z/derived/wait_category_summary.csv
handoff_multiworkers/reference/io_diag_20261108T190544Z/derived/time_decomposition.csv
handoff_multiworkers/reference/io_diag_20261108T190544Z/derived/block_class_summary.csv
handoff_multiworkers/reference/counterintuitive_analysis.json
```

得到的边界：

- 读 IO 减少不等于读等待或吞吐同比改善，要检查读路径是否在关键路径上。
- 写等待和写量波动较大；`fsync_at_end=false` 时只代表观察窗口。
- `prxy_0` 的写路径是候选解释，不是跨 trace 已证主因。
- `stg_1／mds_1` 可用于成本定位，但不能冒充“有稳定策略 IO 收益却被开销抵消”的干净案例。

---

## 6. 阶段 3：公平 runner 的设计、实现与冻结

### 6.1 需要解决的测量问题

旧 w1 固定 inline、outstanding=1，旧 w2 使用 async、总 outstanding=64。若直接比较，无法区分 worker／CPU 与异步调度、队列深度的影响。

### 6.2 最小修改

新增显式 `async-single`：单 worker 也使用 AsyncEngine 和可配置的显式队列深度，不再把单 worker 的 outstanding 固定为 1；旧默认、wave、pull 等行为保持不变，非法组合拒绝。

最终严格配置：

| 配置 | w1c1 | w2c2 |
|---|---|---|
| dispatch | `async-single` | `async` |
| workers／CPU | 1／1 | 2／2 |
| 每 worker batch | 64 | 32 |
| 总 outstanding | 64 | 64 |
| ordering | `page-write-dependencies` | `page-write-dependencies` |

batch 是为保持总 outstanding 而派生的配置，不作为第二个独立实验因素。

可审查补丁与验证：

```text
handoff_multiworkers/reference/multicore_runner_work/runner_async_single.patch
handoff_multiworkers/reference/multicore_runner_work/validation/patch_application_validation.json
handoff_multiworkers/reference/multicore_runner_work/validation/python_metadata_validation.json
handoff_multiworkers/reference/multicore_runner_work/validation/remote_dry_run_async_single.log
handoff_multiworkers/reference/multicore_runner_work/validation/remote_integration_async_single.log
handoff_multiworkers/reference/multicore_runner_work/validation/remote_integration_async_single_v2.log
handoff_multiworkers/reference/multicore_runner_work/frozen_runner/runner_freeze.json
handoff_multiworkers/reference/multicore_runner_work/frozen_runner/analysis/validation.json
handoff_multiworkers/reference/mds1_diag_integration/mds1_diag_parameterization.patch
```

第一次 integration 因旧 `native_identity.json` 拒绝而未计为通过，记录被保留；登记有计划的新 runner 身份后，第二次真实 integration 完整通过，随后做 40 项冻结复核并冻结 runner。

**这次修改只解除测量耦合，不算策略优化，不证明多核收益。**

---

## 7. 阶段 4：三轮严格双策略四格

### 7.1 实验设计

对象为：

```text
hm_0／mds_1／prxy_0／stg_1
```

每条 trace、每轮运行八臂：

```text
S3FIFO：{w1c1,w2c2} × {独立 baseline,policy}
FIFO：  {w1c1,w2c2} × {独立 baseline,policy}
```

两种策略的 baseline 独立运行、独立比较，不共用。全部使用 mode1、restore seed、未填充 backing、固定 readahead／CPU 亲和性／feeder／dirty sysctl，总 outstanding=64。性能轮无插桩。

脚本：

```text
handoff_multiworkers/reference/run_mode1_four.sh                 首轮，32 臂
handoff_multiworkers/reference/run_mode1_four_reverse2.sh        两轮反向配对复测，64 臂
```

当前机器上的实验脚本：

```text
/root/cache_ext/run_mode1_four.sh
/root/cache_ext/run_mode1_four_reverse2.sh
reverse2 SHA-256：9101df78691d8f2043e314b44bd797fcb208c8ff8d4e4cfe194dc2a87195fa6a
```

三轮合计：

```text
4 traces × 8 arms × 3 rounds = 96 arms
3000 项完整性与身份检查通过
```

完整索引：

```text
handoff_multiworkers/reference/mode1_four_20261110/validation.json
handoff_multiworkers/reference/mode1_four_20261110/run_index.json
handoff_multiworkers/reference/mode1_four_20261110/analysis.json
handoff_multiworkers/reference/mode1_four_20261110/validation_three_rounds.json
handoff_multiworkers/reference/mode1_four_20261110/run_index_three_rounds.json
handoff_multiworkers/reference/mode1_four_20261110/analysis_three_rounds.json
handoff_multiworkers/reference/mode1_four_20261110/three_round_metrics.csv
handoff_multiworkers/reference/mode1_four_20261110/three_round_cell_summary.csv
handoff_multiworkers/reference/mode1_four_20261110/three_round_effects.csv
handoff_multiworkers/reference/mode1_four_20261110/three_round_effect_summary.csv
handoff_multiworkers/reference/mode1_four_20261110/three_round_multicore_cost.csv
handoff_multiworkers/reference/mode1_four_20261110/analyze_three_rounds.py
```

旧 `hm_0` mode0 四格只作 legacy：

```text
handoff_multiworkers/reference/hm0_core4_20261109T174456Z/analysis.json
handoff_multiworkers/reference/hm0_core4_20261109T174456Z/validation.json
```

### 7.2 三轮吞吐结论

数值为三轮均值［最小值，最大值］；策略差值均相对**同策略、同宽度的独立 baseline**：

| trace | S3FIFO vs baseline：w1 | S3FIFO vs baseline：w2 | S3FIFO：w2/w1 | 当前分类 |
|---|---:|---:|---:|---|
| `hm_0` | −3.01%［−4.40，−1.22］ | −0.74%［−4.27，＋4.82］ | ＋35.83%［35.19，37.00］ | w2 相对收益跨零，不确定 |
| `mds_1` | −31.22%［−31.50，−30.90］ | −38.64%［−39.13，−37.87］ | ＋50.06%［49.77，50.46］ | 当前不可直接采用；有诊断价值 |
| `prxy_0` | ＋5.59%［＋0.05，＋9.61］ | ＋10.46%［＋5.80，＋13.22］ | ＋19.35%［14.03，25.25］ | 局部保留；正向防回归 |
| `stg_1` | −30.29%［−30.49，−30.18］ | −37.02%［−37.20，−36.74］ | ＋48.81%［48.63，48.96］ | 当前不可直接采用；优先诊断 |

w1→w2 的策略相对 baseline 吞吐差距变化：

- `hm_0`：均值＋2.27 pp，但范围−1.56～＋8.25 pp，方向不稳定；
- `mds_1`：−7.42 pp，稳定恶化；
- `prxy_0`：＋4.87 pp，稳定改善；
- `stg_1`：−6.74 pp，稳定恶化。

### 7.3 H1／H2／H3 三层成本口径

定义：

```text
H1 = mean(B_s3(w2),B_fifo(w2)) − mean(B_s3(w1),B_fifo(w1))
H2 = [FIFO(w2)−B_fifo(w2)] − [FIFO(w1)−B_fifo(w1)]
H3 = [S3FIFO(w2)−FIFO(w2)] − [S3FIFO(w1)−FIFO(w1)]
```

含义：

- H1：未启用策略时，整个 replay／系统路径的通用多核增量，不是纯用户态 replay 成本。
- H2：以 FIFO 为最小策略代理的 cache_ext 共享路径及 FIFO 交互，不是纯 eBPF 成本。
- H3：S3FIFO 相对 FIFO 的特有变化及行为反馈，不等于 ghost 成本。

三轮 CPU/op 增量，单位 µs/op：

| trace | H1：replay 通用 | H2：cache_ext 共享 | H3：S3FIFO 特有 |
|---|---:|---:|---:|
| `hm_0` | ＋1.546 | ＋0.035 | ＋0.111 |
| `mds_1` | ＋2.430 | ＋2.505 | ＋2.167 |
| `prxy_0` | ＋1.239 | ＋0.026 | −0.017 |
| `stg_1` | ＋2.264 | ＋1.717 | ＋0.786 |

H1／H2／H3 是并列差分观察口径，不是可机械相加的函数级账单；函数归因仍需同窗口证据。

### 7.4 CPU 需求与当前存废判断

S3FIFO CPU 秒／秒：

- `hm_0`：0.707→1.376，w1 未饱和，且 w2 baseline A/A 波动较大，不能宣称多核相对收益；
- `mds_1`：0.982→1.848，CPU 需求明确；
- `stg_1`：0.996→1.842，CPU 需求明确；
- `prxy_0`：0.864→1.564，净收益为正，但不能解释为解除纯 CPU 饱和。

由此形成四类判断：

| 分类 | 对象 | 后续动作 |
|---|---|---|
| 当前已有稳定净收益 | `prxy_0` w2 S3FIFO | 局部保留并评估适用范围；作防回归对象 |
| 当前为负，但有 CPU 需求和可分离成本 | `mds_1／stg_1` | 做跨层诊断，再决定是否值得单因素修改 |
| 仅少数 trace 受益 | 四条 MSR 的总体判断 | 当前只能作为局部可选，不能全局默认多核 |
| 无 CPU 需求或优化后仍无收益 | `hm_0` 仅符合前半项倾向；后半项暂无对象 | 暂不把 `hm_0` 作为下一轮优化对象；尚无候选优化后证伪对象 |

`prxy_0` w2 还伴随读 bytes/op −30.88%、refault/op −23.17%、CPU/op 仅＋0.40%。`stg_1` w2 CPU/op＋53.22%，refault 均值仅−0.73%，因此它是 CPU／锁路径诊断对象，不是干净的“IO 收益被抵消”案例。

---

## 8. 阶段 5：`stg_1` 两轮跨层诊断

### 8.1 为什么选 `stg_1`

- w1 策略接近单核饱和，确有 CPU 资源需求；
- w2 相对 baseline 稳定退化；
- H1／H2／H3 都有可分离增量；
- IO／refault 没有足够稳定的收益来解释吞吐，适合集中研究成本；
- `prxy_0` 已是正向局部案例，不应拿它的小开销代替共同瓶颈。

### 8.2 脚本和分析器

```text
handoff_multiworkers/reference/stg1_cross_layer_diag/run_stg1_cross_layer_diag.sh
handoff_multiworkers/reference/stg1_cross_layer_diag/analyze_stg1_cross_layer.py
handoff_multiworkers/reference/stg1_cross_layer_diag/test_analyze_stg1_cross_layer.py
handoff_multiworkers/reference/stg1_cross_layer_diag/synthetic_validation.json
handoff_multiworkers/reference/stg1_cross_layer_diag/remote_dry_run.log
```

当前机器上的可执行脚本：

```text
/root/cache_ext/scripts/run_stg1_cross_layer_diag.sh
/root/cache_ext/scripts/analyze_stg1_cross_layer.py
```

编排固定八臂、mode1、w1／w2、FIFO／S3FIFO 和两个独立 baseline，复用真实 integration 验证的 on-CPU／off-CPU／块层采集。汇总器输出 cycles/op、同宽度直接差分、H1／H2／H3、互斥 Self 成本分组及样本／period 守恒。

两轮：

```text
20261110T123752Z
20261110T191415Z
```

报告：

```text
handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261110T123752Z/分析结论.md
handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261110T191415Z/复测对比结论.md
```

### 8.3 复现和未复现的热点

复现：

- readahead→`__filemap_add_folio` 的锁路径在 H1／H2／H3 均为正；
- ghost 锁路径方向复现，但后续精确 filemap 轮次中不再是最大项；
- registry／list H2、node H2、S3FIFO added H3 保持正向；
- 页缓存锁与 ghost 是不同对象，不能合并归因。

未复现或证据不足：

- 首轮 `malloc`、`htab_map_update_elem`、`__rcu_read_unlock`、`syscall_exit_to_user_mode` 的大幅低样本差分缩小或变向；
- SRCU H3 后续变向，退出稳定根因候选；
- helper 自身跨轮变化不稳定；
- IO 效应变化较大，不能把 filemap 增量解释成固定读量或 refault 效应。

这两轮确定了“需要精确拆 filemap 进入次数与单次成本”，但没有选择优化补丁。

---

## 9. 阶段 6：filemap 精确测量链与两轮八臂

### 9.1 采集器设计

目标为：只统计目标 replay TGID 在 `__filemap_add_folio` 内对 `mapping->i_pages.xa_lock` 的 `native_queued_spin_lock_slowpath`。

使用：

- `fentry／fexit(__filemap_add_folio)` 限定目标作用域和锁地址；
- `fentry／fexit(native_queued_spin_lock_slowpath)` 配对慢路；
- 每 CPU `PERF_COUNT_HW_CPU_CYCLES`；
- unspecified／sync／async／sync+async readahead 分组；
- entries／completed／cycles／ns 和排除项守恒；
- 跨 CPU、multiplex、读取失败、非单调样本显式排除并计数。

cycles 包含探针和整个 slowpath 入口至返回，不是纯锁体旋转；cycles/op 是各等待 CPU 的资源成本之和，不是串行墙钟时间。

核心代码和补丁：

```text
handoff_multiworkers/reference/filemap_spin_diag/scripts/replay_io_diag.bpf.c
handoff_multiworkers/reference/filemap_spin_diag/scripts/replay_io_diag.c
handoff_multiworkers/reference/filemap_spin_diag/scripts/filemap_spin_output.c
handoff_multiworkers/reference/filemap_spin_diag/scripts/filemap_spin_validate.py
handoff_multiworkers/reference/filemap_spin_diag/scripts/replay_io_monitor.py
handoff_multiworkers/reference/filemap_spin_diag/scripts/run_replay_io_diag.sh
handoff_multiworkers/reference/filemap_spin_diag/filemap_spin_diag.patch
handoff_multiworkers/reference/filemap_spin_diag/patch_manifest.json
handoff_multiworkers/reference/filemap_spin_diag/实验索引.md
```

### 9.2 integration 失败与修正

两次失败臂永久保留：

```text
handoff_multiworkers/reference/filemap_spin_diag/results/filemap_20261110T202125Z/integration_summary.json
handoff_multiworkers/reference/filemap_spin_diag/results/filemap_20261110T203518Z/integration_summary.json
```

失败原因是原 off-CPU `bpf_get_stackid` 出现 3 次 `-EEXIST`；扩桶到 65,536 后仍失败，因此扩桶被证伪。最终改用完整零填充内核 IP 数组作为 off-CPU 聚合键，不复用 stack ID、不覆盖旧栈。

通过臂：

```text
handoff_multiworkers/reference/filemap_spin_diag/results/filemap_20261110T204553Z/integration_summary.json
handoff_multiworkers/reference/filemap_spin_diag/results/filemap_20261110T204553Z/filemap_spin_diag.json
handoff_multiworkers/reference/filemap_spin_diag/results/filemap_20261110T204553Z/analysis/validation.json
```

该臂 9,960,201 次进入＝返回，cycle 覆盖率 100%，filemap pending／drop／排除计数均为零。它只证明测量链可用，不证明多核收益。

启动前还修复了 frozen runner 与诊断覆盖层的哈希校验边界，失败启动 `filemap8_20261111T075811Z` 为零实验臂：

```text
handoff_multiworkers/reference/filemap_spin_diag/formal_freeze_fix/formal_freeze_fix.patch
handoff_multiworkers/reference/filemap_spin_diag/formal_freeze_fix/remote_freeze_validation.log
handoff_multiworkers/reference/filemap_spin_diag/formal_freeze_fix/remote_eight_arm_dry_run.log
```

### 9.3 两轮精确 filemap 八臂

首轮与复测：

```text
filemap8_20261111T084353Z
20261111T121544Z
```

结果：

| 层 | 首轮 Δcycles/op | 复测 Δcycles/op | 首轮 Δcycles／有效进入 | 复测 Δcycles／有效进入 |
|---|---:|---:|---:|---:|
| H1 | ＋3,439.726 | ＋3,465.691 | ＋350.231 | ＋319.734 |
| H2 | ＋3,426.117 | ＋3,158.227 | ＋299.279 | ＋273.944 |
| H3 | ＋5,235.654 | ＋5,543.735 | ＋843.260 | ＋919.963 |

H3 算术分解：

| 分项 | 首轮 | 复测 |
|---|---:|---:|
| 进入次数项 | ＋768.483 cycles/op | ＋846.808 cycles/op |
| 单次成本项 | ＋4,467.171 cycles/op | ＋4,696.928 cycles/op |
| 单次成本项占比 | 85.3% | 84.7% |

结论：

- S3FIFO 特有的 filemap 多核增量主要来自单次慢路变贵，进入次数项较小但不是绝对为零；
- H1／H2 是次数和单次成本共同增加，不能套用一个根因；
- 稳定超过 baseline 的是单次慢路成本倍率，不是总 cycles/op 的相对倍率；
- S3FIFO 的总 cycles/op 绝对增量两轮约为其 baseline 的 3.5 倍；
- ghost 两轮较小，registry／list 与 node 仍是共享路径审计对象；
- 该分解是会计恒等式，不是因果证明或性能退化贡献率。

证据：

```text
handoff_multiworkers/reference/stg1_cross_layer_diag/results/filemap8_20261111T084353Z/分析结论.md
handoff_multiworkers/reference/stg1_cross_layer_diag/results/filemap8_20261111T084353Z/cross_layer/filemap_focused_analysis.json
handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261111T121544Z/复测对比结论.md
handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261111T121544Z/identity_comparison.json
handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261111T121544Z/cross_layer/filemap_focused_analysis.json
handoff_multiworkers/reference/stg1_cross_layer_diag/analyze_filemap_eight_arm.py
```

---

## 10. 阶段 7：锁等待者 contention 诊断

### 10.1 新增了什么

在原 filemap fexit 配对事件上增加：

```text
锁地址 × replay TID × 起始 CPU × readahead
```

统计 completed、cycles、ns 和排除原因；与原 filemap 总计逐项守恒。它仍然只观察**等待者**，不识别 holder。

代码与验证：

```text
handoff_multiworkers/reference/filemap_contention_diag/filemap_contention_diag.patch
handoff_multiworkers/reference/filemap_contention_diag/patch_manifest.json
handoff_multiworkers/reference/filemap_contention_diag/eight_arm_overlay.patch
handoff_multiworkers/reference/filemap_contention_diag/run_stg1_contention_diag.sh
handoff_multiworkers/reference/filemap_contention_diag/remote_validation.json
handoff_multiworkers/reference/filemap_contention_diag/remote_eight_arm_dry_run.log
handoff_multiworkers/reference/filemap_contention_diag/remote_eight_arm_preflight.log
```

真实 integration：

```text
contention_20261111T134316Z
```

证据：

```text
handoff_multiworkers/reference/filemap_contention_diag/results/contention_20261111T134316Z/integration_contention_analysis.json
handoff_multiworkers/reference/filemap_contention_diag/results/contention_20261111T134316Z/analysis/validation.json
handoff_multiworkers/reference/filemap_contention_diag/analyze_contention_integration.py
```

9,987,706 次等待全部完成，43／43 项独立检查通过；两个 worker 和 CPU 的等待约各半，sync／async 均有约一半。

### 10.2 最新八臂结果

运行：

```text
RUN_ID=contention8_20261111T180639Z
RUN_LABEL=io_diag_stg1_cross_layer_contention8_20261111T180639Z
时间：2026-11-11 18:06:40Z—18:13:16Z
```

完整性：八臂各 2,196,861 次操作，160 项跨层检查、60 个 contention 行、20 个线程覆盖行、独立生命周期和新旧计数守恒全部通过，本地复算测试 3／3 通过。

| 臂 | entries/op：w1→w2 | cycles/op：w1→w2 | Δcycles/op | cycles／有效进入：w1→w2 |
|---|---:|---:|---:|---:|
| S3FIFO 的独立 baseline | 0.562539→2.483100 | 854.976→4,806.182 | ＋3,951.206 | 1,519.851→1,935.557 |
| FIFO 的独立 baseline | 0.574141→2.424474 | 875.069→4,642.805 | ＋3,767.736 | 1,524.137→1,914.974 |
| FIFO | 0.905235→3.417663 | 1,677.120→8,890.359 | ＋7,213.239 | 1,852.691→2,601.298 |
| S3FIFO | 1.964978→4.568538 | 4,153.745→17,051.632 | ＋12,897.888 | 2,113.888→3,732.404 |

必须同时保留：

- S3FIFO 的绝对 Δcycles/op 是其独立 baseline 的 3.26 倍，FIFO 是 1.91 倍；
- S3FIFO 总 cycles/op 的相对倍率为 4.105×，不高于 baseline 的 5.621×／5.306×；
- 更有区分度的是单次成本倍率：S3FIFO 1.766×、FIFO 1.404×、baseline 1.274×／1.256×；
- 不能混用“绝对增量更大”和“所有相对倍率更高”。

三层：

| 层 | Δentries/op | Δcycles/op | Δcycles／有效进入 | Δns／完成进入 |
|---|---:|---:|---:|---:|
| H1 | ＋1.885447 | ＋3,859.471 | ＋403.272 | ＋103.672 |
| H2 | ＋0.662095 | ＋3,445.503 | ＋357.769 | ＋100.284 |
| H3 | ＋0.091132 | ＋5,684.649 | ＋869.909 | ＋240.777 |

H3 次数项＋1,030.392、单次成本项＋4,654.257 cycles/op，单次成本项占 81.87%。方向与旧两轮一致，但本轮次数项不可忽略。

分布：

- 八臂各自只有一个观测锁地址，top-lock completed／cycles／ns 集中度均 100%；这是共性，不是 S3FIFO 特有根因；
- w2 的两个 worker 和起始 CPU 都接近各半，没有单 worker／CPU 倾斜；
- sync／async 都有约一半等待，不能只禁用一种 readahead；
- 起始 CPU 属于等待者，不是 holder CPU；原始锁地址不能跨臂连接；
- contention 分布只有一轮，且采集器已改变，不能把绝对 cycles 与旧两轮混合成严格三轮波动。

完整证据：

```text
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/八臂锁等待者分析结论.md
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/raw_analysis/
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/cross_layer/
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/contention/
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/filemap_effect/
handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/meta/
handoff_multiworkers/reference/filemap_contention_diag/analyze_contention_eight_arm.py
handoff_multiworkers/reference/filemap_contention_diag/test_analyze_contention_eight_arm.py
```

复算命令：

```bash
cd /root/cache_ext

python3 handoff_multiworkers/reference/filemap_contention_diag/analyze_contention_eight_arm.py \
  --root handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z

python3 -m unittest -v \
  handoff_multiworkers/reference/filemap_contention_diag/test_analyze_contention_eight_arm.py
```

---

## 11. 源码审计排除了什么直接解释

实验时保存的 `handoff_multiworkers/reference/remote_kernel/mm/filemap.c` 与当时运行内核对应文件 SHA-256 均为：

```text
0a4c2d6986da9ec1e9591437e7b58fd7d87932d9b7c5cce623a680cd1e98c15a
```

源码和真实 `vmlinux` 反汇编确认：

1. `xas_lock_irq` 获取 `mapping->i_pages.xa_lock`；
2. 锁内执行 `xas_for_each_conflict`、必要时 `xas_split`、`xas_store` 和计数更新；
3. `xas_unlock_irq` 解锁；
4. 解锁后才执行 `valid_folios_add`、SRCU 和 cache_ext `folio_added`。

因此不能声称 S3FIFO ghost、registry 或 `folio_added` 本体直接在该锁临界区内运行并延长持锁。当前待验证方向是：策略通过回收、重读、refault／shadow 和 readahead 行为，间接改变 XArray 插入、锁到达重叠或其他 holder 活动。

qspinlock 队尾不是 holder ID，不能从等待者记录恢复实际持锁者。

审计证据：

```text
handoff_multiworkers/reference/filemap_contention_diag/kernel_filemap_add_folio.disassembly.txt
handoff_multiworkers/reference/filemap_contention_diag/kernel_source/
handoff_multiworkers/reference/remote_kernel/mm/filemap.c
```

---

## 12. 当前 holder 诊断：已完成什么、尚未完成什么

### 12.1 用户已经明确要求的下一步

实现最小持锁区间诊断，识别：

- 实际 holder 的锁地址、TGID／TID、CPU、comm 和可靠调用点；
- 持锁开始、释放开始及持锁 ns；
- 持锁区间与目标 replay 等待区间的时间重叠；
- replay 自己持锁、其他 replay 线程持锁和外部 holder；
- 未配对、嵌套冲突、锁地址发现前事件、停止边界和丢弃计数。

计划探针：

```text
fexit/_raw_spin_lock_irq    已获取锁，记录持锁开始
fentry/_raw_spin_unlock_irq 开始释放，配对持锁结束
```

必须覆盖快慢路径及非 replay holder，不能用 qspinlock 队尾代替 holder，也不能把其他锁的同名调用混入。

### 12.2 当前真实完成度

已经完成：

- 远端确认 `_raw_spin_lock_irq` 和 `_raw_spin_unlock_irq` 均存在于 kallsyms、BTF 和 `available_filter_functions`；
- 确认编译工具、`bpftool` 和相关 BPF helper 可用；
- 审计 filemap 锁路径和现有采集器；
- 讨论并倾向采用**独立诊断覆盖层**，保留原 filemap cycles 采集器和 frozen runner，不直接改写旧结果链；
- 备份实验脚本到交接参考目录，供新实现对照。

交接参考备份：

```text
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/replay_io_diag.bpf.c
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/replay_io_diag.c
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/filemap_spin_output.c
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/filemap_spin_validate.py
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/replay_io_monitor.py
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/build_replay_io_diag.sh
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/run_replay_io_diag.sh
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/run_stg1_cross_layer_diag.sh
handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/SHA256SUMS
```

尚未完成：

- 没有新的 holder BPF C、loader、monitor、validator 或 analyzer；
- 没有可审查 holder 补丁；
- 没有合成测试、目标机编译、空载 load／attach 或真实 integration；
- 没有 holder 数据，没有运行新的八臂；
- 没有修改内核、策略、trace、readahead 或 frozen runner；
- 没有任何性能优化候选或收益结论。

`/root/cache_ext/filemap_holder_diag/scripts/`、`tests/`、`validation/` 只是为后续实现准备的位置，不应当作已有成果引用。

### 12.3 设计时必须保留的正确性要求

1. 锁地址过滤必须先证明目标身份，不能按函数名把所有 `_raw_spin_lock_irq` 都计入。
2. 地址发现前事件必须显式计数并说明覆盖边界，不能默认是目标锁，也不能假装完整覆盖。
3. 获取／释放必须按锁地址和线程配对；嵌套、冲突、orphan、CPU 异常和非单调时间全部显式记录。
4. 停止时的 active holder／waiter 必须计入边界；entries、completed、pending 和丢弃必须守恒，失败则整臂不通过。
5. 重叠可采用“等待结束或持锁结束谁先发生谁结算”，但必须有并发去重，避免两个事件同时结算同一 holder／waiter 对。
6. 多 waiter 与同一 holder 的结果若按等待对求和，应命名为 pairwise overlap，不能冒充 holder 时间的墙钟并集。
7. 调用栈需实际验证可读、可符号化；不能预先假定 fexit 上一定能得到可靠调用点。
8. 新采集链必须按顺序通过：离线正反例→目标机编译→合成测试→真实空载加载→一个真实 integration→再决定是否八臂。

### 12.4 新会话应从哪里继续

优先在以下位置实现独立覆盖层和测试：

```text
/root/cache_ext/filemap_holder_diag/scripts/
/root/cache_ext/filemap_holder_diag/tests/
/root/cache_ext/filemap_holder_diag/validation/
```

参考 `handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/`，并与 `/root/cache_ext/scripts/` 的当前版本核对。真实 integration 前必须重新核对运行内核；如需安装或切换内核，先获得用户批准。先完成采集器和最小验证，不要直接重跑旧 contention 八臂，也不要在 holder integration 之前启动新八臂。

---

## 13. holder 结果将如何指导后续决策

| 若新证据显示 | 下一步解释与动作 |
|---|---|
| replay 的 add holder 区间变长 | 继续查 `xas_find_conflict／xas_store／shadow`、XArray 分裂与插入行为，不直接改 ghost 锁 |
| 非 replay holder 或其他调用点主导 | 查 backing、IO 和页缓存其他操作，不能归因给策略本体 |
| holder 很短，但排队和到达重叠主导 | 说明共享串行点限制扩核收益，应重新评估该 trace 的多核价值，而非继续加 worker |
| registry／list 等共享路径仍是独立大项 | 单独做代码审计和候选设计，不与 filemap 修改混成一次实验 |
| 没有稳定、可分离且可优化的成本 | 停止扩展多核主线，保留证伪结论 |
| 候选后新增 CPU 转化为稳定策略相对收益 | 保留候选并评估适用范围；`prxy_0` 必须通过防回归 |

最终存废判据：

- 若多数 trace 没有 CPU 需求、资源收益持续低于新增成本，或候选后仍无可靠净收益，则回退单核或仅保留局部可选配置；
- 若只有 `prxy_0` 等少数 trace 受益，结论是“特定负载可选”，不是全局默认多核；
- 当前实现不可直接采用与整个研究路线终止是两个不同判断，不能混写。

---

## 14. FIU 与外部适用性验证

历史 FIU 使用旧配置，不能替代当前 frozen runner。当前不跑 FIU 全量，也不让外部验证阻塞 `stg_1` holder 诊断。

只有在以下情况才补 `web-vm` 三轮独立八臂：

- 要宣称跨负载或全局保留／废除多核；
- 候选优化需要外部适用性验证。

先检查 Linux baseline 是否健康扩展；若 baseline 仍恶化，归为通用 replay 问题，不归咎策略。历史依据：

```text
handoff_multiworkers/reference/analysis_multicpu/w1_w2_cross_trace_report.md
```

---

## 15. 脚本与产物索引

### 15.1 主线文档

| 文件 | 用途 |
|---|---|
| `handoff_multiworkers/reference/replay与多核执行_可行性与必要性大纲.md` | 最完整的主线、判据、实时进度和证据索引 |
| `handoff_multiworkers/reference/cache_ext_优化大纲.md` | 策略优势、额外成本、测量问题的核心分类 |
| `handoff_multiworkers/reference/filemap_spin_diag/实验索引.md` | filemap→contention 的采集链和实验历史 |
| `handoff_multiworkers/reference/结论报告.md` | 更早的 Twitter／C1 方法学结论，属于前序工作，不代表当前多 worker 状态 |
| 本文 | 新会话交接与当前实现状态 |

### 15.2 性能对照与 runner

| 文件 | 用途 |
|---|---|
| `handoff_multiworkers/reference/回收预算扣减_逐行实验清单.md` | 前置 fallback 修复的逐行实验与运行索引 |
| `handoff_multiworkers/reference/reclaim_report_review/README.md` | 回收预算审查材料入口 |
| `handoff_multiworkers/reference/reclaim_report_review/RECLAIM_BUDGET_DEDUCT_PLAN.md` | 原生预算扣减方案与语义约束 |
| `handoff_multiworkers/reference/perf_analysis/perf_report.md` | mode0／mode1 配对性能报告与负面结果 |
| `handoff_multiworkers/reference/perf_analysis/perf_summary.csv` | 回收预算实验汇总 |
| `handoff_multiworkers/reference/perf_analysis/perf_pairs.csv` | 逐配对性能数据 |
| `handoff_multiworkers/reference/perf_analysis/validation.json` | 回收预算实验完整性校验 |
| `handoff_multiworkers/reference/analysis_multicpu/w1_w2_cross_trace_report.md` | 历史 28 MSR＋11 FIU 四格分析 |
| `handoff_multiworkers/reference/stage1_final/stage1_w2c2_20261109T082003Z/report.md` | 当前 w2 的早期无插桩配对 |
| `handoff_multiworkers/reference/multicore_runner_work/runner_async_single.patch` | 公平 runner 最小修改 |
| `handoff_multiworkers/reference/multicore_runner_work/frozen_runner/runner_freeze.json` | runner 冻结身份 |
| `handoff_multiworkers/reference/run_mode1_four.sh` | 首轮四条 trace 的 mode1 八臂编排 |
| `handoff_multiworkers/reference/run_mode1_four_reverse2.sh` | 两轮反向复测 |
| `handoff_multiworkers/reference/mode1_four_20261110/analysis_three_rounds.json` | 三轮全量分析 |
| `handoff_multiworkers/reference/mode1_four_20261110/validation_three_rounds.json` | 96 臂完整性 |
| `handoff_multiworkers/reference/mode1_four_20261110/analyze_three_rounds.py` | 三轮复算脚本 |

### 15.3 诊断采集与分析

| 文件 | 用途 |
|---|---|
| `handoff_multiworkers/reference/mds1_diag_integration/abba_20261109T124409Z/ABBA归因报告.md` | 早期 system CPU／锁／IO 同窗口归因 |
| `handoff_multiworkers/reference/stg1_cross_layer_diag/run_stg1_cross_layer_diag.sh` | `stg_1` 八臂诊断入口 |
| `handoff_multiworkers/reference/stg1_cross_layer_diag/analyze_stg1_cross_layer.py` | 跨层汇总与 H1／H2／H3 |
| `handoff_multiworkers/reference/filemap_spin_diag/filemap_spin_diag.patch` | filemap 精确采集九文件补丁 |
| `handoff_multiworkers/reference/filemap_spin_diag/raw_offcpu_stack_incremental.patch` | off-CPU 完整栈键修正 |
| `handoff_multiworkers/reference/filemap_contention_diag/filemap_contention_diag.patch` | 等待者分组增量补丁 |
| `handoff_multiworkers/reference/filemap_contention_diag/run_stg1_contention_diag.sh` | contention 八臂入口 |
| `handoff_multiworkers/reference/filemap_contention_diag/analyze_contention_eight_arm.py` | 最新八臂独立复算 |
| `handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/` | holder 实现前的实验脚本备份，**不是新采集器** |

### 15.4 关键结果报告

| 文件 | 结论 |
|---|---|
| `handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261110T123752Z/分析结论.md` | 首轮跨层热点 |
| `handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261110T191415Z/复测对比结论.md` | 跨层热点复测 |
| `handoff_multiworkers/reference/stg1_cross_layer_diag/results/filemap8_20261111T084353Z/分析结论.md` | 首轮精确 filemap 八臂 |
| `handoff_multiworkers/reference/stg1_cross_layer_diag/results/20261111T121544Z/复测对比结论.md` | 精确 filemap 独立复测 |
| `handoff_multiworkers/reference/filemap_contention_diag/results/contention_20261111T134316Z/integration_contention_analysis.json` | 等待者 integration |
| `handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/八臂锁等待者分析结论.md` | 最新 contention 八臂完整结论 |

---

## 16. 不要做的事

- 不要把 holder 诊断称为已实现或已验证。
- 不要直接重跑三轮性能四格来替代机制诊断。
- 不要把历史 w1／w2 的配置交互称为纯 worker 数效应。
- 不要把 `stg_1／mds_1` 描述成具有稳定 IO 策略收益的案例。
- 不要把 filemap 的锁等待全部归给 ghost，或声称策略回调位于 `i_pages.xa_lock` 内。
- 不要把绝对 Δcycles/op 与相对倍率混用。
- 不要把 pairwise overlap 当成墙钟时间，或把插桩吞吐与无插桩吞吐直接比较。
- 不要因为当前多核净收益为负就立即废除全部研究，也不要为了保留多核无限重复相同实验。
- 不要跳过离线正反例、目标机编译、合成、空载和真实 integration 直接运行 holder 八臂。
- 不要未经批准安装内核或重启。

---

## 17. 可直接粘贴到新会话的续作说明

```text
继续 cache_ext 多 workers 主线。当前会话直接运行在塔式 123 本机。先阅读：
1. /root/cache_ext/scripts/handover/多workers全流程交接.md
2. handoff_multiworkers/reference/replay与多核执行_可行性与必要性大纲.md
3. handoff_multiworkers/reference/filemap_contention_diag/results/contention8_20261111T180639Z/八臂锁等待者分析结论.md

多核前先通过 cache_ext_reclaim_budget_mode_v1 修复 shrink_lruvec 原生 inactive-file 预算未扣除 cache_ext 实际回收量的问题，避免原生 fallback 稀释策略回收控制权；后续严格对照统一 mode1，按实际 reclaimed 扣减并保留有界 fallback。机制成立不等于性能收益，不得忽略部分 trace 的吞吐退化或不确定结果。

当前运行内核是 6.6.8-cache-ext-cache-ext-before-nodepub，不是近期实验的 budgetmode1，预算开关当前不存在。静态实现和编译可以先做；真实 integration 前必须核对目标内核，安装或重启必须先获得批准。

当前严格三轮 96 臂性能对照、stg_1 跨层诊断、两轮 filemap 八臂和 contention 八臂均已完成。prxy_0 有局部稳定净收益；mds_1/stg_1 有 CPU 需求但稳定退化；stg_1 的 S3FIFO 特有 filemap 增量以单次慢路成本为主。等待集中于同一 mapping 锁是各臂共性，不识别 holder；策略 folio_added 等钩子在 i_pages.xa_lock 解锁后。

当前唯一任务：在 /root/cache_ext/filemap_holder_diag/ 下实现独立的最小 holder 区间诊断覆盖层。/root/cache_ext/handoff_multiworkers/reference/filemap_holder_diag/remote_baseline/ 是实验脚本备份，不是新实现。用 fexit/_raw_spin_lock_irq 和 fentry/_raw_spin_unlock_irq 配对实际持锁，严格过滤目标锁，记录 holder 身份、调用栈、持锁 ns 和与 replay 等待的时间重叠，显式处理发现前事件、orphan、嵌套冲突、并发去重和停止边界守恒。

依次通过离线正反例、目标机编译、合成、真实空载加载和一个真实 integration 后，再决定是否运行新八臂。不要直接重跑旧八臂，不选择优化补丁，不修改内核／策略／frozen runner；安装内核或重启必须先批准。中文沟通，不使用子代理。
```
