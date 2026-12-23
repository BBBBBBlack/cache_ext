# cache_ext · Twitter / LevelDB 实验分析交接

2026-12-23，供远程 Linux 服务器上的新会话使用。项目根目录为 `/root/cache_ext`。请用中文回复。

## 1. 接手后直接做什么

用户已在这台服务器上跑完 Twitter 实验。请**直接分析已有结果**，找出每个 cluster 上 baseline、FIFO、S3FIFO 的吞吐和尾延迟差异，判断减少读 I/O 带来的收益能否抵消额外 CPU，哪些差异可能来自实验顺序、设备延迟、回收或工作负载变化。给出按 cluster 的数据、证据强度、适用场景和下一步建议。

先查所有候选目录。最初全量批次中途断开，随后用户询问从 cluster18 续跑。**很可能 cluster17 在旧批次，18、20、24、25 在新批次**。这只是查找线索，尚未从远端文件确认批次名、完整性和结果。不要只分析最新目录，也不要直接拼接两次的 cluster18。

本任务为离线分析。保留原数据、计划、SHA、已有报告和未提交修改，在新的 `results/analysis/twitter_review_<UTC>/` 下写派生文件。无需重跑、编译、重启、切换内核、执行 `verify --configure`、修改 sysfs、删除数据库或拉取新版本。项目根仓库和 `linux/` 是独立 Git 工作树。若本机源码、旧文档、当前 `uname` 与实验记录不同，以实验时的快照为准。

## 2. 实验背景

cache_ext 是基于 eBPF 的 Linux 文件页缓存替换框架。长期目标是根据应用阶段在策略间平滑切换。本轮只评价静态策略。My-YCSB 回放 Twitter trace，操作 LevelDB，策略作用于内核文件页缓存。一个应用操作可能涉及多个文件页、多个块请求，也可能完全不读盘。

| 实验臂 | 含义 |
|---|---|
| `base` | 同一实验内核上不挂载策略，使用 Linux 原生回收。不能把它称为未打补丁的上游内核。 |
| `fifo_lruvec_cap` | 单条 FIFO 策略链表，从冷端选页，跳过暂不合适的候选。构建变体为 `fifo`。 |
| `s3fifo_lruvec_cap` | S3FIFO 的 small/main 两条队列，使用 C1 原生 shadow 历史。构建变体为 `s3fifo_shadow_l1`。 |

