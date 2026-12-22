// Native CEXTIN01 decoder and buffered I/O loop. No Python per-request calls.
// ABI is mirrored in native_replay.py. Counters describe completed I/O only.
#include <algorithm>
#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <limits>
#include <memory>
#include <mutex>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>
#include <unistd.h>

using Clock = std::chrono::steady_clock;
using u64 = uint64_t;
static double seconds(Clock::time_point a, Clock::time_point b) {
    return std::chrono::duration<double>(b - a).count();
}
static void fail(const std::string& what) { throw std::runtime_error(what); }
static void io_error(const char* what) { fail(std::string(what) + ": " + std::strerror(errno)); }

struct ReplayResult {
    u64 requests, read_requests, write_requests, bytes_read, bytes_written;
    u64 ranges, source_requests, io_calls, input_batches;
    double elapsed_seconds, input_receive_seconds;
    char footer[16385], error[512];
};
struct Span {
    u64 offset, size;
    // Dispatcher-only cache, initialized once at multi-worker submit. Kept in
    // the existing span allocation; transfer still uses original byte ranges.
    u64 first_page = 0, last_page = 0;
};
struct Task { std::vector<Span> spans; bool write = false; };
struct Completed { u64 calls = 0, bytes = 0; };

// Explicit little-endian decoding, independent of struct padding/alignment.
static u64 le(const unsigned char* p, unsigned n) {
    u64 v = 0;
    for (unsigned i = 0; i < n; ++i) v |= u64(p[i]) << (8 * i);
    return v;
}
class Input {
    int fd;
    ReplayResult& r;
public:
    const std::atomic<bool>* cancel = nullptr;
    Input(int fd_, ReplayResult& r_) : fd(fd_), r(r_) {}
    void read(void* dst, size_t n) {
        const auto start = Clock::now();
        size_t done = 0;
        while (done < n) {
            // Pull workers may fail while a peer is waiting for more input.
            // Check cancellation at transport-read granularity, not per I/O.
            if (cancel) {
                if (cancel->load(std::memory_order_relaxed)) fail("pull input cancelled");
                pollfd descriptor{fd, POLLIN, 0};
                int status = ::poll(&descriptor, 1, 100);
                if (status < 0 && errno == EINTR) continue;
                if (status < 0) io_error("poll trace pipe");
                if (!status) continue;
            }
            ssize_t got = ::read(fd, static_cast<char*>(dst) + done, n - done);
            if (got < 0 && errno == EINTR) continue;
            if (got < 0) io_error("read trace pipe");
            if (!got) fail("truncated trace input (missing batch or success footer)");
            done += size_t(got);
        }
        r.input_receive_seconds += seconds(start, Clock::now());
    }
    uint32_t count() { unsigned char b[4]; read(b, 4); return uint32_t(le(b, 4)); }
};

struct Buffers {
    // Separate buffers: a read must never contaminate subsequent zero writes.
    std::vector<char> read, write;
    explicit Buffers(size_t n) : read(n), write(n, 0) {}
};
static Completed transfer(int fd, const Task& task, Buffers& buffers, bool fixed_write_chunks) {
    Completed result;
    for (const auto& span : task.spans) {
        u64 done = 0;
        while (done < span.size) {
            // Baleen retries a short write within the original chunk; MSR
            // restarts min(chunk, remaining), matching their Python helpers.
            const size_t limit = task.write && fixed_write_chunks
                ? buffers.read.size() - size_t(done % buffers.read.size()) : buffers.read.size();
            const size_t n = size_t(std::min<u64>(limit, span.size - done));
            ssize_t got = task.write
                ? ::pwrite(fd, buffers.write.data(), n, off_t(span.offset + done))
                : ::pread(fd, buffers.read.data(), n, off_t(span.offset + done));
            if (got < 0 && errno == EINTR) continue;
            if (got < 0) io_error(task.write ? "pwrite backing" : "pread backing");
            if (!got) fail("zero-length backing I/O");
            done += u64(got);
            ++result.calls;
        }
        result.bytes += span.size;
    }
    return result;
}

