#include <argp.h>
#include <bpf/bpf.h>
#include <bpf/libbpf.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/epoll.h>

#include <sys/stat.h>

#include "a_communication.h"
#include "a_uapi.h"
#include "logger.h"

#include "a_arc_policy.skel.h"
#include "a_fifo_policy.skel.h"
#include "a_lfu_policy.skel.h"
#include "a_lru_policy.skel.h"
#include "a_s3fifo_policy.skel.h"

#define REGISTRY_MAP_PATH "/sys/fs/bpf/dispatcher_registry"

/**
 * ******************************************传参处理*******************************************
 */
enum policy_type
{
  POLICY_UNKNOWN = 0,
  POLICY_FIFO,
  POLICY_S3FIFO,
  POLICY_LRU,
  POLICY_LFU,
  POLICY_ARC,
};

struct cmdline_args
{
  char* cgroup_path;
  enum policy_type old_policy;
  enum policy_type new_policy;
};

static struct argp_option options[] = {
    {"cgroup_path", 'c', "PATH", 0, "Path to cgroup (must match Dispatcher's cgroup)"},
    {"old", 'o', "NAME", 0, "Old policy to load first (e.g., fifo)"},
    {"new", 'n', "NAME", 0, "New policy to migrate to (e.g., s3fifo)"},
    {0}};

static error_t parse_opt(int key, char* arg, struct argp_state* state)
{
  struct cmdline_args* args = state->input;
  switch (key)
  {
  case 'c':
    args->cgroup_path = arg;
    break;
  case 'o':
    if (strcmp(arg, "fifo") == 0)
      args->old_policy = POLICY_FIFO;
    else if (strcmp(arg, "s3fifo") == 0)
      args->old_policy = POLICY_S3FIFO;
    else if (strcmp(arg, "lfu") == 0)
      args->old_policy = POLICY_LFU;
    else if (strcmp(arg, "lru") == 0)
      args->old_policy = POLICY_LRU;
    else if (strcmp(arg, "arc") == 0)
      args->old_policy = POLICY_ARC;
    break;
  case 'n':
    if (strcmp(arg, "fifo") == 0)
      args->new_policy = POLICY_FIFO;
    else if (strcmp(arg, "s3fifo") == 0)
      args->new_policy = POLICY_S3FIFO;
    else if (strcmp(arg, "lfu") == 0)
      args->new_policy = POLICY_LFU;
    else if (strcmp(arg, "lru") == 0)
      args->new_policy = POLICY_LRU;
    else if (strcmp(arg, "arc") == 0)
      args->new_policy = POLICY_ARC;
    break;
  default:
    return ARGP_ERR_UNKNOWN;
  }
  return 0;
}

static struct argp argp = {options, parse_opt, 0, "Load FIFO policy and attach to a specific Cgroup Dispatcher."};

/********策略选择*********/
#define DEFINE_POLICY_WRAPPERS(lower)                                     \
  static int wrap_##lower##_load(struct policy_driver* driver)            \
  {                                                                       \
    return a_##lower##_policy_bpf__load(driver->skel.lower);              \
  }                                                                       \
  static int wrap_##lower##_attach(struct policy_driver* driver)          \
  {                                                                       \
    return a_##lower##_policy_bpf__attach(driver->skel.lower);            \
  }                                                                       \
  static void wrap_##lower##_destroy(struct policy_driver* driver)        \
  {                                                                       \
    if (driver->skel.lower)                                               \
    {                                                                     \
      a_##lower##_policy_bpf__destroy(driver->skel.lower);                \
      driver->skel.lower = NULL;                                          \
    }                                                                     \
  }                                                                       \
  static u64 wrap_##lower##_get_call_count(struct policy_driver* driver)  \
  {                                                                       \
    return (driver->skel.lower && driver->skel.lower->bss)                \
               ? driver->skel.lower->bss->call_count                      \
               : 0;                                                       \
  }                                                                       \
  static u64 wrap_##lower##_get_evict_count(struct policy_driver* driver) \
  {                                                                       \
    return (driver->skel.lower && driver->skel.lower->bss)                \
               ? driver->skel.lower->bss->evict_count                     \
               : 0;                                                       \
  }

