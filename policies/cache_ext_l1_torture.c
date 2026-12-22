// cache_ext L1 torture loader (test-only). See cache_ext_l1_torture.bpf.c.
// Usage: ./cache_ext_l1_torture.out --watch_dir DIR --cgroup_path PATH
//            [--mode never|partial|lists] [--partial N] [--lists N] [--seconds S]
// Exit status: 0 after a clean run, 3 if attaching failed (expected for --lists 8),
// 1 for any other error. Prints one "[L1 torture]" line per 10 s and at exit.
#include <argp.h>
#include <bpf/bpf.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#include "dir_watcher.h"

typedef uint64_t u64;

#include "cache_ext_l1_torture.skel.h"

struct cmdline_args {
	char *watch_dir;
	char *cgroup_path;
	char *mode;
	unsigned int partial;
	unsigned int lists;
	unsigned int seconds;
};

static struct argp_option options[] = {
	{ "watch_dir", 'w', "DIR", 0, "Directory to watch" },
	{ "cgroup_path", 'c', "PATH", 0, "Path to a cache_ext* cgroup" },
	{ "mode", 'm', "MODE", 0, "never (default), partial or lists" },
	{ "partial", 'p', "N", 0, "partial: folios returned per call (default 8)" },
	{ "lists", 'l', "N", 0, "lists: lists created at init (default 7, max 8)" },
	{ "seconds", 's', "S", 0, "exit after S seconds (default: run until SIGINT/SIGTERM)" },
	{ 0 },
};

static volatile sig_atomic_t exiting;

static void sig_handler(int signo)
{
	exiting = 1;
}

static int parse_uint(const char *s, unsigned int *out)
{
	char *end;
	unsigned long v;

	errno = 0;
	v = strtoul(s, &end, 10);
	if (errno || *s == '\0' || *end != '\0' || v > 1000000)
		return -1;
	*out = (unsigned int)v;
	return 0;
}

static error_t parse_opt(int key, char *arg, struct argp_state *state)
{
	struct cmdline_args *args = state->input;

	switch (key) {
	case 'w':
		args->watch_dir = arg;
		break;
	case 'c':
		args->cgroup_path = arg;
		break;
	case 'm':
		args->mode = arg;
		break;
	case 'p':
		if (parse_uint(arg, &args->partial))
			argp_error(state, "bad --partial");
		break;
	case 'l':
		if (parse_uint(arg, &args->lists))
			argp_error(state, "bad --lists");
		break;
	case 's':
		if (parse_uint(arg, &args->seconds))
			argp_error(state, "bad --seconds");
		break;
	default:
		return ARGP_ERR_UNKNOWN;
	}
	return 0;
}

static void print_stats(struct cache_ext_l1_torture_bpf *skel, const char *when)
{
	if (!skel || !skel->bss)
		return;
	printf("[L1 torture] %s mode=%u init_calls=%llu lists_created=%llu first_failed_list=%llu "
	       "added=%llu add_failed=%llu evict_calls=%llu requested=%llu returned=%llu "
	       "iter_errors=%llu\n",
	       when, skel->rodata->torture_mode,
	       (unsigned long long)skel->bss->t_init_calls,
	       (unsigned long long)skel->bss->t_lists_created,
	       (unsigned long long)skel->bss->t_first_failed_list,
	       (unsigned long long)skel->bss->t_added,
	       (unsigned long long)skel->bss->t_add_failed,
	       (unsigned long long)skel->bss->t_evict_calls,
	       (unsigned long long)skel->bss->t_requested,
	       (unsigned long long)skel->bss->t_returned,
	       (unsigned long long)skel->bss->t_iter_errors);
	fflush(stdout);
}

static int validate_watch_dir(const char *watch_dir, char *full)
{
	if (access(watch_dir, F_OK) == -1) {
		fprintf(stderr, "Directory does not exist: %s\n", watch_dir);
		return 1;
	}
	if (realpath(watch_dir, full) == NULL) {
		perror("realpath");
		return 1;
	}
	if (strlen(full) > 128) {
		fprintf(stderr, "watch_dir path too long\n");
		return 1;
	}
	return 0;
}

