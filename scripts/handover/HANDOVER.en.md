# cache_ext handover: L1 lruvec backend and the l1s1 shortfall increment

Status as of 2026-12-15, ~14:40 UTC. Written for the agent taking over. The earlier Chinese
handover, [多workers全流程交接.md](多workers全流程交接.md) (2026-11-13), covers the multi-worker and
lock-diagnosis phase that came before this work.

**Where things stand:**
- **L1** (policy lists in `struct lruvec`) is built, has passed smoke and torture, and has had two
  pilot A/B runs.
- **Pilot results:**
  - L1 cuts per-request CPU clearly;
  - throughput gains are not yet proven;
  - S3FIFO on L1 refaults more than on the node backend on write-heavy traces.
- **l1s1** is the fix for those extra refaults. It is written, unit-tested and compiled, its
  policies are built, and the `-l1s1` performance kernel is installed. It has not been booted or
  run.

## 0. Read first, in this order

1. **§2 of this file: the working rules.** Breaking them has cost trust before.
2. [scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md](../OPTION_A_L1_STRUCTURE_FIRST.en.md): the L1
   plan, with its status log at the top, §7 validation and §8 decision points.
3. [scripts/L1_RUNBOOK.en.md](../L1_RUNBOOK.en.md): how L1 is checked, built and run.
4. [scripts/L1_SHORTFALL_PROPOSAL.en.md](../L1_SHORTFALL_PROPOSAL.en.md) and
   [results/analysis/lruvec_l1s1/README.en.md](../../results/analysis/lruvec_l1s1/README.en.md): the
   current increment.
5. The pilot reviews, in Chinese, written on tashi123:
   [pilot2](../../results/analysis/l1_ab_pilot2_review/README.md) and
   [pilot1](../../results/analysis/l1_ab_pilot1_review/README.md).
6. [scripts/OPTION_A_L1_PROPOSAL.en.md](../OPTION_A_L1_PROPOSAL.en.md): the code design
   (sketches, locking, races). Read it only when you change kernel code.

## 1. Project objectives

- **The base:** cache_ext (SOSP 2025 artifact, this repo) lets eBPF programs choose page-cache
  victims per memory cgroup on a modified Linux 6.6.8.
- **The long-term goal:** runtime policy scheduling and transition, meaning switching policies
  natively and cheaply. The user values credible, reproducible mechanisms over endless tuning.
- **The measured problem:** across the 26-trace MSR settle run at 50%, a policy (S3FIFO) is behind
  native reclaim on most traces. The main loss is policy CPU per evicted page, about
  0.4–0.9 µs on the node backend, not worse decisions.
- **Option A** ([scripts/OPTION_A_LRUVEC_BACKEND.md](../OPTION_A_LRUVEC_BACKEND.md)) moves the
  policy lists into the kernel's own LRU structure. **L1** is its first, structure-only step:
  - the same BPF programs make the same decisions;
  - only the data structure behind the kfuncs changes.
- **The bar** (plan §7.6, §8): S3FIFO's extra CPU over native must fall by **44–58%** from the
  node backend to L1. That's the cut needed for the target traces (prn_0, proj_3, src2_0,
  web_0) to become wins.
  - **If the cut falls short:** add kernel-side decisions (`decide` verdicts and kernel access
    modes, Option A M2/M3) as separate patches.
  - **If it clears the bar:** recalibrate the S3FIFO ghost window, then rerun the 26-trace set at
    50% and 25%.

## 2. Working rules (from the user; follow them exactly)

- **No ssh to tashi123** without telling the user the exact command and getting approval for
  that one command. Some remote data is off-limits, which is why the repo is mirrored locally.
  Work from the local mirror.
- **Building, installing, rebooting and every run on tashi123 are the user's.** You write
  patches, scripts and tests locally; the user runs them, and the results come back through
  Mutagen. Don't launch experiments, roll back source or reboot.
- **`linux/` in the mirror stays at F1.** Kernel changes live only in patch files under
  `patches/`. `linux/mm/vmscan.c` is user-owned: the L1 changes to it were approved item by item
  (plan §2), and any new vmscan change needs approval. l1s1 changed it inside its patch at the
  user's request.
- **Read-only, user-owned files:**
  - `scripts/run_msr_filled_f1.sh`, `scripts/tests/test_blocks_fill_backing.py`;
  - the `eval/blocks/` scripts and `bench/a_bench_blocks.py` (the harness).
