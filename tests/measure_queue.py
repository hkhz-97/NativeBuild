#!/usr/bin/env python3
"""Exercise the static scheduler using a blocked burst of offline macOS builds.

The old CLI can optionally be measured in a separate state directory. It emits
a run ID before admission. The new CLI must wait without preparing a snapshot.
"""
import argparse
from collections import Counter
import fcntl
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import time

from measure_scheduler import approval, check_build, distribution, trace

if sys.platform == "darwin":
    from process_usage import _children, _read, _ticks, usage


LIMIT = 3
POLICY = {"scheduler": {"enabled": True, "max_concurrent": 4, "max_heavy": LIMIT,
                        "max_per_project": 2, "max_full_checks": 1,
                        "queue": {"max_pending": 150}}}
PAYLOAD = b"q" * (256 * 1024)
DIGEST = hashlib.sha256(PAYLOAD).hexdigest()
BUILD = """import fs from 'node:fs';
import { createHash } from 'node:crypto';
const mark = action => fs.appendFileSync(log, JSON.stringify(
    [action, project, process.ppid, process.pid, Number(process.hrtime.bigint() / 1000n)]
) + '\\n');
mark('start');
const digest = createHash('sha256').update(fs.readFileSync('input.txt')).digest('hex');
fs.mkdirSync('dist');
fs.writeFileSync('dist/index.html', project + ':' + digest);
await new Promise(resolve => setTimeout(resolve, 120));
mark('end');
"""


class InvalidTrial(Exception):
    pass


def require(condition, message):
    if not condition:
        raise InvalidTrial(message)


def elapsed(start):
    return (time.monotonic_ns() - start) / 1e6


def command(env, *args):
    result = subprocess.run(args, env=env, capture_output=True, timeout=30)
    require(result.returncode == 0, f"{args[1]} exited with {result.returncode}")
    return result.stdout


def fixture(home, project):
    root = home / f"project-{project}"
    root.mkdir()
    (root / "package.json").write_text('{"scripts":{"build":"node build.mjs"}}')
    (root / "input.txt").write_bytes(PAYLOAD)
    prefix = f"const project = {project}, log = {json.dumps(str(home / 'markers'))};\n"
    (root / "build.mjs").write_text(prefix + BUILD)
    return root


def pending(home, jobs, baseline):
    """Count actual files staged under the private TMPDIR with heavy.lock held."""
    entries = list((home / "tmp").iterdir())
    copies = [p for p in entries if p.name.startswith(".nativebuild-snapshot-")]
    require(len(copies) == (len(jobs) if baseline else 0), "Unexpected pending snapshot count")
    require(baseline or not entries, "Temporary work created before admission")
    require(not (home / "markers").exists(), "A worker started before admission")
    for folder in ("builds", "dependencies"):
        require(not (home / "state" / folder).exists(), "Work staged in the state directory")
    for job in jobs:
        info = _read(job.pid)
        require(job.poll() is None and not _children(job.pid) and not info.child_user
                and not info.child_system, "Waiting process exited or started a child")
    return dict(count=len(copies),
                bytes=sum(f.stat().st_size for p in copies for f in p.rglob("*") if f.is_file()))


def idle(jobs):
    """Take aggregate CPU deltas and total RSS readings for a stable set of waiters."""
    def sample():
        rows = [_read(job.pid) for job in jobs]
        require(not any(row.exit for row in rows), "Idle waiter exited")
        return _ticks(), sum(row.user + row.system for row in rows), [row.rss for row in rows]

    time.sleep(0.1)
    first, initial_cpu, _ = sample()
    previous, cpu = first, initial_cpu
    samples = []
    for _ in range(20):
        time.sleep(0.1)
        now, current, memory = sample()
        require(current >= cpu and now > previous, "Idle counters reset")
        samples.append(dict(cpu_pct=100 * (current - cpu) / (now - previous),
                            rss_bytes=sum(memory), per_waiter_bytes=memory))
        previous, cpu = now, current
    return dict(count=len(jobs), samples=samples, total=usage(samples),
                per_waiter_bytes=distribution(n for s in samples for n in s["per_waiter_bytes"]),
                mean_cpu_pct=100 * (cpu - initial_cpu) / (previous - first))


def validate_queue(rows, projects):
    ids = {row["request_id"]: row["project"] for row in rows}
    require(len(ids) == len(rows) and all(type(n) is int and n > 0 for n in ids),
            "Invalid or duplicate queue ID")
    require(Counter(row["project"] for row in rows) == Counter(projects),
            "Queued projects differ from the submitted builds")
    require(all(row["status"] == "queued" and row["task"] == "build" and row["reason"]
                and row["run_id"] is None for row in rows), "Unexpected queue state")
    return ids


