# L1 runbook: build, smoke, torture

How to take the L1 patches from the local mirror to results on tashi123. The plan is
[OPTION_A_L1_STRUCTURE_FIRST.en.md](OPTION_A_L1_STRUCTURE_FIRST.en.md), the code design is
[OPTION_A_L1_PROPOSAL.en.md](OPTION_A_L1_PROPOSAL.en.md) (§12 lists where the code differs from
its sketches).

## Current L1 patch, 2026-12-14

Apply the single L1 kernel patch on C1. It now includes zone-aware eligibility and
scan accounting, a limit of 32 fallback visits per lock hold, and the single-lruvec
reclaim path. The S3FIFO policy patch is unchanged. No revision selector is needed.

The release names remain `-l1` and `-l1dbg`. Smoke s3 and torture t1/t2 cover the
[earlier sources](../patches/history/l1_before_reclaim/record.json). The merged
[record](../results/analysis/lruvec_l1/record.json) tracks the new source hashes.
Both builds need fresh runtime validation. The installer refuses to overwrite existing
archives, images or modules. Preserve the old builds before replacing an installation.
Verification rejects a matching release with an older patch or build ID.

Run the commands from `/root/cache_ext`.

## Files

| File | What it is |
|---|---|
| `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1.patch` | Kernel patch, applies on F1 + the C1 kernel patch |
| `patches/6.6.8-cache-ext-budgetmode1-b1-delsplit2-g2-g3-f1-c1-l1_policy.patch` | S3FIFO accessor port, applies on F1 + the C1 policy patch |
| `results/analysis/lruvec_l1/record.json` | Patch and source hashes; `validation` is filled in as steps pass |
| `scripts/lruvec_l1.py` | Patch checks, apply/revert, policy builds, identity, `verify`, `backend` |
| `scripts/build_install_lruvec_l1.sh` | Builds and installs `-l1` (performance) or `-l1dbg` (torture) |
| `scripts/l1_checks.py` | Smoke (plan §7.3) and torture (plan §7.4) runner; dry-run by default |
| `scripts/run_l1_ab.sh`, `scripts/analyze_l1_ab.py` | Equivalence and performance A/B (plan §7.5, §7.6); dry-run by default |
| `policies/cache_ext_l1_torture.bpf.c`, `policies/cache_ext_l1_torture.c` | Test policy: never evicts, partial batches, 7 or 8 lists |
| `scripts/tests/test_lruvec_l1.py`, `scripts/tests/test_l1_checks.py`, `scripts/tests/test_l1_ab.py` | Unit tests |

## 1. Static checks (no kernel change)

```bash
python3 -B scripts/lruvec_l1.py check-patch
```

```bash
python3 -B scripts/tests/test_lruvec_l1.py
```

```bash
python3 -B scripts/tests/test_l1_checks.py
```

```bash
python3 -B scripts/tests/test_l1_ab.py
```

`check-patch` applies C1 then L1 to copies of F1 with `--fuzz=0`, forward and reverse, and
compares every file with the record. The unit tests also compile the state-word helpers with
the host compiler (skipped where there is none).

## 2. Kernels (needs approval: build and install)

Performance kernel, built in `linux/` like C1; `linux/` is back at F1 afterwards:

```bash
JOBS=4 bash scripts/build_install_lruvec_l1.sh --execute
```

Debug kernel for torture only (`DEBUG_VM`, `DEBUG_LIST`, `PROVE_LOCKING`,
`DEBUG_ATOMIC_SLEEP`, KASAN). It copies the patched sources to `/root/build/lruvec_l1_debug`
and builds there, so the in-tree performance build is untouched:

```bash
JOBS=4 bash scripts/build_install_lruvec_l1.sh --execute-debug
```

Neither script reboots. Booting a kernel needs a separate approval.

## 3. Policies

```bash
python3 -B scripts/lruvec_l1.py build-policies --output results/analysis/lruvec_l1/policies_r1_w4000000
```

Variants, each in its own directory with a manifest of artifact hashes:

- `s3fifo_shadow_l1`: the A/B S3FIFO object (C1 shadow build plus the accessor port), both
  backends;
- `s3fifo_shadow_c1`: the same without the port, for the accessor control arm (node backend);
- `s3fifo_audit_l1`: the audit build for the window recalibration (plan §12.3);
- `fifo`: unchanged FIFO;
- `torture`, `torture_never`, `torture_partial8`: the test policy and two harness-compatible
  wrappers.

## 4. Smoke on `-l1` (needs approval: boot and run)

`verify --configure` switches MGLRU off at run time (the `.config` enables it by default) and
sets budget mode 1. Attach refuses the lruvec backend while MGLRU is on, and MGLRU must stay off
while an L1 policy is attached (proposal §12 item 3).

```bash
python3 -B scripts/lruvec_l1.py verify --configure
```

```bash
python3 -B scripts/l1_checks.py smoke --policy-build results/analysis/lruvec_l1/policies_r1_w4000000
```

```bash
python3 -B scripts/l1_checks.py smoke --policy-build results/analysis/lruvec_l1/policies_r1_w4000000 --execute
```

Cases: FIFO and ported S3FIFO on each backend, and the audit build on the lruvec backend. Each
case writes 1 GiB of files with `O_DIRECT`, attaches the loader to a 256 MiB `cache_ext_l1_*`
cgroup, reads the files twice, rewrites a dirty file, detaches and removes the cgroup. Checks:

- the case started cold: the data files were written back and evicted before it
  (`cold_start`). Every case reads the same files and a removed cgroup's page cache stays
  behind, charged to the offline memcg, so smoke `s2` (before this check) ran its later cases
  warm, with less policy reclaim in each successive case;