#define INIT_POLICY_CASE(UPPER, lower)                                               \
  case POLICY_##UPPER:                                                               \
    driver->type = POLICY_##UPPER;                                                   \
    driver->skel.lower = a_##lower##_policy_bpf__open();                             \
    if (!driver->skel.lower)                                                         \
      return -1;                                                                     \
    driver->load = wrap_##lower##_load;                                              \
    driver->attach = wrap_##lower##_attach;                                          \
    driver->destroy = wrap_##lower##_destroy;                                        \
    driver->get_call_count = wrap_##lower##_get_call_count;                          \
    driver->get_evict_count = wrap_##lower##_get_evict_count;                        \
    driver->progs.do_targeted_init = driver->skel.lower->progs.do_targeted_init;     \
    driver->progs.folio_added = driver->skel.lower->progs.lower##_folio_added;       \
    driver->progs.folio_accessed = driver->skel.lower->progs.lower##_folio_accessed; \
    driver->progs.evict_folios = driver->skel.lower->progs.lower##_evict_folios;     \
    driver->progs.folios_evicted = driver->skel.lower->progs.lower##_folios_evicted; \
    driver->progs.slot_pop = driver->skel.lower->progs.lower##_pop;                  \
    driver->progs.slot_push = driver->skel.lower->progs.lower##_push;                \
    break;

struct policy_driver
{
  enum policy_type type;
  union
  {
    struct a_arc_policy_bpf* arc;
    struct a_fifo_policy_bpf* fifo;
    struct a_s3fifo_policy_bpf* s3fifo;
    struct a_lfu_policy_bpf* lfu;
    struct a_lru_policy_bpf* lru;
  } skel;

  int (*load)(struct policy_driver* driver);
  int (*attach)(struct policy_driver* driver);
  void (*destroy)(struct policy_driver* driver);

  u64 (*get_call_count)(struct policy_driver* driver);
  u64 (*get_evict_count)(struct policy_driver* driver);

  struct
  {
    struct bpf_program* do_targeted_init;
    struct bpf_program* trigger_push;
    struct bpf_program* trigger_pull;
    struct bpf_program* folio_added;
    struct bpf_program* folio_accessed;
    struct bpf_program* evict_folios;
    struct bpf_program* folios_evicted;
    struct bpf_program* migrate_push_out;
    struct bpf_program* slot_pop;
    struct bpf_program* slot_push;
  } progs;
};

DEFINE_POLICY_WRAPPERS(fifo)
DEFINE_POLICY_WRAPPERS(s3fifo)
DEFINE_POLICY_WRAPPERS(lfu)
DEFINE_POLICY_WRAPPERS(lru)
DEFINE_POLICY_WRAPPERS(arc)

int select_skel(struct policy_driver* driver, enum policy_type type)
{
  switch (type)
  {
    INIT_POLICY_CASE(FIFO, fifo);
    INIT_POLICY_CASE(S3FIFO, s3fifo);
    INIT_POLICY_CASE(LFU, lfu);
    INIT_POLICY_CASE(LRU, lru);
    INIT_POLICY_CASE(ARC, arc);
  default:
    fprintf(stderr, "Invalid or unknown policy selected.\n");
    return -1;
  }
  if (driver->progs.do_targeted_init)
    bpf_program__set_autoattach(driver->progs.do_targeted_init, false);
  if (driver->progs.trigger_push)
    bpf_program__set_autoattach(driver->progs.trigger_push, false);
  if (driver->progs.trigger_pull)
    bpf_program__set_autoattach(driver->progs.trigger_pull, false);
  return 0;
}

/**
 * ******************************************通知dispatcher*******************************************
 */

struct loader_server
{
  struct ipc_server_ctx ipc;
  __u64 cgroup_id;
  char socket_path[PATH_MAX];
};

#define MAX_EPOLL_EVENTS 10