static void prepare_page_ranges(Task& task, u64 page_size) {
    // Production spans have already passed size/capacity/overflow validation.
    for (auto& span : task.spans) {
        span.first_page = span.offset / page_size;
        span.last_page = (span.offset + span.size - 1) / page_size;
    }
}

static bool conflicts(const Task& a, const Task& b) {
    if (!a.write && !b.write) return false;
    for (const auto& x : a.spans)
        for (const auto& y : b.spans)
            if (x.first_page <= y.last_page && y.first_page <= x.last_page)
                return true;
    return false;
}

class Engine {
    enum State { IDLE, READY, RUNNING, DONE };
    struct Slot {
        State state = IDLE;
        Task task;
        std::vector<Task> batch;
        std::vector<Completed> batch_results;
        Buffers buffers;
        Completed result;
        std::string error;
        std::condition_variable wake;
        explicit Slot(size_t chunk) : buffers(chunk) {}
    };
    int fd;
    u64 page_size, progress;
    ReplayResult& r;
    Clock::time_point started;
    std::vector<std::unique_ptr<Slot>> slots;
    std::vector<std::thread> threads;
    std::mutex mutex;
    std::condition_variable completed;
    bool stopping = false;
    bool fixed_write_chunks;
    size_t next_slot = 0;
    unsigned batch_size;
    size_t staged = 0;

