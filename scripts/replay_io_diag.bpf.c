// SPDX-License-Identifier: GPL-2.0
/* Same-window off-CPU and dm device request-latency aggregation. */
#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_core_read.h>
#include <bpf/bpf_tracing.h>

#define MAX_STACK_DEPTH 40
#define HIST_SLOTS 24
#define TASK_COMM_LEN 16
#define REQ_OP_MASK 0xff
#define REQ_OP_READ 0
#define REQ_OP_WRITE 1

const volatile __u32 device_major = 253;
const volatile __u32 device_first_minor = 1;
/* Diagnostic-only switch; false omits per-event waiter dimension aggregation. */
const volatile bool capture_contention = true;

struct config {
    __u64 enabled;
    __u32 target_tgid;
    __u32 pad;
};

struct offcpu_start {
    __u64 timestamp_ns;
    __u32 state;
    __s32 stack_size;
    __u64 ips[MAX_STACK_DEPTH];
};

/* Aggregate by the complete zero-padded stack, not a collision-prone stack ID. */
struct offcpu_key {
    __u32 state;
    __u32 pad;
    __u64 ips[MAX_STACK_DEPTH];
};

struct io_start {
    __u64 timestamp_ns;
    __u32 issuer_tgid;
    __u32 operation;
    __u32 target_issuer;
    char issuer_comm[TASK_COMM_LEN];
};

struct io_key {
    __u32 operation;
    __u32 target_issuer;
    char issuer_comm[TASK_COMM_LEN];
};

struct histogram {
    __u64 count;
    __u64 total_ns;
    __u64 max_ns;
    __u64 slots[HIST_SLOTS];
};

static const struct histogram empty_histogram;

enum drop_reason {
    DROP_OFFCPU_STACK = 0,
    DROP_OFFCPU_START_MAP = 1,
    DROP_OFFCPU_STAT_MAP = 2,
    DROP_IO_START_MAP = 3,
    DROP_IO_STAT_MAP = 4,
    DROP_NR = 5,
};

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct config);
} config_map SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 16384);
    __type(key, __u32);
    __type(value, struct offcpu_start);
} offcpu_starts SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 16384);
    __type(key, struct offcpu_key);
    __type(value, struct histogram);
} offcpu_stats SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 65536);
    __type(key, __u64);
    __type(value, struct io_start);
} io_starts SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, struct io_key);
    __type(value, struct histogram);
} io_stats SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, DROP_NR);
    __type(key, __u32);
    __type(value, __u64);
} drops SEC(".maps");

static __always_inline struct config *get_config(void)
{
    __u32 key = 0;
    return bpf_map_lookup_elem(&config_map, &key);
}

static __always_inline void drop(__u32 reason)
{
    __u64 *value = bpf_map_lookup_elem(&drops, &reason);
    if (value)
        __sync_fetch_and_add(value, 1);
}

static __always_inline __u32 latency_slot(__u64 delta_ns)
{
    __u64 microseconds = delta_ns / 1000;
    __u32 slot = 0;

    if (!microseconds)
        return 0;
    slot = 1;
    while (microseconds > 1 && slot < HIST_SLOTS - 1) {
        microseconds >>= 1;
        slot++;
    }
    return slot;
}

static __always_inline void account_histogram(void *map, void *key, __u64 delta_ns,
                                               __u32 map_drop_reason)
{
    struct histogram *value;
    __u32 slot = latency_slot(delta_ns);

    value = bpf_map_lookup_elem(map, key);
    if (!value) {
        /* Another CPU may win BPF_NOEXIST insertion; look up once more. */
        bpf_map_update_elem(map, key, &empty_histogram, BPF_NOEXIST);
        value = bpf_map_lookup_elem(map, key);
        if (!value) {
            drop(map_drop_reason);
            return;
        }
    }
    __sync_fetch_and_add(&value->count, 1);
    __sync_fetch_and_add(&value->total_ns, delta_ns);
    __sync_fetch_and_add(&value->slots[slot], 1);
    if (delta_ns > value->max_ns)
        value->max_ns = delta_ns;
}