static int wait_dispatcher(struct loader_server* server,
                           int dispatcher_pull_prog_fd)
{
  struct epoll_event events[MAX_EPOLL_EVENTS];
  int is_complete = 0;
  int ret = 0;
  printf("[Loader] Waiting for dispatcher events via epoll...\n");

  while (!is_complete)
  {
    int nfds = epoll_wait(server->ipc.epoll_fd, events, MAX_EPOLL_EVENTS, -1);
    if (nfds < 0)
    {
      if (errno == EINTR)
        continue;
      perror("epoll_wait failed");
      ret = -1;
      break;
    }

    for (int i = 0; i < nfds; i++)
    {
      if (events[i].data.fd == server->ipc.listen_fd)
      {
        int conn_fd = accept(server->ipc.listen_fd, NULL, NULL);
        if (conn_fd < 0)
        {
          if (errno == EAGAIN || errno == EWOULDBLOCK)
            continue;
          perror("Failed to accept dispatcher connection");
          continue;
        }

        struct ipc_msg msg;
        ssize_t n = recv(conn_fd, &msg, sizeof(msg), MSG_WAITALL);
        close(conn_fd);

        if (n != sizeof(msg))
          continue;

        if (msg.cmd == CMD_MIGRATION_COMPLETE)
        {
          printf("[Loader] Received MIGRATION_COMPLETE from dispatcher.\n");
          is_complete = 1;
        }
        else
          fprintf(stderr, "Unexpected dispatcher control message: %d\n", msg.cmd);
      }
    }
  }
  return ret;
}

// *********************************************************************************************

struct dispatcher_prog_ids
{
  __u32 folio_added_id;
  __u32 folio_accessed_id;
  __u32 evict_folios_id;
  __u32 folios_evicted_id;
  __u32 trigger_pull_id;
};
struct dispatcher_prog_fds
{
  int fd_added;
  int fd_accessed;
  int fd_evict;
  int fd_evicted;
  int fd_trigger_pull;
};

int get_dispatcher_fd_from_registry(__u64 target_cgroup_id, const char* cgroup_path,
                                    struct dispatcher_prog_fds* fds)
{
  // B. 打开注册表 Map
  int map_fd = bpf_obj_get(REGISTRY_MAP_PATH);
  if (map_fd < 0)
  {
    fprintf(stderr, "Error: Registry map not found at %s.\n", REGISTRY_MAP_PATH);
    fprintf(stderr, "Hint: Is the 'a_dispatcher' running?\n");
    return -1;
  }

  // C. 查表：Cgroup ID -> Dispatcher Prog ID
  struct dispatcher_prog_ids ids = {0};
  int ret = bpf_map_lookup_elem(map_fd, &target_cgroup_id, &ids);
  close(map_fd);

  if (ret < 0)
  {
    fprintf(stderr, "Error: No dispatcher registered for Cgroup %s (ID: %llu).\n",
            cgroup_path, target_cgroup_id);
    fprintf(stderr, "Hint: Please check if 'a_dispatcher' is attached to this specific cgroup.\n");
    return -1;
  }

  // D. 把 Prog ID 转换成 Kernel File Descriptor
  fds->fd_added = bpf_prog_get_fd_by_id(ids.folio_added_id);
  fds->fd_accessed = bpf_prog_get_fd_by_id(ids.folio_accessed_id);
  fds->fd_evict = bpf_prog_get_fd_by_id(ids.evict_folios_id);
  fds->fd_evicted = bpf_prog_get_fd_by_id(ids.folios_evicted_id);
  fds->fd_trigger_pull = bpf_prog_get_fd_by_id(ids.trigger_pull_id);

  printf("Service Discovery: folio_added (FD:%d), evict_folios (FD:%d), dispatcher trigger_pull (FD:%d)\n",
         fds->fd_added, fds->fd_evict, fds->fd_trigger_pull);

  if (fds->fd_trigger_pull < 0)
  {
    fprintf(stderr, "Error: Failed to get dispatcher trigger_pull fd from registry.\n");
    return -1;
  }

  return 0;
}

// 提取出的通用挂载函数
static int attach_prog_to_slot(
    struct bpf_program* prog, int host_fd, const char* func_name, int slot_id)
{
  char slot_func_name[64];
  snprintf(slot_func_name, sizeof(slot_func_name), "slot_%s%d", func_name, slot_id);