    void account(const Task& task, const Completed& c) {
        ++r.requests;
        if (task.write) { ++r.write_requests; r.bytes_written += c.bytes; }
        else { ++r.read_requests; r.bytes_read += c.bytes; }
        r.io_calls += c.calls;
        if (progress && r.requests % progress == 0) {
            std::printf("[progress] requests=%llu, elapsed=%.1fs\n",
                        (unsigned long long)r.requests, seconds(started, Clock::now()));
            std::fflush(stdout);
        }
    }
    void work(Slot& slot) {
        std::unique_lock<std::mutex> lock(mutex);
        while (true) {
            slot.wake.wait(lock, [&] { return stopping || slot.state == READY; });
            if (stopping) return;
            slot.state = RUNNING;
            lock.unlock();
            Completed result;
            std::string error;
            try {
                if (batch_size == 1)
                    result = transfer(fd, slot.task, slot.buffers, fixed_write_chunks);
                else {
                    // One publication/completion per batch, unchanged I/O calls.
                    for (const auto& task : slot.batch)
                        slot.batch_results.push_back(transfer(fd, task, slot.buffers, fixed_write_chunks));
                }
            }
            catch (const std::exception& e) { error = e.what(); }
            lock.lock();
            slot.result = result;
            slot.error = std::move(error);
            slot.state = DONE;
            completed.notify_one();
        }
    }
    // Called under mutex; worker cannot change/reuse a DONE task.
    void collect() {
        for (auto& s : slots) if (s->state == DONE) {
            if (!s->error.empty()) fail(s->error);
            if (batch_size == 1) account(s->task, s->result);
            else {
                for (size_t i = 0; i < s->batch.size(); ++i)
                    account(s->batch[i], s->batch_results[i]);
                s->batch.clear();
                s->batch_results.clear();
            }
            s->state = IDLE;
        }
    }
    void stop() {
        {
            std::lock_guard<std::mutex> lock(mutex);
            stopping = true;
            for (auto& s : slots) s->wake.notify_one();
        }
        for (auto& thread : threads) if (thread.joinable()) thread.join();
    }
    // A bounded wave: each worker owns an ordered batch. Across workers there
    // are no conflicting pages involving a write. Drain before reusing any
    // queue, so callbacks cannot observe a producer mutating their tasks.
    void flush_batch() {
        if (!staged) return;
        std::unique_lock<std::mutex> lock(mutex);
        for (auto& s : slots) if (!s->batch.empty()) {
            s->state = READY;
            s->wake.notify_one();
        }
        while (true) {
            collect();
            bool busy = false;
            for (const auto& s : slots) busy |= s->state != IDLE;
            if (!busy) break;
            completed.wait(lock);
        }
        staged = 0;
    }
    void stage(Task&& task) {
        while (true) {
            size_t owner = slots.size(), target = 0;
            bool multiple_owners = false;
            for (size_t i = 0; i < slots.size(); ++i) {
                if (slots[i]->batch.size() < slots[target]->batch.size()) target = i;
                for (const auto& prior : slots[i]->batch) if (conflicts(prior, task)) {
                    if (owner != slots.size() && owner != i) multiple_owners = true;
                    owner = i;
                    break;
                }
            }
            // All predecessors on one worker: append there, preserving order.
            // Dependencies on multiple workers require a completed wave first.
            if (owner != slots.size()) target = owner;
            if (multiple_owners || slots[target]->batch.size() == batch_size) {
                flush_batch();
                continue;
            }
            slots[target]->batch.push_back(std::move(task));
            ++staged;
            if (staged == slots.size() * batch_size) flush_batch();
            return;
        }
    }
public:
    Engine(int fd_, unsigned workers, size_t chunk, u64 page, u64 progress_,
           ReplayResult& r_, Clock::time_point start, bool fixed_chunks = false,
           unsigned batch_size_ = 1)
        : fd(fd_), page_size(page), progress(progress_), r(r_), started(start),
          fixed_write_chunks(fixed_chunks), batch_size(batch_size_) {
        if (!batch_size || batch_size > 256) fail("invalid replay batch size");
        if (!page_size) fail("invalid page size");
        for (unsigned i = 0; i < workers; ++i) slots.emplace_back(new Slot(chunk));
        if (workers == 1) return;
        if (batch_size > 1) for (auto& s : slots) {
            s->batch.reserve(batch_size);
            s->batch_results.reserve(batch_size);
        }
        try {
            for (auto& s : slots) threads.emplace_back([this, ptr=s.get()] { work(*ptr); });
        } catch (...) { stop(); throw; }
    }
    ~Engine() { stop(); }
    void submit(Task&& task) {
        if (slots.size() == 1) {
            account(task, transfer(fd, task, slots[0]->buffers, fixed_write_chunks));
            return;
        }
        // Before staging or locking; never recompute for each predecessor or
        // after a wave flush/retry. Inline replay pays no page-number divisions.
        prepare_page_ranges(task, page_size);
        if (batch_size > 1) { stage(std::move(task)); return; }
        std::unique_lock<std::mutex> lock(mutex);
        while (true) {
            collect();
            Slot* available = nullptr;
            bool blocked = false;
            for (size_t i = 0; i < slots.size(); ++i) {
                size_t index = (next_slot + i) % slots.size();
                auto& s = slots[index];
                if (s->state == IDLE) { if (!available) available = s.get(); }
                else if (conflicts(s->task, task)) blocked = true;
            }
            if (!blocked && available) {
                available->task = std::move(task);
                available->state = READY;
                next_slot = (next_slot + 1) % slots.size();
                available->wake.notify_one();
                return;
            }
            // Wait for ANY completion, never the oldest unrelated request.
            completed.wait(lock);
        }
    }
    void drain() {
        if (slots.size() == 1) return;
        if (batch_size > 1) { flush_batch(); return; }
        std::unique_lock<std::mutex> lock(mutex);
        while (true) {
            collect();
            bool busy = false;
            for (auto& s : slots) busy |= s->state != IDLE;
            if (!busy) return;
            completed.wait(lock);
        }
    }
    void flush_pending() {} // Inline/wave transport publication is unchanged.
};

// Bounded asynchronous scheduler. A slot cannot be recycled until its I/O has
// completed AND every outgoing dependency has been consumed under mutex.
// Edges always point from an older outstanding request to a newer request.
class AsyncEngine {
    enum State { FREE, BLOCKED, READY, RUNNING };
    struct Node {
        State state = FREE;
        Task task;
        size_t dependencies = 0, active_position = 0;
        std::vector<size_t> dependents;
    };
    int fd;
    u64 page_size, progress;
    ReplayResult& result;
    Clock::time_point started;
    bool fixed_write_chunks, stopping = false, drain_waiting = false;
    size_t space_wait_goal = 0;
    bool space_notified = false;
    static constexpr size_t submit_group = 8;
    // Decoder-local tasks, not registered/in-flight yet. Never retained across
    // a potentially blocking input read; at most eight complete tasks.
    std::array<Task, submit_group> pending;
    size_t pending_count = 0;
    size_t sleeping_workers = 0;
    std::string error;
    std::vector<Node> nodes;
    std::vector<size_t> free_slots, active;
    std::deque<size_t> ready;
    std::vector<std::unique_ptr<Buffers>> buffers;
    std::vector<std::thread> threads;
    std::mutex mutex;
    std::condition_variable work_ready, changed;