- **Hard limits:**
  - don't modify frozen inputs;
  - don't fabricate files;
  - don't replace recorded SHA values to make a check pass; a real source change gets a
    `revisions` entry;
  - never overwrite an experiment directory: build and run scripts refuse an existing output,
    so use a new name;
  - no `reset --hard`-style restores or blanket cleanups, and don't restore files the user
    deleted.
- **Scripts that hardcode `/root/cache_ext`** or need the modified kernel are run remotely. Don't
  change their paths to suit the local copy.
- **Docs:**
  - maintain English `*.en.md` only; Chinese `X.md` files are ad-hoc translations, so don't sync
    or delete them;
  - draw diagrams in plain text;
  - keep UTF-8, LF line endings and case-sensitive file names.
- **Design decision:** the L1 state word keeps bit 0 as the format tag (state word vs node
  pointer). Don't propose removing it, replacing it with a format byte, or removing the node
  backend.
- **Parallel edits:** someone on tashi123 (the user or another agent, who writes Chinese READMEs
  under `results/analysis/`) also edits L1 files. That includes `record.json`,
  `L1_RUNBOOK.en.md`, `run_l1_ab.sh`, `lruvec_l1.py`, `l1_checks.py`, `analyze_l1_ab.py`, the
  build scripts and the patches.
  - Before editing a shared file, look for newer remote changes (`find . -newer <file>` or
    compare mtimes) and read them.
  - Ask the user before writing a shared file. Never edit a file on both sides at once.
- **Privacy:** keep the user's personal details out of anything sent to outside services.

## 3. Environment

| Item | Value |
|---|---|
| Experiment host | `tashi123` (root), project `/root/cache_ext`. 16.2 GB RAM, so cgroup limits above that never bind (global reclaim). NVMe: a WD_BLACK AN1500 (RAID-0 card) behind dm-1, device `253:1` in `io.stat` |
| Local mirror | `/home/black/ClaudeProjects/cache_ext` (WSL2). Not a git repo. **No compiler, no make, no pip** |
| Sync | Mutagen session `cache-ext`, two-way safe. Not synced (remote only): `vmlinux`, `System.map`, `policies/*.out`, `*.o`, `results/**/seeds`, `perf.data*`, `.git`. Missing locally is not lost |
| Run hygiene | Pause Mutagen during runs: its agent used 30–50% of CPUs 1–3 in earlier runs. Every arm waits 15 s from the backing rewrite (the settle gate). MGLRU off, `vmscan.cache_ext_budget_mode=1` |
| Toolchain on tashi123 | `LLVM=1 CC=clang-17`; BPF built with clang-17 and `/usr/local/sbin/bpftool` |

## 4. Code architecture

### 4.1 Repository layout (the parts that matter now)

```
linux/                 kernel tree at F1 (base); patched only by applying patch files
patches/               kernel and policy patch stack (§4.2); patches/history/ = superseded
policies/              BPF policies at F1: cache_ext_s3fifo.bpf.c/.c, cache_ext_fifo.bpf.c/.c,
                       cache_ext_lib.bpf.h (kfunc declarations), cache_ext_l1_torture.bpf.c/.c
scripts/               stage helpers, build scripts, runners, analysers, checks, plan docs
scripts/tests/         unit tests (python -m unittest discover -s scripts/tests -p 'test_l*1*.py')
eval/blocks/, bench/, blocks/   replay harness (user-owned): a_single_policy_compare.sh,
                       a_bench_blocks.py, native_replay
results/blocks/<run>/  raw A/B runs        results/l1_checks/<suite>_<id>/  smoke and torture
results/analysis/<topic>/  records, reviews, policy builds   backups/<release>/  kernel archives
```

### 4.2 Patch stack and kernel releases

Each stage is one kernel patch (plus a policy patch where needed). It is applied with
`patch -p1 --fuzz=0`, checked forward and in reverse on copies, and recorded with SHA-256 hashes.

```
F1 tree (linux/) = budget mode 1 + B1 + delete-split v2 + G2 + G3 + F1      release ...-f1
  + C1   patches/...-f1-c1.patch (+ _policy)   native-shadow ghost          release ...-f1-c1
  + L1   patches/...-f1-c1-l1.patch (+ _policy) lruvec backend               release ...-c1-l1, -l1dbg
  + l1s1 patches/...-f1-c1-l1s1.patch (+ _policy) reclaim shortfall          release ...-c1-l1s1 (-l1s1dbg)
```

- **Full release names** start with `6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-`.
- **Earlier stages:** each has its analysis directory under `results/analysis/`. For example,
  `hotspot_b1_*`, `delete_split_*`, `ghost_g2_*`, `ghost_g3_*`, `reclaim_f1_ab_g3_f1_01`.
