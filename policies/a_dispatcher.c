#define _POSIX_C_SOURCE 200809L
#define _GNU_SOURCE

#include <argp.h>
#include <bpf/bpf.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/stat.h>

#include "a_communication.h"
#include "a_uapi.h"

#include "a_dispatcher.skel.h"
#include "dir_watcher.h"

#define REGISTRY_MAP_PATH "/sys/fs/bpf/dispatcher_registry"

#define MAX_EVENTS 10

char* USAGE = "Usage: ./a_dispatcher --watch_dir <dir> --cgroup_path <path>\n";
struct cmdline_args
{
  char* watch_dir;
  char* cgroup_path;
};

static struct argp_option options[] = {
    {"watch_dir", 'w', "DIR", 0, "Directory to watch"},
    {"cgroup_path", 'c', "PATH", 0,
     "Path to cgroup (e.g., /sys/fs/cgroup/cache_ext_test)"},
    {0},
};

static volatile sig_atomic_t exiting;

static void sig_handler(int signo)
{
  exiting = 1;
}

static error_t parse_opt(int key, char* arg, struct argp_state* state)
{
  struct cmdline_args* args = state->input;
  switch (key)
  {
  case 'w':
    args->watch_dir = arg;
    break;
  case 'c':
    args->cgroup_path = arg;
    break;
  default:
    return ARGP_ERR_UNKNOWN;
  }
  return 0;
}

static int parse_args(int argc, char** argv, struct cmdline_args* args)
{
  struct argp argp = {options, parse_opt, 0, 0};
  argp_parse(&argp, argc, argv, 0, 0, args);

  if (args->watch_dir == NULL)
  {
    fprintf(stderr, "Missing required argument: watch_dir\n");
    return 1;
  }

  if (args->cgroup_path == NULL)
  {
    fprintf(stderr, "Missing required argument: cgroup_path\n");
    return 1;
  }

  return 0;
}

/*
 * Validate watch_dir
 *
 * watch_dir_full_path must be able to hold PATH_MAX bytes.
 */
static int validate_watch_dir(const char* watch_dir, char* watch_dir_full_path)
{
  // Does watch_dir exist?
  if (access(watch_dir, F_OK) == -1)
  {
    fprintf(stderr, "Directory does not exist: %s\n", watch_dir);
    return 1;
  }

  // Get full path of watch_dir
  if (realpath(watch_dir, watch_dir_full_path) == NULL)
  {
    perror("realpath");
    return 1;
  }

  // BPF policy restriction
  if (strlen(watch_dir_full_path) > 128)
  {
    fprintf(stderr, "watch_dir path too long\n");
    return 1;
  }

  return 0;
}

static u64 get_cgroup_id(int cgroup_fd)
{
  struct stat st;
  if (fstat(cgroup_fd, &st) < 0)
    return 0;

  return (u64)st.st_ino;
}

struct dispatcher_prog_ids
{
  __u32 folio_added_id;
  __u32 folio_accessed_id;
  __u32 evict_folios_id;
  __u32 folios_evicted_id;
  __u32 trigger_pull_id;
};

struct dispatcher_ring_ctx
{
  __u64 cgroup_id;
  bool notified;
  __u32 last_progress_p;
};

/**
 * ******************************************registry*******************************************
 */
int get_or_create_registry_map()
{
  // 1. 尝试直接打开
  int fd = bpf_obj_get(REGISTRY_MAP_PATH);
  if (fd >= 0)
    return fd;

  // 2. 如果不存在 (ENOENT)，则创建
  if (errno == ENOENT)
  {
    // 创建一个 Hash Map: Key=Cgroup_ID(u64), Value=Prog_ID(u32)
    struct bpf_map_create_opts opts = {.sz = sizeof(opts)};
    fd = bpf_map_create(BPF_MAP_TYPE_HASH, "dispatcher_reg",
                        sizeof(__u64), sizeof(struct dispatcher_prog_ids), 1024, &opts);
    if (fd < 0)
    {
      perror("Failed to create registry map");
      return -1;
    }
    // pin到了文件系统，全局可见
    if (bpf_obj_pin(fd, REGISTRY_MAP_PATH) < 0)
    {
      perror("Failed to pin registry map");
      close(fd);
      return -1;
    }
    printf("Created and pinned registry map at %s\n", REGISTRY_MAP_PATH);
    return fd;
  }
  perror("Failed to open registry map");
  return -1;
}

