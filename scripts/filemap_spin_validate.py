#!/usr/bin/env python3
"""Shared completeness checks and normalized metrics for filemap spin diagnostics."""
from __future__ import annotations

import re

EXPECTED_DROPS = (
    "filemap_add_start_map", "filemap_spin_start_map", "filemap_spin_orphan_return",
    "filemap_cycle_read", "filemap_add_scope_collision", "filemap_spin_scope_collision",
    "filemap_ra_start_map", "filemap_ra_orphan_return", "filemap_spin_stat_map",
    "filemap_add_orphan_return", "filemap_aux_map",
)
EXPECTED_KINDS = ("unspecified", "sync", "async", "sync+async")
CYCLE_EXCLUSIONS = (
    "cpu_migrations", "multiplexed", "invalid_start", "invalid_end", "nonmonotonic_cycles",
)
GROUP_COUNTERS = ("entries", "completed", "valid_cycle_samples", "total_cycles", "total_ns")
AUX_COUNTERS = (
    "add_entries", "add_completed", "ra_sync_entries", "ra_sync_completed",
    "ra_async_entries", "ra_async_completed",
)
SCOPE = ("target TGID; native_queued_spin_lock_slowpath only for mapping->i_pages.xa_lock "
         "inside __filemap_add_folio")
CYCLE_DEFINITION = ("per-CPU PERF_TYPE_HARDWARE/PERF_COUNT_HW_CPU_CYCLES from fentry to fexit; "
                    "includes probe and whole slowpath overhead, not pure lock-body spinning")
CONTENTION_SCHEMA = "filemap-lock-contention-v1"
CONTENTION_DROPS = ("stat_map",)
CONTENTION_COUNTERS = tuple(name for name in GROUP_COUNTERS if name != "entries")
CONTENTION_KEY_DEFINITION = "lock_addr (within one arm), replay TID, slowpath start CPU, readahead context"
CONTENTION_ADDRESS_SCOPE = ("raw kernel addresses are for grouping within this arm only; "
                            "never join lock addresses across arms")
CONTENTION_WAITER_DEFINITION = ("completed target filemap xa_lock slowpath waits; "
                                "does not identify the lock holder")


def _nonnegative_int(value):
    return type(value) is int and value >= 0