- **C1:** S3FIFO's ghost uses the kernel's native workingset shadow entries (refault distance on
  the `nonresident_age` clock, window 4M pages) instead of a kernel FIFO ghost. Record:
  [results/analysis/native_shadow_ghost_c1/](../../results/analysis/native_shadow_ghost_c1/).
- **L1:** record at
  [results/analysis/lruvec_l1/record.json](../../results/analysis/lruvec_l1/record.json). It includes the
  reclaim fixes (L1r1), merged on 2026-12-14; the pre-merge patch is in
  `patches/history/l1_before_reclaim/`.
- **l1s1:** record at
  [results/analysis/lruvec_l1s1/record.json](../../results/analysis/lruvec_l1s1/record.json), revision 1
  (the policy-patch fix, §5.3).

**Stage helpers** follow one pattern (`native_shadow_c1.py`, `lruvec_l1.py`, `lruvec_l1s1.py`).
Their commands:
- `check-patch`: exact forward and reverse on temp copies; it also works in the local mirror;
- `apply-kernel` / `revert-kernel`: in place, with `--execute`;
- `check-source`, `write-identity`, `build-policies`;
- `verify`: the running kernel must match the archived build ID and the record;
- `backend` (and `shortfall` for l1s1).

The build scripts `build_install_*.sh`:
- refuse an existing archive or install;
- hold the blocks run lock;
- apply the stack, build, archive to `backups/<release>/` (with `identity.json`), install, and
  restore `linux/` to F1;
- never reboot.

### 4.3 cache_ext in the kernel

**Policy interface:** a BPF `struct_ops` (`struct cache_ext_ops`) attached per memory cgroup.
Callbacks:
- `init(memcg)`: creates lists with `bpf_cache_ext_ds_registry_new_list`;
- `folio_added`: admits a folio to a list (`list_add_tail` / `list_admit_tail`);
- `folio_accessed`;
- `evict_folios(ctx, memcg)`: walks lists with `bpf_cache_ext_list_iterate_extended` and returns
  victims through `CACHE_EXT_EVICT_NODE`, `CONTINUE_ITER` or `RETRY_LATER`;
- `folios_evicted`.

**Per-cgroup registry:** `memcg->nodeinfo[0]->cache_ext_ds_registry`. It holds the attach
`generation`, `backend`, `id_bitmap` and, for the node backend, a hash of lists.

**Two backends, chosen per attach** with `/sys/module/cache_ext/parameters/backend`:

```
node backend (0, original)               lruvec backend (1, L1)
- separate cache_ext_list_node per       - lists inside struct lruvec: lruvec->ce.lists[1..7],
  folio, lists in the registry             linked through folio->lru under lru_lock
- folio also on the native LRU           - managed folios are on the policy lists only,
  (activation, native inactive scan)       counted as LRU_INACTIVE_FILE
- list handle = cache_ext_list address   - list handle = CE_HANDLE(generation, id)
```

- **L1 state word** (`include/linux/cache_ext_state.h`), stored in `folio->cache_ext_state`, the
  field that holds the node pointer on the node backend:
  - bit 0: format tag;
  - bits 1–3: home list id;
  - bits 4–11: epoch;
  - bit 12: reclaim-deferred (kept dirty);
  - bit 13: recent-deferred;
  - bit 14: insert at cold end;
  - bits 16–39 and 40–63: two 24-bit metadata fields. S3FIFO keeps freq (0–3) in `metadata[0]`
    and a promoted flag in `metadata[1]`.
- **Kfuncs** dispatch on `registry->backend`, for example `cache_ext_l1_new_list`,
  `cache_ext_l1_iterate` and `cache_ext_l1_admit`.
- **The walker** (`ce_walk` in `mm/cache_ext_lruvec.c`) calls the BPF callback per folio. Victims
  are isolated in place through an evict sink (plan §12.4).
- **Access:** the L1 `mm/swap.c` hunk sets `PG_referenced` on managed folios and never activates
  them.
- **Detach:** a drain moves managed folios back to the native lists, then `del_all` clears the
  registry.

### 4.4 Reclaim path (`shrink_lruvec` in `mm/vmscan.c`, inside the patches)

