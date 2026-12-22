#ifndef FILEMAP_HOLDER_H
#define FILEMAP_HOLDER_H
#define HOLDER_CAPACITY 1048576
/* Timestamps are CLOCK_MONOTONIC nanoseconds. phase events are inclusive. */
enum { HOLD = 1, WAIT, PHASE };
enum { REMOVE = 1, DELETE_NODE, REGISTRY_ACQUIRE, REGISTRY_BODY,
       GHOST, PHASE_MAX };
struct holder_event {
    unsigned long long start, end, parent, pid_tgid, lock;
    unsigned int type, phase, cpu;
    int stack;
    char comm[16];
};
struct holder_state {
    struct holder_event hold, wait;
    unsigned long long phase[PHASE_MAX];
};
struct holder_counts {
    unsigned long long acquired, released, waits, wait_ends, phases;
    unsigned long long event_drops, stack_errors, collisions, phase_errors;
};
#endif