struct sched_switch_args {
    __u64 pad;
    char prev_comm[TASK_COMM_LEN];
    __s32 prev_pid;
    __s32 prev_prio;
    long prev_state;
    char next_comm[TASK_COMM_LEN];
    __s32 next_pid;
    __s32 next_prio;
};

SEC("tracepoint/sched/sched_switch")
int replay_sched_switch(struct sched_switch_args *ctx)
{
    struct config *cfg = get_config();
    __u64 now = bpf_ktime_get_ns();
    __u32 tgid = bpf_get_current_pid_tgid() >> 32;

    if (!cfg || !cfg->enabled)
        return 0;
    if ((__u32)ctx->prev_pid && tgid == cfg->target_tgid) {
        struct offcpu_start start = {};
        __u32 tid = ctx->prev_pid;

        start.timestamp_ns = now;
        start.state = (__u32)ctx->prev_state;
        start.stack_size = bpf_get_stack(ctx, start.ips, sizeof(start.ips), 0);
        if (start.stack_size <= 0)
            drop(DROP_OFFCPU_STACK);
        if (bpf_map_update_elem(&offcpu_starts, &tid, &start, BPF_ANY))
            drop(DROP_OFFCPU_START_MAP);
    }
    if ((__u32)ctx->next_pid) {
        __u32 tid = ctx->next_pid;
        struct offcpu_start *start = bpf_map_lookup_elem(&offcpu_starts, &tid);

        if (start) {
            struct offcpu_key key = {.state = start->state};
            __u64 delta = now > start->timestamp_ns ? now - start->timestamp_ns : 0;
            __builtin_memcpy(key.ips, start->ips, sizeof(key.ips));
            bpf_map_delete_elem(&offcpu_starts, &tid);
            if (delta)
                account_histogram(&offcpu_stats, &key, delta, DROP_OFFCPU_STAT_MAP);
        }
    }
    return 0;
}

SEC("kprobe/submit_bio")
int BPF_KPROBE(replay_io_start, struct bio *bio)
{
    struct config *cfg = get_config();
    struct io_start start = {};
    struct block_device *bdev;
    __u64 key = (__u64)bio;
    __u64 pid_tgid;
    __u32 device, operation;

    if (!cfg || !cfg->enabled || !bio)
        return 0;
    bdev = BPF_CORE_READ(bio, bi_bdev);
    if (!bdev)
        return 0;
    device = BPF_CORE_READ(bdev, bd_dev);
    if ((device >> 20) != device_major || (device & 0xfffff) != device_first_minor)
        return 0;
    operation = BPF_CORE_READ(bio, bi_opf) & REQ_OP_MASK;
    if (operation != REQ_OP_READ && operation != REQ_OP_WRITE)
        return 0;
    pid_tgid = bpf_get_current_pid_tgid();
    start.timestamp_ns = bpf_ktime_get_ns();
    start.issuer_tgid = pid_tgid >> 32;
    start.target_issuer = start.issuer_tgid == cfg->target_tgid;
    start.operation = operation;
    bpf_get_current_comm(start.issuer_comm, sizeof(start.issuer_comm));
    if (bpf_map_update_elem(&io_starts, &key, &start, BPF_ANY))
        drop(DROP_IO_START_MAP);
    return 0;
}