```
budget    = nr[LRU_INACTIVE_FILE] at this priority
remaining = sc->nr_to_reclaim - sc->nr_reclaimed
policy call: cache_ext_isolate_and_reclaim(min(budget, remaining))   -> BPF evict_folios
mode 1: nr[LRU_INACTIVE_FILE] -= policy reclaimed
[l1s1 mode 2: one more policy call for the picks reclaim kept]
goal met -> return
short    -> fallback_calls++; L1 forced walk on the policy lists:
            cache_ext_l1_fallback_budget -> cache_ext_lruvec_fallback(share, goal, cap)
            takes folios from the cold ends, no BPF call
then the native loop for unmanaged pages
```

Counters are in `memory.cache_ext_reclaim_stat`:
- `calls`, `requested_pages`, `returned_*`, `submitted_*`, `reclaimed_pages`;
- `keep_*` (why reclaim kept a pick);
- `deferred_*`, `fallback_calls`;
- `forced_scanned` and `forced_pages` (the L1 forced walk);
- `node_api_calls`, which must stay 0 on the lruvec backend;
- l1s1 adds `forced_first_scanned` and `retry_*`.

### 4.5 Policies

- **FIFO:** one list.
- **S3FIFO** (the C1 shadow build with the L1 accessor port: variant `s3fifo_shadow_l1`):
  - lists: main (id 1) and small (id 2), created in that order;
  - `evict_small` promotes a folio with freq + dirty penalty > 1, else evicts it;
  - `evict_main_iter` runs rounds 0–3, decrementing freq and evicting when freq < round;
  - it chooses small when `small >= cache/15 || main <= 2*small`;
  - its small and main sizes are BPF counters, decreased in `folios_evicted` using the promoted
    flag.
- **`s3fifo_shadow_c1`:** the unported build, used as the accessor-cost control on the node
  backend.
- **Torture policy:** test-only; modes never, partial, and lists.

### 4.6 Experiment tooling

- **`scripts/run_l1_ab.sh`:** same-boot A/B with arms `base`, `fifo_node`, `fifo_lruvec`,
  `s3fifo_node`, `s3fifo_lruvec`, `s3fifo_c1_node` (plus the l1s1 arms, §5.4).
  - Order: one warm-up per trace, then each cycle runs the arm list forward and back.
  - Cgroup: 50% of the working set, capped at 12 GiB; 15 s settle gate.
  - Per arm it sets the backend and checks it with `verify`, and saves the arm's kernel log.
  - Dry run unless `--execute`; results go to `results/blocks/l1_ab_<id>/`.
- **`scripts/analyze_l1_ab.py`:**
  - validates every arm: hashes, attach and drain lines, settle record, `node_api_calls`;
  - compares pairs with exact two-sided Mann–Whitney tests;
  - verdicts: structure (FIFO lruvec CPU < node), prxy_0 no-regression, equivalence (FIFO reads
    and refaults within 1% on hm_0, web_0, src2_1), and reported-only S3FIFO cut, accessor
    control and shortfall.
- **`scripts/l1_checks.py`:** smoke (5 cases, performance kernel) and torture (10 cases, debug
  kernel).
- **`scripts/run_settle_ab.sh` + `settle_monitor.py` + `analyze_settle_ab.py`:** the equal-delay
  baseline-vs-policy runner used before L1.

## 5. Implementation details

### 5.1 L1 forced walk (`cache_ext_lruvec_fallback`)

- **Mode 0 (the current L1 behaviour):**
  - batches of `min(nr_to_scan - scanned, 32)`, with the goal checked only between batches;
  - per batch, lists are visited in id order, each taking `DIV_ROUND_UP(batch*left[id], total)`
    from its cold end;
  - at most 32 visits per lock hold, with per-list visit budgets `left[id]` snapshot on the
    first pass.
- **Zone and mapping checks:** zone-ineligible folios rotate to the hot end; unmappable mapped
  folios are skipped.
- **Budget refund:** while short, only scanned credit is deducted; once the goal is met, the full
  share is deducted.

### 5.2 Why S3FIFO refaults more on L1 (the motivation for l1s1)

- **What the forced walk takes:** S3FIFO's policy call stops at the cold end, and the forced walk
  then takes exactly the folios S3FIFO would examine next, with no BPF call and no freq check.
  That includes main-list folios with freq > 0 and small-list folios with freq > 1, which S3FIFO
  would keep.
- **On the node backend** the native inactive scan fills the shortfall instead. Folios accessed
  twice or refaulted are protected there by activation, which L1 turns off for managed folios.
- **Volume:** the walk overshoots the goal (up to 32 per pass).

Pilot2, per-run means:

