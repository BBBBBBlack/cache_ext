#include "vmlinux.h"
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>
#include "filemap_holder.h"
char LICENSE[] SEC("license") = "GPL";
const volatile __u32 target_tgid;
const volatile __u64 target_ino;
const volatile __u32 target_dev;
const volatile __u64 period_ns = 100000000, active_ns = 1000000;
volatile __u64 target_lock;
volatile __u32 enabled;
volatile __u64 next_event;
struct { __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY); __uint(max_entries, 1);
    __type(key, __u32); __type(value, struct holder_state); } states SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_PERCPU_ARRAY); __uint(max_entries, 1);
    __type(key, __u32); __type(value, struct holder_counts); } counts SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_ARRAY); __uint(max_entries, HOLDER_CAPACITY);
    __type(key, __u32); __type(value, struct holder_event); } events SEC(".maps");
struct { __uint(type, BPF_MAP_TYPE_STACK_TRACE); __uint(max_entries, 4096);
    __type(key, __u32); __type(value, __u64[32]); } stacks SEC(".maps");
static __always_inline struct holder_state *state(void) {
    __u32 z = 0; return bpf_map_lookup_elem(&states, &z);
}
static __always_inline struct holder_counts *count(void) {
    __u32 z = 0; return bpf_map_lookup_elem(&counts, &z);
}
static __always_inline bool sampling(__u64 now) {
    return enabled && period_ns && now % period_ns < active_ns;
}
static __always_inline void emit(struct holder_event *e, struct holder_counts *c) {
    /* Preallocated array lookup and direct stores only: no reserve/output
     * helper, allocation, wakeup, or diagnostic lock in the event path.
     * Every writer owns a distinct slot; userspace reads only after detach. */
    __u64 slot = __sync_fetch_and_add(&next_event, 1);
    if (slot >= HOLDER_CAPACITY) { c->event_drops++; return; }
    __u32 key = slot;
    struct holder_event *dst = bpf_map_lookup_elem(&events, &key);
    if (!dst) { c->event_drops++; return; }
    __builtin_memcpy(dst, e, sizeof(*e));
}
SEC("fentry/__filemap_add_folio")
int BPF_PROG(discover, struct address_space *mapping) {
    if (!enabled || target_lock || bpf_get_current_pid_tgid() >> 32 != target_tgid) return 0;
    struct inode *inode = BPF_CORE_READ(mapping, host);
    if (BPF_CORE_READ(inode, i_ino) == target_ino &&
        BPF_CORE_READ(inode, i_sb, s_dev) == target_dev)
        target_lock = (__u64)&mapping->i_pages.xa_lock;
    return 0;
}
static __always_inline int acquired(void *ctx, void *lock) {
    if (!target_lock || (__u64)lock != target_lock) return 0;
    __u64 now = bpf_ktime_get_ns();
    if (!sampling(now)) return 0;
    struct holder_state *s = state(); struct holder_counts *c = count();
    if (!s || !c) return 0;
    if (s->hold.start) { c->collisions++; return 0; }
    __builtin_memset(&s->hold, 0, sizeof(s->hold));
    __builtin_memset(s->phase, 0, sizeof(s->phase));
    s->hold.start = now; s->hold.lock = (__u64)lock;
    s->hold.pid_tgid = bpf_get_current_pid_tgid();
    s->hold.cpu = bpf_get_smp_processor_id(); s->hold.type = HOLD;
    bpf_get_current_comm(s->hold.comm, sizeof(s->hold.comm));
    s->hold.stack = bpf_get_stackid(ctx, &stacks, 0);
    if (s->hold.stack < 0) c->stack_errors++;
    c->acquired++; return 0;
}
static __always_inline int released(void *lock) {
    if (!target_lock || (__u64)lock != target_lock) return 0;
    __u64 now = bpf_ktime_get_ns();
    struct holder_state *s = state(); struct holder_counts *c = count();
    if (!s || !c || !s->hold.start) return 0;
    if (s->hold.pid_tgid != bpf_get_current_pid_tgid()) { c->collisions++; return 0; }
    for (int i = 1; i < PHASE_MAX; i++) if (s->phase[i]) c->phase_errors++;
    s->hold.end = now; emit(&s->hold, c); s->hold.start = 0; c->released++;
    return 0;
}
#define LOCK_PAIR(name, suffix) \
SEC("fexit/" name) int BPF_PROG(acq_##suffix, void *lock) { return acquired(ctx, lock); }
#define UNLOCK(name, suffix) \
SEC("fentry/" name) int BPF_PROG(rel_##suffix, void *lock) { return released(lock); }
LOCK_PAIR("_raw_spin_lock", plain)
LOCK_PAIR("_raw_spin_lock_irq", irq)
LOCK_PAIR("_raw_spin_lock_irqsave", irqsave)
LOCK_PAIR("_raw_spin_lock_bh", bh)
UNLOCK("_raw_spin_unlock", plain)
UNLOCK("_raw_spin_unlock_irq", irq)
UNLOCK("_raw_spin_unlock_irqrestore", irqrestore)
UNLOCK("_raw_spin_unlock_bh", bh)
SEC("fexit/_raw_spin_trylock")
int BPF_PROG(acq_try, void *lock, int ret) { return ret ? acquired(ctx, lock) : 0; }
SEC("fexit/_raw_spin_trylock_bh")
int BPF_PROG(acq_try_bh, void *lock, int ret) { return ret ? acquired(ctx, lock) : 0; }
SEC("fentry/native_queued_spin_lock_slowpath")
int BPF_PROG(wait_start, void *lock) {
    if (!target_lock || (__u64)lock != target_lock ||
        bpf_get_current_pid_tgid() >> 32 != target_tgid) return 0;
    __u64 now = bpf_ktime_get_ns();
    if (!sampling(now)) return 0;
    struct holder_state *s = state(); struct holder_counts *c = count();
    if (!s || !c) return 0;
    if (s->wait.start) { c->collisions++; return 0; }
    __builtin_memset(&s->wait, 0, sizeof(s->wait));
    s->wait.start = now; s->wait.lock = (__u64)lock;
    s->wait.pid_tgid = bpf_get_current_pid_tgid(); s->wait.type = WAIT;
    s->wait.cpu = bpf_get_smp_processor_id();
    c->waits++; return 0;
}
SEC("fexit/native_queued_spin_lock_slowpath")
int BPF_PROG(wait_end, void *lock) {
    if (!target_lock || (__u64)lock != target_lock) return 0;
    __u64 now = bpf_ktime_get_ns();
    struct holder_state *s = state(); struct holder_counts *c = count();
    if (!s || !c || !s->wait.start) return 0;
    if (s->wait.pid_tgid != bpf_get_current_pid_tgid()) { c->collisions++; return 0; }
    s->wait.end = now; emit(&s->wait, c); s->wait.start = 0; c->wait_ends++;
    return 0;
}
static __always_inline void phase_begin(int phase) {
    if (!enabled || !target_lock) return;
    struct holder_state *s = state();
    if (!s || !s->hold.start || s->hold.pid_tgid != bpf_get_current_pid_tgid()) return;
    struct holder_counts *c = count();
    if (s->phase[phase]) { if (c) c->phase_errors++; return; }
    s->phase[phase] = bpf_ktime_get_ns();
}
static __always_inline void phase_end(int phase) {
    if (!target_lock) return;
    struct holder_state *s = state(); struct holder_counts *c = count();
    if (!s || !c || !s->hold.start || !s->phase[phase] ||
        s->hold.pid_tgid != bpf_get_current_pid_tgid()) return;
    struct holder_event e = {.start = s->phase[phase], .end = bpf_ktime_get_ns(),
        .parent = s->hold.start, .pid_tgid = s->hold.pid_tgid, .lock = target_lock,
        .type = PHASE, .phase = phase, .cpu = s->hold.cpu};
    s->phase[phase] = 0; c->phases++; emit(&e, c);
}
#define PHASE_PAIR(name, suffix, id) \
SEC("fentry/" name) int BPF_PROG(begin_##suffix) { phase_begin(id); return 0; } \
SEC("fexit/" name) int BPF_PROG(end_##suffix) { phase_end(id); return 0; }
PHASE_PAIR("__filemap_remove_folio", remove, REMOVE)
PHASE_PAIR("valid_folios_del", deletion, DELETE_NODE)
PHASE_PAIR("bpf_cache_ext_ghost_fifo_record", ghost, GHOST)
SEC("fentry/cache_ext_ds_registry_write_lock")
int BPF_PROG(begin_registry) { phase_begin(REGISTRY_ACQUIRE); return 0; }
SEC("fexit/cache_ext_ds_registry_write_lock")
int BPF_PROG(got_registry) { phase_end(REGISTRY_ACQUIRE); phase_begin(REGISTRY_BODY); return 0; }
SEC("fentry/cache_ext_ds_registry_write_unlock")
int BPF_PROG(end_registry) { phase_end(REGISTRY_BODY); return 0; }
