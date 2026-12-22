// SPDX-License-Identifier: GPL-2.0
/* libbpf skeleton controller and JSON decoder for replay_io_diag.bpf.c. */
#define _GNU_SOURCE
#include <bpf/libbpf.h>
#include <bpf/bpf.h>
#include <errno.h>
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <linux/perf_event.h>
#include <sys/syscall.h>
#include "replay_io_diag.skel.h"

#define MAX_STACK_DEPTH 40
#define HIST_SLOTS 24
#define TASK_COMM_LEN 16
#define DROP_NR 5
#define FILEMAP_RA_KINDS 4
#define FILEMAP_DROP_NR 11

struct config {
    uint64_t enabled;
    uint32_t target_tgid;
    uint32_t pad;
};
struct offcpu_start {
    uint64_t timestamp_ns;
    uint32_t state;
    int32_t stack_size;
    uint64_t ips[MAX_STACK_DEPTH];
};
struct offcpu_key {
    uint32_t state;
    uint32_t pad;
    uint64_t ips[MAX_STACK_DEPTH];
};
struct io_key {
    uint32_t operation;
    uint32_t target_issuer;
    char issuer_comm[TASK_COMM_LEN];
};
struct histogram {
    uint64_t count;
    uint64_t total_ns;
    uint64_t max_ns;
    uint64_t slots[HIST_SLOTS];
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
struct symbol {
    uint64_t address;
    char *name;
};
static struct symbol *symbols;
static size_t symbol_count;
static volatile sig_atomic_t stopping;
static int *cycle_fds;
static int cycle_cpu_count;
static const char *drop_names[DROP_NR] = {
    "offcpu_stack", "offcpu_start_map", "offcpu_stat_map", "io_start_map", "io_stat_map"
};
static int prepare_cycle_events(struct replay_io_diag_bpf *obj)
{
    int error;

    cycle_cpu_count = libbpf_num_possible_cpus();
    if (cycle_cpu_count <= 0 || cycle_cpu_count > 4096) {
        fprintf(stderr, "invalid possible CPU count: %d\n", cycle_cpu_count);
        return -1;
    }
    error = bpf_map__set_max_entries(obj->maps.cycle_events, cycle_cpu_count);
    if (error) {
        fprintf(stderr, "set cycle map CPU count: %s\n", strerror(-error));
        return error;
    }
    cycle_fds = calloc((size_t)cycle_cpu_count, sizeof(*cycle_fds));
    if (!cycle_fds)
        return -ENOMEM;
    for (int cpu = 0; cpu < cycle_cpu_count; cpu++)
        cycle_fds[cpu] = -1;
    return 0;
}

/* Called after map creation, but before probes can observe replay. */
static int open_cycle_events(struct replay_io_diag_bpf *obj)
{
    for (int cpu = 0; cpu < cycle_cpu_count; cpu++) {
        struct perf_event_attr attr = {
            .type = PERF_TYPE_HARDWARE,
            .size = sizeof(attr),
            .config = PERF_COUNT_HW_CPU_CYCLES,
            .disabled = 0,
        };
        uint32_t index = (uint32_t)cpu;
        int fd = (int)syscall(SYS_perf_event_open, &attr, -1, cpu, -1,
                              PERF_FLAG_FD_CLOEXEC);
        if (fd < 0) {
            fprintf(stderr, "open per-CPU hardware cycles on CPU %d: %s\n",
                    cpu, strerror(errno));
            return -errno;
        }
        cycle_fds[cpu] = fd;
        if (bpf_map_update_elem(bpf_map__fd(obj->maps.cycle_events), &index, &fd, BPF_ANY)) {
            fprintf(stderr, "register cycle event for CPU %d: %s\n", cpu, strerror(errno));
            return -errno;
        }
    }
    return 0;
}

static void close_cycle_events(void)
{
    if (cycle_fds) {
        for (int cpu = 0; cpu < cycle_cpu_count; cpu++) {
            if (cycle_fds[cpu] >= 0)
                close(cycle_fds[cpu]);
        }
    }
    free(cycle_fds);
    cycle_fds = NULL;
    cycle_cpu_count = 0;
}

static uint64_t monotonic_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ULL + ts.tv_nsec;
}

static void on_signal(int signal_number)
{
    (void)signal_number;
    stopping = 1;
}

static int libbpf_print(enum libbpf_print_level level, const char *format, va_list args)
{
    if (level == LIBBPF_DEBUG)
        return 0;
    return vfprintf(stderr, format, args);
}