| Trace, policy | Policy picks reclaim kept | Forced evictions | Ratio |
|---|---|---|---|
| src2_0 S3FIFO | 2,216 | 6,325 | 2.9× |
| prxy_0 S3FIFO | 2,681 | 3,898 | 1.5× |
| src2_1 S3FIFO | 793 | 3,090 | 3.9× (99 short passes, ≥31 forced per pass) |

The FIFO control shows no refault difference: for FIFO, the cold end is its own next victim.

### 5.3 l1s1 (reclaim shortfall), the current increment

Proposal: [scripts/L1_SHORTFALL_PROPOSAL.en.md](../L1_SHORTFALL_PROPOSAL.en.md). Files and
commands: [results/analysis/lruvec_l1s1/README.en.md](../../results/analysis/lruvec_l1s1/README.en.md).
Review diff of the shared scripts:
[shared_scripts.diff](../../results/analysis/lruvec_l1s1/shared_scripts.diff).

**Switch:** `/sys/module/vmscan/parameters/cache_ext_shortfall_mode`, lruvec backend only.
- **0:** legacy.
- **1:** the forced batch is capped at `goal - reclaimed`, and the lists are taken from strictly
  in the policy's order.
- **2:** first, one more policy call for the picks reclaim kept. It runs only when the policy
  returned everything asked and reclaim kept some. The request is
  `min(shortfall, budget left, kept)`, from the same budget. Then the mode-1 walk.

**Order kfunc:** `bpf_cache_ext_list_set_forced_order(memcg, const u64 *lists, u32 lists__sz)`,
registered in the `cache_ext_registry_ops` set.
- **When:** only from the attaching task while `ops->init` runs.
  `cache_ext_ds_registry_open_init()` and `end_init()` around `ops->init` in `mm/cache_ext.c` set
  `registry->order_task`.
- **Once per attach:** the first call uses up the attempt even if it fails.
- **Return codes:** `-EPERM` outside the window, `-EALREADY` after the first call, `-EINVAL` or
  `-ENOENT` for a bad array or handle.
- **Handle checks before the write lock:** on lruvec through `ce_handle_id()`, via the new
  `cache_ext_l1_forced_order()`; on node through `cache_ext_ds_registry_get()`, which takes the
  registry read lock.
- **Storage:** lruvec stores `forced_order` (7 ids × 4 bits). Node stores nothing.
- **Reset:** fields reset in `begin_generation`; the order is cleared in `del_all`, after the
  drain.

**Other changes:**
- **Counters:** `forced_first_scanned`, `retry_calls`, `retry_requested`, `retry_pages`.
- **`cache_ext_isolate_and_reclaim`** gains a `returned` out argument.
- **New helper:** `cache_ext_retry()`.
- **Mode-0 guarantee:** mode 0 keeps the old walk's behaviour exactly: the same list order and
  the same proportional split. The loop was rewritten, so the C harness checks the old cases.

**Policy patch:**
- **S3FIFO** sets the order `{small, main}` in `init` when built with `S3FIFO_FORCED_ORDER=1`
  (the Makefile default). A failure fails the attach, and the kfunc is declared strongly, so an
  l1s1 build loads only on `-l1s1` kernels. `S3FIFO_FORCED_ORDER=0` gives the `idorder` variant.
- **Torture policy:** probes the kfunc (expected 0, -114, -1) and prints
  `[L1 torture] <when> order_init=.. order_again=.. order_late=..`.
- **Revision 1:** `typedef int64_t s64` in the torture loader. The bpftool skeleton uses `s64`.

**New scripts:**
- **`scripts/lruvec_l1s1.py`:** the stage helper. `build-policies` keeps the variant names the
  runner knows and marks each one with `l1s1_policy_patch`.
- **`scripts/build_install_lruvec_l1s1.sh`:** the build script for the `-l1s1` release.

### 5.4 Shared scripts changed for l1s1 (on 2026-12-15, at the user's request)

- **`run_l1_ab.sh`:**
  - picks `lruvec_l1s1.py` when `uname -r` ends in `-l1s1`;
  - new arms: `s3fifo_lruvec_cap` (mode 1), `s3fifo_lruvec_retry` (mode 2) and
    `s3fifo_lruvec_cap_idorder` (mode 1, idorder build);
  - sets, checks and resets the mode per arm;
  - refuses a build that doesn't match the kernel.
- **`analyze_l1_ab.py`:**
  - the new arms and pairs;
  - mode and order validation;
  - Mann–Whitney tests on refaults and device reads;
  - a reported `shortfall` verdict. It adopts mode 2 on resolved lower refaults and device reads
    on src2_0 and prxy_0, with resolved higher CPU/req on no trace.
