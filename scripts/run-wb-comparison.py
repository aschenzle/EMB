#!/usr/bin/env python3
"""Run repeatable white-box EvoMaster experiments against one or more dist SUTs.

Example (requires the SUT, controller, agent, and EvoMaster CLI jars):
    python scripts/run-wb-comparison.py --app gdpr-kv --runs 3 \
        --evomaster-jar /path/to/evomaster.jar

Multiple apps and parallel workers are also supported:
    python scripts/run-wb-comparison.py --app gdpr-kv pn-paper-tracker \
        --runs 3 --jobs 2 --evomaster-jar /path/to/evomaster.jar

Each cycle runs all three DynamoDB modes with the same seed. Without --seed,
each cycle gets a different randomly generated seed. Each mode retains
EvoMaster's generated tests and statistics, plus raw process logs and SHA-256
fingerprints for EvoMaster, the instrumentation agent, and the SUT jars.
"""

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
import zipfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
SHA256_HEX = re.compile(r"^[0-9a-fA-F]{64}$")


@dataclass(frozen=True)
class Mode:
    """Describe one DynamoDB configuration for a comparable run."""

    name: str
    instrument_dynamodb: bool
    dynamodb_heuristics: bool
    extract_dynamodb_execution_info: bool
    generate_dynamodb_data: bool


@dataclass(frozen=True)
class RunTask:
    """Describe one scheduled mode execution for an application cycle."""

    app: str
    cycle_index: int
    cycle_number: int
    seed: int
    mode: Mode
    run_dir: Path
    sut_jar: Path
    runner_jar: Path


MODES = (
    Mode("no-ddb-heuristics", False, False, False, False),
    Mode("ddb-heuristics-no-insertions", True, True, True, False),
    Mode("ddb-heuristics-with-insertions", True, True, True, True),
)


def positive_int(value):
    """Parse a strictly positive command-line integer."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def normalize_apps(raw_apps):
    """Flatten comma-separated or repeated --app values while preserving order."""
    apps = []
    seen = set()
    for entry in raw_apps:
        for item in entry.split(","):
            app = item.strip()
            if app and app not in seen:
                apps.append(app)
                seen.add(app)
    return apps


def parse_args():
    """Read experiment settings from the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, nargs="+",
                        help="application name(s), e.g. gdpr-kv pn-paper-tracker")
    parser.add_argument("--runs", type=positive_int, required=True,
                        help="number of three-mode comparison cycles")
    parser.add_argument("--seed", type=int,
                        help="fixed seed for every cycle (default: a random seed per cycle)")
    parser.add_argument("--dist", type=Path, default=PROJECT_DIR / "dist")
    parser.add_argument("--evomaster-jar", type=Path,
                        help="EvoMaster CLI jar (default: <dist>/evomaster.jar)")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_DIR / "results")
    parser.add_argument("--java", default="java", help="Java command for the controller and SUT")
    parser.add_argument("--em-java", help="Java command for EvoMaster (default: --java)")
    parser.add_argument("--controller-port", type=positive_int, default=40100)
    parser.add_argument("--auto-port", action="store_true",
                        help="automatically choose free controller/SUT ports starting at --controller-port")
    parser.add_argument("-j", "--jobs", type=positive_int, default=1,
                        help="number of concurrent runs to execute in parallel (default: 1)")
    parser.add_argument("--parallel", action="store_true",
                        help="run cycles/modes/apps in parallel (uses --jobs, defaulting to 2)")
    parser.add_argument("--startup-timeout", type=positive_int, default=300,
                        help="seconds to wait for the controller (default: 300)")
    parser.add_argument("--max-time", default="3600s", help="EvoMaster search budget (default: 3600s)")
    parser.add_argument("--checksums-file", type=Path,
                        help="JSON or sha256sum file specifying expected SHA-256 hashes for EvoMaster and SUT jars")
    parser.add_argument("--allow-artifact-mismatch", action="store_true",
                        help="allow running even if jar SHA-256 hashes differ from existing runs in --output-dir")
    parser.add_argument("--mode", nargs="+", choices=[m.name for m in MODES],
                        help="subset of modes to run (default: all 3 modes)")
    parser.add_argument("--em-arg", action="append", default=[],
                        help="extra CLI argument forwarded verbatim to EvoMaster (repeatable, e.g. --em-arg=--extraPhaseBudgetPercentage=0.1)")
    args = parser.parse_args()
    args.apps = normalize_apps(args.app)
    if not args.apps:
        parser.error("--app must specify at least one application name")
    for app in args.apps:
        if Path(app).name != app or app in (".", ".."):
            parser.error(f"--app entries must be single application names: {app}")
    if args.controller_port >= 65535:
        parser.error("--controller-port must leave room for the SUT port")
    if args.seed is not None and not 0 <= args.seed < 2**63:
        parser.error("--seed must be a non-negative signed 64-bit integer")
    if args.parallel and args.jobs == 1:
        args.jobs = 2
    selected_names = set(args.mode) if args.mode else None
    args.modes = tuple(m for m in MODES if selected_names is None or m.name in selected_names)
    return args


