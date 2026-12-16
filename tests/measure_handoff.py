#!/usr/bin/env python3
"""Measure a conservative admission bound for a waiter behind a legacy lock.

The clock starts immediately before unlocking and stops at the kernel's
creation timestamp for the build child. This includes any work between
admission and spawn, including snapshot preparation on the static route.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import random
import select
import subprocess
import sys
import tempfile
import time

from measure_scheduler import approval, check_build, distribution, fixture, trace

if sys.platform == "darwin":
    from measure_resources import milliseconds_per_tick
    from process_usage import _children, _read, _ticks


def require(condition, message):
    if not condition:
        raise ValueError(message)


def requests(binary, env):
    data = json.loads(subprocess.check_output([binary, "queue", "--json"], env=env,
                                              stderr=subprocess.PIPE, timeout=10))
    require(data["schema_version"] == 1, "Unknown queue response")
    return data["requests"]


def ready(proc, binary, env, static):
    if not static:
        require(select.select([proc.stdout], [], [], 10)[0], "No baseline start event")
        first = proc.stdout.readline()
        require(json.loads(first)["status"] == "running", "Invalid baseline start")
        return first, None
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and proc.poll() is None:
        rows = requests(binary, env)
        if rows:
            require(len(rows) == 1 and rows[0]["status"] == "queued"
                    and rows[0]["reason"] == "legacy_lock" and rows[0]["run_id"] is None,
                    "Expected a single waiter behind heavy.lock")
            return b"", rows[0]["request_id"]
        time.sleep(0.005)
    raise ValueError("No waiting request")


def run(binary, env, command, expected, static, hold_ms):
    state = Path(env["NATIVEBUILD_HOME"])
    tmp = Path(env["TMPDIR"])
    scale = milliseconds_per_tick()
    with (state / "heavy.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        try:
            first, request = ready(proc, binary, env, static)
            before = time.monotonic_ns()
            time.sleep(hold_ms / 1000)
            require(proc.poll() is None and not _children(proc.pid), "Worker ran before unlock")
            require(len(list(tmp.glob(".nativebuild-snapshot-*"))) == int(not static),
                    "Unexpected work while queued")
            held = (time.monotonic_ns() - before) / 1e6
            release = _ticks()
            fcntl.flock(lock, fcntl.LOCK_UN)
            deadline = time.monotonic() + 10
            while proc.poll() is None and time.monotonic() < deadline:
                children = _children(proc.pid)
                if children:
                    require(len(children) == 1, "Unexpected child count")
                    started = _read(children[0]).start
                    require(release <= started <= _ticks(), "Unexpected worker timestamp")
                    break
                time.sleep(0.001)
            else:
                raise ValueError("Could not observe the build child")
            stdout, stderr = proc.communicate(timeout=15)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate(timeout=5)
    text = (first + stdout).decode()
    errors = stderr.decode()
    timing = trace(errors)
    require(proc.returncode == 0 and timing["children"] == 1 and timing["wait_ns"] > 0,
            "Expected a successful build after waiting")
    for marker in ("fixture.start", "fixture.complete"):
        require(errors.splitlines().count(marker) == 1, "Unexpected build count")
    check_build(text, state, expected)
    require(not any(tmp.iterdir()), "Temporary files remained")
    if static:
        require(all(json.loads(line)["details"]["request_id"] == request
                    for line in text.splitlines()), "Request ID changed")
        require(not requests(binary, env), "Claims remained")
    return dict(hold_ms=held, release_ticks=release, child_start_ticks=started,
                upper_bound_ms=(started - release) * scale, trace=timing)


def compare(paths, pairs, report, work):
    project = work / "app"
    expected = fixture(project, False)
    cases = {}
    for name, binary in paths.items():
        state = work / name
        state.mkdir(mode=0o700)
        tmp = state / "temp"
        tmp.mkdir()
        static = name == "candidate"
        if static:
            (state / "config.json").write_text('{"scheduler":{"enabled":true}}')
        env = dict(PATH=os.environ["PATH"], HOME=str(work), NATIVEBUILD_HOME=str(state),
                   TMPDIR=str(tmp), NATIVEBUILD_MEASURE_SCHEDULER="1")
        token = approval(subprocess.check_output([binary, "inspect", project], env=env,
                                                 stderr=subprocess.PIPE, timeout=10))
        cases[name] = binary, env, [binary, "build", project, "--approve", token], expected, static
    delays = random.Random(24)
    for pair in range(1, pairs + 1):
        hold_ms = delays.uniform(10, 90)
        for name in (cases if pair % 2 else reversed(cases)):
            report["current"] = dict(variant=name, pair=pair)
            report["runs"][name].append(run(*cases[name], hold_ms))
    del report["current"]
    summary = report["upper_bound_ms"] = {
        name: distribution(r["upper_bound_ms"] for r in rows) for name, rows in report["runs"].items()
    }
    report["verdict"] = ("smoke" if pairs < 20 else
                         "within_budget" if summary["candidate"]["p95"] <= 50 else "inconclusive")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=30)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private report file")
    paths = dict(baseline=args.baseline.resolve(strict=True), candidate=args.binary.resolve(strict=True))
    report = dict(schema_version=1, pairs=args.pairs, verdict="invalid",
                  sha256={k: hashlib.sha256(p.read_bytes()).hexdigest() for k, p in paths.items()},
                  runs={k: [] for k in paths})
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(paths, args.pairs, report, Path(work).resolve())
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        report["failure"] = str(exc) if type(exc) is ValueError else type(exc).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return int(report["verdict"] in ("invalid", "inconclusive"))


if __name__ == "__main__":
    sys.exit(main())