- **`l1_checks.py`:**
  - accepts `-l1s1` and `-l1s1dbg` with an l1s1 build;
  - `--shortfall-mode N`;
  - the order-probe checks;
  - `forced_from_first_list`, `no_retry_calls`, `no_forced_first_scanned`.

## 6. Experiments and results

### 6.1 Before L1 (pointers; details in the result directories)

- **C1** (`native_shadow_ghost_c1/`): on memcg-limit traces C1 makes the same decisions as F1's
  FIFO ghost, with about 0.25–0.4 µs less CPU per reclaimed page.
- **Harness artifact:** baseline arms started their replay about 10 s earlier than policy arms
  (policy load). That favoured the baseline in every older baseline-vs-policy result. The fix is
  the equal-delay settle gate (D = 15 s): with it, hm_0, web_0 and prxy_0 are at parity.
- **26-trace MSR settle run at 50%** (`settle_ab_msr26_p50_20261201T171635Z`, reviewed in
  `results/analysis/settle_ab_msr26_p50_20261201T171635Z_review_20261202/`):
  - S3FIFO is ahead on prn_1, web_0 and prxy_0, and behind on 16 traces;
  - extra policy CPU is about 0.4–0.9 µs per evicted page;
  - S3FIFO misses more on proj_0 and src1_2;
  - traces whose cgroup would exceed RAM run under global reclaim.

### 6.2 L1 validation

| Check | Result |
|---|---|
| Smoke s1–s3 (pre-merge), s4 (merged L1, 2026-12-14) | s4: PASS 5/5 ([summary](../../results/l1_checks/smoke_s4/summary.json)) |
| Torture t1, t2 (`-l1dbg`, pre-merge sources) | 10/10 cases passed after a runner fix |
| Torture on merged `-l1dbg` | Not run. The runbook says both builds need fresh runtime validation |
| `lru_lock` diagnostic (plan §7.7) | Script not written |

### 6.3 L1 pilot A/B runs (kernel `-l1`, build `427dc926…`, boot `145f130b…`)

**pilot1** (`results/blocks/l1_ab_pilot1`): src2_0 only, 1 cycle, 2 runs per arm.
- FIFO structure verdict: `fail` on means (+0.29% CPU, p = 0.67; with 2v2 the minimum p is 1/3).
- S3FIFO extra-CPU cut: 43.0%.

**pilot2** (`results/blocks/l1_ab_pilot2`): src2_1, src2_0, prxy_0; 3 cycles, 6 runs per arm;
111 runs, all exit 0, analyzer errors empty; `overall: pass` on this subset. L1 against node:

| Trace | Policy | CPU/req | Extra-CPU cut | Throughput | Device reads | Refaults |
|---|---|---|---|---|---|---|
| src2_1 | FIFO | −7.03% (p .002) | 38.3% | +4.15% (p .002) | −0.004% | +0.001% |
| src2_1 | S3FIFO | −5.50% (p .002) | 26.5% | +4.99% (p .18) | −0.002% | +0.001% |
| src2_0 | FIFO | −1.99% (p .002) | 51.9% | +3.08% (p .041) | −0.12% | +0.11% |
| src2_0 | S3FIFO | −1.83% (p .002) | 42.2% | −0.62% (p .39) | +1.30% | **+6.85%** |
| prxy_0 | FIFO | −0.19% (p .94) | 11.7% | −1.59% (p .18) | −0.04% | +0.02% |
| prxy_0 | S3FIFO | −0.54% (p .13) | 80.8% (tiny base) | +0.11% (p .94) | +0.64% | **+4.12%** |

- **Equivalence:** only src2_1 has run so far, and it is well within 1%. hm_0 and web_0 are
  missing.
- **Accessor port cost:** S3FIFO node (ported) vs `s3fifo_c1_node` costs +0.339 µs/req on src2_1
  (+1.0%, p = .002). It isn't detected on the other two traces.
- **src2_0 S3FIFO:**
  - L1 saves about 89 ms CPU per run, but the extra read waits (+1,446 read I/Os, about 31 µs
    each) cost about 45 ms of it;
  - one slow run (arm 14) also moves the mean;
  - every S3FIFO lruvec run had more refaults than every node run on src2_0 and prxy_0.
- **Early stalls:** 5 of 36 runs on src2_0 had a slow first second across backends (low
  cgroup CPU, no reclaim yet). The cause is unknown and it adds noise.