- the loader attached and exited 0; no OOM kill; the policy reclaimed pages;
- `node_api_calls` stayed 0;
- lruvec backend: `l1_managed_pages` > 0 during the run and 0 after detach, the drain logged
  a line, and no tagged word was left on the native lists (debug kernel only);
- no warning, BUG, KASAN, lockdep or list-corruption line in the kernel log.

Results: `results/l1_checks/smoke_<run_id>/` (one JSON per case and `summary.json`).

## 5. Torture on `-l1dbg` (needs approval: boot and run)

```bash
python3 -B scripts/l1_checks.py torture --policy-build results/analysis/lruvec_l1/policies_r1_w4000000 --execute
```

| Case | What it does | Passes when |
|---|---|---|
| `never_evict` | Test policy admits, never evicts | `forced_pages` > 0, no OOM kill |
| `partial_8_of_32` | Test policy returns at most 8 per call | `short_return_calls` > 0, policy reclaimed, no OOM kill |
| `lists_8_fails` | `init` asks for 8 lists | attach fails, the 8th `new_list` returned 0 |
| `lists_7_cycles` | 10 attach/detach cycles with 7 lists | every attach succeeds |
| `truncate_fadvise` | Background reads; truncate and rewrite one file, `DONTNEED` another | clean log, managed 0 after detach |
| `compaction` | Background reads; 10 × `compact_memory` | same |
| `mlock_munlock` | `mlock` 64 MiB of a managed file, then `munlock` | same |
| `dirty_writeback` | Three buffered rewrites of a managed file, then `sync` | same, policy reclaimed |
| `attach_detach_loop` | Background reads; 20 attach/detach cycles of FIFO | same |
| `rmdir_resident` | Remove the cgroup while the policy is attached and pages are resident | clean log, no OOM kill |

`rmdir_resident`: if `offline_css` has already cleared the cgroup's subsystem pointer when
detach runs, detach can't find the memcg and no drain runs. The managed pages then stay on the
policy lists of the offline memcg and are reclaimed through the fallback; the node backend's
registry teardown has the same gap today. Whether this happens depends on timing: `rmdir`
returns before the css goes offline. In torture `t1` the drain still ran and moved 64,672 pages
(`tagged_left=0`), so the no-drain path is not exercised. The runner therefore skips the drain
checks for this case.

Cases with several cycles (`lists_7_cycles`, `attach_detach_loop`) also check that the kernel
logged one `Registering struct ops` line per cycle (`all_cycles_attached`). In `t1` the runner
read every cycle's attach line from one shared log. Cycles 2–10 of `lists_7_cycles` therefore
looked attached at once and were interrupted before attaching. Now only each run's own output
counts; in `t2` all 10 cycles attached.

The runner takes the loader's own output as the attach signal, and the FIFO and S3FIFO loaders
write to a block-buffered log: their attach line appears with the first stats print, 10 s (FIFO)
or 30 s (S3FIFO) after the attach. Workloads and `cycle_seconds` therefore start that much
later; in `t2` each `attach_detach_loop` cycle was attached a median 12.6 s, not 2 s. This
does not affect the checks.

## 6. Equivalence and A/B on `-l1` (needs approval: boot and run)

One run covers plan §7.5 and §7.6. Boot `-l1` (one boot only), then:

```bash
python3 -B scripts/lruvec_l1.py verify --configure
```

```bash
bash scripts/run_l1_ab.sh --print-order
```

```bash
bash scripts/run_l1_ab.sh
```

The second command prints the arm order. The third is a dry run: it checks the policy build
against its manifest and prints every harness command without running anything.

A short pilot on the shortest trace, one cycle (13 arms):

```bash
bash scripts/run_l1_ab.sh --run-id pilot1 --traces src2_0 --cycles 1 --execute
```

The full run, 7 traces × 25 arms:

```bash
bash scripts/run_l1_ab.sh --run-id ab1 --execute
```

- **Arms:**
  - `base`;
  - `fifo_node` and `fifo_lruvec`: one FIFO object on backend 0 and 1;
  - `s3fifo_node` and `s3fifo_lruvec`: the ported S3FIFO object on backend 0 and 1;
  - `s3fifo_c1_node`: the unported object on backend 0, the accessor control.

  `--arms` picks a subset. For §7.5 alone: `--traces hm_0,web_0,src2_1 --arms fifo_node,fifo_lruvec`.
- **Each arm:** the runner sets `cache_ext.backend` and checks it with `verify`. The replay
  starts 15 s after the backing rewrite (`--delay`). The runner then saves the kernel log lines
  the arm produced (`NN_<arm>.kmsg.txt`). It resets the backend to 0 when it exits.
- **Timing:** the harness starts the replay at least 10 s after starting the loader. It doesn't
  rely on the loader's buffered output (§5). The analyser checks the kernel's attach line and
  reports an attach logged after the replay started.
- **Before running:** pause the Mutagen sync for the run. In earlier runs its agent used 30–50% of
  CPUs 1–3 during replays; the runner warns if the agent is running. The `s3fifo_shadow_c1`
  object has never been loaded, so its first load is in this run.
- **Results:** `results/blocks/l1_ab_<run_id>/`, and `l1_ab_summary.json` from
  `scripts/analyze_l1_ab.py`, which the runner calls at the end. Plan §7.6 says how the analyser
  reads the pass rules.

## 7. After the runs

Report the results; the record's `validation` entries and the plan's §7 status are updated from
them. The `lru_lock` diagnostic (plan §7.7) has its own script, not written yet.