    void check_error() {
        if (!error.empty()) fail(error);
    }
    void make_ready(size_t id) {
        nodes[id].state = READY;
        ready.push_back(id);
    }
    // Called once after a submission group or one completion's dependency
    // release, not once for each successor. Never wait for a full ready batch.
    void wake_ready_workers() {
        const size_t n = std::min(sleeping_workers, ready.size());
        for (size_t i = 0; i < n; ++i) work_ready.notify_one();
    }
    void notify_space_or_drain() {
        // All state and predicates share mutex: no lost wakeup between marking
        // a waiter and sleeping. One outstanding notification per space wait.
        if (space_wait_goal && !space_notified &&
            (free_slots.size() >= space_wait_goal || active.empty())) {
            space_notified = true;
            changed.notify_one();
        } else if (drain_waiting && active.empty()) {
            changed.notify_one();
        }
    }
    void work(Buffers& buffer) {
        std::unique_lock<std::mutex> lock(mutex);
        while (true) {
            if (ready.empty() && !stopping) {
                ++sleeping_workers;
                work_ready.wait(lock, [&] { return stopping || !ready.empty(); });
                --sleeping_workers;
            }
            if (stopping) return;
            const size_t id = ready.front();
            ready.pop_front();
            Node& node = nodes[id];
            node.state = RUNNING;
            lock.unlock();
            Completed done = transfer(fd, node.task, buffer, fixed_write_chunks);
            lock.lock();
            if (stopping) return;
            ++result.requests;
            if (node.task.write) { ++result.write_requests; result.bytes_written += done.bytes; }
            else { ++result.read_requests; result.bytes_read += done.bytes; }
            result.io_calls += done.calls;
            if (progress && result.requests % progress == 0) {
                std::printf("[progress] requests=%llu, elapsed=%.1fs\n",
                            (unsigned long long)result.requests, seconds(started, Clock::now()));
                std::fflush(stdout);
            }
            // Unlock successors immediately, including successors that were
            // blocked behind another BLOCKED request when they were submitted.
            for (size_t successor : node.dependents)
                if (--nodes[successor].dependencies == 0) make_ready(successor);
            wake_ready_workers();
            node.dependents.clear();
            node.task.spans.clear();
            const size_t position = node.active_position;
            active[position] = active.back();
            nodes[active[position]].active_position = position;
            active.pop_back();
            node.state = FREE;
            free_slots.push_back(id);
            notify_space_or_drain();
        }
    }
    void stop() {
        {
            std::lock_guard<std::mutex> lock(mutex);
            stopping = true;
            work_ready.notify_all();
            changed.notify_all();
        }
        for (auto& thread : threads) if (thread.joinable()) thread.join();
    }
public:
    AsyncEngine(int fd_, unsigned workers, size_t chunk, u64 page, u64 progress_,
                ReplayResult& r, Clock::time_point start, bool fixed_chunks,
                unsigned queue_depth)
        : fd(fd_), page_size(page), progress(progress_), result(r), started(start),
          fixed_write_chunks(fixed_chunks) {
        if (!workers || workers > 1024 || !page || !queue_depth || queue_depth > 256)
            fail("invalid async replay configuration");
        const size_t capacity = size_t(workers) * queue_depth;
        nodes.resize(capacity);
        free_slots.reserve(capacity);
        active.reserve(capacity);
        for (size_t i = 0; i < capacity; ++i) free_slots.push_back(i);
        for (unsigned i = 0; i < workers; ++i) buffers.emplace_back(new Buffers(chunk));
        try {
            for (auto& buffer : buffers) threads.emplace_back([this, ptr=buffer.get()] {
                try { work(*ptr); }
                catch (const std::exception& exc) {
                    std::lock_guard<std::mutex> lock(mutex);
                    if (error.empty()) error = exc.what();
                    stopping = true;
                    work_ready.notify_all();
                    changed.notify_all();
                }
            });
        } catch (...) { stop(); throw; }
    }
    ~AsyncEngine() { stop(); }
    void submit(Task&& task) {
        prepare_page_ranges(task, page_size);
        pending[pending_count++] = std::move(task);
        if (pending_count == submit_group) flush_pending();
    }
    void flush_pending() {
        size_t next = 0;
        while (next < pending_count) {
            std::unique_lock<std::mutex> lock(mutex);
            check_error();
            if (free_slots.empty()) {
                // Only when the window is full: request a small credit group.
                // Never require an empty window for space (apart from capacity
                // one, where it is inherent). A partial group/input boundary
                // requires only its remaining tasks. Errors wake immediately.
                space_wait_goal = std::min(pending_count-next,
                                           std::max(size_t(1), nodes.size()/2));
                space_notified = false;
                changed.wait(lock, [&] {
                    return free_slots.size() >= space_wait_goal || active.empty() || !error.empty();
                });
                space_wait_goal = 0;
                space_notified = false;
                check_error();
            }
            const size_t count = std::min(free_slots.size(), pending_count-next);
            for (size_t i = 0; i < count; ++i) {
                const size_t id = free_slots.back();
                free_slots.pop_back();
                Node& node = nodes[id];
                node.task = std::move(pending[next++]);
                node.dependencies = 0;
                // Includes older tasks from THIS group and all older unfinished
                // tasks, not just RUNNING ones. FIFO registration is unchanged.
                for (size_t prior : active) if (conflicts(nodes[prior].task, node.task)) {
                    nodes[prior].dependents.push_back(id);
                    ++node.dependencies;
                }
                node.active_position = active.size();
                active.push_back(id);
                node.state = BLOCKED;
                if (!node.dependencies) make_ready(id);
            }
            wake_ready_workers();
            // Unlock even if the group did not fit. Workers can complete and
            // release dependencies before the next space wait; no wave drain.
        }
        pending_count = 0;
    }
    void drain() {
        flush_pending();
        std::unique_lock<std::mutex> lock(mutex);
        if (!active.empty() && error.empty()) {
            drain_waiting = true;
            changed.wait(lock, [&] { return active.empty() || !error.empty(); });
            drain_waiting = false;
        }
        check_error();
    }
};