def concurrency(markers, expected):
    """Reconstruct overlapping work directly from atomic Node append records."""
    started, finished, active = {}, set(), set()
    peak = 0
    for action, project, parent, child, stamp in markers:
        require(parent in expected and project == expected[parent], "Unexpected worker")
        require(type(child) is int and child > 0 and type(stamp) is int, "Invalid marker")
        if action == "start":
            require(parent not in started, "Build started twice")
            require(project not in active, "Overlapping writers in one worktree")
            started[parent] = child, stamp
            active.add(project)
            peak = max(peak, len(active))
            require(peak <= LIMIT, "Heavy slot limit exceeded")
        else:
            require(action == "end" and parent in started and parent not in finished
                    and started[parent][0] == child and started[parent][1] < stamp,
                    "Unexpected worker completion")
            active.remove(project)
            finished.add(parent)
    require(finished == set(expected) and not active, "Missing worker starts or completions")
    require(peak == LIMIT, "The fixture did not exercise all heavy slots")
    return peak


def first_output(jobs, timeout):
    with selectors.DefaultSelector() as selector:
        for job in jobs:
            selector.register(job.stdout, selectors.EVENT_READ, job)
        return [key.data for key, _ in selector.select(timeout)]


def wait_for_legacy_start(job):
    require(first_output([job], 30), "Old CLI did not report a run before admission")
    event = json.loads(job.stdout.readline())
    require(event["status"] == "running", "Old CLI failed to queue")
    return event["run_id"]


def measure_reads(queue, projects, report):
    ids = validate_queue(queue(), projects)
    reads = report["queue_reads_ms"] = []
    for _ in range(20):
        start = time.monotonic_ns()
        current = queue()
        reads.append(elapsed(start))
        require(validate_queue(current, projects) == ids, "Request ID changed while blocked")
    report["read_ms"] = distribution(reads)
    return ids