def stop_process(process):
    """Stop a process and its children, including a SUT launched by the controller."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    else:
        os.killpg(process.pid, signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def controller_available(port):
    """Check whether the local controller accepts TCP connections."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def port_bindable(port):
    """Check whether a local TCP port can be bound without reusing an active socket."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class PortAllocator:
    """Reserve non-overlapping (controller_port, sut_port) pairs for parallel workers."""

    def __init__(self, start_port):
        self._start_port = start_port
        self._lock = threading.Lock()
        self._reserved = set()

    def acquire(self):
        """Find and reserve a free even/odd port pair starting from start_port."""
        with self._lock:
            port = self._start_port
            while port < 65535:
                sut_port = port + 1
                if (port not in self._reserved and sut_port not in self._reserved
                        and not controller_available(port) and not controller_available(sut_port)
                        and port_bindable(port) and port_bindable(sut_port)):
                    self._reserved.add(port)
                    self._reserved.add(sut_port)
                    return port
                port += 2
            raise RuntimeError(f"No free controller/SUT port pair available from {self._start_port}")

    def release(self, port):
        """Release a previously reserved (controller_port, sut_port) pair."""
        with self._lock:
            self._reserved.discard(port)
            self._reserved.discard(port + 1)


def validate_java(command, option):
    """Report a missing Java executable before creating a run directory."""
    if shutil.which(command) is None:
        raise SystemExit(f"Java executable for {option} was not found: {command}")


def _validate_executable_jar(path, label, hint=""):
    """Require a valid jar with a Main-Class manifest entry."""
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8")
    except (OSError, KeyError, UnicodeError, zipfile.BadZipFile) as error:
        raise SystemExit(f"Invalid {label} {path}: {error}") from error
    if not any(line.lower().startswith("main-class:") for line in manifest.splitlines()):
        suffix = f" {hint}" if hint else ""
        raise SystemExit(f"{label} is not executable (no Main-Class): {path}.{suffix}")


def validate_evomaster_jar(path):
    """Require a self-executable EvoMaster jar rather than the Maven core library."""
    _validate_executable_jar(path, "EvoMaster jar", hint="Use core/target/evomaster.jar instead.")


def validate_runner_jar(path):
    """Require a self-executable SUT controller runner jar."""
    _validate_executable_jar(path, "SUT runner jar")


def file_sha256(path):
    """Compute the uppercase SHA-256 hex digest of a file."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest().upper()


def read_jar_build_jdk(path):
    """Extract Build-Jdk or Build-Jdk-Spec from a jar manifest when available."""
    try:
        if not zipfile.is_zipfile(path):
            return None
        with zipfile.ZipFile(path) as archive:
            if "META-INF/MANIFEST.MF" not in archive.namelist():
                return None
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8", errors="replace")
    except (OSError, KeyError, zipfile.BadZipFile):
        return None
    fallback = None
    for line in manifest.splitlines():
        lower = line.lower()
        if lower.startswith("build-jdk:"):
            return line.split(":", 1)[1].strip()
        if lower.startswith("build-jdk-spec:"):
            fallback = line.split(":", 1)[1].strip()
    return fallback