static __u32 get_prog_id(struct bpf_program* prog)
{
  struct bpf_prog_info info = {0};
  __u32 len = sizeof(info);
  if (bpf_obj_get_info_by_fd(bpf_program__fd(prog), &info, &len) == 0)
    return info.id;
  return 0;
}

void register_dispatcher(int cgroup_fd, struct a_dispatcher_bpf* skel)
{
  __u64 cgroup_id = get_cgroup_id(cgroup_fd);
  if (cgroup_id == 0)
  {
    perror("Failed to stat cgroup fd");
    return;
  }

  struct dispatcher_prog_ids ids = {
      .folio_added_id = get_prog_id(skel->progs._folio_added),
      .folio_accessed_id = get_prog_id(skel->progs._folio_accessed),
      .evict_folios_id = get_prog_id(skel->progs._evict_folios),
      .folios_evicted_id = get_prog_id(skel->progs._folios_evicted),
      .trigger_pull_id = get_prog_id(skel->progs.trigger_pull),
  };

  int map_fd = get_or_create_registry_map();
  if (map_fd < 0)
    return;

  if (bpf_map_update_elem(map_fd, &cgroup_id, &ids, BPF_ANY) < 0)
  {
    perror("Failed to register dispatcher");
  }
  else
  {
    printf("[Registry] Mapped Cgroup ID %llu -> folio_added:%u, evict_folios:%u, trigger_pull:%u\n",
           cgroup_id, ids.folio_added_id, ids.evict_folios_id, ids.trigger_pull_id);
  }
  close(map_fd);
}

void unregister_dispatcher(int cgroup_fd)
{
  __u64 cgroup_id = get_cgroup_id(cgroup_fd);
  if (cgroup_id == 0)
    return;

  int map_fd = bpf_obj_get(REGISTRY_MAP_PATH);
  if (map_fd >= 0)
  {
    if (bpf_map_delete_elem(map_fd, &cgroup_id) == 0)
    {
      printf("[Registry] Unmapped Cgroup ID %llu\n", cgroup_id);
    }
    close(map_fd);
  }
}

/**
 * ******************************************recieve / send command*******************************************
 */

struct dispatcher_server
{
  struct ipc_server_ctx ipc;
  int ring_epoll_fd;
  struct dispatcher_ring_ctx ring_ctx;
  struct ring_buffer* complete_rb;
};

void handle_loader_command(struct a_dispatcher_bpf* skel, struct ipc_msg* msg)
{
  // 收到开始迁移通知
  if (msg->cmd == CMD_MIGRATION_BEGIN)
  {
    __atomic_store_n(&skel->bss->enable_secondary_slot, 1, __ATOMIC_RELEASE);
    printf("[Dispatcher] Received MIGRATION_BEGIN. Dual-rail enabled.\n");
  }
  else if (msg->cmd == CMD_MIGRATION_COMPLETE)
  {
    printf("[Dispatcher] Received MIGRATION_COMPLETE. Migration finished.\n");
  }
  else if (msg->cmd == CMD_MIGRATION_FINALIZE)
  {
    __atomic_store_n(&skel->bss->active_slot_id, 2, __ATOMIC_RELEASE);
    __atomic_store_n(&skel->bss->enable_secondary_slot, 0, __ATOMIC_RELEASE);
    printf("[Dispatcher] Finalized: slot2 is now primary, dual-rail disabled.\n");
  }
}

static int handle_loader(int listen_fd, struct a_dispatcher_bpf* skel)
{
  while (1)
  {
    int conn_fd = accept(listen_fd, NULL, NULL);
    if (conn_fd < 0)
    {
      if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)
        return 0;
      perror("accept");
      return -1;
    }

    struct ipc_msg msg;
    // 使用 MSG_WAITALL 确保读取完整结构体，防止流式 socket 半包
    ssize_t n = recv(conn_fd, &msg, sizeof(msg), MSG_WAITALL);
    if (n == sizeof(msg))
    {
      handle_loader_command(skel, &msg);
    }
    close(conn_fd);
  }
}

