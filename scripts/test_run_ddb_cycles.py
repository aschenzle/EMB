"""Tests for the resumable barrier-free parallel multi-cycle DynamoDB runner."""

import _thread
import hashlib
import importlib.util
import json
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("run-ddb-cycles.py")


def find_free_even_port(start=42100):
    """Pick an unused consecutive pair of TCP ports for test runs."""
    port = start
    while port < 49000:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s1, \
                 socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s2:
                s1.bind(("127.0.0.1", port))
                s2.bind(("127.0.0.1", port + 1))
                return port
        except OSError:
            port += 2
    raise RuntimeError("No free test port pair found")


@unittest.skipUnless(all(shutil.which(tool) for tool in ("java", "javac", "jar")),
                     "a JDK is required")
class RunDdbCyclesTest(unittest.TestCase):
    """Exercise barrier-free pooling, --start-cycle, unique seeds, ETA, and resume cleanup."""

    def _create_fake_jars(self, root, dist, apps, sleep_ms=0, fail_when_generate_ddb=False):
        fail_snippet = ""
        if fail_when_generate_ddb:
            fail_snippet = (
                'if ("true".equals(generateDdb)) { '
                'System.err.println("SIMULATED_EVOMASTER_CRASH"); '
                'System.exit(1); }'
            )
        sources = {
            "Controller": """
                import java.net.ServerSocket;
                public class Controller {
                    public static void main(String[] args) throws Exception {
                        try (ServerSocket socket = new ServerSocket(Integer.parseInt(args[0]))) {
                            System.out.println("controller ready");
                            while (true) socket.accept().close();
                        }
                    }
                }
            """,
            "EvoMaster": f"""
                import java.nio.file.*;
                public class EvoMaster {{
                    public static void main(String[] args) throws Exception {{
                        String folder = null, statistics = null, seed = null, port = null, maxTime = null, generateDdb = "false";
                        for (String arg : args) {{
                            if (arg.startsWith("--outputFolder=")) folder = arg.substring(15);
                            if (arg.startsWith("--statisticsFile=")) statistics = arg.substring(17);
                            if (arg.startsWith("--seed=")) seed = arg.substring(7);
                            if (arg.startsWith("--sutControllerPort=")) port = arg.substring(20);
                            if (arg.startsWith("--maxTime=")) maxTime = arg.substring(10);
                            if (arg.startsWith("--generateDynamoDbData=")) generateDdb = arg.substring(23);
                        }}
                        try (java.net.Socket socket = new java.net.Socket("127.0.0.1", Integer.parseInt(port))) {{
                            if ({sleep_ms} > 0) Thread.sleep({sleep_ms});
                            {fail_snippet}
                            Files.createDirectories(Paths.get(folder));
                            Files.writeString(Paths.get(folder, "GeneratedTest.java"),
                                "seed=" + seed + ";maxTime=" + maxTime);
                            Files.writeString(Paths.get(statistics), "seed\\n" + seed + "\\n");
                            System.out.println("done");
                        }}
                    }}
                }}
            """,
        }
        for name, source in sources.items():
            (root / f"{name}.java").write_text(source, encoding="utf-8")
            subprocess.run(["javac", str(root / f"{name}.java")], check=True,
                           capture_output=True, text=True)
        subprocess.run(["jar", "cfe", str(dist / "evomaster.jar"), "EvoMaster",
                        "-C", str(root), "EvoMaster.class"],
                       check=True, capture_output=True, text=True)
        for app in apps:
            subprocess.run(["jar", "cfe", str(dist / f"{app}-evomaster-runner.jar"), "Controller",
                            "-C", str(root), "Controller.class"],
                           check=True, capture_output=True, text=True)
            (dist / f"{app}-sut.jar").touch()
        (dist / "evomaster-agent.jar").touch()

    def test_defaults_and_duration_parser(self):
        """Default CLI settings match 5 SUTs, 10 cycles from 1, 3600s, and 8 parallel jobs."""
        spec = importlib.util.spec_from_file_location("run_ddb_cycles", SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        args = mod.parse_args([])
        self.assertEqual(
            ["gdpr-kv", "pn-mandate", "pn-paper-tracker", "arcane-dam-server", "reciter"],
            args.apps,
        )
        self.assertEqual(10, args.cycles)
        self.assertEqual(1, args.start_cycle)
        self.assertEqual("3600s", args.max_time)
        self.assertEqual(3600.0, args.max_time_sec)
        self.assertEqual(8, args.jobs)
        self.assertIsNone(args.checksums_file)
        self.assertFalse(args.allow_artifact_mismatch)
        self.assertEqual(3600.0, mod.parse_duration_seconds("1h"))
        self.assertEqual(5400.0, mod.parse_duration_seconds("1h30m"))

        offset_args = mod.parse_args(["--start-cycle", "6", "--cycles", "5"])
        self.assertEqual(6, offset_args.start_cycle)
        self.assertEqual(5, offset_args.cycles)

    def test_barrier_free_pool_start_cycle_seeds_eta_and_resume_cleanup(self):
        """Pool schedules across modes and cycles concurrently, honors --start-cycle, and resumes cleanly."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            out = root / "results"
            dist.mkdir()
            apps = ["argentina", "brazil"]
            self._create_fake_jars(root, dist, apps, sleep_ms=10000)

            base_port = find_free_even_port()
            first = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", *apps, "--start-cycle", "6", "--cycles", "2",
                "--jobs", "8", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--controller-port", str(base_port), "--startup-timeout", "20",
            ], capture_output=True, text=True, timeout=180)
            self.assertEqual(0, first.returncode, first.stdout + first.stderr)

            # Verify pool banner, cycle range, and that barriers were broken across both modes and cycles.
            self.assertIn("cycles=cycle-006..cycle-007 (2 cycle(s))", first.stdout)
            self.assertIn("workers=8", first.stdout)
            self.assertIn("Expected completion:", first.stdout)
            self.assertIn("[Cycle 006] Completed all 2 SUTs across all 3 modes.", first.stdout)
            self.assertIn("[Cycle 007] Completed all 2 SUTs across all 3 modes.", first.stdout)

            active = 0
            peak_active = 0
            for line in first.stdout.splitlines():
                if line.startswith("  START "):
                    active += 1
                    peak_active = max(peak_active, active)
                elif line.startswith("  DONE  "):
                    active -= 1
            self.assertGreaterEqual(peak_active, 7, f"Expected >=7 concurrent workers, saw {peak_active}\n{first.stdout}")

            first_done_pos = first.stdout.find("  DONE  ")
            self.assertGreater(first_done_pos, 0)
            starts_before_first_done = first.stdout[:first_done_pos]
            self.assertIn("cycle-006 ddb-heuristics-no-insertions", starts_before_first_done)
            self.assertIn("cycle-006 ddb-heuristics-with-insertions", starts_before_first_done)
            self.assertIn("cycle-007 no-ddb-heuristics", starts_before_first_done)

            # Verify only cycle-006 and cycle-007 were created, with 12 mutually distinct seeds and no extraPhaseBudget.
            self.assertFalse((out / "argentina" / "cycle-001").exists())
            all_seeds = []
            modes = ("no-ddb-heuristics", "ddb-heuristics-no-insertions", "ddb-heuristics-with-insertions")
            for cycle in ("cycle-006", "cycle-007"):
                for app in apps:
                    for mode in modes:
                        meta = json.loads((out / app / cycle / mode / "run.json").read_text())
                        self.assertFalse(any("extraPhaseBudget" in arg for arg in meta["evomaster_command"]))
                        all_seeds.append(meta["seed"])
            self.assertEqual(len(apps) * 2 * len(modes), len(set(all_seeds)))

            # Simulate interruption during cycle-007:
            # 1) Mark an untouched completed run with a sentinel file to verify it is NOT overwritten.
            sentinel = out / "argentina" / "cycle-007" / "no-ddb-heuristics" / "SENTINEL.txt"
            sentinel.write_text("keep-me", encoding="utf-8")
            a_seed_before = json.loads((out / "argentina" / "cycle-007" / "no-ddb-heuristics" / "run.json").read_text())["seed"]
            # 2) Corrupt brazil's mode 2 into a partial artifact with a leftover file.
            partial_dir = out / "brazil" / "cycle-007" / "ddb-heuristics-no-insertions"
            (partial_dir / "statistics.csv").unlink()
            stale_file = partial_dir / "PARTIAL_STALE.tmp"
            stale_file.write_text("stale", encoding="utf-8")
            # 3) Remove argentina's mode 3 completely as not-yet-started.
            shutil.rmtree(out / "argentina" / "cycle-007" / "ddb-heuristics-with-insertions")

            resumed = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", *apps, "--start-cycle", "6", "--cycles", "2",
                "--jobs", "8", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--controller-port", str(base_port), "--startup-timeout", "20",
            ], capture_output=True, text=True, timeout=90)
            self.assertEqual(0, resumed.returncode, resumed.stdout + resumed.stderr)
            self.assertIn("[Cycle 006] Already completed", resumed.stdout)
            self.assertIn("Removed partial run directory:", resumed.stdout)
            self.assertIn("pending=2/12 run(s) (10 already complete)", resumed.stdout)
            self.assertIn("[measured avg of 12 run(s)]", resumed.stdout)
            self.assertTrue(sentinel.is_file(), "Completed run was unexpectedly overwritten")
            self.assertFalse(stale_file.exists(), "Stale partial artifact was not cleaned up")
            self.assertEqual(
                a_seed_before,
                json.loads((out / "argentina" / "cycle-007" / "no-ddb-heuristics" / "run.json").read_text())["seed"],
            )

            resumed_seeds = [
                json.loads((out / app / cycle / mode / "run.json").read_text())["seed"]
                for cycle in ("cycle-006", "cycle-007")
                for app in apps
                for mode in modes
            ]
            self.assertEqual(len(apps) * 2 * len(modes), len(set(resumed_seeds)))

    def test_artifact_checksums_and_resume_mismatch_detection(self):
        """--checksums-file verifies jars and resume rejects mismatched SUT jars unless overridden."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            out = root / "results"
            dist.mkdir()
            self._create_fake_jars(root, dist, ["france"], sleep_ms=100)
            (dist / "france-sut.jar").write_bytes(b"france-sut-mbappe-v1")

            checksums = root / "checksums.json"
            checksums.write_text(json.dumps({
                name: hashlib.sha256((dist / name).read_bytes()).hexdigest().upper()
                for name in ("evomaster.jar", "evomaster-agent.jar",
                             "france-evomaster-runner.jar", "france-sut.jar")
            }), encoding="utf-8")

            base_port = find_free_even_port(45100)
            first = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", "france", "--start-cycle", "1", "--cycles", "1",
                "--jobs", "3", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--checksums-file", str(checksums),
                "--controller-port", str(base_port), "--startup-timeout", "15",
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(0, first.returncode, first.stdout + first.stderr)
            self.assertIn("[Artifacts] evomaster.jar=", first.stdout)

            meta1 = json.loads((out / "france" / "cycle-001" / "no-ddb-heuristics" / "run.json").read_text())
            v1_sut_sha = hashlib.sha256(b"france-sut-mbappe-v1").hexdigest().upper()
            self.assertEqual(v1_sut_sha, meta1["artifacts"]["sut_jar"]["sha256"])

            # Mutating france-sut.jar must fail both --checksums-file and cross-cycle consistency checks.
            (dist / "france-sut.jar").write_bytes(b"france-sut-griezmann-v2")

            bad_manifest = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", "france", "--start-cycle", "2", "--cycles", "1",
                "--jobs", "3", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--checksums-file", str(checksums),
                "--controller-port", str(base_port), "--startup-timeout", "15",
            ], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(0, bad_manifest.returncode)
            self.assertIn("Artifact checksum verification failed", bad_manifest.stderr)
            self.assertIn("france-sut.jar", bad_manifest.stderr)
            self.assertFalse((out / "france" / "cycle-002").exists())

            mismatch = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", "france", "--start-cycle", "2", "--cycles", "1",
                "--jobs", "3", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--controller-port", str(base_port), "--startup-timeout", "15",
            ], capture_output=True, text=True, timeout=30)
            self.assertNotEqual(0, mismatch.returncode)
            self.assertIn("Artifact consistency check failed", mismatch.stderr)
            self.assertIn("france-sut.jar", mismatch.stderr)
            self.assertFalse((out / "france" / "cycle-002").exists())

            override = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", "france", "--start-cycle", "2", "--cycles", "1",
                "--jobs", "3", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--allow-artifact-mismatch",
                "--controller-port", str(base_port), "--startup-timeout", "15",
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(0, override.returncode, override.stdout + override.stderr)
            meta2 = json.loads((out / "france" / "cycle-002" / "no-ddb-heuristics" / "run.json").read_text())
            v2_sut_sha = hashlib.sha256(b"france-sut-griezmann-v2").hexdigest().upper()
            self.assertEqual(v2_sut_sha, meta2["artifacts"]["sut_jar"]["sha256"])

    def test_failed_run_archives_logs_before_cleanup(self):
        """A non-zero EvoMaster exit cleans the partial run dir while archiving its logs under _failed_logs."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            out = root / "results"
            dist.mkdir()
            apps = ["uruguay"]
            self._create_fake_jars(root, dist, apps, sleep_ms=200, fail_when_generate_ddb=True)

            base_port = find_free_even_port(44100)
            run = subprocess.run([
                sys.executable, str(SCRIPT),
                "--app", *apps, "--start-cycle", "10", "--cycles", "1",
                "--jobs", "3", "--max-time", "5s",
                "--dist", str(dist), "--output-dir", str(out),
                "--controller-port", str(base_port), "--startup-timeout", "15",
            ], capture_output=True, text=True, timeout=90)
            self.assertNotEqual(0, run.returncode)
            self.assertIn("logs saved to", run.stderr)
            self.assertFalse((out / "uruguay" / "cycle-010" / "ddb-heuristics-with-insertions").exists())
            self.assertTrue((out / "uruguay" / "cycle-010" / "no-ddb-heuristics" / "statistics.csv").is_file())

            archived = list((out / "_failed_logs").glob("uruguay_cycle-010_ddb-heuristics-with-insertions_*"))
            self.assertEqual(1, len(archived), f"Expected 1 archived failure dir, got {archived}")
            em_log = archived[0] / "evomaster.log"
            self.assertTrue(em_log.is_file())
            self.assertIn("SIMULATED_EVOMASTER_CRASH", em_log.read_text(encoding="utf-8"))
            self.assertTrue((archived[0] / "controller.log").is_file())
            self.assertTrue((archived[0] / "run.json").is_file())

    def test_interrupt_stops_workers_and_cleans_partial_artifacts(self):
        """KeyboardInterrupt mid-pool stops child processes promptly and cleans partial dirs."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            out = root / "results"
            dist.mkdir()
            apps = ["argentina", "brazil"]
            self._create_fake_jars(root, dist, apps, sleep_ms=20000)

            base_port = find_free_even_port(43100)
            spec = importlib.util.spec_from_file_location("run_ddb_cycles", SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            def trigger_sigint():
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if all((out / app / "cycle-001" / "no-ddb-heuristics" / "evomaster.log").exists()
                           for app in apps):
                        time.sleep(0.3)
                        _thread.interrupt_main()
                        return
                    time.sleep(0.1)

            watcher = threading.Thread(target=trigger_sigint, daemon=True)
            watcher.start()
            t0 = time.monotonic()
            with self.assertRaises(SystemExit) as ctx:
                mod.main([
                    "--app", *apps, "--cycles", "1", "--jobs", "2", "--max-time", "20s",
                    "--dist", str(dist), "--output-dir", str(out),
                    "--controller-port", str(base_port), "--startup-timeout", "10",
                ])
            elapsed = time.monotonic() - t0
            self.assertEqual(130, ctx.exception.code)
            self.assertLess(elapsed, 12.0, "Interrupt waited too long instead of stopping workers")
            for app in apps:
                partial = out / app / "cycle-001" / "no-ddb-heuristics"
                self.assertFalse(partial.exists(), f"Partial dir remained after interrupt: {partial}")


if __name__ == "__main__":
    unittest.main()
