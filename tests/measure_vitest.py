"""Compare full.mjs with the release CLI on macOS. Initial installs use public npm."""
import argparse
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"
PROFILE = ROOT / "fixtures/postgres-suite"
NODE = Path(shutil.which("node")).resolve()
NPM = Path(shutil.which("npm")).resolve()
STAGES = ["typegen", "typecheck", "lint", "dependencies", "vitest"]


def swap_mb():
    text = subprocess.check_output(["sysctl", "-n", "vm.swapusage"], text=True)
    return float(re.search(r"used\s*=\s*([\d.]+)M", text)[1])


def prepare(project, home):
    work = shutil.copytree(project, home / "prepared")
    env = dict(HOME=home, TMPDIR=home, PATH=NODE.parent,
               NPM_CONFIG_USERCONFIG=home / "user.npmrc",
               NPM_CONFIG_GLOBALCONFIG=home / "global.npmrc")
    subprocess.run([NODE, NPM, "ci", "--ignore-scripts", "--no-bin-links", "--no-audit",
                    "--no-fund", "--no-update-notifier", "--include=dev",
                    "--registry=https://registry.npmjs.org"], env=env, cwd=work, check=True)
    return work


def execute(command, cwd, env):
    result = subprocess.run(command, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
    if result.returncode:
        raise RuntimeError(result.stderr + result.stdout)
    return result


def direct(prepared, workers):
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "copy"
        subprocess.run(["/bin/cp", "-cR", prepared, work], check=True)
        env = dict(HOME=work, TMPDIR=work, PATH=NODE.parent, CI="1",
                   NATIVEBUILD_WORKERS=str(workers))
        result = execute([NODE, "full.mjs"], work, env)
        report = json.loads((work / ".nativebuild/vitest.json").read_text())
        passed = report["numPassedTests"]
        if not report["success"] or report["numFailedTests"] or passed != report["numTotalTests"]:
            raise ValueError("Direct suite failed or skipped tests")
        return passed, result.stdout


def cli(project, state, digest, workers, warm):
    command = [CLI, "run", project, "full", "--approve", digest, "--workers", str(workers)]
    result = execute(command, ROOT, dict(os.environ, NATIVEBUILD_HOME=state))
    event = json.loads(result.stdout.splitlines()[-1])
    if event["status"] != "passed" or (warm and "npm dependencies: cache hit" not in result.stderr):
        raise ValueError(f"Expected a passing run with warm={warm}: {event} {result.stderr}")
    return event["details"]["tests"], result.stderr


def compare(project, prepared, state, digest, workers, runs):
    samples = {"direct": [], "cli": []}
    swap = [swap_mb()]
    minimum = json.loads((project / "package.json").read_text())["nativebuild"]["vitest"]["minimumTests"]
    expected = None
    for i in range(runs + 1):  # One unmeasured warmup per side.
        for name in list(samples)[::1 if i % 2 else -1]:
            started = time.monotonic()
            if name == "direct":
                passed, log = direct(prepared, workers)
            else:
                passed, log = cli(project, state, digest, workers, i > 0)
            elapsed = (time.monotonic() - started) * 1000
            stages = [json.loads(line) for line in log.splitlines() if line.startswith('{"stage":')]
            if expected is None:
                expected = passed
            if passed < minimum or passed != expected or [s["stage"] for s in stages] != STAGES:
                raise ValueError(f"Unexpected {name} result: {passed} tests, {stages}")
            if i:
                samples[name].append({"wall": elapsed, **{s["stage"]: s["elapsed_ms"] for s in stages}})
                swap.append(swap_mb())
    medians = {}
    for name, rows in samples.items():
        times = sorted(row["wall"] for row in rows)
        medians[name] = statistics.median(times)
        stages = {s: statistics.median(row[s] for row in rows) for s in STAGES}
        print(f"workers={workers} {name} n={runs} passed={expected} failed=0 skipped=0 "
              f"median={medians[name]:.1f} p95={times[math.ceil(.95*runs)-1]:.1f} "
              f"min={times[0]:.1f} max={times[-1]:.1f} ms stage_medians_ms={stages}")
    overhead = 100 * (medians["cli"] / medians["direct"] - 1)
    print(f"workers={workers} overhead={overhead:+.2f}% system_swap_mb "
          f"start={swap[0]} end={swap[-1]} max_sample={max(swap)}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--workers", default="1,2,4")
    args = parser.parse_args()
    workers = args.workers.split(",")
    if args.runs < 1 or not set(workers) <= {"1", "2", "4"}:
        parser.error("Use positive --runs and a comma-separated subset of 1,2,4")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        project = shutil.copytree(PROFILE, home / "project",
                                  ignore=shutil.ignore_patterns("node_modules", ".nativebuild", ".npmrc"))
        tasks = json.loads(subprocess.check_output([CLI, "inspect", project]))["tasks"]
        prepared = prepare(project, home)
        for count in workers:
            compare(project, prepared, home / "state", tasks["full"]["approval"], int(count), args.runs)
