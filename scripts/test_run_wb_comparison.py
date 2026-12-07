"""Integration checks for the repeatable white-box experiment runner."""

import hashlib
import json
import importlib.util
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("run-wb-comparison.py")


def load_runner_module():
    """Load run-wb-comparison.py as a module for unit tests."""
    spec = importlib.util.spec_from_file_location("run_wb_comparison", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def find_free_even_port(start=41100):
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


class ControllerWarningTest(unittest.TestCase):
    """Check that controller errors are visible even after a zero EvoMaster exit."""

    def test_dynamodb_serialization_failure_is_reported(self):
        """A DynamoDB request serialization error warns about incomplete coverage."""
        module = load_runner_module()
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "controller.log"
            log.write_text("java.io.NotSerializableException: "
                           "software.amazon.awssdk.services.dynamodb.model.QueryRequest\n")
            self.assertIn("coverage may be incomplete", module.controller_warnings(log)[0])


class ArtifactVerificationTest(unittest.TestCase):
    """Verify SHA-256 manifest checking and cross-run binary consistency."""

    def test_checksums_file_supports_json_and_sha256sum_formats(self):
        """Both JSON and sha256sum manifests verify EvoMaster and SUT jars."""
        module = load_runner_module()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            em_jar = root / "evomaster.jar"
            agent_jar = root / "evomaster-agent.jar"
            runner_jar = root / "croatia-evomaster-runner.jar"
            sut_jar = root / "croatia-sut.jar"
            em_jar.write_bytes(b"evomaster-release-2026")
            agent_jar.write_bytes(b"agent-release-2026")
            runner_jar.write_bytes(b"croatia-runner-modric")
            sut_jar.write_bytes(b"croatia-sut-zagreb")

            fp = module.collect_artifact_fingerprints(
                em_jar, agent_jar, {"croatia": (sut_jar, runner_jar)}
            )
            self.assertEqual(
                hashlib.sha256(b"croatia-sut-zagreb").hexdigest().upper(),
                fp["apps"]["croatia"]["sut_jar"]["sha256"],
            )

            json_manifest = root / "checksums.json"
            json_manifest.write_text(json.dumps({
                "evomaster.jar": fp["evomaster_jar"]["sha256"].lower(),
                "evomaster-agent.jar": fp["agent_jar"]["sha256"],
                "croatia-evomaster-runner.jar": fp["apps"]["croatia"]["runner_jar"]["sha256"],
                "croatia-sut.jar": fp["apps"]["croatia"]["sut_jar"]["sha256"],
            }), encoding="utf-8")
            module.verify_artifacts_against_checksums(fp, json_manifest)

            text_manifest = root / "checksums.sha256"
            text_manifest.write_text(
                "# World Cup baseline checksums\n"
                f"{fp['evomaster_jar']['sha256']}  evomaster.jar\n"
                f"{fp['agent_jar']['sha256']} *evomaster-agent.jar\n"
                f"{fp['apps']['croatia']['runner_jar']['sha256']}  croatia-evomaster-runner.jar\n"
                f"{fp['apps']['croatia']['sut_jar']['sha256']}  croatia-sut.jar\n",
                encoding="utf-8",
            )
            module.verify_artifacts_against_checksums(fp, text_manifest)

            bad_manifest = root / "bad.json"
            bad_manifest.write_text(json.dumps({
                "evomaster.jar": "0" * 64,
                "evomaster-agent.jar": fp["agent_jar"]["sha256"],
                "croatia-evomaster-runner.jar": fp["apps"]["croatia"]["runner_jar"]["sha256"],
            }), encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                module.verify_artifacts_against_checksums(fp, bad_manifest)
            message = str(ctx.exception)
            self.assertIn("evomaster.jar", message)
            self.assertIn("missing checksum entry for croatia-sut.jar", message)

    def test_existing_run_consistency_detects_changed_evomaster_or_sut_jar(self):
        """A changed runner, SUT, or EvoMaster jar fails fast against completed runs."""
        module = load_runner_module()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            out = root / "results"
            em_jar = root / "evomaster.jar"
            agent_jar = root / "evomaster-agent.jar"
            runner_jar = root / "spain-evomaster-runner.jar"
            sut_jar = root / "spain-sut.jar"
            em_jar.write_bytes(b"em-v1")
            agent_jar.write_bytes(b"agent-v1")
            runner_jar.write_bytes(b"spain-runner-v1")
            sut_jar.write_bytes(b"spain-sut-v1")

            fp_v1 = module.collect_artifact_fingerprints(
                em_jar, agent_jar, {"spain": (sut_jar, runner_jar)}
            )
            run_dir = out / "spain" / "cycle-001" / "no-ddb-heuristics"
            run_dir.mkdir(parents=True)
            (run_dir / "run.json").write_text(json.dumps({
                "app": "spain",
                "cycle": 1,
                "evomaster_exit_code": 0,
                "error": None,
                "artifacts": module.run_artifacts_metadata(
                    "spain", em_jar, agent_jar, runner_jar, sut_jar, fingerprints=fp_v1
                ),
            }), encoding="utf-8")

            # Identical jars pass cleanly.
            module.verify_artifacts_against_existing_runs(out, ["spain"], fp_v1)

            # A failed run with different artifacts should be ignored.
            failed_dir = out / "spain" / "cycle-002" / "no-ddb-heuristics"
            failed_dir.mkdir(parents=True)
            (failed_dir / "run.json").write_text(json.dumps({
                "app": "spain",
                "cycle": 2,
                "evomaster_exit_code": 1,
                "error": "boom",
                "artifacts": {"evomaster_jar": {"sha256": "F" * 64}},
            }), encoding="utf-8")
            module.verify_artifacts_against_existing_runs(out, ["spain"], fp_v1)

            # Replacing runner_jar fails fast.
            runner_jar.write_bytes(b"spain-runner-v2-contaminated")
            fp_v2 = module.collect_artifact_fingerprints(
                em_jar, agent_jar, {"spain": (sut_jar, runner_jar)}
            )
            with self.assertRaises(SystemExit) as ctx:
                module.verify_artifacts_against_existing_runs(out, ["spain"], fp_v2)
            self.assertIn("spain-evomaster-runner.jar", str(ctx.exception))
            self.assertIn("spain/cycle-001/no-ddb-heuristics", str(ctx.exception))

            # Replacing evomaster.jar fails fast even when running another app in the same output dir.
            runner_jar.write_bytes(b"spain-runner-v1")
            em_jar.write_bytes(b"em-v2")
            morocco_runner = root / "morocco-evomaster-runner.jar"
            morocco_sut = root / "morocco-sut.jar"
            morocco_runner.write_bytes(b"morocco-runner")
            morocco_sut.write_bytes(b"morocco-sut")
            fp_other = module.collect_artifact_fingerprints(
                em_jar, agent_jar, {"morocco": (morocco_sut, morocco_runner)}
            )
            with self.assertRaises(SystemExit) as ctx:
                module.verify_artifacts_against_existing_runs(out, ["morocco"], fp_other)
            self.assertIn("evomaster.jar", str(ctx.exception))


@unittest.skipUnless(all(shutil.which(tool) for tool in ("java", "javac", "jar")),
                     "a JDK is required")
class RunWbComparisonTest(unittest.TestCase):
    """Exercise real controller and EvoMaster subprocess lifecycles."""

    def _create_fake_jars(self, root, dist, apps):
        sources = {
            "Controller": """
                import java.net.ServerSocket;
                public class Controller {
                    public static void main(String[] args) throws Exception {
                        try (ServerSocket socket = new ServerSocket(Integer.parseInt(args[0]))) {
                            System.out.println("World Cup controller ready");
                            while (true) socket.accept().close();
                        }
                    }
                }
            """,
            "EvoMaster": """
                import java.nio.file.*;
                public class EvoMaster {
                    public static void main(String[] args) throws Exception {
                        String folder = null, statistics = null, seed = null, port = null;
                        for (String arg : args) {
                            if (arg.startsWith("--outputFolder=")) folder = arg.substring(15);
                            if (arg.startsWith("--statisticsFile=")) statistics = arg.substring(17);
                            if (arg.startsWith("--seed=")) seed = arg.substring(7);
                            if (arg.startsWith("--sutControllerPort=")) port = arg.substring(20);
                            System.out.println(arg);
                        }
                        try (java.net.Socket socket = new java.net.Socket("127.0.0.1", Integer.parseInt(port))) {
                            Files.createDirectories(Paths.get(folder));
                            Files.writeString(Paths.get(folder, "WorldCupTest.java"), "seed=" + seed);
                            Files.writeString(Paths.get(statistics), "seed\\n" + seed + "\\n");
                        }
                    }
                }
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

    def test_two_cycles_keep_three_modes_separate_with_the_same_seed(self):
        """Each World Cup cycle runs three DynamoDB modes without extraPhaseBudgetPercentage."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            dist.mkdir()
            self._create_fake_jars(root, dist, ["world-cup"])

            missing_java = subprocess.run([
                sys.executable, str(SCRIPT), "--app", "world-cup", "--runs", "1",
                "--dist", str(dist), "--output-dir", str(root / "invalid"),
                "--java", str(root / "missing-java.exe"),
            ], capture_output=True, text=True)
            self.assertIn("Java executable for --java was not found", missing_java.stderr)
            self.assertFalse((root / "invalid").exists())

            library_jar = dist / "evomaster-core.jar"
            subprocess.run(["jar", "cf", str(library_jar), "-C", str(root), "EvoMaster.class"],
                           check=True, capture_output=True, text=True)
            non_executable = subprocess.run([
                sys.executable, str(SCRIPT), "--app", "world-cup", "--runs", "1",
                "--dist", str(dist), "--output-dir", str(root / "invalid"),
                "--evomaster-jar", str(library_jar),
            ], capture_output=True, text=True)
            self.assertIn("EvoMaster jar is not executable", non_executable.stderr)
            self.assertFalse((root / "invalid").exists())

            # Non-executable SUT runner jar must also be rejected before starting.
            bad_runner_dist = root / "bad_runner_dist"
            shutil.copytree(dist, bad_runner_dist)
            subprocess.run(["jar", "cf", str(bad_runner_dist / "world-cup-evomaster-runner.jar"),
                            "-C", str(root), "Controller.class"],
                           check=True, capture_output=True, text=True)
            non_exec_runner = subprocess.run([
                sys.executable, str(SCRIPT), "--app", "world-cup", "--runs", "1",
                "--dist", str(bad_runner_dist), "--output-dir", str(root / "invalid"),
            ], capture_output=True, text=True)
            self.assertIn("SUT runner jar is not executable", non_exec_runner.stderr)
            self.assertFalse((root / "invalid").exists())

            base_port = find_free_even_port()
            result = subprocess.run([
                sys.executable, str(SCRIPT), "--app", "world-cup", "--runs", "2",
                "--seed", "2026", "--dist", str(dist), "--output-dir", str(root / "raw"),
                "--controller-port", str(base_port), "--startup-timeout", "10",
            ], capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)
            self.assertIn("[Artifacts] evomaster.jar=", result.stdout)
            expected_em_sha = hashlib.sha256((dist / "evomaster.jar").read_bytes()).hexdigest().upper()
            expected_runner_sha = hashlib.sha256((dist / "world-cup-evomaster-runner.jar").read_bytes()).hexdigest().upper()
            modes = {
                "no-ddb-heuristics": (False, False, False, False),
                "ddb-heuristics-no-insertions": (True, True, True, False),
                "ddb-heuristics-with-insertions": (True, True, True, True),
            }
            option_names = ("instrumentMR_DYNAMODB", "heuristicsForDynamoDb",
                            "extractDynamoDbExecutionInfo", "generateDynamoDbData")
            for number in (1, 2):
                cycle_dir = root / "raw" / "world-cup" / f"cycle-{number:03d}"
                self.assertEqual(set(modes), {folder.name for folder in cycle_dir.iterdir()})
                for mode_name, expected_flags in modes.items():
                    run = cycle_dir / mode_name
                    metadata = json.loads((run / "run.json").read_text(encoding="utf-8"))
                    self.assertEqual(number, metadata["cycle"])
                    self.assertEqual(mode_name, metadata["mode"])
                    self.assertEqual(2026, metadata["seed"])
                    self.assertNotIn("extra_phase_budget_percentage", metadata)
                    self.assertFalse(any("extraPhaseBudget" in arg for arg in metadata["evomaster_command"]))
                    self.assertEqual(0, metadata["evomaster_exit_code"])
                    self.assertEqual([], metadata["warnings"])
                    self.assertEqual(expected_em_sha, metadata["artifacts"]["evomaster_jar"]["sha256"])
                    self.assertEqual(expected_runner_sha, metadata["artifacts"]["runner_jar"]["sha256"])
                    self.assertEqual("world-cup-sut.jar", metadata["artifacts"]["sut_jar"]["filename"])
                    self.assertIn("seed=2026", (run / "tests" / "WorldCupTest.java").read_text())
                    self.assertEqual("seed\n2026\n", (run / "statistics.csv").read_text())
                    log = (run / "evomaster.log").read_text()
                    self.assertNotIn("extraPhaseBudget", log)
                    for option, enabled in zip(option_names, expected_flags):
                        self.assertIn(f"--{option}={str(enabled).lower()}", log)
                    self.assertIn("World Cup controller ready", (run / "controller.log").read_text())

            appended = subprocess.run([
                sys.executable, str(SCRIPT), "--app", "world-cup", "--runs", "1",
                "--dist", str(dist), "--output-dir", str(root / "raw"),
                "--controller-port", str(base_port), "--startup-timeout", "10",
            ], capture_output=True, text=True, timeout=30)
            self.assertEqual(0, appended.returncode, appended.stdout + appended.stderr)
            random_seeds = set()
            for mode_name in modes:
                run = root / "raw" / "world-cup" / "cycle-003" / mode_name
                metadata = json.loads((run / "run.json").read_text(encoding="utf-8"))
                self.assertTrue(1 <= metadata["seed"] < 2**63)
                self.assertIn(f"--seed={metadata['seed']}", metadata["evomaster_command"])
                self.assertFalse(any("extraPhaseBudget" in arg for arg in metadata["evomaster_command"]))
                random_seeds.add(metadata["seed"])
            self.assertEqual(1, len(random_seeds))

    def test_parallel_multi_app_allocates_free_ports_and_preserves_cycle_seeds(self):
        """Parallel mode executes multiple apps and modes concurrently without port collisions."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dist = root / "dist"
            dist.mkdir()
            apps = ["world-cup", "copa-america"]
            self._create_fake_jars(root, dist, apps)

            base_port = find_free_even_port(41300)
            # Occupy base_port so the allocator must skip it cleanly.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
                occupied.bind(("127.0.0.1", base_port))
                occupied.listen(1)
                result = subprocess.run([
                    sys.executable, str(SCRIPT),
                    "--app", "world-cup", "copa-america",
                    "--runs", "1", "--jobs", "3",
                    "--dist", str(dist), "--output-dir", str(root / "parallel"),
                    "--controller-port", str(base_port), "--startup-timeout", "10",
                ], capture_output=True, text=True, timeout=60)
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)

            modes = (
                "no-ddb-heuristics",
                "ddb-heuristics-no-insertions",
                "ddb-heuristics-with-insertions",
            )
            for app in apps:
                seeds = set()
                for mode_name in modes:
                    run = root / "parallel" / app / "cycle-001" / mode_name
                    metadata = json.loads((run / "run.json").read_text(encoding="utf-8"))
                    self.assertEqual(app, metadata["app"])
                    self.assertEqual(0, metadata["evomaster_exit_code"])
                    self.assertEqual([], metadata["warnings"])
                    self.assertNotEqual(base_port, metadata["controller_port"])
                    self.assertEqual(metadata["controller_port"] + 1, metadata["sut_port"])
                    self.assertIn(f"seed={metadata['seed']}",
                                  (run / "tests" / "WorldCupTest.java").read_text())
                    seeds.add(metadata["seed"])
                self.assertEqual(1, len(seeds))


if __name__ == "__main__":
    unittest.main()