- **Device latency** drifts between runs (host NVMe read latency 96–146 µs on src2_1), so mean
  throughput gains of 4–5% can't all be credited to L1.

### 6.4 l1s1 so far (all on tashi123, run by the user, 2026-12-15)

| Step | Result |
|---|---|
| `lruvec_l1s1.py check-patch` | PASS (also passes locally) |
| Unit tests (`unittest.log`) | 61 tests OK. Includes the C harness `test_l1s1_reclaim.c`: cap, policy order, order encoding, kfunc rules on both backends |
| Object compile (`objects.log`) | The 5 changed objects compile with clang-17. Only warning: the existing 1040-byte stack frame in `__cache_ext_isolate_and_reclaim`, identical in L1r1 |
| Policy build `policies_w4000000` | Failed on the torture loader (`s64`). Fixed in policy-patch revision 1. The failed directory is kept |
| Policy build `policies_r2_w4000000` | OK, all variants (manifest `kernel_increment: l1s1`) |
| `-l1s1` performance kernel | Built and installed 2026-12-15T14:31:16Z (`backups/…-l1s1/`, build ID `2a570b75…`). Six stack-frame warnings, none new in cache_ext code. Not booted yet |
| `-l1s1dbg` | Not built |
| Smoke, torture, A/B on l1s1 | Not run |

`record.json` `validation` entries for l1s1 still say `NOT_RUN`; whoever owns the record can fill
them in from the table above.

## 7. Current challenges

1. **S3FIFO's extra refaults on L1** for write-heavy traces (src2_0 +6.9%, prxy_0 +4.1%). The
   cause and the fix are in §5.2 and §5.3; l1s1 is untested.
2. **CPU savings don't become throughput.** L1's per-request CPU cut is clear, but on src2_0
   the extra reads cancel half of it. Elapsed-time gains of about 0.5% are below the noise, so
   judge L1 and l1s1 by refaults, device reads and CPU per request.
3. **S3FIFO's cut is just under the bar:** 42–43% on src2_0 against the 44–58% needed. Only one
   of the four target traces (prn_0, proj_3, src2_0, web_0) has been run.
4. **Noise sources:**
   - early-run stalls of unknown cause;
   - NVMe latency drift and the drive's slow/fast read modes after idle;
   - Mutagen CPU load;
   - 16 GB RAM, so large traces run under global reclaim.
5. **Incomplete validation:**
   - equivalence on hm_0 and web_0;
   - the full A/B (7 traces);
   - torture on the merged `-l1dbg`;
   - the `lru_lock` diagnostic;
   - the S3FIFO window recalibration (plan §12.3), which is still the untuned 4M pages.
6. **Accessor port overhead:** about 1% CPU on src2_1.
7. **Process:** records and shared scripts are edited on both sides. Release names are reused by
   merged builds (`verify` checks build ID and patch hashes), and archives can't be overwritten.

## 8. Progress timeline

| Date | Step |
|---|---|
| ≤ 2026-11-27 | F1 stack; C1 written, built and A/B'd |
| 2026-12-01/02 | Harness start-delay artifact found; settle runner; 26-trace MSR run at 50%; analysis of where policy CPU goes |
| 2026-12-08/09 | L1 plan and proposal; L1 kernel and policy patches written; reclaim split into walker and evict sink |
| 2026-12-10/11 | `-l1` built; smoke 5/5; `-l1dbg` torture 9/10, then 10/10 after a runner fix |
| 2026-12-14 | Reclaim fixes (L1r1) merged into L1 and rebuilt; smoke s4 PASS; A/B runner and analyzer; pilot1 |
| 2026-12-14/15 | pilot2 (3 traces × 3 cycles) and its review; the refault penalty traced to the forced walk |
| 2026-12-15 | Shortfall proposal (alternatives weighed: CLOCK on `PG_referenced`, deferred bits, policy metadata, weighted start); l1s1 written, tested and built as above |

## 9. Next steps

### 9.1 Finish l1s1 (the user runs each step; results sync back)

From `/root/cache_ext`, with the policy build `results/analysis/lruvec_l1s1/policies_r2_w4000000`:

```bash
JOBS=4 bash scripts/build_install_lruvec_l1s1.sh --execute-debug
```

Boot `-l1s1` (the user), then:

```bash
python3 -B scripts/lruvec_l1s1.py verify --configure
```

```bash
python3 -B scripts/l1_checks.py smoke --policy-build results/analysis/lruvec_l1s1/policies_r2_w4000000 --run-id s1m0 --shortfall-mode 0 --execute
```