def artifact_info(path):
    """Return size, SHA-256, filename, and optional build JDK metadata for a jar."""
    jar_path = Path(path)
    info = {
        "filename": jar_path.name,
        "size_bytes": jar_path.stat().st_size,
        "sha256": file_sha256(jar_path),
    }
    build_jdk = read_jar_build_jdk(jar_path)
    if build_jdk:
        info["build_jdk"] = build_jdk
    return info


def collect_artifact_fingerprints(evomaster_jar, agent_jar, artifacts):
    """Fingerprint EvoMaster, agent, and every selected SUT runner/app jar once."""
    return {
        "evomaster_jar": artifact_info(evomaster_jar),
        "agent_jar": artifact_info(agent_jar),
        "apps": {
            app: {
                "runner_jar": artifact_info(runner_jar),
                "sut_jar": artifact_info(sut_jar),
            }
            for app, (sut_jar, runner_jar) in artifacts.items()
        },
    }


def run_artifacts_metadata(app, evomaster_jar, agent_jar, runner_jar, sut_jar, fingerprints=None):
    """Build the per-run artifacts block recorded in run.json."""
    if fingerprints is not None and app in fingerprints.get("apps", {}):
        app_fp = fingerprints["apps"][app]
        return {
            "evomaster_jar": dict(fingerprints["evomaster_jar"]),
            "agent_jar": dict(fingerprints["agent_jar"]),
            "runner_jar": dict(app_fp["runner_jar"]),
            "sut_jar": dict(app_fp["sut_jar"]),
        }
    return {
        "evomaster_jar": artifact_info(evomaster_jar),
        "agent_jar": artifact_info(agent_jar),
        "runner_jar": artifact_info(runner_jar),
        "sut_jar": artifact_info(sut_jar),
    }


def _normalize_sha256(value, label):
    """Validate and uppercase a 64-character SHA-256 hex digest."""
    if not isinstance(value, str) or not SHA256_HEX.fullmatch(value.strip()):
        raise SystemExit(f"Invalid SHA-256 digest for {label}: {value!r}")
    return value.strip().upper()


