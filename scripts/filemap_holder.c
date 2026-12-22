#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <errno.h>
#include <poll.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include "filemap_holder.h"
#include "filemap_holder.skel.h"
static FILE *out;
int main(int argc, char **argv) {
    /* pid backing output-dir active-us period-us; commands: enable, disable, EOF */
    if (argc != 6) { fprintf(stderr, "usage: %s PID BACKING OUTPUT ACTIVE_US PERIOD_US\n", argv[0]); return 2; }
    int rc = 1; struct stat st; char path[4096];
    struct filemap_holder_bpf *sk = NULL;
    if (stat(argv[2], &st)) { perror("backing"); return 1; }
    snprintf(path, sizeof(path), "%s/holder.events", argv[3]);
    out = fopen(path, "wbx"); if (!out) { perror(path); return 1; }
    sk = filemap_holder_bpf__open(); if (!sk) goto done;
    sk->rodata->target_tgid = strtoul(argv[1], NULL, 10);
    sk->rodata->target_ino = st.st_ino;
    sk->rodata->target_dev = (major(st.st_dev) << 20) | minor(st.st_dev);
    sk->rodata->active_ns = strtoull(argv[4], NULL, 10) * 1000;
    sk->rodata->period_ns = strtoull(argv[5], NULL, 10) * 1000;
    if (!sk->rodata->active_ns || sk->rodata->active_ns > sk->rodata->period_ns) goto done;
    if (filemap_holder_bpf__load(sk) || filemap_holder_bpf__attach(sk)) goto done;
    puts("ready"); fflush(stdout);
    /* Unbuffered stdin: poll must not overlook a command buffered by stdio. */
    setvbuf(stdin, NULL, _IONBF, 0);
    struct pollfd ctl = {.fd = STDIN_FILENO, .events = POLLIN}; char command[64];
    for (;;) {
        if (poll(&ctl, 1, -1) < 0) goto done;
        if (ctl.revents & (POLLIN | POLLHUP)) {
            if (!fgets(command, sizeof(command), stdin)) break;
            if (!strcmp(command, "enable\n")) { sk->bss->enabled = 1; puts("enabled"); }
            else if (!strcmp(command, "disable\n")) { sk->bss->enabled = 0; puts("disabled"); }
            else goto done;
            fflush(stdout);
        }
    }
    sk->bss->enabled = 0;
    /* No new sampled intervals, allow in-flight intervals to drain. */
    usleep(100000);
    filemap_holder_bpf__detach(sk);
    unsigned long long recorded = sk->bss->next_event;
    unsigned int limit = recorded < HOLDER_CAPACITY ? recorded : HOLDER_CAPACITY;
    for (unsigned int i = 0; i < limit; i++) {
        struct holder_event e;
        if (bpf_map_lookup_elem(bpf_map__fd(sk->maps.events), &i, &e) ||
            fwrite(&e, sizeof(e), 1, out) != 1) goto done;
    }
    int n = libbpf_num_possible_cpus(); unsigned int zero = 0;
    struct holder_counts *cs = calloc(n, sizeof(*cs));
    struct holder_state *ss = calloc(n, sizeof(*ss));
    if (!cs || !ss || bpf_map_lookup_elem(bpf_map__fd(sk->maps.counts), &zero, cs) ||
        bpf_map_lookup_elem(bpf_map__fd(sk->maps.states), &zero, ss)) { free(cs); free(ss); goto done; }
    struct holder_counts sum = {}; unsigned long long ph = 0, pw = 0;
    for (int i = 0; i < n; i++) {
#define SUM(f) sum.f += cs[i].f
        SUM(acquired); SUM(released); SUM(waits); SUM(wait_ends); SUM(phases);
        SUM(event_drops); SUM(stack_errors); SUM(collisions); SUM(phase_errors);
#undef SUM
        ph += !!ss[i].hold.start; pw += !!ss[i].wait.start;
    }
    free(cs); free(ss);
    snprintf(path, sizeof(path), "%s/holder.counts.json", argv[3]);
    FILE *f = fopen(path, "wx"); if (!f) goto done;
    fprintf(f, "{\"target_lock\":%llu,\"event_size\":%zu,\"pending_holds\":%llu,\"pending_waits\":%llu",
            (unsigned long long)sk->bss->target_lock, sizeof(struct holder_event), ph, pw);
#define PRINT(fld) fprintf(f, ",\"" #fld "\":%llu", sum.fld)
    PRINT(acquired); PRINT(released); PRINT(waits); PRINT(wait_ends); PRINT(phases);
    PRINT(event_drops); PRINT(stack_errors); PRINT(collisions); PRINT(phase_errors);
#undef PRINT
    fprintf(f, ",\"schema\":\"holder-counts-v2\",\"slots_requested\":%llu}\n", recorded); fclose(f);
    snprintf(path, sizeof(path), "%s/holder.stacks.json", argv[3]);
    f = fopen(path, "wx"); if (!f) goto done;
    unsigned int key, next; unsigned long long ips[32]; int first = 1;
    fprintf(f, "{");
    for (int ret = bpf_map_get_next_key(bpf_map__fd(sk->maps.stacks), NULL, &next); !ret;
         ret = bpf_map_get_next_key(bpf_map__fd(sk->maps.stacks), &key, &next)) {
        key = next;
        if (bpf_map_lookup_elem(bpf_map__fd(sk->maps.stacks), &key, ips)) { fclose(f); goto done; }
        fprintf(f, "%s\"%u\":[", first ? "" : ",", key); first = 0;
        for (int i = 0; i < 32 && ips[i]; i++) fprintf(f, "%s\"%llx\"", i ? "," : "", ips[i]);
        fprintf(f, "]");
    }
    fprintf(f, "}\n"); fclose(f); rc = 0;
done:
    filemap_holder_bpf__destroy(sk);
    if (fclose(out)) rc = 1;
    return rc;
}