SEC("kprobe/bio_endio")
int BPF_KPROBE(replay_io_done, struct bio *bio)
{
    struct config *cfg = get_config();
    struct io_start *start;
    struct io_key key = {};
    __u64 bio_key = (__u64)bio, now, delta;

    if (!cfg || !cfg->enabled || !bio)
        return 0;
    start = bpf_map_lookup_elem(&io_starts, &bio_key);
    if (!start)
        return 0;
    now = bpf_ktime_get_ns();
    delta = now > start->timestamp_ns ? now - start->timestamp_ns : 0;
    key.operation = start->operation;
    key.target_issuer = start->target_issuer;
    __builtin_memcpy(key.issuer_comm, start->issuer_comm, sizeof(key.issuer_comm));
    bpf_map_delete_elem(&io_starts, &bio_key);
    if (delta)
        account_histogram(&io_stats, &key, delta, DROP_IO_STAT_MAP);
    return 0;
}

/*
 * Exact entry counts and per-CPU hardware cycles for the filemap xa_lock
 * slow path.  fentry/fexit avoids kretprobe maxactive return loss.
 * The measured interval includes BPF entry/return overhead and the whole
 * native_queued_spin_lock_slowpath body; it is not pure lock-body spinning.
 */
#define FILEMAP_RA_SYNC 1
#define FILEMAP_RA_ASYNC 2
#define FILEMAP_RA_KINDS 4

enum filemap_drop_reason {
    FM_DROP_ADD_START_MAP = 0,
    FM_DROP_SPIN_START_MAP = 1,
    FM_DROP_SPIN_ORPHAN_RETURN = 2,
    FM_DROP_CYCLE_READ = 3,
    FM_DROP_ADD_SCOPE_COLLISION = 4,
    FM_DROP_SPIN_SCOPE_COLLISION = 5,
    FM_DROP_RA_START_MAP = 6,
    FM_DROP_RA_ORPHAN_RETURN = 7,
    FM_DROP_SPIN_STAT_MAP = 8,
    FM_DROP_ADD_ORPHAN_RETURN = 9,
    FM_DROP_AUX_MAP = 10,
    FM_DROP_NR = 11,
};

struct filemap_scope {
    void *expected_lock;
    __u32 readahead_kind;
    __u32 pad;
};

struct filemap_ra_state {
    __u32 sync_depth;
    __u32 async_depth;
};

struct filemap_spin_start {
    struct bpf_perf_event_value cycles;
    __u64 timestamp_ns;
    __u32 cpu;
    __u32 readahead_kind;
    __u32 cycle_valid;
    __u32 pad;
};

struct filemap_spin_stats {
    __u64 entries;
    __u64 completed;
    __u64 valid_cycles;
    __u64 total_cycles;
    __u64 total_ns;
    __u64 cpu_migrations;
    __u64 multiplexed;
    __u64 invalid_start;
    __u64 invalid_end;
    __u64 nonmonotonic_cycles;
    __u64 nonmonotonic_ns;
};

struct filemap_contention_key {
    __u64 lock_addr;
    __u32 tid;
    __u32 cpu; /* CPU at slowpath entry; migrated cycle samples stay excluded. */
    __u32 readahead_kind;
    __u32 pad;
};

struct filemap_contention_stats {
    __u64 completed;
    __u64 valid_cycles;
    __u64 total_cycles;
    __u64 total_ns;
    __u64 cpu_migrations;
    __u64 multiplexed;
    __u64 invalid_start;
    __u64 invalid_end;
    __u64 nonmonotonic_cycles;
    __u64 nonmonotonic_ns;
};

enum filemap_contention_drop_reason {
    FM_CONTENTION_DROP_STAT_MAP = 0,
    FM_CONTENTION_DROP_NR = 1,
};

struct filemap_aux {
    __u64 add_entries;
    __u64 add_completed;
    __u64 ra_sync_entries;
    __u64 ra_sync_completed;
    __u64 ra_async_entries;
    __u64 ra_async_completed;
};