预期内核为 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf`。同名版本在其他机器可能有后续修改，逐批核实 build ID、boot ID、补丁哈希和 loader SHA。不要套用另一台服务器的 build ID、设备号、MSR 结果或后续 LFU 修改。

- **L1s1nf** 将受管 folio 通过 `folio->lru` 连接到所属 memcg、NUMA node 的 lruvec 策略队列，复用 `lru_lock`。频率等元数据保存在 `folio->cache_ext_state`。BPF 直接接收 folio。此版本移除了独立 node 后端，内核身份文件没有 `backend` 字段是正常的，计划和结果用 1 表示 lruvec。
- **预算 mode 1** 按策略实际回收页数扣减原生 inactive-file 扫描预算。**shortfall mode 1** 在策略回收不足时，按剩余预算和实际缺口限制受管页的兜底扫描。S3FIFO 设置 small 优先。兜底不调用策略评分，隔离后仍按内核规则尝试回收，可能失败。mode 2 才有额外策略重试。本轮不测 mode 2。
- **C1 shadow** 在文件页重新加入时检查原生 XArray shadow。有效、同回收目标 memcg、未失效且逻辑距离小于窗口时进 main，否则进 small。预期窗口 4,000,000，以 manifest 为准。距离来自原生回收域逻辑时钟，非墙钟秒数。写入也可能命中，全局回收留下的 root shadow 对子组可能是 foreign。shadow 命中、文件 refault、块设备读请求是三类不同计数。
- **S3FIFO** 访问时频率上限为 3。small 中高频页可晋升 main，main 扫描时递减频率，脏页有额外保护。small 扫描顺序受加载时容量约 1/15 及两个队列相对大小影响。若宿主机先发生全局回收，实际缓存可能远低于 cgroup 上限，需检查这一点。

## 3. 这轮怎么跑的

以下是历史命令，**不要重新执行**。第一条由用户确认，第二条是中断后建议的续跑方式。

```bash
bash eval/twitter/a_total_single_policy_compare.sh arms=base,fifo_lruvec_cap,s3fifo_lruvec_cap --execute
bash eval/twitter/a_total_single_policy_compare.sh clusters=18,20,24,25 arms=base,fifo_lruvec_cap,s3fifo_lruvec_cap --execute
```

| 项目 | 预期设置，最终以 plan、config 和有效 YAML 为准 |
|---|---|
| cluster | 17、18、20、24、25。每个 cluster 单独比较。 |
| 执行顺序 | 正向 base → FIFO → S3FIFO，反向 S3FIFO → FIFO → base，即 ABCCBA。README 默认双臂 ABBA 与这次显式三臂命令不同。 |
| 重复数 | 1 cycle = 2 passes，每臂 2 次，每 cluster 6 次。全部纳入应有 30 次正式 Trace。 |
| 负载 | 2 个 My-YCSB workers，CPU 亲和范围默认由 nproc 决定。45 秒预热，正式上限 1800 秒，默认忽略 nr_op，仍可能遇到 EOF。 |
| 容量 | `/root/data/twitter/traces/twitter_wss.csv` 的 `leveldb_kv_bytes` × 50%，向上取整到 MiB。默认超过 12 GiB 的 cluster **跳过**。计划缺项先查 WSS、实际参数及日志。 |
| 采集 | 预期 MGLRU 关闭、预算 1、shortfall 1、perf 关闭、cgroup 与宿主快照开启。正式阶段按 Trace begin/end 划分。 |

初始化库在 `/root/data/leveldb_twitter_cluster<N>_db`。每臂从该库同步到对应 `_db_temp` 副本，清理页缓存并预读 trace，随后执行预热及正式 Trace。传统 YCSB 的 `/root/data/leveldb_db` 与本轮无关。部分输入可能在切换 cluster 时自动清理，离线分析不要求重建数据库。

## 4. 定位结果和处理断点

先在远程服务器执行以下只读检查。若使用了自定义 `results_dir`，也查看实际输出路径。

```bash
cd /root/cache_ext
git status --short
git -C linux status --short
find results/twitter -maxdepth 2 -name plan.tsv -print | sort
for p in results/twitter/*/plan.tsv; do
    [ -f "$p" ] || continue
    d=${p%/plan.tsv}
    printf '\n--- %s ---\n' "$d"
    cat "$d/kernel.initial.json"
    awk -F '\t' 'NR>1 {n[$1]++} END {for (c in n) print "cluster",c,"planned",n[c]}' "$p"
    find "$d" -name kernel.after.json -printf '%P\n' | sort
done
```

每批根目录有 `kernel.initial.json`、`policy-manifest.json`、`inputs.sha256` 和预先写入的 `plan.tsv`。每次正式运行位于 `cluster<N>/<arm>/repeat<1或2>/no_perf/`。核对 `command.sh`、`console.log`、`kernel.before.json`、`kernel.after.json`、策略臂的 `loader.sha256`、`twitter_spc_*_none.json`、有效 YAML、cgroup JSONL 及对应的 `*.jsonl.host.jsonl`。同目录还可能有去掉 `_none` 的 JSON 副本，不能重复计数。计划、目录或 after 文件单独存在都不能证明一次运行有效。

**完整批次**可读原有 `analysis/README.md` 及 CSV。要重新计算，用新输出目录。下面假设已把 `BATCH` 设为选定的实际批次路径。

```bash
cd /root/cache_ext
REVIEW=$(mktemp -d "results/analysis/twitter_review_$(date -u +%Y%m%dT%H%M%SZ)_XXXXXX")
echo "$REVIEW"
python3 -B scripts/analyze_twitter_l1_ab.py "${BATCH:?请先设置实际批次路径}" --output "$REVIEW/$(basename "$BATCH")"
```

**中断批次**的分析器会检查整份计划并拒绝残缺结果。下列可选命令提取该批次中一个完整的三臂 cluster。先设置 `BATCH` 为旧目录，复用上面的 `REVIEW`。它仅在新的分析目录创建派生计划、来源说明和软链接，保留原始计划和全部校验。cluster17 是示例。遇到失败，记录实际缺失项，不补造 end、SHA 或身份文件。

```bash
CLUSTER=17
python3 -B - "${BATCH:?}" "${CLUSTER:?}" "${REVIEW:?}" <<'PY'
import csv, json, subprocess, sys
from pathlib import Path
src = Path(sys.argv[1]).resolve(strict=True)
c = str(int(sys.argv[2]))
out = Path(sys.argv[3]).resolve() / (src.name + '-cluster' + c)
with (src/'plan.tsv').open() as f:
    reader = csv.DictReader(f, delimiter='\t')
    rows = [r for r in reader if r['cluster'] == c]
arms = ['base', 'fifo_lruvec_cap', 's3fifo_lruvec_cap']
want = [(str(i//3+1), 'forward' if i<3 else 'reverse', str(i%3+1), a)
        for i,a in enumerate(arms + arms[::-1])]
got = [(r['repeat'],r['direction'],r['position'],r['arm']) for r in rows]
if got != want or any((r['cycle'],r['shortfall_mode'],r['perf_mode']) != ('1','1','none') for r in rows):
    sys.exit(f'Unexpected plan for cluster{c}: {got}')
out.mkdir(exist_ok=False)
view = out/'view'
view.mkdir()
for name in ['kernel.initial.json','inputs.sha256','policy-manifest.json','cluster'+c]:
    (view/name).symlink_to((src/name).resolve(strict=True))
with (view/'plan.tsv').open('x', newline='') as f:
    w = csv.DictWriter(f, fieldnames=reader.fieldnames, delimiter='\t')
    w.writeheader()
    w.writerows(rows)
(out/'source.json').write_text(json.dumps({'original':str(src),'cluster':c}, indent=2)+'\n')
subprocess.run([sys.executable,'-B','scripts/analyze_twitter_l1_ab.py',str(view),
                '--output',str(out/'analysis')], check=True)
PY
```

汇总时逐 cluster 记录来源目录、boot ID 和纳入的六个位置。旧批只取完整 cluster，新批从实际完成的 cluster 开始。若两批都有完整的同一 cluster，分开列出并注明选择依据，避免按结果好坏挑选。若均残缺，单独报告可用观测和缺口。避免跨批拼出一个 cycle。不同 cluster 可以来自不同批次，但每个对照必须使用同批同 cluster 的 base。

## 5. 分析前的核验

1. 检查每臂身份一致、预期内核和配置生效、loader SHA 与 manifest 对应、读取了正确的 WSS 行。比较批次间 `inputs.sha256` 及策略变体的哈希。若当前文件已变化，区分实验时的记录与今天的工作树。不要更新历史清单。
2. 检查 `console.log` 中的失败、OOM、提前退出、BPF 加载和策略统计。能找到时检查 FIFO 返回量、S3FIFO 的 `add_fail_total`、`cb_meta_missing`、队列负数计数、shadow hit/far/foreign/write。loader 输出可能含预热，未对齐 Trace 前后只作诊断。无法取得历史内核日志时注明未核实。
3. 对照 `per_run.csv` 核实正式时长、完成操作数、READ/UPDATE/INSERT/SCAN 等占比、CPU 范围、内存上限及 I/O 设备。固定时间内各臂可回放不同长度的 trace。若操作构成有偏移，按相同操作进度或相近窗口复核，说明限度。
4. 检查 `io_status`、宿主起止滞后和 `host_max_gap_s`。间隔超过 2 秒需要披露。计数缺失或回退保留为空。用实际 `config.db_device` 与 `host_disks.csv` 核对设备，必要时用 `lsblk`、`findmnt` 辅助识别，勿照抄其他主机的设备号。分析器的 `--device 主:次` 选择 cgroup I/O 层，`--disk 设备名` 选择宿主层，分开解释，避免叠加 dm、分区和物理盘。

## 6. 指标和解释边界

| 指标 | 计算口径和注意事项 |
|---|---|
| 吞吐、延迟 | 完成操作数 / Trace 秒数。平均延迟按操作数加权。READ P99 取各次 READ P99 的均值，另查 UPDATE 等主要操作。没有相应操作时留空。 |
| CPU/op | 目标 cgroup 的 `cpu.stat usage_usec` 增量 / 完成操作数，单位 µs/op。拆 user、system。双 worker 会并行，不能用每操作墙钟时间减 CPU/op 推算等待。 |
| I/O | 目标设备 `io.stat` 的 `rbytes/wbytes` 按 op 归一，`rios/wios` 按千操作归一。读量、读请求数和请求大小可能变化方向不同。总 GiB 仅作补充。 |
| refault/kop | `workingset_refault_file` 增量 / 操作数 × 1000。反映内核文件页 refault，不能直接换算为应用 miss、ghost 命中或物理读次数。 |
| 回收 | `reclaimed_pages` 是策略路径实际回收，`forced_scanned` 是受管页兜底扫描，`forced_pages` 是该兜底实际回收。区分 `fallback_calls` 和 `retry_calls`，mode 1 应无额外策略重试。base 的策略专属计数若为 0 或缺失，直接列绝对量。 |
| 宿主侧 | `device_read_us/write_us` 为 diskstats 耗时增量 / 完成 I/O 数。检查 kswapd CPU、全局和直接回收、内存 PSI、组外 CPU。组外 CPU 含其他负载，kswapd 可能已包含其中。不能全部归给策略。 |

先看读量减少能否伴随吞吐提升、CPU/op 和 P99 如何变化。若少读却更慢，排查每次读大小、设备延迟、写放大迹象、操作构成、system CPU 和后台回收。若 refault 降但读量不降，考虑 LevelDB 自身缓存、预读、文件生命周期和写入。快照缺少 compaction 事件时不能断言由 compaction 引起。本轮默认没有 perf，不能由 CPU/op 倒推出 SRCU、JIT、锁或 metadata 的精确占比。

历史 MSR 的主要启发是框架 CPU 和磁盘 I/O 可能互相抵消，设备时延和宿主回收也会改变结论。Twitter 涉及 LevelDB 用户态及后台工作，不能移植 MSR 的具体比例或胜负。

### 原服务器上的 L1s1nf 开销归因资料

下面的路径相对于原服务器的 `/root/cache_ext`。报告和分析器未纳入当前 Git 提交，远程 clone 可能没有。缺少这些参考资料仍能分析 Twitter。

| 路径 | 用途 |
|---|---|
| `results/analysis/nf_profile_attribution1_review/README.md` | 中文报告，第 2 节给出 src2_1 的 12 类增量成本。 |
| 同目录 `summary.csv`、`groups.csv`、`arms.csv` | 各类净 cycles/请求、细项样本与差值、每个实验臂的总指标。 |
| 同目录 `leaves.csv`、`caller_stacks.csv`、`halves.csv`、`audit.json` | 叶子函数、关键调用栈、前后半段和分析输入身份。 |
| `results/blocks/nf_profile_attribution1/` | 原始 perf 数据，覆盖 src2_1、proj_3、web_0、prxy_0。 |
| `scripts/profile_l1s1nf.py`、`scripts/analyze_l1s1nf_profile.py` | 采集及离线分类代码。无 perf 性能参照在 `results/blocks/l1_ab_nfperf_nf1/`。 |

原 MSR 诊断使用单 worker，每臂一次。每个 perf 样本的 period 仅归到一个叶子分组，按回放请求归一后减同 trace 的 base。src2_1 的 FIFO 和 S3FIFO 分别增加约 13,443 和 18,655 cycles/请求，SRCU 和可确认的 BPF 调用保护合计分别约占净增量的 28.4% 和 24.9%。这些数值是定位候选机制的背景，不能当成 Twitter 的测量值或删除代码可节省的比例。

## 7. 给用户交付的结果

- 先用中文给结论，说明有效 cluster、共几次正式运行、分批来源、异常和缺口。所有 cluster 都列出，区分跳过、缺失和无效。
- 第一张表按 cluster 列出 **baseline 吞吐与读 B/op、FIFO 相对 base 的读量及吞吐变化、S3FIFO 相对 base 的读量及吞吐变化**。第二张表列各臂的 CPU/op、写 B/op、refault/kop、forced pages/kop、平均延迟、READ P99 和设备读延迟。补充 S3FIFO 相对 FIFO 的直接对照。
- 每臂正式运行等权平均，变化率为 `100 × (候选均值 / 参照均值 − 1)`。同时列出两次结果或范围，检查正反方向是否一致。一个 cycle 只有两次/臂，双侧精确 Mann–Whitney 检验最小 p 为 1/3，不能声称 5% 显著。周期快照不算独立重复。S3FIFO 位于中间连续两次，ABCCBA 仍可能受非线性漂移影响。
- 用 `per_run.csv`、`means.csv`、`contrasts.csv`、`cycles.csv`、`host_disks.csv` 支撑判断。必要时用 `scripts/leveldb_io_windows.py` 细分时间段。报告中区分观测、可能原因和待验证假设，附源批次映射、可复算的脚本或命令、CSV 和中文 README 路径。

建议阅读顺序为 `eval/twitter/README.md` → `eval/twitter/a_total_single_policy_compare.sh` → `eval/twitter/a_single_policy_compare.sh` → `bench/a_bench_twitter_trace.py`、`bench/twitter_host.py` → `scripts/analyze_twitter_l1_ab.py`、`scripts/leveldb_io_windows.py`。若要核对策略源码，优先找对应 `policy-manifest.json` 记录的隔离构建目录，预期在 `results/analysis/lruvec_l1s1nf/policies_w4000000/`。顶层 `policies/`、`linux/` 可能仍是补丁基线。
