# 在另一台 Linux 服务器上复现 cache_ext

## Git 克隆与 Twitter 实验

### 源机器

Linux 子仓库保存 F1 源码。主仓库保存该提交的子模块指针、`scripts/configs/f1.config`、补丁、构建清单和策略源码。无需再生成一份 F1 完整补丁。两个仓库都要提交并推送，先处理 Linux。以下命令针对当前两个分支，提交前检查暂存区。

```bash
cd /root/cache_ext
python3 -B scripts/lruvec_l1s1nf.py check-patch
git -C linux add -- include/linux/{cache_ext,memcontrol,pagemap}.h mm/{cache_ext_ds.c,cache_ext_ghost.c,cache_ext_ghost_fifo_core.h,filemap.c,memcontrol.c,vmscan.c}
git -C linux diff --cached --stat
git -C linux commit -m '保存 cache_ext F1 内核源码基线'
git -C linux push origin cache_ext
```

主仓库至少应提交以下文件。保留 My-YCSB 和 LevelDB 原子模块指针。若暂存区有无关更改，请先分开处理。

```bash
cd /root/cache_ext
git add -- linux .gitignore TRANSFER.md scripts/{restore_sources.py,configs/f1.config} \
  scripts/{lruvec_l1,lruvec_l1s1,lruvec_l1s1nf,native_shadow_c1,reclaim_f1_ab,ghost_g2_ab,ghost_g3_ab,audit_filemap_lock_coverage}.py \
  scripts/build_install_lruvec_l1s1{,nf}.sh scripts/analyze_{c1_baseline_ab,c1_shadow_ab,twitter_l1_ab}.py \
  scripts/tests/test_twitter_l1s1.py bench/{twitter_host,a_bench_twitter_trace}.py blocks/host_snapshots.py \
  eval/twitter/{README.md,a_single_policy_compare.sh,a_total_single_policy_compare.sh} \
  policies/{.gitignore,Makefile,vmlinux.h,cache_ext_fifo.bpf.c,cache_ext_lib.bpf.h,cache_ext_s3fifo.bpf.c,cache_ext_s3fifo.c,cache_ext_l1_torture.bpf.c,cache_ext_l1_torture.c} \
  patches/{my_ycsb_cache_ext_v1,reclaim_ref_transfer_f1_v1}.patch patches/6.6.8-*-f1-c1*.patch \
  results/analysis/reclaim_ref_transfer_f1/validation.json results/analysis/{native_shadow_ghost_c1,lruvec_l1,lruvec_l1s1,lruvec_l1s1nf}/record.json
git diff --cached --stat
git ls-files -s linux
git -C linux rev-parse HEAD
```

确认最后两条命令给出的提交号相同、暂存内容正确，再提交并推送主仓库。

```bash
git commit -m '支持从 Git 恢复 F1 和运行 L1s1 / L1s1nf Twitter 对照'
git push origin no_kernel_change
```

### 目标机器

在同配置的 Ubuntu 机器上使用 Bash。需要能通过 SSH 读取两个 GitHub 仓库，另需 cgroup v2、Clang/LLVM 17、内核构建依赖、配套的 libbpf 和 bpftool、Python 的 psutil、ruamel.yaml、PyYAML、CMake、C++17、yaml-cpp、Snappy。保持项目路径为 `/root/cache_ext`。以下命令用于首次克隆，已有干净克隆可在更新主仓库后从恢复命令开始。

```bash
set -e
cd /root
git clone -b no_kernel_change git@github.com:BBBBBBlack/cache_ext.git cache_ext
cd /root/cache_ext
python3 -B scripts/restore_sources.py
make -s -C linux LLVM=1 CC=clang-17 syncconfig </dev/null
python3 -B scripts/lruvec_l1s1nf.py check-patch
cmake -S My-YCSB -B My-YCSB/build -DCMAKE_BUILD_TYPE=Release
cmake --build My-YCSB/build --target run_leveldb init_leveldb -j4
My-YCSB/build/run_leveldb --diagnostics-version
```