  bpf_program__set_type(prog, BPF_PROG_TYPE_EXT);

  if (bpf_program__set_attach_target(prog, host_fd, slot_func_name))
  {
    fprintf(stderr, "Failed to set attach target for %s\n", slot_func_name);
    return -1;
  }
  return 0;
}

// Attach freplace program directly to target function (without slot suffix)
static int attach_prog_to_freplace_target(
    struct bpf_program* prog, int host_fd, const char* target_func_name)
{
  if (!prog || !target_func_name || host_fd < 0)
    return 0; // Skip if not available

  bpf_program__set_type(prog, BPF_PROG_TYPE_EXT);

  if (bpf_program__set_attach_target(prog, host_fd, target_func_name))
  {
    fprintf(stderr, "Failed to set attach target for freplace %s\n", target_func_name);
    return -1;
  }
  return 0;
}

static int prepare_slot_hooks(
    struct policy_driver* policy, struct dispatcher_prog_fds* fds, int slot_id)
{
  if (attach_prog_to_slot(policy->progs.folio_added, fds->fd_added,
                          "folio_added", slot_id) < 0)
    return -1;
  if (attach_prog_to_slot(policy->progs.folio_accessed, fds->fd_accessed,
                          "folio_accessed", slot_id) < 0)
    return -1;
  if (attach_prog_to_slot(policy->progs.evict_folios, fds->fd_evict,
                          "evict_folios", slot_id) < 0)
    return -1;
  if (attach_prog_to_slot(policy->progs.folios_evicted, fds->fd_evicted,
                          "folios_evicted", slot_id) < 0)
    return -1;

  if (slot_id == 1)
  {
    if (policy->progs.slot_pop && fds->fd_trigger_pull > 0)
    {
      if (attach_prog_to_freplace_target(
              policy->progs.slot_pop, fds->fd_trigger_pull, "slot_pop") < 0)
        fprintf(stderr, "Warning: Failed to attach old policy slot_pop\n");
    }
    if (policy->progs.slot_push)
      bpf_program__set_autoload(policy->progs.slot_push, false);
  }
  else if (slot_id == 2)
  {
    if (policy->progs.slot_push && fds->fd_trigger_pull > 0)
    {
      if (attach_prog_to_freplace_target(
              policy->progs.slot_push, fds->fd_trigger_pull, "slot_push") < 0)
        fprintf(stderr, "Warning: Failed to attach new policy slot_push\n");
    }
    if (policy->progs.slot_pop)
      bpf_program__set_autoload(policy->progs.slot_pop, false);
  }

  return 0;
}

static int trigger_syscall_prog_fd(int prog_fd)
{
  if (prog_fd < 0)
  {
    fprintf(stderr, "Invalid trigger_pull prog fd\n");
    return -1;
  }
  DECLARE_LIBBPF_OPTS(bpf_test_run_opts, opts,
                      .ctx_in = NULL,
                      .ctx_size_in = 0, );
  int err = bpf_prog_test_run_opts(prog_fd, &opts);
  if (err < 0)
  {
    fprintf(stderr, "Failed to run syscall prog: %s\n", strerror(errno));
    return -1;
  }
  return opts.retval;
}

static void wait_for_natural_migration(struct policy_driver* new_policy,
                                       int timeout_ms)
{
  int elapsed_ms = 0;
  int poll_ms = 100;
  u64 prev_count = 0;
  int growing_rounds = 0;

  printf("[Loader] Waiting for dual-rail natural migration...\n");
  while (elapsed_ms < timeout_ms)
  {
    usleep(poll_ms * 1000);
    elapsed_ms += poll_ms;

    if (!new_policy->get_call_count)
      continue;

    u64 cur = new_policy->get_call_count(new_policy);
    if (cur > prev_count)
    {
      growing_rounds++;
      prev_count = cur;
    }
    if (growing_rounds >= 3)
    {
      printf("[Loader] New policy receiving traffic (call_count=%lu), "
             "natural migration active.\n",
             cur);
      return;
    }
  }
  printf("[Loader] Warmup timeout (%dms), proceeding to drain.\n", timeout_ms);
}