struct {
    __uint(type, BPF_MAP_TYPE_PERF_EVENT_ARRAY);
    __uint(key_size, sizeof(__u32));
    __uint(value_size, sizeof(__u32));
    __uint(max_entries, 1); /* resized to possible CPUs before load */
} cycle_events SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, struct filemap_scope);
} filemap_scopes SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, struct filemap_ra_state);
} filemap_ra_states SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, struct filemap_spin_start);
} filemap_spin_starts SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, FILEMAP_RA_KINDS);
    __type(key, __u32);
    __type(value, struct filemap_spin_stats);
} filemap_spin_stats SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, 1);
    __type(key, __u32);
    __type(value, struct filemap_aux);
} filemap_aux_map SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 16384);
    __type(key, struct filemap_contention_key);
    __type(value, struct filemap_contention_stats);
} filemap_contention_stats SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, FM_CONTENTION_DROP_NR);
    __type(key, __u32);
    __type(value, __u64);
} filemap_contention_drops SEC(".maps");

struct {
    __uint(type, BPF_MAP_TYPE_ARRAY);
    __uint(max_entries, FM_DROP_NR);
    __type(key, __u32);
    __type(value, __u64);
} filemap_drops SEC(".maps");

static __always_inline void filemap_drop(__u32 reason)
{
    __u64 *value = bpf_map_lookup_elem(&filemap_drops, &reason);
    if (value)
        __sync_fetch_and_add(value, 1);
}

static __always_inline struct filemap_aux *filemap_get_aux(void)
{
    __u32 key = 0;
    struct filemap_aux *aux = bpf_map_lookup_elem(&filemap_aux_map, &key);
    if (!aux)
        filemap_drop(FM_DROP_AUX_MAP);
    return aux;
}

static __always_inline struct filemap_spin_stats *filemap_get_stat(__u32 kind)
{
    struct filemap_spin_stats *stats = bpf_map_lookup_elem(&filemap_spin_stats, &kind);
    if (!stats)
        filemap_drop(FM_DROP_SPIN_STAT_MAP);
    return stats;
}

static __always_inline void filemap_contention_account(
    struct qspinlock *lock, __u32 tid, const struct filemap_spin_start *start,
    const struct filemap_contention_stats *delta)
{
    static const struct filemap_contention_stats empty;
    struct filemap_contention_key key = {
        .lock_addr = (__u64)lock,
        .tid = tid,
        .cpu = start->cpu,
        .readahead_kind = start->readahead_kind,
    };
    struct filemap_contention_stats *value;
    __u32 drop_reason = FM_CONTENTION_DROP_STAT_MAP;
    __u64 *drops;

    value = bpf_map_lookup_elem(&filemap_contention_stats, &key);
    if (!value) {
        /* A racing CPU may win insertion; look up once more before dropping. */
        bpf_map_update_elem(&filemap_contention_stats, &key, &empty, BPF_NOEXIST);
        value = bpf_map_lookup_elem(&filemap_contention_stats, &key);
        if (!value) {
            drops = bpf_map_lookup_elem(&filemap_contention_drops, &drop_reason);
            if (drops)
                __sync_fetch_and_add(drops, 1);
            return;
        }
    }
    __sync_fetch_and_add(&value->completed, delta->completed);
    if (delta->valid_cycles)
        __sync_fetch_and_add(&value->valid_cycles, delta->valid_cycles);
    if (delta->total_cycles)
        __sync_fetch_and_add(&value->total_cycles, delta->total_cycles);
    if (delta->total_ns)
        __sync_fetch_and_add(&value->total_ns, delta->total_ns);
    if (delta->cpu_migrations)
        __sync_fetch_and_add(&value->cpu_migrations, delta->cpu_migrations);
    if (delta->multiplexed)
        __sync_fetch_and_add(&value->multiplexed, delta->multiplexed);
    if (delta->invalid_start)
        __sync_fetch_and_add(&value->invalid_start, delta->invalid_start);
    if (delta->invalid_end)
        __sync_fetch_and_add(&value->invalid_end, delta->invalid_end);
    if (delta->nonmonotonic_cycles)
        __sync_fetch_and_add(&value->nonmonotonic_cycles, delta->nonmonotonic_cycles);
    if (delta->nonmonotonic_ns)
        __sync_fetch_and_add(&value->nonmonotonic_ns, delta->nonmonotonic_ns);
}

