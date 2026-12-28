#!/usr/bin/env python3
"""Compare warm one-slot SQLite verification on macOS, with separate CPU/RSS trials."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import select
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from measure_mixed import InvalidTrial, prepare, require
from measure_scheduler import distribution, INTERVAL, VARIANTS
from workflow_queue import PROFILE, RUNNER, responses

if sys.platform == "darwin":
    from process_usage import measure, usage


def timed(command, env, *, cwd=None, feedback=b"reader POST /books ", reply=None):
    # Time the first complete result line, then validate the work after exit.
    begin = time.monotonic_ns()
    with subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.PIPE if reply else None,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as job:
        try:
            if reply:
                report = bytearray()
                while not report.endswith(b"\n"):
                    left = 15 - (time.monotonic_ns() - begin) / 1e9
                    require(left > 0 and select.select([job.stdout], [], [], left)[0],
                            "No inspection before deadline")
                    data = os.read(job.stdout.fileno(), 4096)
                    require(data and len(report) + len(data) <= 1024 * 1024, "Invalid inspection")
                    report.extend(data)
                job.stdin.write(reply(report))
                job.stdin.flush()
                approved = time.monotonic_ns()
            prefix = bytearray()
            while True:
                left = 15 - (time.monotonic_ns() - begin) / 1e9
                require(left > 0 and select.select([job.stderr], [], [], left)[0],
                        "No workflow feedback before deadline")
                chunk = os.read(job.stderr.fileno(), 4096)
                received = time.monotonic_ns()
                require(chunk, "Verification exited without workflow feedback")
                prefix.extend(chunk)
                if feedback in prefix.rpartition(b"\n")[0]:
                    break
            out, tail = job.communicate(timeout=15)
            end = time.monotonic_ns()
        finally:
            if job.poll() is None:
                job.terminate()
                try:
                    job.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    job.kill()
    result = dict(returncode=job.returncode, stdout=out.decode(), stderr=(prefix + tail).decode(),
                  feedback_ms=(received - begin) / 1e6, wall_ms=(end - begin) / 1e6)
    if reply:
        result["inspection_ms"] = (approved - begin) / 1e6
    return result


def run(plan, reference, seen, sample=False):
    commands, identities, env = plan
    result = (measure(commands[0], None, env, timeout=30, interval=INTERVAL)
              if sample else timed(commands[0], env))
    require(result["returncode"] == 0, "Verification failed")
    start, end = map(json.loads, result["stdout"].splitlines())
    require(start["status"] == "running" and end["status"] == "passed"
            and start["run_id"] == end["run_id"]
            and end["checks"]["full"] == end["checks"]["database"] == "passed",
            "Missing verification stages")
    require(all(row["task"] == "verify" and (row["project"], row["source_hash"]) == identities[0]
                and row["details"]["request_id"] == start["details"]["request_id"]
                for row in (start, end)), "Inputs or reservation changed during verification")
    for field, value in (("run", end["run_id"]), ("request", end["details"]["request_id"])):
        require((field, value) not in seen, "Repeated work identity")
        seen.add((field, value))
    require(responses(result["stderr"].encode()) == reference, "Journey or route results changed")
    require(not any(Path(env["TMPDIR"]).iterdir()), "Unreleased snapshot")
    if sample:
        require(result["samples"], "Missing process-tree samples")
        return result["samples"]
    return dict(run_id=end["run_id"], request_id=end["details"]["request_id"],
                queue_ms=end["details"]["queue_ms"], wall_ms=result["wall_ms"],
                feedback_ms=result["feedback_ms"])


def paired(runs, field):
    changes = [100 * (b[field] / a[field] - 1) for a, b in zip(*(runs[name] for name in VARIANTS))]
    return paired_summary(changes)


def paired_summary(changes):
    result = distribution(changes)
    if len(changes) >= 20:
        rng = random.Random(31)
        medians = sorted(statistics.median(rng.choices(changes, k=len(changes))) for _ in range(5000))
        result["median_ci95"] = [medians[124], medians[4874]]
    return result


def host():
    return subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level",
                                    "vm.swapusage"], text=True, timeout=5).splitlines()


def compare(variants, work, pairs, report):
    ignore = shutil.ignore_patterns(".nativebuild", "node_modules", "dist")
    project = shutil.copytree(PROFILE, work / "web", ignore=ignore)
    direct = shutil.copytree(project, work / "reference")
    node = subprocess.check_output(["node", "-p", "process.versions.node"],
                                   env={"PATH": os.environ["PATH"]}, text=True, timeout=5).strip()
    reference = responses(subprocess.run(
        ["node", "--input-type=module", "--eval", RUNNER, "verify", "0"], cwd=direct,
        env=dict(PATH=os.environ["PATH"], HOME=str(work)), capture_output=True,
        check=True, timeout=15).stderr)
    plans = {name: prepare(binary, work / name, 1, [(project, "verify", None)])
             for name, binary in variants.items()}
    require(plans["baseline"][1] == plans["candidate"][1], "Different approved inputs")
    report.update(node=node, source_hash=plans["baseline"][1][0][1],
                  sha256={k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in variants.items()},
                  host_before=host(), warmup={}, runs={k: [] for k in variants})
    seen = {name: set() for name in variants}
    for name in VARIANTS:
        report["warmup"][name] = run(plans[name], reference, seen[name])
    runs = report["runs"]
    for i in range(pairs):
        for name in VARIANTS[::1 if i % 2 == 0 else -1]:
            runs[name].append(run(plans[name], reference, seen[name]))
    report["host_after"] = host()

    # Sampling short jobs can exceed a 1% budget by itself. Keep these out
    # of the paired clocks and check the same outputs on every invocation.
    samples = {name: [] for name in variants}
    for i in range(report["sample_pairs"]):
        for name in VARIANTS[::1 if i % 2 == 0 else -1]:
            samples[name].extend(run(plans[name], reference, seen[name], sample=True))
    summary = report["summary"] = {}
    for name, binary in variants.items():
        queue = subprocess.check_output([binary, "queue", "--json"], env=plans[name][2], timeout=5)
        require(not json.loads(queue)["requests"], "Unreleased verification permit")
        summary[name] = {key: distribution(row[key] for row in runs[name])
                         for key in ("wall_ms", "feedback_ms", "queue_ms")}
        summary[name].update(samples=len(samples[name]), usage=usage(samples[name]),
                             verified=pairs, posts=3 * pairs, routes=6 * pairs)
    report["paired_change_pct"] = {key: paired(runs, key) for key in ("wall_ms", "feedback_ms")}
    old, new = (summary[name]["wall_ms"]["median"] for name in VARIANTS)
    report["median_change_pct"] = 100 * (new / old - 1)
    if pairs < 20:
        report["verdict"] = "smoke"
    else:
        delta = report["paired_change_pct"]["wall_ms"]
        limit = report["limit_pct"]
        if max(delta["median"], report["median_change_pct"]) > limit:
            report["verdict"] = "over_budget"
        elif delta["median_ci95"][1] > limit:
            report["verdict"] = "inconclusive"
        else:
            report["verdict"] = "within_budget"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--pairs", type=int, default=40)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not __debug__ or sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, Python assertions, a positive pair count and a new private report")
    variants = dict(baseline=args.baseline.resolve(strict=True), candidate=args.binary.resolve(strict=True))
    report = dict(schema_version=1, pairs=args.pairs, sample_pairs=min(6, args.pairs),
                  interval_ms=1000 * INTERVAL, limit_pct=1, verdict="invalid")
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(variants, Path(work).resolve(), args.pairs, report)
    except InvalidTrial as error:
        report["failure"] = str(error)
    except (AssertionError, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as error:
        report["failure"] = type(error).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("warmup", "runs")}, indent=2))
    return int(report["verdict"] in ("over_budget", "invalid"))


if __name__ == "__main__":
    sys.exit(main())
