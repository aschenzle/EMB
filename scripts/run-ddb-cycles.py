#!/usr/bin/env python3
"""Run resumable multi-cycle white-box DynamoDB experiments across SUTs in parallel.

By default, runs 10 cycles of 1h (3600s) across:
  gdpr-kv, pn-mandate, pn-paper-tracker, arcane-dam-server, reciter

All pending (cycle, mode, app) runs are scheduled in a single barrier-free worker
pool (--jobs 8 by default) so workers stay saturated across modes and cycles
without waiting for slower SUTs or modes to finish. Use --start-cycle to offset
cycle folder numbering (e.g. --start-cycle 6 --cycles 5 creates cycle-006..cycle-010)
when splitting cycles across multiple machines. Each individual run receives its
own unique random seed, and SHA-256 fingerprints of EvoMaster, the agent, and the
SUT jars are verified and recorded in every run.json.
"""

import argparse
import importlib.util
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_APPS = (
    "gdpr-kv",
    "pn-mandate",
    "pn-paper-tracker",
    "arcane-dam-server",
    "reciter",
)
DEFAULT_CYCLES = 10
DEFAULT_START_CYCLE = 1
DEFAULT_MAX_TIME = "3600s"
DEFAULT_JOBS = 8
STATE_FILENAME = ".ddb-cycles-state.json"
FAILED_LOGS_DIRNAME = "_failed_logs"
DIAGNOSTIC_LOG_FILES = ("evomaster.log", "controller.log", "run.json", "em.yaml", "statistics.csv")