def cancel_half(binary, env, jobs, projects, ids, report):
    acks, exits = [], []
    by_project = {project: request for request, project in ids.items()}
    for index in range(1, len(jobs) // 2 + 1):
        request = by_project[projects[index]]
        start = time.monotonic_ns()
        command(env, binary, "queue", "cancel", str(request))
        acks.append(elapsed(start))
        stdout, stderr = jobs[index].communicate(timeout=15)
        exits.append(elapsed(start))
        require(jobs[index].returncode == 130 and not stdout
                and trace(stderr.decode())["children"] == 0,
                "Queued cancellation started work or returned an unexpected result")
        del ids[request]
    report.update(cancel_ack_ms=distribution(acks), cancel_exit_ms=distribution(exits),
                  cancel_samples_ms=list(zip(acks, exits)), cancelled=len(acks))


def drain(lock, home, jobs, numbers, stale, report):
    survivors = [0] + list(range(stale, len(jobs)))
    active = [jobs[i] for i in survivors]
    pending(home, active, False)
    require(not first_output(active, 0), "Unexpected run event before admission")
    # This includes preparation, flush and the observing process's wakeup.
    # It is an upper bound on admission latency, not a pure scheduler duration.
    start = time.monotonic_ns()
    fcntl.flock(lock, fcntl.LOCK_UN)
    ready = first_output([jobs[i] for i in survivors if i != stale], 30)
    report["release_to_first_output_ms"] = elapsed(start)
    require(ready, "No build admitted after releasing the heavy lock")
    expected = {}
    deadline = time.monotonic() + 120
    for index in survivors:
        job = jobs[index]
        stdout, stderr = job.communicate(timeout=max(0.1, deadline - time.monotonic()))
        metrics = trace(stderr.decode())
        if index == stale:
            require(job.returncode == 1 and not stdout and metrics["children"] == 0
                    and b"approval" in stderr.lower(), "Stale approval was not rejected")
            report["stale_rejected"] = 1
        else:
            require(job.returncode == 0 and metrics["children"] == 1,
                    "A valid queued build failed or started the wrong number of workers")
            check_build(stdout, home / "state", f"{numbers[index]}:{DIGEST}")
            expected[job.pid] = numbers[index]
    report["release_through_verification_ms"] = elapsed(start)
    markers = [json.loads(line) for line in (home / "markers").read_text().splitlines()]
    report.update(markers=markers, completed=len(expected),
                  peak_workers=concurrency(markers, expected))
    for pid in {record[3] for record in markers}:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        raise InvalidTrial("Worker remained alive after queue drained")
    require(not any((home / "state" / "builds").iterdir()), "Unexpected extra artifacts")


def run_trial(binary, home, count, report, baseline=False):
    state = home / "state"
    tmp = home / "tmp"
    state.mkdir(parents=True, mode=0o700)
    tmp.mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=str(home), NATIVEBUILD_HOME=str(state),
               TMPDIR=str(tmp), NATIVEBUILD_MEASURE_SCHEDULER="1")
    if not baseline:
        (state / "config.json").write_text(json.dumps(POLICY))
    projects = list(range(count))
    if not baseline:
        # Keep the first half individually addressable for cancellation and
        # reserve a unique checkout for the stale approval. Race two pairs.
        for i in (-2, -5):
            projects[i] = projects[i - 1]
    fixtures = {}
    for number in sorted(set(projects)):
        root = fixture(home, number)
        plan = command(env, binary, "inspect", root)
        fixtures[number] = root, approval(plan), json.loads(plan)["project"]

    def queue():
        result = json.loads(command(env, binary, "queue", "--json"))
        require(result["schema_version"] == 1, "Unknown queue schema")
        return result["requests"]

    jobs, run_ids = [], []

    project_ids = [fixtures[n][2] for n in projects]

    def await_queue():
        deadline = time.monotonic() + 60
        while True:
            require(all(job.poll() is None for job in jobs), "CLI exited while awaiting admission")
            rows = queue()
            if len(rows) == len(jobs):
                validate_queue(rows, project_ids[:len(jobs)])
                return
            require(time.monotonic() < deadline, "Queue did not reach expected size")
            time.sleep(0.025)

    report.update(sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  count=count, idle={}, pending={})
    with open(state / "heavy.lock", "xb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            for number in projects:
                root, token, _ = fixtures[number]
                job = subprocess.Popen([binary, "build", root, "--approve", token],
                                       env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                jobs.append(job)
                if baseline:
                    run_ids.append(wait_for_legacy_start(job))
                if len(jobs) in (1, 10, 20, count):
                    if not baseline:
                        await_queue()
                    if len(jobs) in (1, 10):
                        report["idle"][len(jobs)] = idle(jobs)
                    report["pending"][len(jobs)] = pending(home, jobs, baseline)

            if baseline:
                for job, run_id in zip(jobs, run_ids):
                    command(env, binary, "stop", str(run_id))
                    job.communicate(timeout=15)
                    require(job.returncode == 130, "Old CLI did not cancel")
            else:
                ids = measure_reads(queue, project_ids, report)
                cancel_half(binary, env, jobs, project_ids, ids, report)
                stale = count // 2 + 1
                remaining = project_ids[:1] + project_ids[stale:]
                require(validate_queue(queue(), remaining) == ids, "Incorrect queue after cancellation")
                (fixtures[stale][0] / "input.txt").write_bytes(b"z" * len(PAYLOAD))
                drain(lock, home, jobs, projects, stale, report)
                require(not queue(), "Queue did not drain")
            require(not any(tmp.iterdir()), "Temporary snapshots left behind")
        finally:
            for job in jobs:
                if job.poll() is None:
                    job.terminate()
            for job in jobs:
                try:
                    job.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.communicate(timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--baseline", type=Path, help="Older single-slot CLI for pending memory comparison")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--count", type=int, default=100)
    args = parser.parse_args()
    if sys.platform != "darwin" or not 20 <= args.count <= 100 or args.output.exists():
        parser.error("Use macOS, 20 to 100 clients and a new private report file")
    report = dict(schema_version=1, policy=POLICY, verdict="invalid", candidate={})
    candidate = report["candidate"]
    try:
        with tempfile.TemporaryDirectory() as work:
            scratch = Path(work).resolve()
            if args.baseline:
                report["baseline"] = {}
                run_trial(args.baseline.resolve(strict=True), scratch / "old", 20,
                          report["baseline"], baseline=True)
            run_trial(args.binary.resolve(strict=True), scratch / "new", args.count, candidate)
            if args.baseline:
                report["per_waiter_median_rss_delta_bytes"] = {
                    size: candidate["idle"][size]["per_waiter_bytes"]["median"]
                    - report["baseline"]["idle"][size]["per_waiter_bytes"]["median"]
                    for size in (1, 10)
                }
        exceeded = []
        if candidate["idle"][10]["mean_cpu_pct"] > 2:
            exceeded.append("idle_cpu")
        if args.count == 100 and candidate["read_ms"]["p95"] > 25:
            exceeded.append("queue_reads")
        if (candidate["cancel_ack_ms"]["p95"] or candidate["cancel_ack_ms"]["peak"]) > 250:
            exceeded.append("cancel_ack")
        report.update(exceeded=exceeded, verdict="over_budget" if exceeded else "completed")
    except InvalidTrial as exc:
        report["failure"] = str(exc)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        # A subprocess exception may contain approval digests or private paths.
        report["failure"] = type(exc).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("baseline", "candidate")}))
    for key in ("baseline", "candidate"):
        if key in report:
            result = report[key]
            print(key, json.dumps({k: v for k, v in result.items() if k not in (
                "markers", "queue_reads_ms", "cancel_samples_ms", "idle")}))
            for size, data in result.get("idle", {}).items():
                print(key, size, json.dumps({k: v for k, v in data.items() if k != "samples"}))
    return int(report["verdict"] != "completed")


if __name__ == "__main__":
    sys.exit(main())
