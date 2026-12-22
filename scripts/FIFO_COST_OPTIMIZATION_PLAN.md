# FIFO 回收与节点维护优化方案

2026-11-16。基于当前磁盘 B1 + Split v2 + G2 源码审查；本次仅制定方案，未修改
内核、策略或正在执行的实验。不包含无 folio_accessed 回调时的入口优化。

## 判断与证据边界

优先尝试减少重复引用操作、逐页LRU加锁和重复接纳事务，不继续只把工作搬到锁外。
前两项是源码可确认的重复操作，不代表已经测得它们是剩余成本中最大的两项。
现有no_perf结果不足以给出收益百分比，历史perf分类也不能作为当前的可节省上限。

依据：

- `mm/cache_ext_ds.c::cache_ext_list_node_try_pin` 先 folio_try_get，再 pin_count++。
- `mm/vmscan.c::__cache_ext_isolate_and_reclaim` 每批最多32候选，每个候选调用
  `cache_ext_isolate_folio`，该函数再次 folio_try_get，逐页获取/释放LRU锁。
  隔离成功随后 node_unpin 又 folio_put。第一份引用始终存在时第二次获取是可审查的
  引用交接机会；不能单独删除第二次get而保持原unpin不变。
- `mm/vmscan.c::isolate_lru_folios` 原生批量扫描在锁内处理多页并汇总LRU计数。
  现有 `folio_lruvec_relock_irq[save]` 支持同lruvec复用锁；调用前必须满足memcg绑定
  稳定条件，不能仅凭所有候选来自同一policy便认定同lruvec。
- 加入路径是 `valid_folios_add` 的 registry写锁+all_nodes锁，再经FIFO watchlist
  判断，list_add_tail又读锁查句柄、写锁入队。node已发布但尚未入策略队列的窗口存在。
- 当前 registry->nr_nodes 在相关框架代码中仅初始化/加减，修改已有all_nodes锁保护。
  可审查去原子或删除计数，但量级小，不单独组织内核大矩阵。
- 历史node publication解耦未证明稳定w1收益，不能将它重新包装为新高收益候选。
  已有Split/FIFO返回对照w2约+4.2%吞吐、−3.07%CPU/op，w1约+1.09%/−1.11%；
  这些收益不能再次归给新方案。

## F1：候选引用直接交接给隔离路径（建议首个独立补丁）

现状成功路径：

```
选页：folio引用+1，node pin+1
隔离：folio引用再+1，取得PG_lru所有权并摘原生LRU
unpin：folio引用−1，node pin−1
原生reclaim持有剩下的一个folio引用
```

候选成功路径：

```
选页：folio引用+1，node pin+1
隔离：使用已有引用，取得PG_lru所有权并摘原生LRU
交接：原引用转给原生reclaim；只归还node pin
```

成功候选少一次folio引用获取和一次释放，不省略node pin保护、PG_lru原子仲裁或
候选双向绑定核验。node pin在隔离结束前一直保护node->folio不被迁移重绑。

实现范围：

- 新增仅供内核回收路径调用的“消费既有pin引用”接口；不向BPF提供任意指针的
  转移接口。沿用现有受pin保护的folio/node校验，接口契约明确消费的恰好一份引用。
- 隔离失败、失效绑定、已removed、已有其他隔离者、unevictable：沿用完整unpin，
  释放folio引用。成功分支才将folio引用转交，并执行node-only的pin归还/释放仲裁。
- 节点释放逻辑共用，不把迁移使用的node-only reservation与普通候选pin混用；
  最后pin归还后不再访问node。保证进shrink_folio_list前候选pin已全部归还。
- `nodes_to_evict`由当前BPF可见ctx返回，安全性不能靠新helper名字保证；需审计
  verifier/现有ctx可信边界，至少不放宽原有合法来源、绑定和引用所有权要求。

风险收益：工作量减少明确；通常是小幅CPU候选，高周转可能累积，低周转收益弱。
最重要的风险是引用少放、多放或移交后仍按原unpin路径放引用，引发UAF/回收拒绝。
目标文件 `cache_ext_ds.c`、`cache_ext.h`、`vmscan.c`；不改变FIFO选页顺序。

## F2：同lruvec批量隔离，摊薄LRU锁和计数（建议第二个独立补丁）

