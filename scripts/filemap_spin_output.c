// SPDX-License-Identifier: GPL-2.0
/* JSON decoder for the filemap xa_lock fentry/fexit counters. */
#include <bpf/bpf.h>
#include <errno.h>
#include <inttypes.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include "replay_io_diag.skel.h"

#define FILEMAP_RA_KINDS 4
#define FILEMAP_DROP_NR 11
#define FILEMAP_CONTENTION_DROP_NR 1

struct filemap_contention_key {
    uint64_t lock_addr;
    uint32_t tid;
    uint32_t cpu;
    uint32_t readahead_kind;
    uint32_t pad;
};

struct filemap_contention_stats {
    uint64_t completed;
    uint64_t valid_cycles;
    uint64_t total_cycles;
    uint64_t total_ns;
    uint64_t cpu_migrations;
    uint64_t multiplexed;
    uint64_t invalid_start;
    uint64_t invalid_end;
    uint64_t nonmonotonic_cycles;
    uint64_t nonmonotonic_ns;
};

struct filemap_spin_stats {
    uint64_t entries;
    uint64_t completed;
    uint64_t valid_cycles;
    uint64_t total_cycles;
    uint64_t total_ns;
    uint64_t cpu_migrations;
    uint64_t multiplexed;
    uint64_t invalid_start;
    uint64_t invalid_end;
    uint64_t nonmonotonic_cycles;
    uint64_t nonmonotonic_ns;
};

struct filemap_aux {
    uint64_t add_entries;
    uint64_t add_completed;
    uint64_t ra_sync_entries;
    uint64_t ra_sync_completed;
    uint64_t ra_async_entries;
    uint64_t ra_async_completed;
};

static const char *const readahead_names[FILEMAP_RA_KINDS] = {
    "unspecified", "sync", "async", "sync+async"
};
static const char *const filemap_drop_names[FILEMAP_DROP_NR] = {
    "filemap_add_start_map", "filemap_spin_start_map", "filemap_spin_orphan_return",
    "filemap_cycle_read", "filemap_add_scope_collision", "filemap_spin_scope_collision",
    "filemap_ra_start_map", "filemap_ra_orphan_return", "filemap_spin_stat_map",
    "filemap_add_orphan_return", "filemap_aux_map"
};

static int map_count(int fd, size_t key_size)
{
    unsigned char key[256], next[256];
    int count = 0;

    if (key_size > sizeof(key))
        return -E2BIG;
    if (bpf_map_get_next_key(fd, NULL, next)) {
        return errno == ENOENT ? 0 : -errno;
    }
    do {
        count++;
        memcpy(key, next, key_size);
    } while (!bpf_map_get_next_key(fd, key, next));
    return errno == ENOENT ? count : -errno;
}

