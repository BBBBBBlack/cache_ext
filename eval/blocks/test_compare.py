import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("blocks_config", HERE / "blocks_config.py")
config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(config)

FAKE_BENCH = r'''
import json, os, signal, sys, time
from pathlib import Path
args = sys.argv[1:]
def opt(name):
    return args[args.index(name) + 1]
stage = "baseline" if "--default-only" in args else "direct"
if os.environ.get("FAIL_STAGE") == stage:
    sys.exit(7)
if os.environ.get("WAIT_FOR_SIGNAL"):
    def stop(signum, frame):
        Path(os.environ["STOPPED_FILE"]).write_text("stopped")
        sys.exit(143)
    signal.signal(signal.SIGTERM, stop)
    Path(os.environ["READY_FILE"]).write_text(str(os.getpid()))
    while True:
        time.sleep(.05)
path = Path(opt("--results-file"))
rows = json.loads(path.read_text()) if path.exists() else []
rows.append({"config": {"policy_mode": stage, "cgroup_size": opt("--cgroup-sizes"),
                        "args": args, "mglru": Path(os.environ["BLOCKS_MGLRU_PATH"]).read_text().strip()},
             "results": {"operations": 2}})
path.write_text(json.dumps(rows))
Path(opt("--output-dir")).mkdir(parents=True)
'''


class CompareTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="blocks-compare-test-")
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo with spaces"
        self.scripts = self.repo / "eval/blocks"
        self.scripts.mkdir(parents=True)
        for filename in ("blocks_config.py", "a_single_policy_compare.sh", "a_total_single_policy_compare.sh"):
            shutil.copy2(HERE / filename, self.scripts / filename)
        (self.repo / "bench").mkdir()
        (self.repo / "bench/a_bench_blocks.py").write_text(FAKE_BENCH)
        (self.repo / "policies").mkdir()
        for policy in ("s3fifo", "fifo"):
            path = self.repo / f"policies/cache_ext_{policy}.out"
            path.write_text("#!/bin/sh\nexit 0\n")
            path.chmod(0o755)
        self.data = self.root / "trace data"
        self.data.mkdir()
        self.wss = self.data / "msr_wss.csv"
        self.wss.write_text("trace,wss_bytes,unique_pages,requests\na,21811376128,5325043,100\nmissing,1048576,256,1\n")
        (self.data / "a.csv").write_text("1,host,0,Read,0,4096,0\n")
        self.backing = self.root / "backing/data.img"
        self.output = self.root / "results"
        self.mglru = self.root / "mglru_enabled"
        self.mglru.write_text("0x0007\n")
        self.env = {**os.environ, "PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1",
                    "BLOCKS_MGLRU_PATH": str(self.mglru),
                    "BLOCKS_MGLRU_LOCK": str(self.root / "mglru.lock")}
        for key in ("DATASET", "POLICIES", "TRACES", "REPETITIONS", "DATA_DIR", "WSS_CSV", "CGROUP_PCT",
                    "MAX_CGROUP_BYTES", "RESULTS_DIR", "BACKING_ROOT", "TEST_MEMORY", "MEMORY_INTERVAL", "MAX_EVENTS",
                    "TEST_PERF", "PERF_MODE", "SKIP_BASELINE"):
            self.env.pop(key, None)

    def tearDown(self):
        self.temp.cleanup()

    def single(self, *extra, dataset="msr", trace="a", policy="s3fifo", dry=True):
        return [str(self.scripts / "a_single_policy_compare.sh"), dataset, trace, policy,
                f"data_dir={self.data}", f"backing={self.backing}", f"results_dir={self.output}",
                f"dry_run={'true' if dry else 'false'}", *extra]

    def total(self, *extra, dry=True):
        return [str(self.scripts / "a_total_single_policy_compare.sh"), f"data_dir={self.data}",
                "traces=all", "cgroup_pct=70",
                f"backing_root={self.root / 'backing'}", f"results_dir={self.output}",
                f"dry_run={'true' if dry else 'false'}", *extra]

    def run_cmd(self, command, code=0):
        result = subprocess.run(command, text=True, capture_output=True, env=self.env, timeout=15)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def commands(self, stdout):
        return [shlex.split(line.split("] ", 1)[1]) for line in stdout.splitlines() if line.startswith("[Command:")]

    def test_70_percent_and_identical_limits(self):
        result = self.run_cmd(self.single("max_events=100", "test_memory=false"))
        commands = self.commands(result.stdout)
        self.assertEqual(len(commands), 2)
        for command in commands:
            self.assertEqual(command[command.index("--cgroup-sizes") + 1], "14561M")
            self.assertIn("--no-sampling", command)
            self.assertEqual(command[command.index("--trace-dir") + 1], str(self.data))
        self.assertIn("--default-only", commands[0])
        self.assertIn("--policy-loader", commands[1])
        self.assertFalse(self.output.exists())
        self.assertFalse(self.backing.parent.exists())

    def test_single_skip_baseline(self):
        result = self.run_cmd(self.single("skip_baseline=true"))
        self.assertEqual(len(self.commands(result.stdout)), 1)

    def test_policy_cgroup_uses_required_prefix(self):
        for result in (self.run_cmd(self.single()), self.run_cmd(self.total())):
            for command in self.commands(result.stdout):
                policy_name = command[command.index("--cache-ext-cgroup") + 1]
                self.assertTrue(policy_name.startswith("cache_ext"), policy_name)
        rejected = self.run_cmd(self.single("cache_ext_cgroup=blocks_policy"), code=2)
        self.assertIn("must start with cache_ext", rejected.stderr)

    def test_same_seed_for_all_rounds(self):
        commands = self.commands(self.run_cmd(self.total("policies=s3fifo,fifo", "repetitions=2")).stdout)
        seeds = {command[command.index("--backing-seed") + 1] for command in commands}
        self.assertEqual(len(seeds), 1)
        modes = [command[command.index("--backing-seed-mode") + 1] for command in commands]
        self.assertEqual(modes[0], "create")
        self.assertTrue(all(mode == "restore" for mode in modes[1:]))

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_mglru_is_off_in_both_stages_then_restored(self):
        self.run_cmd(self.single(dry=False))
        rows = json.loads((self.output / "results.json").read_text())
        self.assertEqual([row["config"]["mglru"] for row in rows], ["0x0000", "0x0000"])
        self.assertEqual(self.mglru.read_text(), "0x0007\n")

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_mglru_restored_after_policy_failure(self):
        self.env["FAIL_STAGE"] = "direct"
        self.run_cmd(self.single(dry=False), code=7)
        self.assertEqual(self.mglru.read_text(), "0x0007\n")

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_mglru_keep_uses_original_value(self):
        self.run_cmd(self.single("mglru=keep", dry=False))
        rows = json.loads((self.output / "results.json").read_text())
        self.assertEqual([row["config"]["mglru"] for row in rows], ["0x0007", "0x0007"])
        self.assertEqual(self.mglru.read_text(), "0x0007\n")

    def test_perf_modes_and_memory_are_independent(self):
        for mode in ("none", "record", "tracepoint", "both"):
            for memory in ("true", "false"):
                with self.subTest(mode=mode, memory=memory):
                    result = self.run_cmd(self.single(f"perf_mode={mode}", f"test_memory={memory}"))
                    for command in self.commands(result.stdout):
                        self.assertEqual(command[command.index("--perf-mode") + 1], mode)
                        self.assertEqual("--no-sampling" in command, memory == "false")

    def test_perf_alias_and_explicit_precedence(self):
        for args, expected in ((("test_perf=true",), "both"),
                               (("test_perf=false",), "none"),
                               (("perf_mode=record", "test_perf=false"), "record"),
                               (("test_perf=true", "perf_mode=none"), "none")):
            result = self.run_cmd(self.single(*args))
            for command in self.commands(result.stdout):
                self.assertEqual(command[command.index("--perf-mode") + 1], expected)

    def test_total_perf_options_reach_every_stage(self):
        result = self.run_cmd(self.total("policies=s3fifo,fifo", "perf_mode=both",
                                        "test_perf=true", "skip_baseline=false",
                                        "perf_event=cpu-clock", "perf_frequency=49",
                                        "perf_tracepoints=filemap:mm_filemap_add_to_page_cache"))
        commands = self.commands(result.stdout)
        self.assertEqual(len(commands), 3)
        for command in commands:
            for name, value in (("--perf-mode", "both"), ("--perf-event", "cpu-clock"),
                                ("--perf-frequency", "49"), ("--perf-tracepoints", "filemap:mm_filemap_add_to_page_cache")):
                self.assertEqual(command[command.index(name) + 1], value)

    def test_generated_commands_accepted_by_real_benchmark(self):
        result = self.run_cmd(self.single("max_events=100", "test_memory=false"))
        self.backing.parent.mkdir()
        for command in self.commands(result.stdout):
            command[1] = str(HERE.parents[1] / "bench/a_bench_blocks.py")
            parsed = self.run_cmd([*command, "--dry-run"])
            configs = json.loads(parsed.stdout)
            self.assertEqual(configs[0]["cgroup_size"], 15268315136)
            self.assertEqual(configs[0]["max_events"], 100)
            self.assertTrue(configs[0]["no_sampling"])
            if "--policy-loader" in command:
                self.assertTrue(configs[0]["cgroup_name"].startswith("cache_ext"))
                default_command = command.copy()
                index = default_command.index("--cache-ext-cgroup")
                del default_command[index:index + 2]
                default_configs = json.loads(self.run_cmd([*default_command, "--dry-run"]).stdout)
                self.assertEqual(default_configs[0]["cgroup_name"], "cache_ext_blocks_policy")
                invalid_command = command.copy()
                invalid_command[invalid_command.index("--cache-ext-cgroup") + 1] = "blocks_policy"
                rejected = self.run_cmd([*invalid_command, "--dry-run"], code=1)
                self.assertIn("must start with cache_ext", rejected.stderr)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.backing.exists())

    def test_total_baseline_once_per_repetition_and_mode(self):
        result = self.run_cmd(self.total("policies=s3fifo,fifo", "repetitions=2",
                                        "test_perf=true,false", "skip_baseline=false"))
        commands = self.commands(result.stdout)
        self.assertEqual(len(commands), 12)
        baselines = [cmd for cmd in commands if "--default-only" in cmd]
        self.assertEqual(len(baselines), 4)
        self.assertEqual([cmd[cmd.index("--perf-mode") + 1] for cmd in baselines],
                         ["record", "none", "record", "none"])
        direct = [cmd for cmd in commands if "--policy-loader" in cmd]
        paths = [Path(cmd[cmd.index("--output-dir") + 1]).relative_to(self.output).parts[:4] for cmd in direct]
        self.assertEqual(paths, [("a", policy, "repeat" + str(iteration), mode)
                                 for policy in ("s3fifo", "fifo") for iteration in (1, 2)
                                 for mode in ("perf", "no_perf")])
        self.assertIn("SKIP_MISSING", result.stderr)
        self.assertFalse(self.output.exists())

    def test_default_repetitions_one(self):
        result = self.run_cmd(self.total())
        commands = self.commands(result.stdout)
        self.assertEqual(len(commands), 2)
        self.assertIn("--default-only", commands[0])
        self.assertIn("--policy-loader", commands[1])
        self.assertTrue(all(command[command.index("--perf-mode") + 1] == "none"
                            for command in commands))

    def test_total_no_perf_ignores_enabled_perf_mode(self):
        result = self.run_cmd(self.total("test_perf=false,true", "perf_mode=both", "skip_baseline=true"))
        commands = self.commands(result.stdout)
        self.assertEqual([cmd[cmd.index("--perf-mode") + 1] for cmd in commands], ["none", "both"])
        self.assertTrue(all("--default-only" not in cmd for cmd in commands))

    def test_total_invalid_monitoring_options(self):
        for arg in ("test_perf=true,true", "test_perf=false,", "test_perf=maybe", "perf_mode=none",
                    "skip_baseline=maybe"):
            with self.subTest(arg=arg):
                self.run_cmd(self.total(arg), code=2)
        self.assertFalse(self.output.exists())

    def test_cap_skips_instead_of_clamping(self):
        result = self.run_cmd(self.single("max_cgroup_bytes=12884901888"))
        self.assertIn("SKIP_CAP", result.stderr)
        self.assertFalse(self.commands(result.stdout))
        self.run_cmd(self.total("max_cgroup_bytes=12884901888"), code=2)

    def test_missing_wss_and_duplicate_rows_are_errors(self):
        self.run_cmd(self.single(trace="unknown"), code=2)
        self.wss.write_text("trace,wss_bytes\na,1\na,2\n")
        self.run_cmd(self.single(), code=2)
        self.assertFalse(self.output.exists())

    def test_invalid_options(self):
        for arg in ("cgroup_pct=0", "cgroup_pct=NaN", "test_memory=maybe", "max_events=-1",
                    "perf_mode=invalid", "test_perf=maybe", "perf_frequency=0",
                    "runtime=5", "cache_cleanup=global", "scan_max_events=no"):
            with self.subTest(arg=arg):
                self.run_cmd(self.single(arg), code=2)
        self.assertFalse(self.output.exists())

    def test_missing_loaders_and_duplicate_policies(self):
        result = self.run_cmd(self.total("policies=arc,s3fifo"))
        self.assertIn("Missing standalone loader", result.stderr)
        self.assertEqual(len(self.commands(result.stdout)), 2)
        self.run_cmd(self.total("policies=arc"), code=2)
        self.run_cmd(self.total("policies=s3fifo,s3fifo"), code=2)
        self.run_cmd(self.single(policy="arc"), code=2)

    def test_fiu_and_baleen_layout(self):
        for dataset, filename, pattern in (("fiu", "mail.1.blkparse", "*.blkparse"),
                                           ("baleen", "full.trace.0", "full.trace*")):
            with self.subTest(dataset=dataset):
                (self.data / f"{dataset}_wss.csv").write_text("trace,wss_bytes\na,104857600\n")
                directory = self.data / "a"
                directory.mkdir(exist_ok=True)
                (directory / filename).write_text("fixture\n")
                result = self.run_cmd(self.single(dataset=dataset))
                cmd = self.commands(result.stdout)[0]
                self.assertEqual(cmd[cmd.index("--trace-glob") + 1], pattern)
                self.assertEqual(cmd[cmd.index("--trace-dir") + 1], str(directory))
                self.assertEqual(cmd[cmd.index("--cgroup-sizes") + 1], "70M")

    def test_custom_wss_columns(self):
        self.wss.write_text("volume,footprint\na,1048576\n")
        result = self.run_cmd(self.total("wss_trace_column=volume", "wss_bytes_column=footprint"))
        self.assertIn("--cgroup-sizes 1M", result.stdout)

    def test_existing_results_not_overwritten(self):
        self.output.mkdir()
        sentinel = self.output / "preserve.txt"
        sentinel.write_text("keep")
        self.run_cmd(self.single(), code=2)
        self.run_cmd(self.total(), code=2)
        self.assertEqual(sentinel.read_text(), "keep")

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_mocked_total_outputs_and_baseline_reference(self):
        self.run_cmd(self.total("policies=s3fifo,fifo", "repetitions=2", "test_perf=true,false",
                                "skip_baseline=false", dry=False))
        for iteration in (1, 2):
            for mode in ("perf", "no_perf"):
                first = self.output / f"a/s3fifo/repeat{iteration}/{mode}"
                second = self.output / f"a/fifo/repeat{iteration}/{mode}"
                self.assertEqual(len(json.loads((first / "results.json").read_text())), 2)
                self.assertEqual(len(json.loads((second / "results.json").read_text())), 1)
                self.assertEqual((second / "baseline_source.txt").read_text().strip(), str(first / "results.json"))
                metadata = json.loads((second / "wss.json").read_text())
                self.assertEqual(metadata["cgroup_bytes"], 15268315136)
                self.assertTrue((first / "command.sh").exists())

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_skipped_baselines_have_no_fabricated_reference(self):
        self.run_cmd(self.total("policies=s3fifo,fifo", "test_perf=true,false",
                                "skip_baseline=true", dry=False))
        self.assertFalse(list(self.output.rglob("baseline_source.txt")))
        results = list(self.output.rglob("results.json"))
        self.assertEqual(len(results), 4)
        for path in results:
            rows = json.loads(path.read_text())
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["config"]["policy_mode"], "direct")

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_failure_stops_total(self):
        self.env["FAIL_STAGE"] = "direct"
        self.run_cmd(self.total("policies=s3fifo,fifo", "skip_baseline=false", dry=False), code=7)
        self.assertFalse((self.output / "a/fifo").exists())
        first = self.output / "a/s3fifo/repeat1/no_perf"
        self.assertEqual(len(json.loads((first / "results.json").read_text())), 1)

    @unittest.skipUnless(os.geteuid() == 0, "shell runner requires root; benchmark remains mocked")
    def test_signal_reaches_owned_benchmark(self):
        self.env.update(WAIT_FOR_SIGNAL="1", READY_FILE=str(self.root / "ready"), STOPPED_FILE=str(self.root / "stopped"))
        process = subprocess.Popen(self.total(dry=False), stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env)
        try:
            deadline = time.monotonic() + 10
            while not (self.root / "ready").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((self.root / "ready").exists())
            process.terminate()
            process.communicate(timeout=10)
            self.assertEqual(process.returncode, 143)
            self.assertTrue((self.root / "stopped").exists())
            self.assertEqual(self.mglru.read_text(), "0x0007\n")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()


if __name__ == "__main__":
    unittest.main()