Repeat with `--shortfall-mode 1` (run id `s1m1`) and `2` (`s1m2`). On `-l1s1dbg`:

```bash
python3 -B scripts/l1_checks.py torture --policy-build results/analysis/lruvec_l1s1/policies_r2_w4000000 --run-id s1t1 --shortfall-mode 1 --execute
```

Back on `-l1s1`, with Mutagen paused:

```bash
bash scripts/run_l1_ab.sh --run-id shortfall1 --policy-build results/analysis/lruvec_l1s1/policies_r2_w4000000 --traces src2_0,prxy_0,proj_3 --arms s3fifo_node,s3fifo_lruvec,s3fifo_lruvec_cap,s3fifo_lruvec_retry --cycles 3 --execute
```

- **Optional arm:** add `s3fifo_lruvec_cap_idorder` to `--arms` to separate the policy order from
  the cap.
- **Checking the A/B:**
  - The analyzer's `shortfall` verdict decides adoption.
  - mode-0 `s3fifo_lruvec` should reproduce pilot2.
  - Forced evictions on src2_0 should fall from about 6,300 to at most about 2,200 in mode 1, and
    far lower in mode 2.
  - Refaults should return to the node range (src2_0 26,166–26,499; prxy_0 23,086–23,191).
  - Check `forced_first_scanned` > 0 in capped arms, `retry_requested - retry_pages`, and CPU per
    request (mode 2 adds at most about 16 ms per run on src2_0).
- **After the A/B:**
  - **If a mode is adopted:** merge l1s1 into L1 the way L1r1 was merged (history directory,
    record revision, same-name rebuild), with the owner's agreement. Then decide the default mode.
  - **If not:** keep L1 as is and report.
  - Either way, the CLOCK-on-`PG_referenced` second chance (proposal §9) stays an option inside
    the capped walk.

### 9.2 Then the rest of the L1 plan

1. **Full A/B** (`run_l1_ab.sh --run-id ab1`, 7 traces): equivalence on hm_0, web_0 and src2_1,
   plus the target traces prn_0, proj_3, web_0. Use the adopted l1s1 mode if there is one.
2. **Torture on the merged `-l1dbg`**, which the runbook still requires.
3. **Plan §8 decision:** if S3FIFO's cut stays below 44–58%, add M2/M3 (kernel `decide` verdicts,
   access modes) as separate patches. If it clears the bar, recalibrate the S3FIFO window on L1
   (§12.3), then rerun the 26-trace set at 50% and 25% with the settle runner.
4. **The `lru_lock` hold-time diagnostic** (plan §7.7): its script is not written yet.
5. **Smaller open items:**
   - the accessor-port cost (+1% CPU on src2_1);
   - the cause of the early-run stalls;
   - a 25% S3FIFO check;
   - analyzer support for merging run directories.

## 10. Key files index

| Topic | File |
|---|---|
| L1 plan, status log, decisions | `scripts/OPTION_A_L1_STRUCTURE_FIRST.en.md` |
| L1 code design | `scripts/OPTION_A_L1_PROPOSAL.en.md` |
| L1 runbook | `scripts/L1_RUNBOOK.en.md` |
| l1s1 proposal / record / README | `scripts/L1_SHORTFALL_PROPOSAL.en.md`, `results/analysis/lruvec_l1s1/` |
| Patches | `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1{,-l1,-l1s1}{,_policy}.patch` |
| Kernel L1 code (in the patched tree) | `mm/cache_ext_lruvec.c`, `include/linux/cache_ext_state.h`, `mm/cache_ext_ds.c`, `mm/cache_ext.c`, `mm/vmscan.c`, `mm/swap.c`, `include/linux/mm_inline.h` |
| Stage helpers and builds | `scripts/native_shadow_c1.py`, `scripts/lruvec_l1.py`, `scripts/lruvec_l1s1.py`, `scripts/build_install_lruvec_l1{,s1}.sh` |
| A/B and checks | `scripts/run_l1_ab.sh`, `scripts/analyze_l1_ab.py`, `scripts/l1_checks.py` |
| Tests | `scripts/tests/test_lruvec_l1.py`, `test_l1_checks.py`, `test_l1_ab.py`, `test_l1_reclaim.py/.c`, `test_l1s1.py`, `test_l1s1_reclaim.py/.c` |
| Results | `results/blocks/l1_ab_pilot{1,2}/`, `results/analysis/l1_ab_pilot{1,2}_review/`, `results/l1_checks/` |
