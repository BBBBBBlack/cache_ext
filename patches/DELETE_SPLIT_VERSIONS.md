# Split 补丁版本

当前源码为 **B1 + Split v2 + ghost G2**（2026-11-15 后续更新）。已按用户要求
反向应用 `batch_delete_split_v3.patch` 并核验精确 v2 基线，再应用独立
`ghost_slot_compact_g2_v1.patch`。说明见 `scripts/GHOST_G2_SPLIT_V2.md`。
v1/v2/v3 原补丁与 SHA 均保留。以下 v3 章节描述历史应用方式，不能直接当成当前状态。

## v3：增加批量删除

`delete_split_b1_v3.patch` 是从原 B1 出发的完整补丁，包含 v2 的全部内容，
以及 `delete_from_page_cache_batch()` 的两阶段删除。
`batch_delete_split_v3.patch` 则是 v2 → v3 的独立增量，只改变该函数。
当前已经应用，**无需重复应用**。

```bash
# 仅从原 B1 出发使用完整 v3：
cd /root/cache_ext/linux
git apply --check ../patches/delete_split_b1_v3.patch
git apply ../patches/delete_split_b1_v3.patch

# 当前 v3 若只想退回 v2，使用增量的逆补丁：
git apply --reverse --check ../patches/batch_delete_split_v3.patch
git apply --reverse ../patches/batch_delete_split_v3.patch
```

以上是两个不同起始状态的操作示例，不要整段连跑。
v3 全量逆补丁则恢复原 B1。v2 起点只需正向应用 `batch_delete_split_v3.patch`。
正反向还原已在临时目录验证，未对工作树执行回退。

说明与验证命令：`scripts/BATCH_DELETE_SPLIT_V3.md`。
尚未安装或运行 v3 内核；原 v1 构建/验证/切换脚本的身份检查不适用于 v3。

## v2：历史版本

`delete_split_b1_v2.patch` 是从原 B1 出发的完整合并补丁，包含：

- `delete_split_b1_v1.patch`：回收成功路径 __remove_mapping 的两阶段删除。
- `filemap_remove_split_v2.patch`：普通 filemap_remove_folio 的两阶段删除。

v2 不包含批量删除改造。以下为 v2 的历史应用与撤销方式，不适用于当前 v3 工作树。
从原 B1 源码应用时只需 v2 一份，不能再叠加上述两个组成补丁。

```bash
cd /root/cache_ext/linux
git apply --check ../patches/delete_split_b1_v2.patch
git apply ../patches/delete_split_b1_v2.patch
```

在 v2 源码上完整撤销至 B1：

```bash
cd /root/cache_ext/linux
git apply --reverse --check ../patches/delete_split_b1_v2.patch
git apply --reverse ../patches/delete_split_b1_v2.patch
```

若只撤销普通删除扩展、保留已测 Split v1，则反向应用
`filemap_remove_split_v2.patch` 即可。

v1 保持原文件和原 SHA，供已完成实验及旧构建/切换脚本的身份核验使用。
不要把 v2 的新增范围标记为已通过 v1 的真实运行验证。
旧脚本固定的是 v1 身份，不能直接用于当前 v2 源码。

合并验证：从备份 B1 应用 v2 后逐文件与当前源码及顺序应用两个组成补丁的结果一致；
反向应用精确还原 B1。记录位于
`results/analysis/delete_split_b1_v2_combined_20261115/validation.json`。