static int handle_bpf_dispatcher_command(void* ctx, void* data, size_t data_sz)
{
  struct dispatcher_ring_ctx* ring_ctx = ctx;
  if (!ring_ctx || data_sz < sizeof(struct migration_status_event))
    return 0;

  struct migration_status_event* event = data;
  if (event->phase == PHASE_END && !ring_ctx->notified)
  {
    ring_ctx->notified = true;
    struct ipc_msg complete_msg = {.cmd = CMD_MIGRATION_COMPLETE, .p = 0};
    if (send_ipc_message(LOADER_CONTROL_SOCKET_PATH, ring_ctx->cgroup_id, &complete_msg) == 0)
      printf("[Dispatcher] Forwarded COMPLETE event to loader.\n");
  }
  return 0;
}

static int handle_bpf_dispatcher(struct ring_buffer* complete_rb)
{
  int ret = ring_buffer__consume(complete_rb);
  if (ret < 0 && ret != -EINTR)
  {
    fprintf(stderr, "ring_buffer__poll failed: %d\n", ret);
    return -1;
  }
  return 0;
}

static int build_server(int cgroup_fd, struct a_dispatcher_bpf* skel,
                        struct dispatcher_server* server)
{
  memset(server, 0, sizeof(*server));
  server->ring_epoll_fd = -1;

  // 从 BPF skeleton中获取 ring buffer map (skel->obj 代表整个已解析的 BPF 对象文件)
  struct bpf_map* complete_events_map =
      bpf_object__find_map_by_name(skel->obj, "migration_complete_events");
  if (!complete_events_map)
  {
    fprintf(stderr, "Failed to find migration_complete_events map\n");
    goto cleanup;
  }

  __u64 cgroup_id = get_cgroup_id(cgroup_fd);
  server->ring_ctx.cgroup_id = cgroup_id;
  server->ring_ctx.notified = false;
  server->ring_ctx.last_progress_p = 0;

  /*
  ring buffer
  mmap：通过 map fd 把内核里那块环形内存（以及消费者位置页）映射进 dispatcher.c 进程地址空间 —— 之后读消息是零拷贝的；
  注册 epoll 通知：内部会 epoll_create 并向内核注册这个 map 的可读事件，所以后面 ring_buffer__epoll_fd() 能拿到一个 fd 挂进主循环；
  保存回调和 ctx，组装出一个 struct ring_buffer（用户态管理结构），赋给 server->complete_rb。
  */
  server->complete_rb = ring_buffer__new(
      bpf_map__fd(complete_events_map), // dispatcher.bpf.c 中的 ring buffer map 的 fd
      handle_bpf_dispatcher_command,    // 回调函数: 根据 ring buffer 中的事件数据，做相应处理
      &server->ring_ctx,                // 上下文数据传递给回调函数
      NULL);
  if (!server->complete_rb)
  {
    fprintf(stderr, "Failed to create ring buffer for COMPLETE events\n");
    goto cleanup;
  }
  server->ring_epoll_fd = ring_buffer__epoll_fd(server->complete_rb);
  if (server->ring_epoll_fd < 0)
  {
    fprintf(stderr, "Failed to get ring buffer epoll fd\n");
    goto cleanup;
  }

  // socket
  char socket_path[PATH_MAX];
  snprintf(socket_path, sizeof(socket_path),
           DISPATCHER_CONTROL_SOCKET_PATH, cgroup_id);
  if (build_ipc_server(&server->ipc, socket_path) < 0)
    goto cleanup;
  if (add_epoll_fd(server->ipc.epoll_fd, server->ring_epoll_fd) < 0)
    goto cleanup;

  return 0;

cleanup:
  if (server->complete_rb)
  {
    ring_buffer__free(server->complete_rb);
    server->complete_rb = NULL;
  }
  destroy_ipc_server(&server->ipc);
  return -1;
}

static void destroy_dispatcher_command_server(struct dispatcher_server* server)
{
  if (server->complete_rb)
    ring_buffer__free(server->complete_rb);
  destroy_ipc_server(&server->ipc);
}