static __always_inline void filemap_ra_enter(__u32 kind)
{
    struct config *cfg = get_config();
    struct filemap_ra_state initial = {}, *state;
    struct filemap_aux *aux;
    __u64 pid_tgid;
    __u32 tid;

    if (!cfg || !cfg->enabled)
        return;
    pid_tgid = bpf_get_current_pid_tgid();
    if ((__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return;
    tid = (__u32)pid_tgid;
    state = bpf_map_lookup_elem(&filemap_ra_states, &tid);
    if (!state) {
        if (bpf_map_update_elem(&filemap_ra_states, &tid, &initial, BPF_NOEXIST)) {
            filemap_drop(FM_DROP_RA_START_MAP);
            return;
        }
        state = bpf_map_lookup_elem(&filemap_ra_states, &tid);
        if (!state) {
            filemap_drop(FM_DROP_RA_START_MAP);
            return;
        }
    }
    aux = filemap_get_aux();
    if (kind == FILEMAP_RA_SYNC) {
        state->sync_depth++;
        if (aux)
            __sync_fetch_and_add(&aux->ra_sync_entries, 1);
    } else {
        state->async_depth++;
        if (aux)
            __sync_fetch_and_add(&aux->ra_async_entries, 1);
    }
}

static __always_inline void filemap_ra_exit(__u32 kind)
{
    struct config *cfg = get_config();
    struct filemap_ra_state *state;
    struct filemap_aux *aux;
    __u64 pid_tgid = bpf_get_current_pid_tgid();
    __u32 tid = (__u32)pid_tgid;

    if (!cfg || (__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return;
    state = bpf_map_lookup_elem(&filemap_ra_states, &tid);
    if (!state) {
        if (cfg->enabled)
            filemap_drop(FM_DROP_RA_ORPHAN_RETURN);
        return;
    }
    aux = filemap_get_aux();
    if (kind == FILEMAP_RA_SYNC) {
        if (!state->sync_depth) {
            filemap_drop(FM_DROP_RA_ORPHAN_RETURN);
            return;
        }
        state->sync_depth--;
        if (aux)
            __sync_fetch_and_add(&aux->ra_sync_completed, 1);
    } else {
        if (!state->async_depth) {
            filemap_drop(FM_DROP_RA_ORPHAN_RETURN);
            return;
        }
        state->async_depth--;
        if (aux)
            __sync_fetch_and_add(&aux->ra_async_completed, 1);
    }
    if (!state->sync_depth && !state->async_depth)
        bpf_map_delete_elem(&filemap_ra_states, &tid);
}

SEC("fentry/page_cache_sync_ra")
int BPF_PROG(filemap_sync_ra_enter, struct readahead_control *ractl,
             unsigned long req_count)
{
    filemap_ra_enter(FILEMAP_RA_SYNC);
    return 0;
}

SEC("fexit/page_cache_sync_ra")
int filemap_sync_ra_exit(void *ctx)
{
    filemap_ra_exit(FILEMAP_RA_SYNC);
    return 0;
}

SEC("fentry/page_cache_async_ra")
int BPF_PROG(filemap_async_ra_enter, struct readahead_control *ractl,
             struct folio *folio, unsigned long req_count)
{
    filemap_ra_enter(FILEMAP_RA_ASYNC);
    return 0;
}

SEC("fexit/page_cache_async_ra")
int filemap_async_ra_exit(void *ctx)
{
    filemap_ra_exit(FILEMAP_RA_ASYNC);
    return 0;
}

SEC("fentry/__filemap_add_folio")
int BPF_PROG(filemap_add_enter, struct address_space *mapping,
             struct folio *folio, unsigned long index, gfp_t gfp, void **shadowp)
{
    struct config *cfg = get_config();
    struct filemap_scope initial = {}, *existing;
    struct filemap_ra_state *ra;
    struct filemap_aux *aux;
    __u64 pid_tgid;
    __u32 tid, kind = 0;

    if (!cfg || !cfg->enabled || !mapping)
        return 0;
    pid_tgid = bpf_get_current_pid_tgid();
    if ((__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return 0;
    tid = (__u32)pid_tgid;
    ra = bpf_map_lookup_elem(&filemap_ra_states, &tid);
    if (ra) {
        if (ra->sync_depth)
            kind |= FILEMAP_RA_SYNC;
        if (ra->async_depth)
            kind |= FILEMAP_RA_ASYNC;
    }
    /* CO-RE relocates this member; its first field is the qspinlock. */
    initial.expected_lock = (void *)&mapping->i_pages.xa_lock;
    initial.readahead_kind = kind;
    existing = bpf_map_lookup_elem(&filemap_scopes, &tid);
    if (existing) {
        filemap_drop(FM_DROP_ADD_SCOPE_COLLISION);
        return 0;
    }
    if (bpf_map_update_elem(&filemap_scopes, &tid, &initial, BPF_NOEXIST)) {
        filemap_drop(FM_DROP_ADD_START_MAP);
        return 0;
    }
    aux = filemap_get_aux();
    if (aux)
        __sync_fetch_and_add(&aux->add_entries, 1);
    return 0;
}

SEC("fexit/__filemap_add_folio")
int filemap_add_exit(void *ctx)
{
    struct config *cfg = get_config();
    struct filemap_aux *aux;
    __u64 pid_tgid = bpf_get_current_pid_tgid();
    __u32 tid = (__u32)pid_tgid;

    if (!cfg || (__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return 0;
    if (bpf_map_delete_elem(&filemap_scopes, &tid)) {
        if (cfg->enabled)
            filemap_drop(FM_DROP_ADD_ORPHAN_RETURN);
        return 0;
    }
    aux = filemap_get_aux();
    if (aux)
        __sync_fetch_and_add(&aux->add_completed, 1);
    return 0;
}

SEC("fentry/native_queued_spin_lock_slowpath")
int BPF_PROG(filemap_spin_enter, struct qspinlock *lock, __u32 val)
{
    struct config *cfg = get_config();
    struct filemap_spin_start initial = {}, *existing;
    struct filemap_spin_stats *stats;
    struct filemap_scope *scope;
    __u64 pid_tgid;
    __u32 tid;

    if (!cfg || !cfg->enabled)
        return 0;
    pid_tgid = bpf_get_current_pid_tgid();
    if ((__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return 0;
    tid = (__u32)pid_tgid;
    scope = bpf_map_lookup_elem(&filemap_scopes, &tid);
    if (!scope || (void *)lock != scope->expected_lock)
        return 0;
    existing = bpf_map_lookup_elem(&filemap_spin_starts, &tid);
    if (existing) {
        filemap_drop(FM_DROP_SPIN_SCOPE_COLLISION);
        return 0;
    }
    initial.timestamp_ns = bpf_ktime_get_ns();
    initial.cpu = bpf_get_smp_processor_id();
    initial.readahead_kind = scope->readahead_kind;
    if (bpf_perf_event_read_value(&cycle_events, BPF_F_CURRENT_CPU,
                                  &initial.cycles, sizeof(initial.cycles))) {
        filemap_drop(FM_DROP_CYCLE_READ);
    } else {
        initial.cycle_valid = 1;
    }
    stats = filemap_get_stat(initial.readahead_kind);
    if (!stats)
        return 0;
    __sync_fetch_and_add(&stats->entries, 1);
    if (!initial.cycle_valid)
        __sync_fetch_and_add(&stats->invalid_start, 1);
    if (bpf_map_update_elem(&filemap_spin_starts, &tid, &initial, BPF_NOEXIST))
        filemap_drop(FM_DROP_SPIN_START_MAP);
    return 0;
}

SEC("fexit/native_queued_spin_lock_slowpath")
int BPF_PROG(filemap_spin_exit, struct qspinlock *lock, __u32 val)
{
    struct config *cfg = get_config();
    struct bpf_perf_event_value end = {};
    struct filemap_spin_start start, *stored;
    struct filemap_contention_stats contention = {};
    struct filemap_spin_stats *stats;
    struct filemap_scope *scope;
    __u64 pid_tgid = bpf_get_current_pid_tgid();
    __u64 now = bpf_ktime_get_ns();
    __u64 cycle_delta, enabled, running;
    __u32 tid = (__u32)pid_tgid;
    int read_error;

    if (!cfg || (__u32)(pid_tgid >> 32) != cfg->target_tgid)
        return 0;
    scope = bpf_map_lookup_elem(&filemap_scopes, &tid);
    /* Other locks inside __filemap_add_folio are not orphan target returns. */
    if (scope && (void *)lock != scope->expected_lock)
        return 0;
    stored = bpf_map_lookup_elem(&filemap_spin_starts, &tid);
    if (!stored) {
        if (scope)
            filemap_drop(FM_DROP_SPIN_ORPHAN_RETURN);
        return 0;
    }
    __builtin_memcpy(&start, stored, sizeof(start));
    bpf_map_delete_elem(&filemap_spin_starts, &tid);
    stats = filemap_get_stat(start.readahead_kind);
    if (!stats)
        return 0;
    __sync_fetch_and_add(&stats->completed, 1);
    contention.completed = 1;
    if (now >= start.timestamp_ns) {
        __u64 duration = now - start.timestamp_ns;
        __sync_fetch_and_add(&stats->total_ns, duration);
        contention.total_ns = duration;
    } else {
        __sync_fetch_and_add(&stats->nonmonotonic_ns, 1);
        contention.nonmonotonic_ns = 1;
    }
    /* Exclusions are mutually exclusive; an invalid start has no cycle delta. */
    if (!start.cycle_valid) {
        contention.invalid_start = 1;
        goto account;
    }
    if (bpf_get_smp_processor_id() != start.cpu) {
        __sync_fetch_and_add(&stats->cpu_migrations, 1);
        contention.cpu_migrations = 1;
        goto account;
    }
    read_error = bpf_perf_event_read_value(&cycle_events, BPF_F_CURRENT_CPU,
                                           &end, sizeof(end));
    if (read_error) {
        filemap_drop(FM_DROP_CYCLE_READ);
        __sync_fetch_and_add(&stats->invalid_end, 1);
        contention.invalid_end = 1;
        goto account;
    }
    if (end.counter < start.cycles.counter) {
        __sync_fetch_and_add(&stats->nonmonotonic_cycles, 1);
        contention.nonmonotonic_cycles = 1;
        goto account;
    }
    if (end.enabled < start.cycles.enabled || end.running < start.cycles.running) {
        __sync_fetch_and_add(&stats->multiplexed, 1);
        contention.multiplexed = 1;
        goto account;
    }
    enabled = end.enabled - start.cycles.enabled;
    running = end.running - start.cycles.running;
    if (!running || enabled != running) {
        __sync_fetch_and_add(&stats->multiplexed, 1);
        contention.multiplexed = 1;
        goto account;
    }
    cycle_delta = end.counter - start.cycles.counter;
    __sync_fetch_and_add(&stats->valid_cycles, 1);
    __sync_fetch_and_add(&stats->total_cycles, cycle_delta);
    contention.valid_cycles = 1;
    contention.total_cycles = cycle_delta;
account:
    if (capture_contention)
        filemap_contention_account(lock, tid, &start, &contention);
    return 0;
}

char LICENSE[] SEC("license") = "GPL";