static void json_string(FILE *stream, const char *value)
{
    const unsigned char *p = (const unsigned char *)value;
    fputc('"', stream);
    for (; *p; p++) {
        switch (*p) {
        case '"': fputs("\\\"", stream); break;
        case '\\': fputs("\\\\", stream); break;
        case '\n': fputs("\\n", stream); break;
        case '\r': fputs("\\r", stream); break;
        case '\t': fputs("\\t", stream); break;
        default:
            if (*p < 0x20 || *p == 0x7f)
                fprintf(stream, "\\u%04x", *p);
            else
                fputc(*p, stream);
        }
    }
    fputc('"', stream);
}

static int compare_symbols(const void *left, const void *right)
{
    const struct symbol *a = left, *b = right;
    return a->address < b->address ? -1 : a->address > b->address;
}

static void load_symbols(void)
{
    FILE *stream = fopen("/proc/kallsyms", "r");
    char line[512], type, name[256];
    unsigned long long address;
    size_t capacity = 0;

    if (!stream)
        return;
    while (fgets(line, sizeof(line), stream)) {
        if (sscanf(line, "%llx %c %255s", &address, &type, name) != 3 ||
            !strchr("TtWw", type))
            continue;
        if (symbol_count == capacity) {
            size_t new_capacity = capacity ? capacity * 2 : 65536;
            struct symbol *new_symbols = realloc(symbols, new_capacity * sizeof(*symbols));
            if (!new_symbols)
                break;
            symbols = new_symbols;
            capacity = new_capacity;
        }
        symbols[symbol_count].address = address;
        symbols[symbol_count].name = strdup(name);
        if (!symbols[symbol_count].name)
            break;
        symbol_count++;
    }
    fclose(stream);
    qsort(symbols, symbol_count, sizeof(*symbols), compare_symbols);
}

static const struct symbol *find_symbol(uint64_t address)
{
    size_t low = 0, high = symbol_count;
    while (low < high) {
        size_t middle = low + (high - low) / 2;
        if (symbols[middle].address <= address)
            low = middle + 1;
        else
            high = middle;
    }
    return low ? &symbols[low - 1] : NULL;
}

static void print_stack(FILE *stream, const uint64_t *ips)
{
    bool first = true;

    fputs("\"kernel_stack\":[", stream);
    for (size_t i = 0; i < MAX_STACK_DEPTH && ips[i]; i++) {
        const struct symbol *symbol = find_symbol(ips[i]);
        char item[384];
        if (symbol && symbol->address)
            snprintf(item, sizeof(item), "%s+0x%" PRIx64, symbol->name,
                     ips[i] - symbol->address);
        else
            snprintf(item, sizeof(item), "0x%" PRIx64, ips[i]);
        if (!first)
            fputc(',', stream);
        json_string(stream, item);
        first = false;
    }
    fputc(']', stream);
}

static void print_slots(FILE *stream, const struct histogram *value)
{
    fputs("\"histogram_slots\":[", stream);
    for (int i = 0; i < HIST_SLOTS; i++)
        fprintf(stream, "%s%" PRIu64, i ? "," : "", value->slots[i]);
    fputc(']', stream);
}

static uint64_t quantile_ns(const struct histogram *value, double quantile)
{
    uint64_t target = (uint64_t)(quantile * value->count);
    uint64_t cumulative = 0;
    if ((double)target < quantile * value->count)
        target++;
    if (!target)
        target = 1;
    for (int i = 0; i < HIST_SLOTS; i++) {
        cumulative += value->slots[i];
        if (cumulative >= target) {
            if (i == 0)
                return 999;
            if (i == HIST_SLOTS - 1)
                return (1ULL << (i - 1)) * 1000ULL;
            return ((1ULL << (i - 1)) + (1ULL << i)) / 2 * 1000ULL;
        }
    }
    return value->max_ns;
}

static void print_quantiles(FILE *stream, const struct histogram *value)
{
    fprintf(stream, ",\"mean_us\":%.3f,\"p50_us\":%.3f,\"p95_us\":%.3f,\"p99_us\":%.3f",
            value->count ? value->total_ns / 1000.0 / value->count : 0.0,
            quantile_ns(value, 0.50) / 1000.0,
            quantile_ns(value, 0.95) / 1000.0,
            quantile_ns(value, 0.99) / 1000.0);
}

static int map_entries(int fd, size_t key_size)
{
    unsigned char key[256], next[256];
    int count = 0;
    (void)key_size;
    if (bpf_map_get_next_key(fd, NULL, next))
        return 0;
    do {
        count++;
        memcpy(key, next, key_size);
    } while (!bpf_map_get_next_key(fd, key, next));
    return count;
}