def validate_filemap_spin(data, require_samples=True):
    """Return all detected integrity errors; never infer or repair missing counts."""
    errors = []
    if not isinstance(data, dict) or data.get("schema") != "filemap-spin-diag-v1":
        return ["unexpected filemap spin schema"]
    if data.get("scope") != SCOPE or data.get("cycle_definition") != CYCLE_DEFINITION:
        errors.append("changed filemap scope or cycle definition")
    if not isinstance(data.get("target_tgid"), int) or data["target_tgid"] <= 0:
        errors.append("invalid filemap target TGID")
    if not isinstance(data.get("possible_cpus"), int) or data["possible_cpus"] <= 0:
        errors.append("invalid possible CPU count")
    drops = data.get("drops", {})
    if set(drops) != set(EXPECTED_DROPS):
        errors.append(f"missing or unknown filemap drop counters: {sorted(drops)}")
    else:
        if any(not _nonnegative_int(value) for value in drops.values()):
            errors.append("invalid filemap drop counter value")
        if any(value != 0 for value in drops.values() if type(value) is int):
            errors.append(f"incomplete filemap event/map capture: {drops}")
    groups = data.get("groups")
    if not isinstance(groups, list) or len(groups) != len(EXPECTED_KINDS):
        return [*errors, "expected exactly four filemap readahead groups"]
    by_kind = {}
    for group in groups:
        if not isinstance(group, dict):
            errors.append("invalid filemap group")
            continue
        kind = group.get("readahead")
        if kind in by_kind:
            errors.append(f"duplicate readahead group: {kind}")
            continue
        by_kind[kind] = group
        if any(not _nonnegative_int(group.get(name)) for name in GROUP_COUNTERS):
            errors.append(f"invalid group counters: {kind}")
        excluded = group.get("excluded", {})
        if set(excluded) != set((*CYCLE_EXCLUSIONS, "nonmonotonic_ns")):
            errors.append(f"missing or unknown cycle exclusions: {kind}")
        elif any(not _nonnegative_int(value) for value in excluded.values()):
            errors.append(f"invalid cycle exclusions: {kind}")
        elif (all(_nonnegative_int(group.get(name)) for name in GROUP_COUNTERS)
              and group["valid_cycle_samples"] + sum(excluded[name] for name in CYCLE_EXCLUSIONS)
              != group["completed"]):
            errors.append(f"valid cycles plus exclusions != completed: {kind}")
        if excluded.get("nonmonotonic_ns"):
            errors.append(f"nonmonotonic slowpath duration: {kind}")
        if all(_nonnegative_int(group.get(name)) for name in ("entries", "completed")):
            if group["entries"] != group["completed"]:
                errors.append(f"unpaired slowpath group: {kind}")
        if group.get("valid_cycle_samples") and not group.get("total_cycles"):
            errors.append(f"valid cycle samples have zero total cycles: {kind}")
        if group.get("completed") and not group.get("total_ns"):
            errors.append(f"completed slowpath entries have zero duration: {kind}")
    if set(by_kind) != set(EXPECTED_KINDS):
        errors.append(f"missing or unknown readahead groups: {sorted(by_kind)}")
        return errors
    for name in ("entries", "completed"):
        total = data.get(name)
        if not _nonnegative_int(total):
            errors.append(f"invalid aggregate {name}")
        elif total != sum(group[name] for group in groups):
            errors.append(f"aggregate {name} does not match group sum")
    for counter, records in (("pending_from_counters", "pending_start_records"),
                             ("add_pending_from_counters", "add_scope_records"),
                             ("ra_pending_from_counters", "ra_scope_records")):
        if not _nonnegative_int(data.get(counter)) or not _nonnegative_int(data.get(records)):
            errors.append(f"invalid pending counters: {counter}/{records}")
        elif data[counter] != data[records] or data[counter] != 0:
            errors.append(f"nonzero or mismatched pending scopes: {counter}={data[counter]} "
                          f"{records}={data[records]}")
    if _nonnegative_int(data.get("entries")) and _nonnegative_int(data.get("completed")):
        if data.get("pending_from_counters") != data["entries"] - data["completed"]:
            errors.append("entries != completed + pending")
    aux = data.get("aux", {})
    if set(aux) != set(AUX_COUNTERS) or any(not _nonnegative_int(aux.get(name)) for name in AUX_COUNTERS):
        errors.append("missing or invalid auxiliary counters")
    else:
        for kind in ("add", "ra_sync", "ra_async"):
            if aux[f"{kind}_entries"] != aux[f"{kind}_completed"]:
                errors.append(f"unpaired auxiliary scope: {kind}")
        expected_ra_pending = (aux["ra_sync_entries"] - aux["ra_sync_completed"]
                               + aux["ra_async_entries"] - aux["ra_async_completed"])
        if data.get("ra_pending_from_counters") != expected_ra_pending:
            errors.append("readahead entries != completed + pending")
        if data.get("add_pending_from_counters") != aux["add_entries"] - aux["add_completed"]:
            errors.append("filemap add entries != completed + pending")
    if require_samples:
        if not data.get("entries"):
            errors.append("no filemap xa_lock slowpath entries")
        if not sum(group["valid_cycle_samples"] for group in groups):
            errors.append("no valid same-CPU hardware cycle samples")
    return errors


