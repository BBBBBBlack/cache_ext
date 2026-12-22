// Included production engine is copied/instrumented only in a temporary test
// directory. transfer is mocked; production scheduling/decoder code is real.
#include <cassert>
#include <functional>
#include <iostream>
#include <numeric>
#include <unordered_map>
#include "replay_under_test.cpp"

static void require(bool ok, const char* message) {
    if (!ok) throw std::runtime_error(message);
}
static Task task(u64 offset, bool write = true) {
    Task t; t.write = write; t.spans.push_back({offset, 32}); return t;
}
static Completed done(const Task& t) {
    Completed c; for (auto s : t.spans) { c.bytes += s.size; ++c.calls; } return c;
}

static void dependencies(unsigned workers, unsigned depth) {
    constexpr size_t count = 200;
    std::vector<Task> tasks;
    std::unordered_map<u64, size_t> ids;
    for (size_t i = 0; i < count; ++i) {
        auto t = task((i % 7)*4096 + (i/7)*8, i % 3 != 0);
        if (i % 5 == 0) t.spans.push_back({(16 + i%3)*4096 + i*8, 64});
        prepare_page_ranges(t, 4096);
        ids[t.spans.front().offset] = i; tasks.push_back(t);
    }
    std::mutex events_mutex;
    std::vector<long> starts(count, -1), ends(count, -1);
    long sequence = 0;
    AsyncEngine* current = nullptr;
    test_transfer = [&](int, const Task& t, Buffers&, bool) {
        size_t id = ids.at(t.spans.front().offset);
        {
            std::lock_guard<std::mutex> lock(current->mutex);
            require(current->active.size() <= workers*depth, "active bound exceeded");
            require(current->active.size()+current->free_slots.size()==workers*depth, "slot accounting");
        }
        {
            std::lock_guard<std::mutex> lock(events_mutex);
            require(starts[id] == -1, "duplicate task"); starts[id] = sequence++;
        }
        std::this_thread::sleep_for(std::chrono::microseconds(20+(id%7)*10));
        { std::lock_guard<std::mutex> lock(events_mutex); ends[id] = sequence++; }
        return done(t);
    };
    ReplayResult result{};
    AsyncEngine engine(-1, workers, 4096, 4096, 0, result, Clock::now(), false, depth);
    current = &engine;
    for (const auto& original : tasks) { Task t = original; engine.submit(std::move(t)); }
    engine.drain();
    require(result.requests == count, "request count");
    require(result.read_requests+result.write_requests == count, "read/write count");
    u64 bytes = 0, calls = 0;
    for (size_t i = 0; i < count; ++i) {
        require(starts[i]>=0 && ends[i]>starts[i], "missing execution");
        bytes += done(tasks[i]).bytes; calls += done(tasks[i]).calls;
        for (size_t j = i+1; j < count; ++j)
            if (conflicts(tasks[i], tasks[j])) require(ends[i] < starts[j], "write dependency violated");
    }
    require(result.bytes_read+result.bytes_written==bytes && result.io_calls==calls, "byte/call count");
}

static void immediate_successor() {
    std::mutex mutex; std::condition_variable cv; bool successor_ran = false;
    test_transfer = [&](int, const Task& t, Buffers&, bool) {
        if (t.spans[0].offset == 0) {
            std::unique_lock<std::mutex> lock(mutex);
            require(cv.wait_for(lock, std::chrono::seconds(2), [&] { return successor_ran; }),
                    "successor waited for unrelated slow task / wave barrier");
        } else if (t.spans[0].offset == 4104) {
            std::lock_guard<std::mutex> lock(mutex); successor_ran = true; cv.notify_all();
        }
        return done(t);
    };
    ReplayResult result{};
    AsyncEngine engine(-1, 2, 4096, 4096, 0, result, Clock::now(), false, 32);
    engine.submit(task(0)); engine.submit(task(4096)); engine.submit(task(4104, false));
    engine.drain(); require(result.requests==3 && successor_ran, "immediate successor");
}