// Twitter-style shared iterator: the SAME worker obtains a logical task under
// input_mutex, then executes it outside the lock. There is no dispatcher thread,
// dependency graph, ready/completion queue, or per-worker task handoff.
class PullReplay {
    Input& input;
    ReplayResult& result;
    int fd;
    u64 capacity, progress;
    bool fiu, fixed_write_chunks;
    Clock::time_point started;
    std::array<unsigned char, 2048 * 32> batch;
    uint32_t count = 0, position = 0;
    bool eof = false, in_request = false, request_write = false;
    std::mutex input_mutex, error_mutex;
    std::atomic<bool> stopping{false};
    std::string error;
    std::vector<std::unique_ptr<Buffers>> buffers;
    std::vector<std::thread> threads;

    bool next(Task& task, const Completed* previous) {
        std::lock_guard<std::mutex> lock(input_mutex);
        // Publish the previous completed I/O under the lock already needed to
        // claim a new request; no extra completion lock or atomic per request.
        if (previous) {
            ++result.requests;
            if (task.write) { ++result.write_requests; result.bytes_written += previous->bytes; }
            else { ++result.read_requests; result.bytes_read += previous->bytes; }
            result.io_calls += previous->calls;
            if (progress && result.requests % progress == 0) {
                std::printf("[progress] requests=%llu, elapsed=%.1fs\n",
                            (unsigned long long)result.requests, seconds(started, Clock::now()));
                std::fflush(stdout);
            }
        }
        task.spans.clear();
        if (stopping.load(std::memory_order_relaxed) || eof) return false;
        while (true) {
            if (position == count) {
                count = input.count();
                position = 0;
                if (!count) {
                    const uint32_t bytes = input.count();
                    if (bytes > 16384) fail("oversized trace footer");
                    input.read(result.footer, bytes);
                    if (std::memchr(result.footer, 0, bytes)) fail("NUL in trace footer");
                    if ((!fiu && in_request) || !task.spans.empty()) fail("incomplete request in trace input");
                    eof = true;
                    return false;
                }
                if (count > 2048) fail("oversized trace input batch");
                input.read(batch.data(), size_t(count) * 32);
                ++result.input_batches;
            }
            const auto* p = batch.data() + size_t(position++) * 32;
            const u64 offset = le(p, 8), size = le(p + 8, 8), flags = le(p + 24, 8);
            if ((flags & ~7ULL) || !size || offset > capacity || size > capacity - offset)
                fail("invalid input range/flags or backing is too small");
            if (fiu && size != 4096) fail("FIU record must be one expanded page");
            const bool write = flags & 1;
            if (flags & 2) {
                if (in_request) fail("new request started before previous request ended");
                in_request = true;
                request_write = write;
                ++result.source_requests;
            } else if (!in_request) fail("request range missing START flag");
            if (write != request_write) fail("mixed read/write ranges within one request");
            task.write = write;
            task.spans.push_back({offset, size});
            ++result.ranges;
            if (flags & 4) in_request = false;
            // FIU preserves the existing page-event counting convention. For
            // MSR/Baleen, hold the iterator until the complete multi-span task.
            if (fiu || (flags & 4)) return true;
        }
    }
    void work(Buffers& buffer) noexcept {
        try {
            Task task;
            Completed previous;
            bool have_previous = false;
            while (next(task, have_previous ? &previous : nullptr)) {
                previous = transfer(fd, task, buffer, fixed_write_chunks);
                have_previous = true;
            }
        } catch (const std::exception& exc) {
            // Do not acquire the iterator lock here: another worker may be
            // blocked reading an open pipe. Its poll observes stopping instead.
            std::lock_guard<std::mutex> lock(error_mutex);
            if (error.empty()) error = exc.what();
            stopping.store(true, std::memory_order_relaxed);
        }
    }
    void join() {
        for (auto& thread : threads) if (thread.joinable()) thread.join();
    }
public:
    PullReplay(Input& in, ReplayResult& r, int backing, u64 size, unsigned workers,
               size_t chunk, u64 progress_, Clock::time_point start, bool is_fiu, bool fixed_chunks)
        : input(in), result(r), fd(backing), capacity(size), progress(progress_),
          fiu(is_fiu), fixed_write_chunks(fixed_chunks), started(start) {
        for (unsigned i = 0; i < workers; ++i) buffers.emplace_back(new Buffers(chunk));
        input.cancel = &stopping;
    }
    ~PullReplay() {
        stopping.store(true, std::memory_order_relaxed);
        join();
        input.cancel = nullptr;
    }
    void run() {
        // Main replay thread is also an I/O worker; create only N-1 peers.
        try {
            for (size_t i = 1; i < buffers.size(); ++i)
                threads.emplace_back([this, i] { work(*buffers[i]); });
        } catch (...) {
            stopping.store(true, std::memory_order_relaxed);
            join();
            throw;
        }
        work(*buffers[0]);
        join();
        if (!error.empty()) fail(error);
    }
};