def validate_filemap_contention(data, require_samples=True):
    """Validate waiter groups and their conservation against the original totals."""
    errors = []
    if not isinstance(data, dict) or data.get("schema") != "filemap-spin-diag-v1":
        return ["unexpected filemap spin schema for contention extension"]
    contention = data.get("contention")
    if not isinstance(contention, dict):
        return ["missing filemap contention extension"]
    if contention.get("schema") != CONTENTION_SCHEMA:
        errors.append("unexpected filemap contention schema")
    if (contention.get("key_definition") != CONTENTION_KEY_DEFINITION
            or contention.get("lock_address_scope") != CONTENTION_ADDRESS_SCOPE
            or contention.get("waiter_definition") != CONTENTION_WAITER_DEFINITION):
        errors.append("changed contention key, address scope or waiter definition")
    drops = contention.get("drops", {})
    if not isinstance(drops, dict) or set(drops) != set(CONTENTION_DROPS):
        errors.append(f"missing or unknown contention drop counters: {drops}")
    else:
        if any(not _nonnegative_int(value) for value in drops.values()):
            errors.append("invalid contention drop counter value")
        if any(value != 0 for value in drops.values() if type(value) is int):
            errors.append(f"incomplete contention map capture: {drops}")
    groups = contention.get("groups")
    if not isinstance(groups, list):
        return [*errors, "contention groups must be a list"]
    seen = set()
    for index, group in enumerate(groups):
        label = f"group {index}"
        if not isinstance(group, dict):
            errors.append(f"invalid contention {label}")
            continue
        lock_addr = group.get("lock_addr")
        tid, cpu = group.get("tid"), group.get("cpu")
        kind = group.get("readahead_kind")
        if (not isinstance(lock_addr, str)
                or not re.fullmatch(r"0x[0-9a-f]{16}", lock_addr)
                or int(lock_addr, 16) == 0):
            errors.append(f"invalid contention lock address: {label}")
        if type(tid) is not int or tid <= 0:
            errors.append(f"invalid contention TID: {label}")
        if (type(cpu) is not int or type(data.get("possible_cpus")) is not int
                or not 0 <= cpu < data["possible_cpus"]):
            errors.append(f"invalid contention start CPU: {label}")
        if type(kind) is not int or not 0 <= kind < len(EXPECTED_KINDS):
            errors.append(f"invalid contention readahead kind: {label}")
        elif group.get("readahead") != EXPECTED_KINDS[kind]:
            errors.append(f"contention readahead name/kind mismatch: {label}")
        if (isinstance(lock_addr, str) and type(tid) is int
                and type(cpu) is int and type(kind) is int):
            key = (lock_addr, tid, cpu, kind)
            if key in seen:
                errors.append(f"duplicate contention lock/TID/CPU/readahead group: {label}")
            seen.add(key)
        counters_valid = all(_nonnegative_int(group.get(name)) for name in CONTENTION_COUNTERS)
        if not counters_valid:
            errors.append(f"invalid contention group counters: {label}")
        excluded = group.get("excluded", {})
        if not isinstance(excluded, dict) or set(excluded) != set((*CYCLE_EXCLUSIONS, "nonmonotonic_ns")):
            errors.append(f"missing or unknown contention exclusions: {label}")
        elif any(not _nonnegative_int(value) for value in excluded.values()):
            errors.append(f"invalid contention exclusions: {label}")
        elif counters_valid:
            if group["valid_cycle_samples"] + sum(excluded[name] for name in CYCLE_EXCLUSIONS) != group["completed"]:
                errors.append(f"contention valid cycles plus exclusions != completed: {label}")
            if group["completed"] == 0:
                errors.append(f"empty contention group: {label}")
        if counters_valid:
            if group["valid_cycle_samples"] and not group["total_cycles"]:
                errors.append(f"contention valid cycle samples have zero cycles: {label}")
            if (group["completed"] and not group["total_ns"] and isinstance(excluded, dict)
                    and not excluded.get("nonmonotonic_ns")):
                errors.append(f"contention completed entries have zero duration: {label}")
    # Only compare sums when the legacy structure itself is well formed.
    if not validate_filemap_spin(data, require_samples=False):
        original = data["groups"]
        for name in CONTENTION_COUNTERS:
            expected = sum(group[name] for group in original)
            actual = sum(group.get(name, 0) for group in groups if isinstance(group, dict)
                         and _nonnegative_int(group.get(name)))
            if actual != expected:
                errors.append(f"contention {name} sum {actual} != original {expected}")
        for name in (*CYCLE_EXCLUSIONS, "nonmonotonic_ns"):
            expected = sum(group["excluded"][name] for group in original)
            actual = sum(group["excluded"][name] for group in groups
                         if isinstance(group, dict) and isinstance(group.get("excluded"), dict)
                         and _nonnegative_int(group["excluded"].get(name)))
            if actual != expected:
                errors.append(f"contention excluded {name} sum {actual} != original {expected}")
    if require_samples and not any(isinstance(group, dict) and group.get("completed")
                                   for group in groups):
        errors.append("no filemap contention wait samples")
    return errors