def _load_wb_module():
    """Load run-wb-comparison.py so its modes, port allocator, and runner are reused."""
    script_path = Path(__file__).with_name("run-wb-comparison.py")
    spec = importlib.util.spec_from_file_location("run_wb_comparison", script_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wb = _load_wb_module()
MODES = wb.MODES


def parse_duration_seconds(raw):
    """Parse an EvoMaster duration string like '3600s', '1h', '10m', or '1h30m'."""
    text = str(raw).strip().lower()
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*(d|h|m|s|ms)", text)
    if not matches:
        raise argparse.ArgumentTypeError(f"Invalid duration: {raw}")
    rebuilt = "".join(f"{val}{unit}" for val, unit in matches)
    if rebuilt != re.sub(r"\s+", "", text):
        raise argparse.ArgumentTypeError(f"Invalid duration: {raw}")
    total = 0.0
    for val, unit in matches:
        num = float(val)
        if unit == "d":
            total += num * 86400.0
        elif unit == "h":
            total += num * 3600.0
        elif unit == "m":
            total += num * 60.0
        elif unit == "s":
            total += num
        elif unit == "ms":
            total += num / 1000.0
    if total <= 0:
        raise argparse.ArgumentTypeError(f"Duration must be positive: {raw}")
    return total


def format_duration(seconds):
    """Format seconds into a compact human-readable duration."""
    total = max(0, int(round(seconds)))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    if not days and not hours:
        parts.append(f"{secs}s")
    return " ".join(parts)


def generate_random_seed(used_seeds, rng=None):
    """Generate a unique positive 63-bit random seed."""
    generator = rng or random.SystemRandom()
    seed = generator.randrange(1, 2**63)
    while seed in used_seeds:
        seed = generator.randrange(1, 2**63)
    used_seeds.add(seed)
    return seed


def is_run_completed(run_dir):
    """Return True only if a mode run finished cleanly with valid artifacts."""
    run_json = run_dir / "run.json"
    stats_csv = run_dir / "statistics.csv"
    evomaster_log = run_dir / "evomaster.log"
    tests_dir = run_dir / "tests"
    if not (run_json.is_file() and stats_csv.is_file() and evomaster_log.is_file() and tests_dir.is_dir()):
        return False
    if evomaster_log.stat().st_size == 0:
        return False
    try:
        metadata = json.loads(run_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if metadata.get("evomaster_exit_code") != 0 or metadata.get("error"):
        return False
    non_empty_lines = [line for line in stats_csv.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
    return len(non_empty_lines) >= 2


def archive_failed_run_logs(output_dir, app, cycle_num, mode_name, run_dir):
    """Copy diagnostic logs from a failed run before partial cleanup deletes run_dir."""
    if not run_dir.is_dir():
        return None
    existing = [run_dir / name for name in DIAGNOSTIC_LOG_FILES if (run_dir / name).is_file()]
    if not existing:
        return None
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    archive_dir = output_dir / FAILED_LOGS_DIRNAME / f"{app}_cycle-{cycle_num:03d}_{mode_name}_{stamp}"
    suffix = 1
    while archive_dir.exists():
        archive_dir = output_dir / FAILED_LOGS_DIRNAME / f"{app}_cycle-{cycle_num:03d}_{mode_name}_{stamp}_{suffix}"
        suffix += 1
    archive_dir.mkdir(parents=True, exist_ok=True)
    for src in existing:
        try:
            shutil.copy2(src, archive_dir / src.name)
        except OSError:
            pass
    return archive_dir


def cleanup_partial_run(run_dir):
    """Remove an incomplete run directory so resuming starts from a clean slate."""
    if run_dir.exists() and not is_run_completed(run_dir):
        shutil.rmtree(run_dir, ignore_errors=True)
        return not run_dir.exists()
    return False


def cleanup_exited_containers():
    """Best-effort cleanup of exited or dead Docker containers left by interrupted runs."""
    if shutil.which("docker") is None:
        return []
    removed = []
    try:
        res = subprocess.run(
            ["docker", "ps", "-aq", "--filter", "status=exited", "--filter", "status=dead"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if res.returncode != 0:
            return removed
        for cid in (line.strip() for line in res.stdout.splitlines() if line.strip()):
            rm = subprocess.run(["docker", "rm", "-f", cid], capture_output=True, text=True, timeout=20, check=False)
            if rm.returncode == 0:
                removed.append(cid[:12])
    except (OSError, subprocess.SubprocessError):
        pass
    return removed


def load_state(state_path):
    """Load persisted seeds and measured run durations for resume and ETA."""
    if not state_path.is_file():
        return {"seeds": {}, "run_durations": {}, "cycle_durations": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"seeds": {}, "run_durations": {}, "cycle_durations": {}}
        return {
            "seeds": dict(data.get("seeds", {})),
            "run_durations": dict(data.get("run_durations", {})),
            "cycle_durations": dict(data.get("cycle_durations", {})),
        }
    except (OSError, json.JSONDecodeError):
        return {"seeds": {}, "run_durations": {}, "cycle_durations": {}}


def save_state(state_path, state):
    """Persist run seeds and timings atomically."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def collect_existing_seeds(output_dir, apps, state):
    """Collect any seeds already present in completed runs or persisted state."""
    used = set()
    for val in state["seeds"].values():
        if isinstance(val, int):
            used.add(val)
    for app in apps:
        app_dir = output_dir / app
        if not app_dir.is_dir():
            continue
        for cycle_dir in app_dir.glob("cycle-*"):
            if not cycle_dir.is_dir():
                continue
            for mode in MODES:
                run_dir = cycle_dir / mode.name
                if is_run_completed(run_dir):
                    try:
                        seed = json.loads((run_dir / "run.json").read_text(encoding="utf-8")).get("seed")
                        if isinstance(seed, int):
                            used.add(seed)
                    except (OSError, json.JSONDecodeError):
                        pass
    return used


def resolve_seed_for_run(app, cycle_num, mode_name, state, used_seeds, rng=None):
    """Draw a unique random seed for an individual (cycle, app, mode) run."""
    key = f"{cycle_num}:{app}:{mode_name}"
    seed = generate_random_seed(used_seeds, rng=rng)
    state["seeds"][key] = seed
    return seed


def estimate_run_seconds(max_time_sec, state):
    """Estimate wall-clock duration of one single (cycle, app, mode) run."""
    matching = []
    for entry in state.get("run_durations", {}).values():
        if isinstance(entry, dict) and abs(float(entry.get("max_time_sec", -1)) - max_time_sec) < 1e-6:
            dur = float(entry.get("seconds", 0))
            if dur > 0:
                matching.append(dur)
    if matching:
        return sum(matching) / len(matching), f"measured avg of {len(matching)} run(s)"
    per_run = max_time_sec + min(max(max_time_sec * 0.25, 25.0), 900.0)
    return per_run, "initial estimate"


def estimate_remaining_seconds(remaining_runs, workers, avg_run_sec):
    """Estimate remaining wall-clock seconds for a flat pool of parallel workers."""
    if remaining_runs <= 0:
        return 0.0
    effective_workers = max(1, min(workers, remaining_runs))
    return max(avg_run_sec, (remaining_runs / effective_workers) * avg_run_sec)


def parse_args(argv=None):
    """Parse CLI options for multi-cycle parallel DDB execution."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", nargs="+", default=list(DEFAULT_APPS),
                        help="application names (default: all 5 DDB SUTs)")
    parser.add_argument("--cycles", "--runs", dest="cycles", type=wb.positive_int, default=DEFAULT_CYCLES,
                        help=f"number of cycles to complete (default: {DEFAULT_CYCLES})")
    parser.add_argument("--start-cycle", type=wb.positive_int, default=DEFAULT_START_CYCLE,
                        help=f"first cycle folder number (default: {DEFAULT_START_CYCLE}; "
                             "e.g. --start-cycle 6 --cycles 5 runs cycle-006..cycle-010)")
    parser.add_argument("--max-time", default=DEFAULT_MAX_TIME,
                        help=f"EvoMaster search budget per mode (default: {DEFAULT_MAX_TIME})")
    parser.add_argument("-j", "--jobs", type=wb.positive_int, default=DEFAULT_JOBS,
                        help=f"total concurrent workers across all cycles/modes/SUTs (default: {DEFAULT_JOBS})")
    parser.add_argument("--dist", type=Path, default=PROJECT_DIR / "dist",
                        help="directory with *-sut.jar, *-evomaster-runner.jar, evomaster-agent.jar, evomaster.jar")
    parser.add_argument("--evomaster-jar", type=Path,
                        help="EvoMaster CLI jar (default: <dist>/evomaster.jar)")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_DIR / "results",
                        help="results output directory (default: <repo>/results)")
    parser.add_argument("--java", default="java", help="Java command for controller and SUT")
    parser.add_argument("--em-java", help="Java command for EvoMaster (default: --java)")
    parser.add_argument("--controller-port", type=wb.positive_int, default=40100,
                        help="starting controller port for parallel workers (default: 40100)")
    parser.add_argument("--startup-timeout", type=wb.positive_int, default=300,
                        help="seconds to wait for each controller to start (default: 300)")
    parser.add_argument("--checksums-file", type=Path,
                        help="JSON or sha256sum file specifying expected SHA-256 hashes for EvoMaster and SUT jars")
    parser.add_argument("--allow-artifact-mismatch", action="store_true",
                        help="allow running even if jar SHA-256 hashes differ from existing runs in --output-dir")
    parser.add_argument("--mode", nargs="+", choices=[m.name for m in MODES],
                        help="subset of modes to run (default: all 3 modes)")
    parser.add_argument("--em-arg", action="append", default=[],
                        help="extra CLI argument forwarded verbatim to EvoMaster (repeatable, e.g. --em-arg=--extraPhaseBudgetPercentage=0.1)")
    args = parser.parse_args(argv)
    args.apps = wb.normalize_apps(args.app)
    if not args.apps:
        parser.error("--app must specify at least one application name")
    for app in args.apps:
        if Path(app).name != app or app in (".", ".."):
            parser.error(f"--app entries must be single application names: {app}")
    if args.controller_port >= 65535 - 2 * max(args.jobs, len(args.apps)):
        parser.error("--controller-port is too high to allocate ports for all parallel workers")
    args.max_time_sec = parse_duration_seconds(args.max_time)
    selected_names = set(args.mode) if args.mode else None
    args.modes = tuple(m for m in MODES if selected_names is None or m.name in selected_names)
    return args


def _cycle_completed(output_dir, apps, cycle_num, modes=MODES):
    """Return True when every selected (app, mode) in cycle_num has completed cleanly."""
    return all(
        is_run_completed(output_dir / app / f"cycle-{cycle_num:03d}" / mode.name)
        for app in apps
        for mode in modes
    )


def main(argv=None):
    """Execute cycles start_cycle..end_cycle in a barrier-free worker pool with resume and ETA."""
    args = parse_args(argv)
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

    wb.validate_java(args.java, "--java")
    wb.validate_java(args.em_java or args.java, "--em-java" if args.em_java else "--java")
    fingerprints = wb.verify_and_fingerprint_artifacts(args, evomaster_jar, agent_jar, artifacts)

    args.output_dir.mkdir(parents=True, exist_ok=True)
    state_path = args.output_dir / STATE_FILENAME
    state = load_state(state_path)
    used_seeds = collect_existing_seeds(args.output_dir, args.apps, state)
    rng = random.SystemRandom()

    cycle_numbers = list(range(args.start_cycle, args.start_cycle + args.cycles))
    first_cycle = cycle_numbers[0]
    last_cycle = cycle_numbers[-1]

    selected_modes = getattr(args, "modes", MODES)
    cleaned_dirs = 0
    for cycle_num in cycle_numbers:
        for app in args.apps:
            for mode in selected_modes:
                run_dir = args.output_dir / app / f"cycle-{cycle_num:03d}" / mode.name
                if cleanup_partial_run(run_dir):
                    cleaned_dirs += 1
                    print(f"[Resume] Removed partial run directory: {run_dir}", flush=True)
    removed_containers = cleanup_exited_containers()
    if removed_containers:
        print(f"[Resume] Removed {len(removed_containers)} exited Docker container(s)", flush=True)
    if cleaned_dirs:
        print(f"[Resume] Cleaned {cleaned_dirs} partial run(s); completed runs preserved.", flush=True)

    pending_tasks = []
    total_runs = len(cycle_numbers) * len(args.apps) * len(selected_modes)
    already_completed = 0
    pending_per_cycle = {}

    for cycle_num in cycle_numbers:
        cycle_pending = 0
        for mode in selected_modes:
            for app in args.apps:
                run_dir = args.output_dir / app / f"cycle-{cycle_num:03d}" / mode.name
                if is_run_completed(run_dir):
                    already_completed += 1
                    continue
                seed = resolve_seed_for_run(app, cycle_num, mode.name, state, used_seeds, rng=rng)
                sut_jar, runner_jar = artifacts[app]
                pending_tasks.append((cycle_num, mode, app, seed, run_dir, sut_jar, runner_jar))
                cycle_pending += 1
        pending_per_cycle[cycle_num] = cycle_pending
        if cycle_pending == 0:
            print(f"[Cycle {cycle_num:03d}] Already completed for all {len(args.apps)} SUTs; skipping.",
                  flush=True)

    if not pending_tasks:
        print(
            f"\nAll {args.cycles} cycle(s) (cycle-{first_cycle:03d}..cycle-{last_cycle:03d}) "
            f"already completed for: {', '.join(args.apps)}",
            flush=True,
        )
        return

    save_state(state_path, state)

    workers = min(args.jobs, len(pending_tasks))
    avg_run_sec, eta_source = estimate_run_seconds(args.max_time_sec, state)
    est_total_sec = estimate_remaining_seconds(len(pending_tasks), workers, avg_run_sec)
    now_dt = datetime.now()
    eta_total_dt = now_dt + timedelta(seconds=est_total_sec)

    print(
        f"\n[Pool] Starting at {now_dt:%Y-%m-%d %H:%M:%S} | "
        f"cycles=cycle-{first_cycle:03d}..cycle-{last_cycle:03d} ({args.cycles} cycle(s)) | "
        f"pending={len(pending_tasks)}/{total_runs} run(s) ({already_completed} already complete) | "
        f"modes={','.join(m.name for m in selected_modes)} | workers={workers} | maxTime={args.max_time}"
        f"{(' | emArgs=' + ' '.join(args.em_arg)) if getattr(args, 'em_arg', None) else ''}\n"
        f"  Expected completion: ~{format_duration(est_total_sec)} "
        f"(at {eta_total_dt:%Y-%m-%d %H:%M:%S}) [{eta_source}]",
        flush=True,
    )

    allocator = wb.PortAllocator(args.controller_port)
    print_lock = threading.Lock()
    state_lock = threading.Lock()
    abort = threading.Event()
    completed_this_session = 0
    errors = []

    def _handle_abort_signal(signum, frame):
        abort.set()
        raise KeyboardInterrupt()

    prev_signals = {}
    for sig_name in ("SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            prev_signals[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_abort_signal)

    pool_t0 = time.monotonic()
    interrupted = False

    def execute_task(item):
        nonlocal completed_this_session
        if abort.is_set():
            return
        cycle_num, mode, app, seed, run_dir, sut_jar, runner_jar = item
        port = allocator.acquire()
        run_t0 = time.monotonic()
        try:
            with print_lock:
                print(
                    f"  START {app} cycle-{cycle_num:03d} {mode.name} "
                    f"seed={seed} port={port}: {run_dir}",
                    flush=True,
                )
            warnings = wb.run_once(
                args, app, cycle_num, seed, mode, run_dir,
                sut_jar, runner_jar, agent_jar, evomaster_jar,
                controller_port=port, stop_event=abort,
                artifact_fingerprints=fingerprints,
            )
            run_elapsed = time.monotonic() - run_t0
            with state_lock:
                state["run_durations"][f"{cycle_num}:{app}:{mode.name}"] = {
                    "seconds": round(run_elapsed, 2),
                    "max_time_sec": args.max_time_sec,
                }
                save_state(state_path, state)
                completed_this_session += 1
                done_total = already_completed + completed_this_session
                remaining = len(pending_tasks) - completed_this_session
                pending_per_cycle[cycle_num] -= 1
                cycle_just_finished = pending_per_cycle[cycle_num] == 0
                cur_avg, _ = estimate_run_seconds(args.max_time_sec, state)
                rem_sec = estimate_remaining_seconds(remaining, workers, cur_avg)
                eta_dt = datetime.now() + timedelta(seconds=rem_sec)
            with print_lock:
                eta_part = f" | ETA ~{format_duration(rem_sec)} (at {eta_dt:%H:%M:%S})" if remaining > 0 else ""
                print(
                    f"  DONE  [{done_total}/{total_runs}] {app} cycle-{cycle_num:03d} {mode.name} "
                    f"in {format_duration(run_elapsed)}{eta_part}",
                    flush=True,
                )
                for warning in warnings:
                    print(
                        f"  WARN  {app} cycle-{cycle_num:03d} {mode.name}: {warning}",
                        flush=True,
                    )
                if cycle_just_finished:
                    print(
                        f"[Cycle {cycle_num:03d}] Completed all {len(args.apps)} SUTs across all 3 modes.",
                        flush=True,
                    )
        finally:
            allocator.release(port)

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_map = {executor.submit(execute_task, item): item for item in pending_tasks}
            pending = set(future_map)
            try:
                while pending:
                    done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                    for future in done:
                        cycle_num, mode, app, _, run_dir = future_map[future][:5]
                        try:
                            future.result()
                        except Exception as error:
                            archive_dir = archive_failed_run_logs(
                                args.output_dir, app, cycle_num, mode.name, run_dir
                            )
                            suffix = f" (logs saved to {archive_dir})" if archive_dir else ""
                            msg = f"{app} cycle-{cycle_num:03d} {mode.name}: {error}{suffix}"
                            errors.append(msg)
                            with print_lock:
                                print(f"  FAIL  {msg}", flush=True)
            except KeyboardInterrupt:
                interrupted = True
                abort.set()
                for pending_future in pending:
                    pending_future.cancel()
                with print_lock:
                    print("\n[Interrupted] Stopping active SUT/EvoMaster workers and cleaning partial runs...",
                          flush=True)

        if interrupted:
            for item in pending_tasks:
                cleanup_partial_run(item[4])
            cleanup_exited_containers()
            sys.exit(130)

        if errors:
            for item in pending_tasks:
                cleanup_partial_run(item[4])
            raise SystemExit("; ".join(errors))

        pool_elapsed = time.monotonic() - pool_t0
        print(
            f"\nAll {args.cycles} cycle(s) (cycle-{first_cycle:03d}..cycle-{last_cycle:03d}) "
            f"completed in {format_duration(pool_elapsed)} for: {', '.join(args.apps)}",
            flush=True,
        )
    finally:
        for sig, prev in prev_signals.items():
            signal.signal(sig, prev)


if __name__ == "__main__":
    main()