static int dispatcher_command_server_step(struct dispatcher_server* server,
                                          struct a_dispatcher_bpf* skel)
{
  struct epoll_event events[MAX_EVENTS];
  int n = epoll_wait(server->ipc.epoll_fd, events, MAX_EVENTS, 10000);
  if (n < 0)
  {
    if (errno == EINTR)
      return 0;

    perror("epoll_wait failed");
    return -1;
  }

  for (int i = 0; i < n; i++)
  {
    int ready_fd = events[i].data.fd;
    // 有新连接到达时触发
    if (ready_fd == server->ipc.listen_fd)
    {
      if (handle_loader(server->ipc.listen_fd, skel) < 0)
        return -1;
    }
    else if (ready_fd == server->ring_epoll_fd)
    {
      if (handle_bpf_dispatcher(server->complete_rb) < 0)
        return -1;
    }
  }
  return 0;
}

int run_command_server(int cgroup_fd, struct a_dispatcher_bpf* skel)
{
  struct dispatcher_server server = {0};

  if (build_server(cgroup_fd, skel, &server) < 0)
    return -1;

  printf("Dispatcher is running and listening for commands...\n");

  while (!exiting)
  {
    if (dispatcher_command_server_step(&server, skel) < 0)
      continue;
    printf("[Dispatcher] folio_added=%lu evict=%lu slot=%u dual=%d stub1=%lu\n",
           skel->bss->dispatcher_folio_added_count,
           skel->bss->dispatcher_evict_count,
           skel->bss->active_slot_id,
           skel->bss->enable_secondary_slot,
           skel->bss->stub_folio_added1_count);
    fflush(stdout);
  }

  destroy_dispatcher_command_server(&server);
  return 0;
}

int main(int argc, char** argv)
{
  struct cmdline_args args = {0};
  struct a_dispatcher_bpf* skel = NULL;
  struct bpf_link* link = NULL;
  struct sigaction sa;
  char watch_dir_path[PATH_MAX];
  int cgroup_fd = -1;
  int ret = 1;

  libbpf_set_strict_mode(LIBBPF_STRICT_ALL);

  if (parse_args(argc, argv, &args))
    return 1;

  memset(&sa, 0, sizeof(sa));
  sigemptyset(&sa.sa_mask);
  sa.sa_handler = sig_handler;

  // Install signal handler
  if (sigaction(SIGINT, &sa, NULL))
  {
    perror("Failed to set up signal handling");
    return 1;
  }

  if (validate_watch_dir(args.watch_dir, watch_dir_path))
    return 1;

  cgroup_fd = open(args.cgroup_path, O_RDONLY);
  if (cgroup_fd < 0)
  {
    perror("Failed to open cgroup path");
    return 1;
  }

  skel = a_dispatcher_bpf__open();
  if (!skel)
  {
    perror("Failed to open BPF skeleton");
    goto cleanup;
  }

  watch_dir_path_len_map(skel) = strlen(watch_dir_path);
  strcpy(watch_dir_path_map(skel), watch_dir_path);

  if (a_dispatcher_bpf__load(skel))
  {
    perror("Failed to load BPF skeleton");
    goto cleanup;
  }

  if (initialize_watch_dir_map(watch_dir_path,
                               bpf_map__fd(inode_watchlist_map(skel)), true))
  {
    perror("Failed to initialize watch_dir map");
    goto cleanup;
  }

  link = bpf_map__attach_cache_ext_ops(skel->maps.dispatcher_ops, cgroup_fd);
  if (link == NULL)
  {
    perror("Failed to attach cache_ext_ops to cgroup");
    goto cleanup;
  }

  // This is necessary for the dir_watcher functionality
  if (a_dispatcher_bpf__attach(skel))
  {
    perror("Failed to attach BPF skeleton");
    goto cleanup;
  }

  register_dispatcher(cgroup_fd, skel);
  // Wait for keyboard input
  run_command_server(cgroup_fd, skel);
  ret = 0;

cleanup:
  if (cgroup_fd >= 0)
  {
    unregister_dispatcher(cgroup_fd);
    close(cgroup_fd);
  }
  bpf_link__destroy(link);
  a_dispatcher_bpf__destroy(skel);
  return ret;
}
