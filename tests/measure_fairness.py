#!/usr/bin/env python3
"""Compare strict FIFO and fair admission on one blocked A1, A2, B1, B2 burst.

The primary clock covers unlocking through the last CLI exit. The macOS sampler
also includes the common Python launcher, queue registration and inspection.
Project inspection and checking published contents happen outside both clocks.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from measure_mixed import INTERVAL, MARKERS, InvalidTrial, prepare, require, worker
from measure_scheduler import check_build, distribution, fixture

if sys.platform == "darwin":
    from process_usage import measure, usage


POLICIES = ("fifo", "fair")
ARRIVALS = ("A1", "A2", "B1", "B2")
LAUNCH = """
import fcntl, json, os, subprocess, sys, time
commands = json.loads(sys.argv[1])
queue = [commands[0][0], 'queue', '--json']
jobs, ids = [], []
with open(os.path.join(os.environ['NATIVEBUILD_HOME'], 'heavy.lock'), 'ab') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        for i, command in enumerate(commands):
            with open(str(i)+'.out','wb') as out, open(str(i)+'.err','wb') as err:
                jobs.append(subprocess.Popen(command, stdout=out, stderr=err))
            deadline = time.monotonic() + 10
            while True:
                rows = json.loads(subprocess.check_output(queue, timeout=5))['requests']
                if any(j.poll() is not None for j in jobs) or time.monotonic() >= deadline:
                    sys.exit('Queue registration failed')
                if any(r['status'] != 'queued' or r['run_id'] is not None for r in rows):
                    sys.exit('A request started while the lock was held')
                current = sorted(r['request_id'] for r in rows)
                if len(current) == len(jobs) and current[:-1] == ids:
                    ids = current
                    break
                time.sleep(.005)
        started = time.monotonic_ns()
        fcntl.flock(lock, fcntl.LOCK_UN)
        codes = [job.wait() for job in jobs]
        print(json.dumps(dict(wall_ms=(time.monotonic_ns()-started)/1e6,
                              request_ids=ids, exit_codes=codes)))
    finally:
        for job in jobs:
            if job.poll() is None:
                job.terminate()
                job.wait()
"""


def run(binary, home, policy, inputs, plan, row):
    commands, identities, env = plan
    capture = home / "capture"
    capture.mkdir()
    result = measure([sys.executable, "-I", "-S", "-c", LAUNCH, json.dumps(commands)],
                     capture, env, timeout=90, interval=INTERVAL)
    row.update(samples=result["samples"], launcher_wall_ms=result["wall_ms"])
    require(result["returncode"] == 0 and result["samples"], "Launcher failed or missing samples")
    row.update(json.loads(result["stdout"]))
    require(row["exit_codes"] == [0] * len(inputs), "Build failure")
    require(0 < row["wall_ms"] <= result["wall_ms"], "Invalid unlock-to-exit time")

    windows, runs = [], []
    for i, (_, task, expected) in enumerate(inputs):
        output, errors = capture / f"{i}.out", capture / f"{i}.err"
        stdout = output.read_text()
        lines = errors.read_text().splitlines()
        start, end = map(json.loads, stdout.splitlines())
        require(all(event["task"] == task and event["details"]["request_id"] == row["request_ids"][i]
                    and (event["project"], event["source_hash"]) == identities[i]
                    for event in (start, end)), "Request or input mismatch")
        require(lines.count("fixture.start") == lines.count("fixture.complete") == 1,
                "Unexpected build count")
        check_build(stdout, home, expected)
        windows.append(worker(lines))
        runs.append(end["run_id"])
        output.unlink()
        errors.unlink()
    capture.rmdir()
    origin = min(begin for begin, _ in windows)
    row.update(run_ids=runs, worker_intervals_ms=[[(t-origin)/1e6 for t in w] for w in windows])
    require(len(set(runs)) == len(inputs), "Duplicate run ID")
    require(not any((home / "tmp").iterdir()) and not any((home / "builds").iterdir()),
            "Unexpected snapshots or artifacts")
    queue = json.loads(subprocess.check_output([binary, "queue", "--json"], env=env, timeout=10))
    require(queue["requests"] == [], "Unreleased claims")
    a1, a2, b1, b2 = windows
    require(a1[1] <= a2[0] and b1[1] <= b2[0], "Overlapping or reordered worktree writers")
    def overlap(left, right):
        return max(left[0], right[0]) < min(left[1], right[1])

    if policy == "fifo":
        require(a1[1] <= b1[0], "FIFO passed the waiting A2 request")
        require(overlap(a2, b1), "FIFO did not overlap A2 and B1")
    else:
        require(overlap(a1, b1), "Fair scheduling did not overlap A1 and B1")
        require(overlap(a2, b2), "Fair scheduling did not overlap A2 and B2")


def summarize(rows):
    samples = [sample for row in rows for sample in row["samples"]]
    return dict(wall_ms=distribution(r["wall_ms"] for r in rows),
                launcher_wall_ms=distribution(r["launcher_wall_ms"] for r in rows),
                b1_start_from_first_worker_ms=distribution(r["worker_intervals_ms"][2][0] for r in rows),
                samples=len(samples), usage=usage(samples), builds=len(rows) * len(ARRIVALS))


def compare(binary, work, pairs, report):
    report["node"] = subprocess.check_output(["node", "-p", "process.versions.node"],
                                             env={"PATH": os.environ["PATH"]}, timeout=15).decode().strip()
    inputs = []
    for name in ("A", "B"):
        project = work / name
        expected = fixture(project, True)
        script = project / "build.mjs"
        script.write_text(MARKERS + script.read_text())
        inputs.extend([(project, "build", expected)] * 2)
    plans = {}
    for policy in POLICIES:
        home = work / policy
        plans[policy] = prepare(binary, home, None, inputs)
        scheduler = dict(enabled=True, max_heavy=2, max_full_checks=1, queue=dict(policy=policy))
        (home / "config.json").write_text(json.dumps(dict(scheduler=scheduler)))
    require(plans["fair"][1] == plans["fifo"][1], "Different fixture identities")
    report.update(warmup={}, runs={policy: [] for policy in POLICIES})
    for pair in range(pairs + 1):
        for policy in POLICIES if pair % 2 else reversed(POLICIES):
            row = report["current"] = dict(policy=policy, pair=pair)
            run(binary, work / policy, policy, inputs, plans[policy], row)
            if pair:
                report["runs"][policy].append(row)
            else:
                report["warmup"][policy] = row
            del report["current"]
    summary = report["summary"] = {p: summarize(rows) for p, rows in report["runs"].items()}
    report["median_change_percent"] = 100 * (summary["fair"]["wall_ms"]["median"]
                                             / summary["fifo"]["wall_ms"]["median"] - 1)
    report["verdict"] = "measured" if pairs >= 20 else "smoke"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private report file")
    binary = args.binary.resolve(strict=True)
    report = dict(schema_version=1, interval_ms=1000 * INTERVAL, pairs=args.pairs, arrivals=ARRIVALS,
                  sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), verdict="invalid")
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(binary, Path(work).resolve(), args.pairs, report)
    except InvalidTrial as exc:
        report["failure"] = str(exc)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        report["failure"] = type(exc).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("warmup", "runs", "current")}, indent=2))
    return int(report["verdict"] == "invalid")


if __name__ == "__main__":
    sys.exit(main())