static int drain_old_policy(int dispatcher_pull_prog_fd)
{
  int total_pulled = 0;
  int idle_rounds = 0;
  int backoff_us = 1000;

  printf("[Loader] Draining remaining pages from old policy...\n");
  while (1)
  {
    int count = trigger_syscall_prog_fd(dispatcher_pull_prog_fd);
    if (count < 0)
    {
      fprintf(stderr, "[Loader] Migration failed during pull.\n");
      return -1;
    }
    if (count == 0)
    {
      if (++idle_rounds >= 3)
      {
        printf("[Loader] Old policy drained completely!\n");
        break;
      }
      usleep(backoff_us);
      backoff_us = (backoff_us < 50000) ? backoff_us * 2 : 50000;
      continue;
    }
    total_pulled += count;
    idle_rounds = 0;
    backoff_us = 1000;
    printf("[Loader] Pulled %d folios (Total: %d)...\n", count, total_pulled);
  }
  printf("[Loader] Active migration finished. Total moved: %d\n", total_pulled);
  return 0;
}

int main(int argc, char** argv)
{
  struct cmdline_args args = {0};
  int ret = 1;

  if (argp_parse(&argp, argc, argv, 0, 0, &args))
    return 1;
  if (!args.cgroup_path)
  {
    fprintf(stderr, "Error: --cgroup_path is required.\n");
    return 1;
  }

  // 获取 Cgroup ID (Inode)
  struct stat st;
  if (stat(args.cgroup_path, &st) < 0)
  {
    fprintf(stderr, "Error: Failed to verify cgroup path %s: %s\n",
            args.cgroup_path, strerror(errno));
    return -1;
  }

  // 查找内核中 Dispatcher 的主入口名称
  __u64 target_cgroup_id = st.st_ino;
  struct loader_server loader_server = {.cgroup_id = target_cgroup_id};

  char socket_path[PATH_MAX];
  snprintf(socket_path, sizeof(socket_path),
           LOADER_CONTROL_SOCKET_PATH, target_cgroup_id);

  if (build_ipc_server(&loader_server.ipc, socket_path) < 0)
  {
    fprintf(stderr, "Failed to build loader control server.\n");
    goto cleanup;
  }

  struct dispatcher_prog_fds fds = {-1, -1, -1, -1, -1};
  if (get_dispatcher_fd_from_registry(
          target_cgroup_id, args.cgroup_path, &fds) < 0)
    goto cleanup;
  if (fds.fd_trigger_pull < 0)
    fprintf(stderr, "Invalid trigger_pull prog fd\n");

  // *********************** Old Policy ***********************
  struct policy_driver old_policy;
  memset(&old_policy, 0, sizeof(old_policy));
  if (select_skel(&old_policy, args.old_policy) < 0)
  {
    fprintf(stderr, "Error: Failed to initialize selected policy skeleton.\n");
    goto cleanup;
  }

  if (prepare_slot_hooks(&old_policy, &fds, 1) < 0)
    goto cleanup;

  if (old_policy.load(&old_policy) || old_policy.attach(&old_policy))
  {
    fprintf(stderr, "Failed to load/attach Old Policy.\n");
    goto cleanup;
  }

  // ============== 新增逻辑：单策略模式判断 ==============
  if (args.new_policy == POLICY_UNKNOWN)
  {
    printf("[Loader] Single policy mode active. Dispatcher and FIFO are running.\n");
    printf("[Loader] Waiting infinitely. Press Ctrl+C to stop...\n");
    while (1)
    {
      sleep(10);
      u64 cc = old_policy.get_call_count ? old_policy.get_call_count(&old_policy) : 0;
      u64 ec = old_policy.get_evict_count ? old_policy.get_evict_count(&old_policy) : 0;
      printf("[Loader] call_count=%lu evict_count=%lu\n", cc, ec);
      fflush(stdout);
    }
    goto cleanup;
  }
  // ====================================================

  printf("Old Policy running. Inject traffic now, then press [ENTER] to migrate...\n");
  {
    u64 cc = old_policy.get_call_count ? old_policy.get_call_count(&old_policy) : 0;
    u64 ec = old_policy.get_evict_count ? old_policy.get_evict_count(&old_policy) : 0;
    printf("[Loader] Before migration: call_count=%lu evict_count=%lu\n", cc, ec);
    fflush(stdout);
  }
  getchar();
  {
    u64 cc = old_policy.get_call_count ? old_policy.get_call_count(&old_policy) : 0;
    u64 ec = old_policy.get_evict_count ? old_policy.get_evict_count(&old_policy) : 0;
    printf("[Loader] At migration trigger: call_count=%lu evict_count=%lu\n", cc, ec);
    fflush(stdout);
  }

  // *********************** New Policy ***********************
  struct policy_driver new_policy;
  memset(&new_policy, 0, sizeof(new_policy));
  if (select_skel(&new_policy, args.new_policy) < 0)
  {
    fprintf(stderr, "Error: Failed to initialize selected policy skeleton.\n");
    goto cleanup;
  }

  if (prepare_slot_hooks(&new_policy, &fds, 2) < 0)
    goto cleanup;

  if (new_policy.load(&new_policy) || new_policy.attach(&new_policy))
  {
    fprintf(stderr, "Failed to load/attach New Policy.\n");
    goto cleanup;
  }

  // 通知 Dispatcher 新策略加载完毕，开始迁移
  struct ipc_msg begin_msg = {.cmd = CMD_MIGRATION_BEGIN, .p = 0};
  if (send_ipc_message(DISPATCHER_CONTROL_SOCKET_PATH, target_cgroup_id, &begin_msg) < 0)
  {
    fprintf(stderr, "Failed to notify dispatcher of migration begin.\n");
    goto cleanup;
  }

  // 探测自然迁移是否真的开始了 —— 每 100ms 读一次新策略 BPF 程序 BSS 段里的 call_count 计数器，增长说明新策略挂上了
  wait_for_natural_migration(&new_policy, 5000);

  // 触发 Dispatcher 的 trigger_pull 程序，主动把旧策略的页迁移到新策略
  if (drain_old_policy(fds.fd_trigger_pull) < 0)
  {
    fprintf(stderr, "Failed while draining old policy.\n");
    goto cleanup;
  }

  // *********************** Finalize & Offload Old Policy ***********************
  printf("\n[Loader] Migration fully completed.\n");

  struct ipc_msg finalize_msg = {.cmd = CMD_MIGRATION_FINALIZE, .p = 0};
  if (send_ipc_message(DISPATCHER_CONTROL_SOCKET_PATH, target_cgroup_id, &finalize_msg) == 0)
    printf("[Loader] Dispatcher finalized: single-slot fast path restored.\n");
  else
    fprintf(stderr, "[Loader] Warning: failed to send finalize to dispatcher.\n");

  if (old_policy.destroy)
  {
    old_policy.destroy(&old_policy);
    memset(&old_policy, 0, sizeof(old_policy));
  }
  printf("[Loader] Old policy successfully detached and destroyed.\n\n");

  // **********************************************

  printf("Both policies are now attached to Dispatcher. Press [ENTER] to exit...\n");
  getchar();

  fflush(stdout);

  // while (1)
  // {
  //   sleep(3);
  //   if (new_policy.get_call_count)
  //     printf("Current call_count: %llu\n", new_policy.get_call_count(&new_policy));
  // }
  ret = 0;

cleanup:
  destroy_ipc_server(&loader_server.ipc);
  if (fds.fd_added >= 0)
    close(fds.fd_added);
  if (fds.fd_accessed >= 0)
    close(fds.fd_accessed);
  if (fds.fd_evict >= 0)
    close(fds.fd_evict);
  if (fds.fd_evicted >= 0)
    close(fds.fd_evicted);
  if (fds.fd_trigger_pull >= 0)
    close(fds.fd_trigger_pull);
  if (old_policy.destroy)
    old_policy.destroy(&old_policy);
  if (new_policy.destroy)
    new_policy.destroy(&new_policy);
  return ret;
}
