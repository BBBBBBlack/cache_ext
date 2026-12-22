# Node publication A/B patches

Prepared 2026-11-01. The live source remains B (publication decoupled). Neither
patch has been applied to the source. No build/install/boot changes were made.

## Recommended comparison: A_locked vs B_decoupled

`node_publication_control_registry_lock.patch` applies **B -> A_locked**.
It changes only valid_folios_add's locking: registry write lock followed by
all_nodes_lock, with reverse unlock order. The preservation-window fixes,
release publication, registry layout, policy semantics and other code stay
the same. This isolates registry-lock removal rather than mixing it with
teardown correctness changes. A_locked is an experimental control, not a
claim to reproduce every byte of the previously running kernel #4.

From /root/cache_ext:

```sh
# Check, then apply only when ready to build the control kernel:
git -C linux apply --check ../patches/node_publication_control_registry_lock.patch
git -C linux apply ../patches/node_publication_control_registry_lock.patch

# Restore B source after building A (this does NOT switch the running kernel):
git -C linux apply -R --check ../patches/node_publication_control_registry_lock.patch
git -C linux apply -R ../patches/node_publication_control_registry_lock.patch
```

The publication-independence test intentionally expects B. Its test which
holds registry while joining a publisher will time out on A_locked; do not
interpret that expected behavior as a new deadlock in ordinary kernel use.
The stub regression tests are not a substitute for runtime correctness tests.

## Full change archive

`node_publication_decouple_v1.patch` describes pre-change source -> B for the
three touched kernel files, excluding pre-existing dirty worktree changes.
Reverse-application restores the pre-change implementation including its old
DETACH_PRESERVE behavior. Prefer A_locked for isolating the performance effect.
Do NOT apply the full patch and the control patch as if they were independent
optimizations. Check source state first.

Full reverse check and control forward check both passed on the B source.

## Boot and experiment precautions

- /boot has a 6.6.8-cache-ext+.old image dated October 23. Its provenance has not
  been established as the immediate pre-change #4 kernel. Its GRUB entry also
  uses the current same-release initrd, so it is not an independently archived
  old kernel/modules/initrd set. Do not treat it as a clean A/B control.
- Before installing anything, preserve current B's boot artifacts, config,
  vmlinux/symbols and metadata. Prefer distinct kernel releases for A and B so
  modules, initrd and GRUB entries cannot overwrite one another. The current
  install_kernel.sh hardcodes LOCALVERSION=-cache-ext; it does NOT yet implement
  this separate-release A/B workflow.
- Kernel installation, GRUB changes and reboot need separate authorization;
  none were performed while preparing these patches.
- Preserve the replay binary, policy identity and backing seed. On loading a
  policy against another kernel, verify compatibility and record the binary
  SHA; do not mix unrelated policy changes into the comparison.
- Run A with the exact usr_2 command used for nodepub_usr2_after1, changing only
  results_dir to a new directory such as nodepub_usr2_controlA1. Keep nominal
  cgroup 50%, CPU2/workers2/pull/max_events=0/no_perf and three repetitions.
  This is host-global pressure (nominal limit exceeds RAM), not effective 50%
  cache residency. Changing capacity would introduce another experimental factor.
- Later B/A boot repetition would strengthen the conclusion beyond one batch
  per boot. Compare total system CPU/request and throughput, not just function Self.

## B source hashes

```json
{
  "include/linux/cache_ext.h": "22593f383f775d7277f584f7476a6be1aa94900ec03f352b65ba6f9384ff859c",
  "mm/memcontrol.c": "5fedd5a99304925b9a8476fabba28fd8fc3bcbdb79f0ca2818b16a0f86d4ff2a",
  "mm/cache_ext_ds.c": "37a6ed925e4a86c7bf16aa4bbb8d514571ec05b0ebe0b4f9f6f7733565d2153b"
}
```

Expected A_locked mm/memcontrol.c SHA256:
`6b0d4ab235e66649dec5a2a6cb02ac81bd9f903c2436332d6e84979937f0e053`.