extern "C" unsigned cache_ext_replay_abi() { return 4; }
// Scheduling feature query; ABI4 I/O arguments/result layout remain unchanged.
extern "C" unsigned cache_ext_async_submit_group() { return 8; }
extern "C" int cache_ext_replay(int input_fd, int backing_fd, u64 capacity,
        u64 chunk, unsigned workers, int dataset, int realtime, double speedup,
        int sync_end, u64 progress, unsigned batch_size, int dispatch_mode,
        ReplayResult* output) noexcept {
    *output = {};
    const auto started = Clock::now();
    try {
        const bool fiu = dataset == 1;
        if (!workers || workers > 1024 || !batch_size || batch_size > 256 || !chunk || chunk > 2147483647ULL ||
            dataset < 0 || dataset > 2 || dispatch_mode < 0 || dispatch_mode > 3 ||
            !std::isfinite(speedup) || speedup <= 0 ||
            capacity > u64(std::numeric_limits<off_t>::max())) fail("invalid native replay configuration");
        if (dispatch_mode == 2 && realtime) fail("pull dispatch does not support realtime pacing");
        if (dispatch_mode == 3 && (workers != 1 || realtime))
            fail("single-worker async requires workers=1 and no realtime pacing");
        long page = ::sysconf(_SC_PAGESIZE);
        if (page <= 0) fail("cannot determine page size");
        Input input(input_fd, *output);
        char magic[8]; input.read(magic, 8);
        if (std::memcmp(magic, "CEXTIN01", 8)) fail("unsupported trace stream protocol");
        if (dispatch_mode == 2) {
            PullReplay replay(input, *output, backing_fd, capacity, workers, size_t(chunk),
                              progress, started, fiu, dataset == 2);
            replay.run();
        } else {
            // Legacy single-worker async stays inline. Mode 3 explicitly opts into
            // the same AsyncEngine, decoupling its queue capacity from workers=1.
            const bool use_async = (dispatch_mode == 1 && workers > 1 && !realtime) || dispatch_mode == 3;
            auto decode = [&](auto& engine) {
            std::array<unsigned char, 2048 * 32> batch;
            Task task;
            bool in_request = false, request_write = false, paced = false;
            Clock::time_point wall_start;
            while (true) {
                uint32_t count = input.count();
                if (!count) {
                    uint32_t bytes = input.count();
                    if (bytes > 16384) fail("oversized trace footer");
                    input.read(output->footer, bytes);
                    if (std::memchr(output->footer, 0, bytes)) fail("NUL in trace footer");
                    break;
                }
                if (count > 2048) fail("oversized trace input batch");
                input.read(batch.data(), size_t(count) * 32);
                ++output->input_batches;
                for (uint32_t i = 0; i < count; ++i) {
                    const auto* p = batch.data() + i * 32;
                    const u64 offset = le(p, 8), size = le(p + 8, 8), bits = le(p + 16, 8), flags = le(p + 24, 8);
                    double relative;
                    std::memcpy(&relative, &bits, sizeof(relative));
                    if ((flags & ~7ULL) || !size || offset > capacity || size > capacity - offset)
                        fail("invalid input range/flags or backing is too small");
                    if (fiu && size != 4096) fail("FIU record must be one expanded page");
                    const bool write = flags & 1;
                    if (flags & 2) {
                        if (in_request) fail("new request started before previous request ended");
                        in_request = true;
                        request_write = write;
                        ++output->source_requests;
                        if (realtime) {
                            if (!std::isfinite(relative) || !std::isfinite(relative / speedup))
                                fail("non-finite trace timestamp");
                            if (!paced) { wall_start = Clock::now(); paced = true; }
                            double delay = relative / speedup - seconds(wall_start, Clock::now());
                            if (delay > 0) std::this_thread::sleep_for(std::chrono::duration<double>(delay));
                        }
                    } else if (!in_request) fail("request range missing START flag");
                    if (write != request_write) fail("mixed read/write ranges within one request");
                    task.write = write;
                    task.spans.push_back({offset, size});
                    ++output->ranges;
                    if (fiu || (flags & 4)) {
                        engine.submit(std::move(task));
                        task = Task{};
                    }
                    if (flags & 4) in_request = false;
                }
                // Publish partial groups before reading another input batch or
                // footer. This is NOT a wait for the published requests to end.
                engine.flush_pending();
                // Do not hold unsent work while blocking for the next input batch.
                if (!use_async && !realtime && batch_size > 1) engine.drain();
            }
            // FIU max_events is page-based and may end inside a source request.
            if ((!fiu && in_request) || !task.spans.empty()) fail("incomplete request in trace input");
            engine.drain();
            };
            if (use_async) {
                AsyncEngine engine(backing_fd, workers, size_t(chunk), u64(page), progress,
                                   *output, started, dataset == 2, batch_size);
                decode(engine);
            } else {
                Engine engine(backing_fd, workers, size_t(chunk), u64(page), progress,
                              *output, started, dataset == 2, realtime ? 1 : batch_size);
                decode(engine);
            }
        }
        if (sync_end && ::fsync(backing_fd)) io_error("fsync backing");
        output->elapsed_seconds = seconds(started, Clock::now());
        return 0;
    } catch (const std::exception& e) {
        std::snprintf(output->error, sizeof(output->error), "%s", e.what());
        output->elapsed_seconds = seconds(started, Clock::now());
        return -1;
    }
}