int dump_filemap_spin(struct replay_io_diag_bpf *obj, const char *output,
                      int possible_cpus, uint32_t target_tgid)
{
    char path[4096];
    struct filemap_aux aux = {};
    struct filemap_spin_stats groups[FILEMAP_RA_KINDS] = {};
    struct filemap_contention_key contention_key = {}, contention_next = {};
    struct filemap_contention_stats contention_value;
    uint64_t drops[FILEMAP_DROP_NR] = {};
    uint64_t contention_drops[FILEMAP_CONTENTION_DROP_NR] = {};
    uint64_t entries = 0, completed = 0;
    uint32_t zero = 0;
    int contention_fd, spin_pending, add_pending, ra_records;
    bool first_contention = true;
    FILE *stream;

    snprintf(path, sizeof(path), "%s/filemap_spin_diag.json", output);
    stream = fopen(path, "w");
    if (!stream) {
        perror(path);
        return -1;
    }
    for (uint32_t i = 0; i < FILEMAP_DROP_NR; i++) {
        if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.filemap_drops), &i, &drops[i]))
            goto read_error;
    }
    for (uint32_t i = 0; i < FILEMAP_CONTENTION_DROP_NR; i++) {
        if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.filemap_contention_drops),
                                &i, &contention_drops[i]))
            goto read_error;
    }
    for (uint32_t i = 0; i < FILEMAP_RA_KINDS; i++) {
        if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.filemap_spin_stats), &i, &groups[i]))
            goto read_error;
        entries += groups[i].entries;
        completed += groups[i].completed;
    }
    if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.filemap_aux_map), &zero, &aux))
        goto read_error;
    spin_pending = map_count(bpf_map__fd(obj->maps.filemap_spin_starts), sizeof(uint32_t));
    add_pending = map_count(bpf_map__fd(obj->maps.filemap_scopes), sizeof(uint32_t));
    ra_records = map_count(bpf_map__fd(obj->maps.filemap_ra_states), sizeof(uint32_t));
    if (spin_pending < 0 || add_pending < 0 || ra_records < 0)
        goto read_error;

    fputs("{\"schema\":\"filemap-spin-diag-v1\",", stream);
    fprintf(stream, "\"contention_enabled\":%s,", obj->rodata->capture_contention ? "true" : "false");
    fputs("\"scope\":\"target TGID; native_queued_spin_lock_slowpath only for mapping->i_pages.xa_lock inside __filemap_add_folio\",", stream);
    fputs("\"lock_identity\":\"CO-RE address of mapping->i_pages.xa_lock; qspinlock is the first field of spinlock_t\",", stream);
    fputs("\"cycle_definition\":\"per-CPU PERF_TYPE_HARDWARE/PERF_COUNT_HW_CPU_CYCLES from fentry to fexit; includes probe and whole slowpath overhead, not pure lock-body spinning\",", stream);
    fputs("\"multiplex_policy\":\"raw delta is retained only on the same CPU with nonzero running and enabled==running; every exclusion is counted\",", stream);
    fputs("\"readahead_definition\":\"sync/async scope at __filemap_add_folio entry; nested scopes retained; unspecified is not discarded\",", stream);
    fprintf(stream, "\"target_tgid\":%u,\"possible_cpus\":%d,", target_tgid, possible_cpus);
    fprintf(stream, "\"entries\":%" PRIu64 ",\"completed\":%" PRIu64 ",", entries, completed);
    fprintf(stream, "\"pending_from_counters\":%" PRId64 ",\"pending_start_records\":%d,",
            (int64_t)(entries - completed), spin_pending);
    fprintf(stream, "\"add_pending_from_counters\":%" PRId64 ",\"add_scope_records\":%d,",
            (int64_t)(aux.add_entries - aux.add_completed), add_pending);
    fprintf(stream, "\"ra_pending_from_counters\":%" PRId64 ",\"ra_scope_records\":%d,",
            (int64_t)(aux.ra_sync_entries + aux.ra_async_entries -
                      aux.ra_sync_completed - aux.ra_async_completed), ra_records);
    fprintf(stream, "\"aux\":{\"add_entries\":%" PRIu64 ",\"add_completed\":%" PRIu64
            ",\"ra_sync_entries\":%" PRIu64 ",\"ra_sync_completed\":%" PRIu64
            ",\"ra_async_entries\":%" PRIu64 ",\"ra_async_completed\":%" PRIu64 "},",
            aux.add_entries, aux.add_completed, aux.ra_sync_entries, aux.ra_sync_completed,
            aux.ra_async_entries, aux.ra_async_completed);
    fputs("\"drops\":{", stream);
    for (int i = 0; i < FILEMAP_DROP_NR; i++)
        fprintf(stream, "%s\"%s\":%" PRIu64, i ? "," : "", filemap_drop_names[i], drops[i]);
    fputs("},\"groups\":[", stream);
    for (int i = 0; i < FILEMAP_RA_KINDS; i++) {
        const struct filemap_spin_stats *value = &groups[i];
        fprintf(stream, "%s{\"readahead\":\"%s\",\"entries\":%" PRIu64
                ",\"completed\":%" PRIu64 ",\"valid_cycle_samples\":%" PRIu64
                ",\"total_cycles\":%" PRIu64 ",\"total_ns\":%" PRIu64
                ",\"excluded\":{\"cpu_migrations\":%" PRIu64 ",\"multiplexed\":%" PRIu64
                ",\"invalid_start\":%" PRIu64 ",\"invalid_end\":%" PRIu64
                ",\"nonmonotonic_cycles\":%" PRIu64 ",\"nonmonotonic_ns\":%" PRIu64 "}}",
                i ? "," : "", readahead_names[i], value->entries, value->completed,
                value->valid_cycles, value->total_cycles, value->total_ns,
                value->cpu_migrations, value->multiplexed, value->invalid_start,
                value->invalid_end, value->nonmonotonic_cycles, value->nonmonotonic_ns);
    }
    fputs("],\"contention\":{\"schema\":\"filemap-lock-contention-v1\",", stream);
    fputs("\"key_definition\":\"lock_addr (within one arm), replay TID, slowpath start CPU, readahead context\",", stream);
    fputs("\"lock_address_scope\":\"raw kernel addresses are for grouping within this arm only; never join lock addresses across arms\",", stream);
    fputs("\"waiter_definition\":\"completed target filemap xa_lock slowpath waits; does not identify the lock holder\",", stream);
    fprintf(stream, "\"drops\":{\"stat_map\":%" PRIu64 "},\"groups\":[", contention_drops[0]);
    contention_fd = bpf_map__fd(obj->maps.filemap_contention_stats);
    if (!bpf_map_get_next_key(contention_fd, NULL, &contention_next)) {
        do {
            const char *readahead;
            contention_key = contention_next;
            if (bpf_map_lookup_elem(contention_fd, &contention_key, &contention_value))
                goto read_error;
            readahead = contention_key.readahead_kind < FILEMAP_RA_KINDS
                        ? readahead_names[contention_key.readahead_kind] : "invalid";
            fprintf(stream, "%s{\"lock_addr\":\"0x%016" PRIx64 "\",\"tid\":%" PRIu32
                    ",\"cpu\":%" PRIu32 ",\"readahead_kind\":%" PRIu32
                    ",\"readahead\":\"%s\"", first_contention ? "" : ",",
                    contention_key.lock_addr, contention_key.tid, contention_key.cpu,
                    contention_key.readahead_kind, readahead);
            fprintf(stream, ",\"completed\":%" PRIu64 ",\"valid_cycle_samples\":%" PRIu64
                    ",\"total_cycles\":%" PRIu64 ",\"total_ns\":%" PRIu64
                    ",\"excluded\":{\"cpu_migrations\":%" PRIu64 ",\"multiplexed\":%" PRIu64
                    ",\"invalid_start\":%" PRIu64 ",\"invalid_end\":%" PRIu64
                    ",\"nonmonotonic_cycles\":%" PRIu64 ",\"nonmonotonic_ns\":%" PRIu64 "}}",
                    contention_value.completed, contention_value.valid_cycles,
                    contention_value.total_cycles, contention_value.total_ns,
                    contention_value.cpu_migrations, contention_value.multiplexed,
                    contention_value.invalid_start, contention_value.invalid_end,
                    contention_value.nonmonotonic_cycles, contention_value.nonmonotonic_ns);
            first_contention = false;
        } while (!bpf_map_get_next_key(contention_fd, &contention_key, &contention_next));
        if (errno != ENOENT)
            goto read_error;
    } else if (errno != ENOENT) {
        goto read_error;
    }
    fputs("]}}\n", stream);
    if (ferror(stream) || fclose(stream)) {
        perror("write filemap_spin_diag.json");
        return -1;
    }
    return 0;

read_error:
    perror("read filemap BPF maps");
    fclose(stream);
    return -1;
}