int main(int argc, char **argv)
{
	struct cmdline_args args = { .mode = "never", .partial = 8, .lists = 7 };
	struct argp argp = { options, parse_opt, 0, 0 };
	struct cache_ext_l1_torture_bpf *skel = NULL;
	struct bpf_link *link = NULL;
	struct sigaction sa;
	char watch_dir_path[PATH_MAX];
	unsigned int mode;
	time_t start;
	int cgroup_fd = -1;
	int ret = 1;

	libbpf_set_strict_mode(LIBBPF_STRICT_ALL);
	argp_parse(&argp, argc, argv, 0, 0, &args);
	if (!args.watch_dir || !args.cgroup_path) {
		fprintf(stderr, "Missing --watch_dir or --cgroup_path\n");
		return 1;
	}
	if (!strcmp(args.mode, "never"))
		mode = 0;
	else if (!strcmp(args.mode, "partial"))
		mode = 1;
	else if (!strcmp(args.mode, "lists"))
		mode = 2;
	else {
		fprintf(stderr, "Unknown --mode %s\n", args.mode);
		return 1;
	}
	if (args.lists < 1 || args.lists > 8 || args.partial < 1 || args.partial > 32) {
		fprintf(stderr, "--lists must be 1..8 and --partial 1..32\n");
		return 1;
	}

	memset(&sa, 0, sizeof(sa));
	sigemptyset(&sa.sa_mask);
	sa.sa_handler = sig_handler;
	if (sigaction(SIGINT, &sa, NULL) || sigaction(SIGTERM, &sa, NULL)) {
		perror("sigaction");
		return 1;
	}
	if (validate_watch_dir(args.watch_dir, watch_dir_path))
		return 1;
	cgroup_fd = open(args.cgroup_path, O_RDONLY);
	if (cgroup_fd < 0) {
		perror("Failed to open cgroup path");
		return 1;
	}

	skel = cache_ext_l1_torture_bpf__open();
	if (!skel) {
		perror("Failed to open BPF skeleton");
		goto cleanup;
	}
	skel->rodata->torture_mode = mode;
	skel->rodata->partial_limit = args.partial;
	skel->rodata->nr_lists = args.lists;
	watch_dir_path_len_map(skel) = strlen(watch_dir_path);
	strcpy(watch_dir_path_map(skel), watch_dir_path);

	if (cache_ext_l1_torture_bpf__load(skel)) {
		perror("Failed to load BPF skeleton");
		goto cleanup;
	}
	if (initialize_watch_dir_map(watch_dir_path, bpf_map__fd(inode_watchlist_map(skel)), true)) {
		perror("Failed to initialize watch_dir map");
		goto cleanup;
	}

	link = bpf_map__attach_cache_ext_ops(skel->maps.l1t_ops, cgroup_fd);
	if (link == NULL) {
		int err = errno;

		printf("[L1 torture] attach=fail errno=%d\n", err);
		print_stats(skel, "final");
		ret = 3;
		goto cleanup;
	}
	printf("[L1 torture] attach=ok\n");
	fflush(stdout);

	if (cache_ext_l1_torture_bpf__attach(skel)) {
		perror("Failed to attach BPF skeleton");
		goto cleanup;
	}

	start = time(NULL);
	while (!exiting) {
		if (args.seconds && time(NULL) - start >= (time_t)args.seconds)
			break;
		sleep(1);
		if ((time(NULL) - start) % 10 == 0)
			print_stats(skel, "periodic");
	}
	ret = 0;

cleanup:
	if (skel && ret == 0)
		print_stats(skel, "final");
	if (cgroup_fd >= 0)
		close(cgroup_fd);
	bpf_link__destroy(link);
	cache_ext_l1_torture_bpf__destroy(skel);
	return ret;
}