static void errors(unsigned count, unsigned depth) {
    test_transfer = [](int, const Task&, Buffers&, bool) -> Completed { throw std::runtime_error("injected IO error"); };
    bool caught = false;
    try {
        ReplayResult result{};
        AsyncEngine engine(-1, 2, 4096, 4096, 0, result, Clock::now(), false, depth);
        for (unsigned i = 0; i < count; ++i) engine.submit(task(i*8));
        engine.drain();
    } catch (const std::exception& e) { caught = std::string(e.what()) == "injected IO error"; }
    require(caught, "lost IO error / waiter not released");
}

static void notification_edges() {
    test_transfer = [](int, const Task& t, Buffers&, bool) { return done(t); };
    ReplayResult result{};
    AsyncEngine engine(-1, 2, 4096, 4096, 0, result, Clock::now(), false, 32);
    std::lock_guard<std::mutex> lock(engine.mutex);
    test_notifications = 0;
    engine.space_wait_goal = 8; engine.space_notified = false;
    engine.active = {20}; engine.free_slots.resize(4);
    engine.notify_space_or_drain(); require(test_notifications==0, "early credit notify");
    engine.free_slots.resize(8);
    engine.notify_space_or_drain(); engine.notify_space_or_drain();
    require(test_notifications==1, "duplicate credit notification");
    engine.space_wait_goal = 0; engine.drain_waiting = true;
    engine.notify_space_or_drain(); require(test_notifications==1, "drain notified before empty");
    engine.active.clear(); engine.notify_space_or_drain();
    require(test_notifications==2, "drain not notified on empty");
    engine.drain_waiting = false;
}

static void le_append(std::string& s, u64 value, unsigned width) {
    for (unsigned i = 0; i < width; ++i) s += char(value >> (8*i));
}
static void write_all(int fd, const std::string& s) {
    size_t n = 0;
    while (n<s.size()) { ssize_t got = ::write(fd, s.data()+n, s.size()-n); require(got>0, "pipe write"); n+=size_t(got); }
}

static void stream(unsigned workers, int dispatch, bool partial_fiu) {
    int pipefd[2]; require(::pipe(pipefd)==0, "pipe");
    std::mutex mutex; std::condition_variable cv; bool executed = false;
    test_transfer = [&](int, const Task& t, Buffers&, bool) {
        std::lock_guard<std::mutex> lock(mutex); executed=true;cv.notify_one();return done(t);
    };
    bool feeder_ok = false;
    std::thread feeder([&] {
        std::string first="CEXTIN01";le_append(first,1,4);
        le_append(first,0,8);le_append(first,4096,8);le_append(first,0,8);
        le_append(first,partial_fiu ? 3 : 7,8);write_all(pipefd[1],first);
        // Feeder does not send another batch/footer until the worker starts.
        // Holding the partial publication group would deadlock this protocol.
        {
            std::unique_lock<std::mutex> lock(mutex);
            feeder_ok=cv.wait_for(lock,std::chrono::seconds(2),[&]{return executed;});
        }
        std::string footer;le_append(footer,0,4);le_append(footer,2,4);footer+="{}";
        write_all(pipefd[1],footer);::close(pipefd[1]);
    });
    ReplayResult result{};
    int rc=cache_ext_replay(pipefd[0],-1,8192,4096,workers,1,0,1.0,0,0,32,dispatch,&result);
    feeder.join();::close(pipefd[0]);
    require(feeder_ok,"partial group withheld across input read");
    require(rc==0 && result.requests==1 && result.ranges==1 && result.source_requests==1,"stream counts");
    require(result.bytes_written==4096 && std::string(result.footer)=="{}","stream bytes/footer");
}

int main(int argc, char** argv) {
    try {
        require(argc>=2,"test case required");std::string mode=argv[1];
        if (mode=="dependencies") dependencies(unsigned(std::stoul(argv[2])),unsigned(std::stoul(argv[3])));
        else if (mode=="immediate") immediate_successor();
        else if (mode=="errors") errors(unsigned(std::stoul(argv[2])),unsigned(std::stoul(argv[3])));
        else if (mode=="notifications") notification_edges();
        else if (mode=="stream") stream(unsigned(std::stoul(argv[2])),std::stoi(argv[3]),std::stoi(argv[4]));
        else throw std::runtime_error("unknown test");
        std::cout << "OK\n";
    } catch (const std::exception& e) {std::cerr<<e.what()<<'\n';return 1;}
}
