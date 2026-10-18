/* Count read/write misses using libCacheSim itself, not a new policy model.
 * Input is run_cachesim.py's ordered 4KiB pages.csv. No warmup or prefetch.
 * Compare the aggregate miss ratio with the unmodified cachesim CLI before
 * treating this breakdown as equivalent (installed library versions can differ).
 */
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <libCacheSim/cache.h>
#include <libCacheSim/evictionAlgo.h>
#include <libCacheSim/reader.h>

int main(int argc, char **argv) {
  if (argc != 5) {
    fprintf(stderr, "usage: %s pages.csv lru|s3fifo capacity_bytes output.csv\n", argv[0]);
    return 2;
  }
  char *end;
  uint64_t capacity = strtoull(argv[3], &end, 10);
  if (*end || capacity < 4096 || capacity % 4096) return 2;
  common_cache_params_t cp = default_common_cache_params();
  cp.cache_size = capacity;
  cp.consider_obj_metadata = false;
  cache_t *cache = NULL;
  if (!strcmp(argv[2], "lru")) cache = LRU_init(cp, NULL);
  else if (!strcmp(argv[2], "s3fifo")) cache = S3FIFO_init(cp, NULL);
  else return 2;
  if (!cache) return 1;
  reader_init_param_t rp = default_reader_init_params();
  rp.time_field = 1;
  rp.obj_id_field = 2;
  rp.obj_size_field = 3;
  rp.op_field = 4;
  rp.obj_id_is_num = true;
  rp.obj_id_is_num_set = true;
  rp.has_header = false;
  rp.has_header_set = true;
  rp.ignore_obj_size = false;
  rp.delimiter = ',';
  reader_t *reader = setup_reader(argv[1], CSV_TRACE, &rp);
  if (!reader) return 1;
  request_t *req = new_request();
  uint64_t count[2] = {0}, misses[2] = {0};
  read_one_req(reader, req);
  int64_t start = req->clock_time;
  while (req->valid) {
    if (req->obj_size != 4096 || (req->op != OP_READ && req->op != OP_WRITE)) {
      fprintf(stderr, "unexpected size/op: %" PRId64 "/%d\n", req->obj_size, req->op);
      return 1;
    }
    req->clock_time -= start;
    int write = req->op == OP_WRITE;
    count[write]++;
    /* Exactly one get per reference; no additional find/update call. */
    if (!cache->get(cache, req)) misses[write]++;
    read_one_req(reader, req);
  }
  FILE *out = fopen(argv[4], "wx");
  if (!out) { perror(argv[4]); return 1; }
  fprintf(out, "policy,cache_bytes,operation,accesses,misses,miss_ratio\n");
  for (int i = 0; i < 3; i++) {
    uint64_t n = i == 2 ? count[0] + count[1] : count[i];
    uint64_t m = i == 2 ? misses[0] + misses[1] : misses[i];
    fprintf(out, "%s,%" PRIu64 ",%s,%" PRIu64 ",%" PRIu64 ",%.12f\n",
            argv[2], capacity, i == 0 ? "read" : i == 1 ? "write" : "total",
            n, m, n ? (double)m / n : 0);
  }
  if (fclose(out)) return 1;
  cache->cache_free(cache);
  close_reader(reader);
  free_request(req);
  return 0;
}