当前批大小32但隔离逐页加锁；新实现仍按原候选顺序处理，复用连续同lruvec的锁，
切换lruvec或结束时解锁。先保留原引用协议，单独测F2，最后再与F1组合。

- 继续逐个核验、取得PG_lru所有权；成功取得后按内核约定保持memcg归属稳定，
  再使用匹配/重锁协议。不得在一次提前采样后直接信任归属。
- 同一段持锁只做LRU摘链与必要账务，保持目前逐个list_add形成的reclaim列表顺序。
  不在lru_lock内调用BPF、registry helper、shrink_folio_list、最后folio_put或unpin。
  原ctx数组可保存待归还的pin，使用固定成功位图，无需动态上下文分配。
- 失败项的引用清理延后到LRU解锁后；所有候选pin在进入原生shrink前归还，避免
  暂存引用改变ref_freeze结果。明确每个失败/早退分支的PG_lru、引用及统计所有权。
- 首版只合并锁。若证实有效，独立增量再按(lruvec, active/inactive, zone)汇总页数，
  在相同锁内统一更新LRU账务；切换lruvec前刷完。不能把folio数当base pages。
- 每段最多当前32候选，必要时缩小段长；不提升回收批大小，不改变预算/fallback。

同一lruvec且全成功的一批，LRU锁理论上32对→1对；不是整个回收路径32倍加速。
node/registry锁、原生XArray锁仍在。锁持有更久可能拖慢其他原生LRU用户，w2尤其
需要检查；不能以锁次数下降代替端到端结果。

## F3：小范围消除查表与修改间的重复加锁

- `bpf_cache_ext_list_add_tail` 的读锁查表+写锁修改，合并成最终写锁内查表和入队。
  提供明确“调用者已持锁”的lookup，保留retired、绑定、已挂链和错误返回检查。
- extended iterate采用已有B2思路，将源/目标句柄解析合入最终锁内。
- 两项独立比较；查表进入写锁会延长排他段。每次入队少一对读锁较明确，iterate
  每批少一对读锁会被32页摊薄，收益预期更低。
- 不直接把FIFO切换到S3FIFO admit API来假装等价：后者增加generation、metadata、
  EVER_ADMITTED和ready语义，必须作为明确协议修改审查。

## F4：创建—发布—接纳合一（最建议的架构调整）

把新增接纳模式作为显式能力，由FIFO先使用；普通legacy政策保持现有接口。
目标是每个成功接纳folio只执行一次registry事务，且只为实际接纳对象创建node。

```
folio成功进入page cache，xa_lock已释放，调用者仍持folio锁
  进入当前ops的SRCU生命周期
  FIFO检查watchlist
  新 admit_or_create(handle, folio, generation)
    锁外GFP_NOWAIT分配/初始化候选node
    一次registry写锁：重验generation、closing、句柄及现有绑定
      all_nodes锁：登记新node
      初始化metadata/state/ready，尾插policy list，最后发布folio绑定
    解锁
  退出SRCU
```

要点：

1. 新模式下原 `valid_folios_add` 不再提前为所有文件创建node。watchlist过滤仍保留，
   只移动它与分配的相对位置。全是受管backing时省不掉节点数，主要收益是事务合并；
   不能宣传本批一定能少分配大量节点。
2. 分配失败不漏记失败、不形成半发布节点。尚未发布的候选node可走普通释放；
   已发布node仍沿用RCU+pin，不能提前复用。
3. generation、handle、closing在最终锁内共同核验，锁序保持registry→all_nodes。
   未完全初始化前，任何合法查询都不能观察到可接管绑定。遇到已有node时需区分
   未接纳、已接纳、旧代/迁移/removed，不覆盖旧绑定，不靠list_empty推断未接纳。
4. 新模式取消“detach后继续预建空node”的需求；先关闭新接纳、取消发布ops、排空
   已开始回调，再清理all_nodes。独立删除与迁移仍需现有RCU/锁协议配合，SRCU排空
   不能代替它们。兼容旧节点和模式转换需要明确规则。
5. 保留all_nodes：它仍用于找到离开policy list但尚存活的节点、detach清理等。
   不为减少一次锁直接删掉登记表。
6. 不给FIFO临时移位/dirty重试新增行为，不修改原生选页保护；旧接口、temp双轨和
   attach前驻留页的接管必须单独审查，首版仅支持显式启用的新FIFO接纳模式。
   此方案不自动解决旧驻留页预热，但不得比现有协议悄悄漏掉本应接管的added事件。