def load_expected_checksums(checksums_path):
    """Load expected jar SHA-256 hashes from a JSON or sha256sum text file."""
    path = Path(checksums_path)
    if not path.is_file():
        raise SystemExit(f"Checksums file not found: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SystemExit(f"Unable to read checksums file {path}: {error}") from error

    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            raise SystemExit(f"Invalid JSON checksums file {path}: {error}") from error
        if not isinstance(payload, dict):
            raise SystemExit(f"Checksums JSON must be an object mapping filenames to SHA-256 hashes: {path}")
        entries = payload.get("artifacts", payload) if isinstance(payload.get("artifacts"), dict) else payload
        expected = {}
        for name, entry in entries.items():
            digest = entry.get("sha256") if isinstance(entry, dict) else entry
            expected[Path(name).name] = _normalize_sha256(digest, name)
        if not expected:
            raise SystemExit(f"Checksums file is empty: {path}")
        return expected

    expected = {}
    for line_no, line in enumerate(raw.splitlines(), start=1):
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        parts = text.split(None, 1)
        if len(parts) != 2:
            raise SystemExit(f"Malformed checksum line {line_no} in {path}: {line!r}")
        digest_raw, name_raw = parts
        name = Path(name_raw.strip().lstrip("*")).name
        expected[name] = _normalize_sha256(digest_raw, f"{path}:{line_no} ({name})")
    if not expected:
        raise SystemExit(f"Checksums file is empty: {path}")
    return expected


def verify_artifacts_against_checksums(fingerprints, checksums_path):
    """Verify EvoMaster, agent, and selected SUT runner/app jars against expected SHA-256 hashes."""
    expected = load_expected_checksums(checksums_path)
    checks = [
        ("evomaster_jar", fingerprints["evomaster_jar"]),
        ("agent_jar", fingerprints["agent_jar"]),
    ]
    for app, app_fp in fingerprints["apps"].items():
        checks.append((f"{app} runner_jar", app_fp["runner_jar"]))
        checks.append((f"{app} sut_jar", app_fp["sut_jar"]))

    failures = []
    for label, info in checks:
        filename = info["filename"]
        expected_hash = expected.get(filename)
        if expected_hash is None:
            failures.append(f"missing checksum entry for {filename} ({label})")
        elif info["sha256"] != expected_hash:
            failures.append(
                f"{filename} ({label}) SHA-256 mismatch: expected {expected_hash}, got {info['sha256']}"
            )
    if failures:
        raise SystemExit(
            f"Artifact checksum verification failed against {checksums_path}:\n  - "
            + "\n  - ".join(failures)
        )


def verify_artifacts_against_existing_runs(output_dir, apps, fingerprints):
    """Fail fast if current jars differ from completed runs already stored in output_dir."""
    out = Path(output_dir)
    if not out.is_dir():
        return
    selected_apps = set(apps)
    mismatches = []
    seen_keys = set()

    for run_json in sorted(out.glob("*/cycle-*/*/run.json")):
        try:
            meta = json.loads(run_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if meta.get("evomaster_exit_code") != 0 or meta.get("error"):
            continue
        recorded = meta.get("artifacts")
        if not isinstance(recorded, dict):
            continue
        run_app = meta.get("app") or run_json.parent.parent.parent.name
        rel_run = f"{run_app}/{run_json.parent.parent.name}/{run_json.parent.name}"

        for role in ("evomaster_jar", "agent_jar"):
            rec_sha = (recorded.get(role) or {}).get("sha256")
            cur_info = fingerprints[role]
            if rec_sha and rec_sha.upper() != cur_info["sha256"]:
                key = (role, rec_sha.upper(), cur_info["sha256"])
                if key not in seen_keys:
                    seen_keys.add(key)
                    mismatches.append(
                        f"{cur_info['filename']} ({role}) differs from existing run {rel_run}: "
                        f"existing={rec_sha.upper()} current={cur_info['sha256']}"
                    )

        if run_app in selected_apps and run_app in fingerprints["apps"]:
            for role in ("runner_jar", "sut_jar"):
                rec_sha = (recorded.get(role) or {}).get("sha256")
                cur_info = fingerprints["apps"][run_app][role]
                if rec_sha and rec_sha.upper() != cur_info["sha256"]:
                    key = (run_app, role, rec_sha.upper(), cur_info["sha256"])
                    if key not in seen_keys:
                        seen_keys.add(key)
                        mismatches.append(
                            f"{cur_info['filename']} ({run_app} {role}) differs from existing run {rel_run}: "
                            f"existing={rec_sha.upper()} current={cur_info['sha256']}"
                        )

    if mismatches:
        raise SystemExit(
            "Artifact consistency check failed against existing completed runs in "
            f"{out} (pass --allow-artifact-mismatch to override):\n  - "
            + "\n  - ".join(mismatches)
        )


def format_artifact_summary(fingerprints):
    """Format a compact startup summary of verified EvoMaster and SUT jar fingerprints."""
    def _fmt(info):
        jdk = f" jdk={info['build_jdk']}" if info.get("build_jdk") else ""
        return f"{info['filename']}={info['sha256'][:12]} ({info['size_bytes']} B{jdk})"

    lines = [f"[Artifacts] {_fmt(fingerprints['evomaster_jar'])} | {_fmt(fingerprints['agent_jar'])}"]
    for app, app_fp in fingerprints["apps"].items():
        lines.append(f"  {app}: {_fmt(app_fp['runner_jar'])} | {_fmt(app_fp['sut_jar'])}")
    return "\n".join(lines)


def verify_and_fingerprint_artifacts(args, evomaster_jar, agent_jar, artifacts):
    """Validate jars, compute SHA-256 fingerprints, and verify checksums and output-dir consistency."""
    validate_evomaster_jar(evomaster_jar)
    for _, (_, runner_jar) in artifacts.items():
        validate_runner_jar(runner_jar)
    fingerprints = collect_artifact_fingerprints(evomaster_jar, agent_jar, artifacts)
    if getattr(args, "checksums_file", None):
        verify_artifacts_against_checksums(fingerprints, args.checksums_file)
    if not getattr(args, "allow_artifact_mismatch", False):
        verify_artifacts_against_existing_runs(args.output_dir, args.apps, fingerprints)
    print(format_artifact_summary(fingerprints), flush=True)
    return fingerprints


def controller_warnings(log_path):
    """Surface instrumentation failures that do not change EvoMaster's exit code."""
    if not log_path.exists():
        return []
    log = log_path.read_text(encoding="utf-8", errors="replace")
    if "NotSerializableException: software.amazon.awssdk.services.dynamodb.model." in log:
        return ["DynamoDB request serialization failed; coverage may be incomplete. "
                "See controller.log and statistics.csv."]
    return []


def run_once(args, app, cycle_number, seed, mode, run_dir, sut_jar, runner_jar,
             agent_jar, evomaster_jar, controller_port=None, stop_event=None,
             artifact_fingerprints=None):
    """Run one mode with the controller and EvoMaster in separate threads."""
    port = args.controller_port if controller_port is None else controller_port
    sut_port = port + 1
    run_dir.mkdir(parents=True)
    controller_command = [args.java, "-Dem.muteSUT=true",
                          f"-Devomaster.instrumentation.jar.path={agent_jar}",
                          "-jar", str(runner_jar), str(port),
                          str(sut_port), str(sut_jar),
                          str(args.startup_timeout), args.java]
    em_command = [args.em_java or args.java, "-jar", str(evomaster_jar),
                  "--blackBox=false", f"--sutControllerPort={port}",
                  f"--seed={seed}", "--stoppingCriterion=TIME",
                  f"--maxTime={args.max_time}",
                  f"--outputFolder={run_dir / 'tests'}",
                  "--writeStatistics=true",
                  f"--statisticsFile={run_dir / 'statistics.csv'}",
                  f"--instrumentMR_DYNAMODB={str(mode.instrument_dynamodb).lower()}",
                  f"--heuristicsForDynamoDb={str(mode.dynamodb_heuristics).lower()}",
                  f"--extractDynamoDbExecutionInfo={str(mode.extract_dynamodb_execution_info).lower()}",
                  f"--generateDynamoDbData={str(mode.generate_dynamodb_data).lower()}",
                  *list(getattr(args, "em_arg", None) or ())]
    artifacts_meta = run_artifacts_metadata(
        app, evomaster_jar, agent_jar, runner_jar, sut_jar,
        fingerprints=artifact_fingerprints,
    )
    metadata = {"app": app, "cycle": cycle_number, "mode": mode.name, "seed": seed,
                "controller_port": port, "sut_port": sut_port,
                "instrument_dynamodb": mode.instrument_dynamodb,
                "dynamodb_heuristics": mode.dynamodb_heuristics,
                "extract_dynamodb_execution_info": mode.extract_dynamodb_execution_info,
                "generate_dynamodb_data": mode.generate_dynamodb_data,
                "artifacts": artifacts_meta,
                "controller_command": controller_command, "evomaster_command": em_command}
    (run_dir / "run.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")

    ready = threading.Event()
    stop = threading.Event()
    failures = []
    exit_codes = {}

    def aborted():
        return stop.is_set() or (stop_event is not None and stop_event.is_set())

    def controller_worker():
        """Launch the controller, signal readiness, and own its cleanup."""
        try:
            with (run_dir / "controller.log").open("wb") as log:
                process = subprocess.Popen(controller_command, cwd=args.dist, stdout=log,
                                           stderr=subprocess.STDOUT,
                                           creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                                           start_new_session=os.name != "nt")
                try:
                    deadline = time.monotonic() + args.startup_timeout
                    while not aborted() and time.monotonic() < deadline:
                        if process.poll() is not None:
                            raise RuntimeError(f"controller exited with code {process.returncode}; see controller.log")
                        if controller_available(port):
                            ready.set()
                            break
                        stop.wait(0.25)
                    if not ready.is_set() and not aborted():
                        raise RuntimeError("controller startup timed out; see controller.log")
                    while not aborted():
                        if process.poll() is not None:
                            raise RuntimeError(f"controller exited with code {process.returncode}; see controller.log")
                        stop.wait(0.25)
                finally:
                    stop_process(process)
        except Exception as error:
            failures.append(str(error))
            stop.set()

    def evomaster_worker():
        """Wait for the controller, run EvoMaster, and record its exit code."""
        while not ready.is_set() and not aborted():
            ready.wait(0.25)
        if aborted():
            return
        try:
            with (run_dir / "evomaster.log").open("wb") as log:
                process = subprocess.Popen(em_command, cwd=run_dir, stdout=log,
                                           stderr=subprocess.STDOUT,
                                           creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                                           start_new_session=os.name != "nt")
                try:
                    while process.poll() is None and not aborted():
                        stop.wait(0.25)
                    if aborted() and process.poll() is None:
                        stop_process(process)
                    exit_codes["evomaster"] = process.wait()
                    if exit_codes["evomaster"] != 0 and not failures:
                        failures.append(f"EvoMaster exited with code {exit_codes['evomaster']}; see evomaster.log")
                finally:
                    stop.set()
        except Exception as error:
            failures.append(str(error))
            stop.set()

    controller = threading.Thread(target=controller_worker, name=f"sut-controller-{port}")
    evomaster = threading.Thread(target=evomaster_worker, name=f"evomaster-{port}")
    controller.start()
    evomaster.start()
    try:
        while evomaster.is_alive():
            evomaster.join(timeout=0.25)
            if stop_event is not None and stop_event.is_set():
                stop.set()
    except KeyboardInterrupt:
        stop.set()
        evomaster.join()
        raise
    finally:
        stop.set()
        evomaster.join()
        controller.join()
    metadata["evomaster_exit_code"] = exit_codes.get("evomaster")
    metadata["error"] = "; ".join(failures) if failures else None
    metadata["warnings"] = controller_warnings(run_dir / "controller.log")
    (run_dir / "run.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    if failures:
        raise RuntimeError("; ".join(failures))
    return metadata["warnings"]


def build_tasks(args, artifacts):
    """Build deterministic cycle numbers, seeds, and run directories across all apps."""
    random_generator = random.SystemRandom()
    generated_seeds = set()
    per_app_tasks = []
    for app in args.apps:
        sut_jar, runner_jar = artifacts[app]
        first_cycle = 1
        while (args.output_dir / app / f"cycle-{first_cycle:03d}").exists():
            first_cycle += 1
        for number in range(first_cycle, first_cycle + args.runs):
            cycle_dir = args.output_dir / app / f"cycle-{number:03d}"
            if cycle_dir.exists():
                raise SystemExit(f"Output directory already exists: {cycle_dir}")
        app_tasks = []
        for index, number in enumerate(range(first_cycle, first_cycle + args.runs), start=1):
            if args.seed is None:
                cycle_seed = random_generator.randrange(1, 2**63)
                while cycle_seed in generated_seeds:
                    cycle_seed = random_generator.randrange(1, 2**63)
                generated_seeds.add(cycle_seed)
            else:
                cycle_seed = args.seed
            for mode in getattr(args, "modes", MODES):
                run_dir = args.output_dir / app / f"cycle-{number:03d}" / mode.name
                app_tasks.append(RunTask(app, index, number, cycle_seed, mode, run_dir,
                                         sut_jar, runner_jar))
        per_app_tasks.append(app_tasks)
    if args.jobs > 1 and len(per_app_tasks) > 1:
        # Interleave across apps so concurrent workers advance all experiments together.
        tasks = []
        max_len = max(len(group) for group in per_app_tasks)
        for pos in range(max_len):
            for group in per_app_tasks:
                if pos < len(group):
                    tasks.append(group[pos])
        return tasks
    return [task for group in per_app_tasks for task in group]


def main():
    """Validate artifacts and execute each three-mode comparison cycle."""
    args = parse_args()
    args.dist = args.dist.resolve()
    args.output_dir = args.output_dir.resolve()
    agent_jar = args.dist / "evomaster-agent.jar"
    evomaster_jar = (args.evomaster_jar or args.dist / "evomaster.jar").resolve()
    artifacts = {}
    required = [agent_jar, evomaster_jar]
    for app in args.apps:
        sut_jar = args.dist / f"{app}-sut.jar"
        runner_jar = args.dist / f"{app}-evomaster-runner.jar"
        artifacts[app] = (sut_jar, runner_jar)
        required.extend((sut_jar, runner_jar))
    for artifact in required:
        if not artifact.is_file():
            raise SystemExit(f"Missing {artifact}")
    validate_java(args.java, "--java")
    validate_java(args.em_java or args.java, "--em-java" if args.em_java else "--java")
    fingerprints = verify_and_fingerprint_artifacts(args, evomaster_jar, agent_jar, artifacts)

    tasks = build_tasks(args, artifacts)
    worker_count = min(args.jobs, len(tasks))
    use_allocator = worker_count > 1 or args.auto_port
    if not use_allocator and controller_available(args.controller_port):
        raise SystemExit(f"Controller port {args.controller_port} is already in use")

    print_lock = threading.Lock()
    if worker_count == 1 and not use_allocator:
        for task in tasks:
            with print_lock:
                print(f"Running {task.app} cycle {task.cycle_index}/{args.runs}, "
                      f"{task.mode.name}, seed {task.seed}: {task.run_dir}", flush=True)
            try:
                warnings = run_once(args, task.app, task.cycle_number, task.seed, task.mode,
                                    task.run_dir, task.sut_jar, task.runner_jar,
                                    agent_jar, evomaster_jar, controller_port=args.controller_port,
                                    artifact_fingerprints=fingerprints)
            except RuntimeError as error:
                raise SystemExit(f"{task.app} cycle {task.cycle_index}, {task.mode.name} failed: {error}") from error
            for warning in warnings:
                with print_lock:
                    print(f"{task.app} cycle {task.cycle_index}, {task.mode.name} warning: {warning}", flush=True)
        return

    allocator = PortAllocator(args.controller_port)
    abort = threading.Event()
    errors = []

    def execute_task(task):
        if abort.is_set():
            return
        port = allocator.acquire()
        try:
            with print_lock:
                print(f"Running {task.app} cycle {task.cycle_index}/{args.runs}, "
                      f"{task.mode.name}, seed {task.seed}, port {port}: {task.run_dir}", flush=True)
            warnings = run_once(args, task.app, task.cycle_number, task.seed, task.mode,
                                task.run_dir, task.sut_jar, task.runner_jar,
                                agent_jar, evomaster_jar, controller_port=port,
                                stop_event=abort, artifact_fingerprints=fingerprints)
            for warning in warnings:
                with print_lock:
                    print(f"{task.app} cycle {task.cycle_index}, {task.mode.name} warning: {warning}", flush=True)
        finally:
            allocator.release(port)

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {executor.submit(execute_task, task): task for task in tasks}
        pending = set(future_map)
        try:
            while pending:
                done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                for future in done:
                    task = future_map[future]
                    try:
                        future.result()
                    except Exception as error:
                        abort.set()
                        for item in pending:
                            item.cancel()
                        errors.append(f"{task.app} cycle {task.cycle_index}, {task.mode.name} failed: {error}")
        except KeyboardInterrupt:
            abort.set()
            for item in pending:
                item.cancel()
            raise
    if errors:
        raise SystemExit("; ".join(errors))


if __name__ == "__main__":
    main()