int dump_filemap_spin(struct replay_io_diag_bpf *obj, const char *output,
                      int possible_cpus, uint32_t target_tgid);

static int dump_output(struct replay_io_diag_bpf *obj, const char *output,
                       uint32_t pid, uint32_t major, uint32_t minor,
                       uint64_t started_ns, uint64_t stopped_ns, const char *profile)
{
    char path[4096];
    FILE *stream;
    struct offcpu_key offcpu_key, offcpu_next;
    struct io_key io_key, io_next;
    struct histogram histogram;
    uint64_t drops[DROP_NR] = {};
    bool first;

    if (dump_filemap_spin(obj, output, cycle_cpu_count, pid))
        return -1;
    snprintf(path, sizeof(path), "%s/io_diag.json", output);
    stream = fopen(path, "w");
    if (!stream) {
        perror(path);
        return -1;
    }
    for (uint32_t i = 0; i < DROP_NR; i++)
        bpf_map_lookup_elem(bpf_map__fd(obj->maps.drops), &i, &drops[i]);
    fprintf(stream, "{\"schema\":\"replay-io-diag-v2\",\"filemap_spin_schema\":\"filemap-spin-diag-v1\",\"target_tgid\":%u,", pid);
    fprintf(stream, "\"diagnostic_profile\":\"%s\",", profile);
    fprintf(stream, "\"device\":{\"major\":%u,\"first_minor\":%u,\"scope\":\"host-wide device; target_issuer only identifies direct issue by replay TGID\"},", major, minor);
    fprintf(stream, "\"latency_definition\":\"submit_bio to bio_endio at selected logical block device\",");
    fprintf(stream, "\"latency_quantiles\":\"histogram bucket approximation; not exact per-event quantiles\",");
    fprintf(stream, "\"window\":{\"enabled_monotonic_ns\":%" PRIu64 ",\"disabled_monotonic_ns\":%" PRIu64 ",\"duration_s\":%.9f},",
            started_ns, stopped_ns, (stopped_ns - started_ns) / 1e9);
    fprintf(stream, "\"offcpu_pending_starts\":%d,\"io_inflight_at_stop\":%d,",
            map_entries(bpf_map__fd(obj->maps.offcpu_starts), sizeof(uint32_t)),
            map_entries(bpf_map__fd(obj->maps.io_starts), sizeof(uint64_t)));
    fputs("\"drops\":{", stream);
    for (int i = 0; i < DROP_NR; i++)
        fprintf(stream, "%s\"%s\":%" PRIu64, i ? "," : "", drop_names[i], drops[i]);
    fputs("},\"offcpu\":[", stream);

    first = true;
    memset(&offcpu_key, 0, sizeof(offcpu_key));
    if (!bpf_map_get_next_key(bpf_map__fd(obj->maps.offcpu_stats), NULL, &offcpu_next)) {
        do {
            offcpu_key = offcpu_next;
            if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.offcpu_stats), &offcpu_key, &histogram))
                continue;
            if (!first)
                fputc(',', stream);
            first = false;
            fprintf(stream, "{\"stack_id\":null,\"stack_key\":\"full_kernel_ips\",\"prev_state\":%u,\"count\":%" PRIu64
                    ",\"total_ns\":%" PRIu64 ",\"max_ns\":%" PRIu64,
                    offcpu_key.state, histogram.count, histogram.total_ns, histogram.max_ns);
            print_quantiles(stream, &histogram);
            fputc(',', stream);
            print_stack(stream, offcpu_key.ips);
            fputc(',', stream);
            print_slots(stream, &histogram);
            fputc('}', stream);
        } while (!bpf_map_get_next_key(bpf_map__fd(obj->maps.offcpu_stats), &offcpu_key, &offcpu_next));
    }
    fputs("],\"block_latency\":[", stream);

    first = true;
    memset(&io_key, 0, sizeof(io_key));
    if (!bpf_map_get_next_key(bpf_map__fd(obj->maps.io_stats), NULL, &io_next)) {
        do {
            io_key = io_next;
            if (bpf_map_lookup_elem(bpf_map__fd(obj->maps.io_stats), &io_key, &histogram))
                continue;
            if (!first)
                fputc(',', stream);
            first = false;
            fprintf(stream, "{\"operation\":\"%s\",\"target_issuer\":%s,\"issuer_comm\":",
                    io_key.operation == 0 ? "read" : "write",
                    io_key.target_issuer ? "true" : "false");
            json_string(stream, io_key.issuer_comm);
            fprintf(stream, ",\"count\":%" PRIu64 ",\"total_ns\":%" PRIu64
                    ",\"max_ns\":%" PRIu64, histogram.count,
                    histogram.total_ns, histogram.max_ns);
            print_quantiles(stream, &histogram);
            fputc(',', stream);
            print_slots(stream, &histogram);
            fputc('}', stream);
        } while (!bpf_map_get_next_key(bpf_map__fd(obj->maps.io_stats), &io_key, &io_next));
    }
    fputs("]}\n", stream);
    if (ferror(stream) || fclose(stream)) {
        perror("write io_diag.json");
        return -1;
    }
    return 0;
}