def filemap_metrics(data, operations):
    """Derive per-op rates without hiding excluded cycle samples."""
    if type(operations) is not int or operations <= 0:
        raise ValueError("operations must be a positive integer")
    rows = []
    groups = [dict(group) for group in data["groups"]]
    all_group = {
        "readahead": "all",
        **{name: sum(group[name] for group in groups) for name in GROUP_COUNTERS},
    }
    all_group["excluded"] = {
        name: sum(group["excluded"][name] for group in groups)
        for name in (*CYCLE_EXCLUSIONS, "nonmonotonic_ns")
    }
    for group in [*groups, all_group]:
        excluded = sum(group["excluded"][name] for name in CYCLE_EXCLUSIONS)
        valid = group["valid_cycle_samples"]
        completed = group["completed"]
        rows.append({
            "readahead": group["readahead"],
            "entries": group["entries"],
            "completed": completed,
            "entries_per_op": group["entries"] / operations,
            "completed_per_op": completed / operations,
            "valid_cycle_samples": valid,
            "valid_cycle_samples_per_op": valid / operations,
            "excluded_cycle_samples": excluded,
            "cycle_sample_coverage": valid / completed if completed else None,
            "total_cycles": group["total_cycles"],
            "total_cycles_per_op": group["total_cycles"] / operations,
            "cycles_per_valid_entry": group["total_cycles"] / valid if valid else None,
            "total_ns": group["total_ns"],
            "ns_per_completed_entry": group["total_ns"] / completed if completed else None,
            **{f"excluded_{name}": group["excluded"][name]
               for name in (*CYCLE_EXCLUSIONS, "nonmonotonic_ns")},
        })
    return rows


def filemap_contention_metrics(data, operations):
    """Normalize raw waiter groups; shares are meaningful only inside one arm."""
    if type(operations) is not int or operations <= 0:
        raise ValueError("operations must be a positive integer")
    groups = data["contention"]["groups"]
    arm_cycles = sum(group["total_cycles"] for group in groups)
    arm_completed = sum(group["completed"] for group in groups)
    rows = []
    for group in groups:
        valid = group["valid_cycle_samples"]
        completed = group["completed"]
        rows.append({
            "lock_addr": group["lock_addr"],
            "tid": group["tid"],
            "cpu": group["cpu"],
            "readahead_kind": group["readahead_kind"],
            "readahead": group["readahead"],
            "completed": completed,
            "completed_per_op": completed / operations,
            "completed_share_of_arm": completed / arm_completed if arm_completed else None,
            "valid_cycle_samples": valid,
            "valid_cycle_samples_per_op": valid / operations,
            "excluded_cycle_samples": sum(group["excluded"][name] for name in CYCLE_EXCLUSIONS),
            "cycle_sample_coverage": valid / completed if completed else None,
            "total_cycles": group["total_cycles"],
            "total_cycles_per_op": group["total_cycles"] / operations,
            "cycles_per_valid_entry": group["total_cycles"] / valid if valid else None,
            "cycle_share_of_arm": group["total_cycles"] / arm_cycles if arm_cycles else None,
            "total_ns": group["total_ns"],
            "total_ns_per_op": group["total_ns"] / operations,
            "ns_per_completed_entry": group["total_ns"] / completed if completed else None,
            **{f"excluded_{name}": group["excluded"][name]
               for name in (*CYCLE_EXCLUSIONS, "nonmonotonic_ns")},
        })
    return rows