它比旧node publication解耦进一步减少重复工作，而不是仅把发布等待换一把锁。
不过每folio分配/RCU释放、all_nodes维护和策略链表仍存在，所以不承诺消除整个
node生命周期成本。F3的add部分收益与F4重叠，不得相加。

## F5：FIFO专用批量选页原语（后备架构候选）

BPF每批调用内核 `fifo_select_batch`，内核直接执行固定的uptodate/LRU/writeback
筛选、deferred处理、pin和尾移，避免每候选一次通用回调及通用move分支。

- 第一版保持现有过滤、检查顺序、原队尾stop边界、4097次现状上限、候选数量和
  选中即尾移语义；不能顺便“修复FIFO算法”或添加active保护。
- FIFO现有回调也更新全局诊断计数；新原语可返回批次局部计数，再聚合一次，
  分清核心选页降本与统计写入降本，避免只用关闭诊断的不同条件比较。
- 仍由BPF决定使用哪个list/原语、处理策略切换；固定筛选语义移到内核，牺牲一部分
  回调通用性。若目标要求每项决策均可BPF自定义，应保持通用后端供其他策略使用。
- 不能声称一次kfunc代替32次kfunc：当前本来是每批一次kfunc，减少的是内部逐页
  回调与通用分支。node、pin和锁开销仍保留。

## 暂不优先

- 重做node publication解耦：已有实验无稳定收益，保留作历史备选。
- registry整段移出xa_lock：已有方案会增加prepare/finish事务和pending分支；
  应在F1/F2后再权衡，不承诺重复Split的收益。
- per-CPU/node slab池：Linux分配器已有CPU本地快路，新增池仍需RCU宽限后才能复用，
  且有memcg退场、内存上限、跨CPU释放和后台工作成本。先减少必要操作更合算。
- 直接复用node的all_node和rcu字段：并发Split finish可能仍读取链表，不能只按
  removed状态就复用。专用slab也不能自动认定比当前kzalloc+kfree_rcu便宜。
- 将FIFO搬到原生folio->lru、彻底去node：原生active/inactive、fallback、迁移/隔离
  也使用该链，且项目需要策略双轨切换。实现意味着重构回收所有权与切换协议，
  不只是轻量FIFO优化，现阶段优先级低于F4。
- all_nodes异步清理、删除pin/RCU、无锁链表：生命周期债务或新重试成本尚未消除。

## 验证顺序与停止条件

推荐 F1 → F2 → F4；F3作低投入独立候选，F5在通用回调成本仍值得处理时再做。
每项先独立，确认有效后组合；不要把G2或不同Split版本掺入FIFO候选A/B。

1. F1逐分支验证引用账：成功/失败/重复候选/并发detach/迁移/最后pin释放；进入
   shrink时恰好保留隔离应持的一份引用。F2验证跨lruvec/zone、大folio、候选顺序、
   原生LRU账务、所有失败退出；F4验证入队/关闭/失败分配/已有绑定的交错。
2. 实际内核验证需要verifier加载、并发内存压力、迁移、truncate和attach/detach；
   模型测试与对象编译不能替代。检查锁序，不在正式性能轮挂重探针。
3. 固定同一基线（建议归档Split v2；G2有无必须两边一致）及policy/native/seed，
   记录build ID、boot ID、budget_mode=1、MGLRU=0。
4. 主负载stg_1 FIFO w1/w2；mds_0作为较小memcg回收案例，proj_3检查选页/IO行为
   未意外改变。prxy_1是低周转负对照，预期收益小；本轮明确搁置accessed入口优化。
   mds_1仅作全局压力补充，不充当受控50%WSS证据。
5. 比较原实现A/候选B的CPU/request、吞吐、成功回收与失败原因、IO/refault及宿主
   状态；有正向信号后做返回A确认。必要时分别记录后台CPU，但不引入重持锁探针。
6. 减少操作数是机制证据，最终采用要求重复的端到端净收益，超过实测波动，且
   不靠少回收、漏管或扩大fallback提速。看不到收益则停止该项，保留补丁记录。

当前不提供吞吐点预测：F1可定量到每成功候选少一对folio引用操作，F2可定量到
同lruvec的32候选少至一对LRU锁，F4可定量到接纳事务合并；这些都不是同倍数的
端到端收益。方案实施前不需要再扩展一轮重诊断来猜测收益。