static int set_enabled(struct replay_io_diag_bpf *obj, uint32_t pid, uint64_t enabled)
{
    uint32_t key = 0;
    struct config value = {.enabled = enabled, .target_tgid = pid};
    return bpf_map_update_elem(bpf_map__fd(obj->maps.config_map), &key, &value, BPF_ANY);
}

static void usage(const char *program)
{
    fprintf(stderr, "Usage: %s --pid PID --output DIRECTORY [--major 253] [--minor 1] [--profile full|filemap|contention]\n", program);
}

int main(int argc, char **argv)
{
    struct replay_io_diag_bpf *obj = NULL;
    struct sigaction action = {.sa_handler = on_signal};
    const char *output = NULL;
    const char *profile = "full";
    uint32_t pid = 0, major = 253, minor = 1;
    uint64_t started_ns = 0;
    char line[128];
    int status = 1;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--pid") && i + 1 < argc)
            pid = (uint32_t)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--output") && i + 1 < argc)
            output = argv[++i];
        else if (!strcmp(argv[i], "--major") && i + 1 < argc)
            major = (uint32_t)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--minor") && i + 1 < argc)
            minor = (uint32_t)strtoul(argv[++i], NULL, 10);
        else if (!strcmp(argv[i], "--profile") && i + 1 < argc)
            profile = argv[++i];
        else {
            usage(argv[0]);
            return 2;
        }
    }
    if (!pid || !output || (strcmp(profile, "full") &&
        strcmp(profile, "filemap") && strcmp(profile, "contention"))) {
        usage(argv[0]);
        return 2;
    }
    sigemptyset(&action.sa_mask);
    sigaction(SIGINT, &action, NULL);
    sigaction(SIGTERM, &action, NULL);
    libbpf_set_print(libbpf_print);
    load_symbols();
    obj = replay_io_diag_bpf__open();
    if (!obj) {
        fprintf(stderr, "failed to open BPF skeleton\n");
        goto cleanup;
    }
    obj->rodata->device_major = major;
    obj->rodata->device_first_minor = minor;
    obj->rodata->capture_contention = strcmp(profile, "filemap") != 0;
    if (strcmp(profile, "full")) {
        struct bpf_program *program;
        bpf_object__for_each_program(program, obj->obj) {
            if (strncmp(bpf_program__name(program), "filemap_", 8))
                bpf_program__set_autoload(program, false);
        }
    }
    if (prepare_cycle_events(obj)) {
        fprintf(stderr, "failed to prepare per-CPU cycle map\n");
        goto cleanup;
    }
    if (replay_io_diag_bpf__load(obj) || open_cycle_events(obj) ||
        replay_io_diag_bpf__attach(obj)) {
        fprintf(stderr, "failed to load cycle events or load/attach BPF programs\n");
        goto cleanup;
    }
    printf("{\"event\":\"ready\",\"pid\":%u,\"possible_cpus\":%d}\n", pid, cycle_cpu_count);
    fflush(stdout);
    while (!stopping && fgets(line, sizeof(line), stdin)) {
        if (!strcmp(line, "enable\n")) {
            started_ns = monotonic_ns();
            if (set_enabled(obj, pid, 1)) {
                perror("enable BPF");
                goto cleanup;
            }
            printf("{\"event\":\"enabled\",\"monotonic_ns\":%" PRIu64 "}\n", started_ns);
            fflush(stdout);
        } else if (!strcmp(line, "disable\n")) {
            break;
        }
    }
    if (started_ns) {
        uint64_t stopped_ns = monotonic_ns();
        if (set_enabled(obj, pid, 0)) {
            perror("disable BPF");
            goto cleanup;
        }
        if (dump_output(obj, output, pid, major, minor, started_ns, stopped_ns, profile))
            goto cleanup;
        printf("{\"event\":\"disabled\",\"monotonic_ns\":%" PRIu64 "}\n", stopped_ns);
        fflush(stdout);
    }
    status = 0;
cleanup:
    replay_io_diag_bpf__destroy(obj);
    close_cycle_events();
    for (size_t i = 0; i < symbol_count; i++)
        free(symbols[i].name);
    free(symbols);
    return status;
}