恢复脚本按主仓库记录初始化 Linux、LevelDB 及其依赖、My-YCSB，补齐 F1 配置并应用 My-YCSB 补丁。可重复执行。已有子模块版本不符、配置不一致或补丁冲突时会停止。遇到不同提交时先确认本地工作已保存，再更新对应子模块。此脚本不自动切换已有工作树。预期诊断版本为 `benchmark-snapshots-v1`。

确认 /boot 空间及目标内核版本未被占用，编译安装 L1s1nf。

```bash
cd /root/cache_ext
JOBS=4 bash scripts/build_install_lruvec_l1s1nf.sh --execute
```

从 GRUB 选择 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1nf` 启动。重启后运行以下命令。若要使用保留 node 的 L1s1，改用下文 L1s1 的安装、启动、核验及策略构建命令。

```bash
cd /root/cache_ext
python3 -B scripts/lruvec_l1s1nf.py verify --configure &&
python3 -B scripts/lruvec_l1s1nf.py build-policies --output results/analysis/lruvec_l1s1nf/policies_w4000000
```

单独复制源机器的 `/root/data/twitter/traces/twitter_wss.csv` 到目标机同一路径。准备好实际 trace 或配置 rsync 来源。新数据库需要每个 cluster 的 init、bench 和 init_complete 三个文件。已核实本地输入时加 `fetch=local`。预览通过后再在空闲主机上执行正式实验，实验会调整宿主机设置，详见 [Twitter 说明](eval/twitter/README.md)。

```bash
bash eval/twitter/a_total_single_policy_compare.sh clusters=17
bash eval/twitter/a_total_single_policy_compare.sh clusters=17 --execute
```

默认每个 cluster 运行一轮 ABBA，顺序为原生、S3FIFO、S3FIFO、原生，全部使用 mode 1。省略 `clusters=17` 则覆盖默认五个 cluster。

---

## 用源码压缩包复现 L1s1

## 源机器

在原仓库的 F1 工作树执行。导出前会校验 F1、C1、L1 和 L1s1 的源码与补丁。再次导出会替换同名压缩包和校验文件。

```bash
cd /root/cache_ext
python3 -B scripts/export_source.py
scp dist/cache_ext.tar.zst dist/cache_ext.tar.zst.sha256 root@目标主机:/root/
```

压缩包包含当前工作树中的源码、补丁、构建清单、`linux/.config` 和 `policies/vmlinux.h`。它保留 Linux、My-YCSB 等独立仓库的本地修改，省略 Git 历史、已安装的内核、旧实验输出和已删除的 RocksDB 目录。导出脚本在原仓库使用。解压后无需拉取子模块。

MSR 数据单独复制。以下示例只准备 `src2_0`，目标机的 `/root/data/msr` 需已创建。

```bash
scp /root/data/msr/{msr_wss,src2_0}.csv root@目标主机:/root/data/msr/
```

## 目标机器

以下命令假定使用相同的 Ubuntu、cgroup v2、LLVM/Clang 17、内核构建依赖、Python 依赖、g++、Git、GNU tar、zstd 及项目配套的 libbpf 和 bpftool。策略 Makefile 使用绝对路径，请保持项目位于 `/root/cache_ext`。用 Bash 以 root 身份执行。

### 首次解压和准备

仅在目标目录尚不存在时执行。构建脚本用 Git 记录内核补丁差异，因此在新副本中为 F1 源码建立本地索引。`syncconfig` 从随包配置生成 `auto.conf` 等文件，以便构建脚本读取内核版本。

```bash
(
  set -e
  cd /root
  test ! -e cache_ext && test ! -L cache_ext || exit 1
  sha256sum -c cache_ext.tar.zst.sha256
  tar --zstd -xf cache_ext.tar.zst
  cd cache_ext
  git -C linux init -q
  git -C linux add -f -- . ':!.config'
  mkdir -p backups /root/data/msr
  make -s -C linux LLVM=1 CC=clang-17 syncconfig </dev/null
  python3 -B scripts/lruvec_l1s1.py check-patch
)
```

若配置哈希校验失败，先检查工具链与原机器的差异。保留原清单和 SHA。避免对 `policies/` 运行 `make clean`，它会删除构建所需的 `vmlinux.h`。

### 编译、安装和启动

确认目标机没有同名内核和备份，且 `/boot` 有足够空间。脚本构建并安装内核，结束时将磁盘源码恢复到 F1。

```bash
cd /root/cache_ext
JOBS=4 bash scripts/build_install_lruvec_l1s1.sh --execute
```

安装成功后，在目标机 GRUB 中选择 `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1s1` 启动。重启后核验本机新生成的内核身份，再构建策略。

```bash
cd /root/cache_ext
python3 -B scripts/lruvec_l1s1.py verify --configure &&
python3 -B scripts/lruvec_l1s1.py build-policies --output results/analysis/lruvec_l1s1/policies_r2_w4000000
```

### 试跑

确认两个 CSV 已就位。先预览实验，正式执行时在命令末尾追加 `--execute`。每次正式运行使用新的 `--run-id`。

```bash
cd /root/cache_ext
bash scripts/run_l1_ab.sh --run-id transfer1 --policy-build results/analysis/lruvec_l1s1/policies_r2_w4000000 --traces src2_0 --arms base,s3fifo_node,s3fifo_lruvec_cap --cycles 1
```

## 单独恢复 Git 克隆中的 My-YCSB

以下步骤仅用于新克隆的根仓库。上面的源码压缩包已包含改动，解压后可跳过补丁，直接编译。补丁只恢复 My-YCSB 的源码和配置，内核、BPF、Twitter 实验脚本、WSS 表和 trace 需另行准备。

在源机器上将 `patches/my_ycsb_cache_ext_v1.patch` 随根仓库提交，保留 My-YCSB 子模块原有的提交指针。无需向上游 My-YCSB 推送。补丁 SHA-256 为 `6132b063d2b6ee3fb7514384ba11d8ad5996436bc7284550f16b8aeeb9af3346`。

在目标机器新克隆的项目根目录执行一次。命令只初始化 My-YCSB 和相邻的 LevelDB 子模块，并检查基线及工作树。

```bash
(
  set -eu
  cd /root/cache_ext
  git submodule update --init -- My-YCSB leveldb
  test "$(git -C My-YCSB rev-parse HEAD)" = df9f1a666c5c5ec97d62c6f7773876426c1d88c9
  test "$(git -C leveldb rev-parse HEAD)" = 66f3f5b84d827defdbeb60bc62af7a2d86c18668
  test -z "$(git -C My-YCSB status --porcelain -uall)"
  patch=../patches/my_ycsb_cache_ext_v1.patch
  git -C My-YCSB apply --check "$patch"
  git -C My-YCSB apply "$patch"
  git -C My-YCSB apply --reverse --check "$patch"
)
```

应用后 My-YCSB 会显示本地修改和新增文件。编译需要 CMake、C++17、yaml-cpp、Snappy 和 libbpf 开发文件。LevelDB 由 My-YCSB 的 CMake 一起编译。

```bash
cd /root/cache_ext
cmake -S My-YCSB -B My-YCSB/build -DCMAKE_BUILD_TYPE=Release &&
cmake --build My-YCSB/build --target run_leveldb init_leveldb -j4 &&
My-YCSB/build/run_leveldb --diagnostics-version
```

预期输出为 `benchmark-snapshots-v1`。若需要撤销且应用后没有再编辑这些文件，可在项目根目录先执行 `git -C My-YCSB apply -R --check ../patches/my_ycsb_cache_ext_v1.patch`，确认后去掉 `--check` 执行撤销。该操作会移除补丁新建的文件。
