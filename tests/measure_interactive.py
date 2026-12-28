#!/usr/bin/env python3
"""Compare light checks during real builds and same-size edits in live macOS watchers.

Feedback starts at inspection for a light check and at atomic replacement for
a watch edit. A successful node --check is silent, so the terminal event is the
first useful result. Record the subsequent one-shot CLI exit separately.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import math
import os
from pathlib import Path
import random
import select
import struct
import subprocess
import sys
import time

from fair_queue import trial
from measure_adaptive import POLICY, STRATEGIES, host
from measure_mixed import InvalidTrial, MARKERS, require, worker
from measure_phase_b import line, running
from measure_scheduler import INTERVAL, check_build, distribution, fixture
from workflow_queue import cli, project

if sys.platform == "darwin":
    from process_usage import _sample, _ticks, _tree, usage


SCENARIOS = ("light_during_build", "watch_edit")
LIMIT = 1.05
TIMEOUT = POLICY["queue"]["default_timeout_seconds"] + 5


def startup_event(pipe):
    require(select.select([pipe], [], [], TIMEOUT)[0], "Timed out waiting for a worker or watcher")
    return line(pipe)


def source(index):
    return f"const version = '{index:010d}';\n"


def comparison(runs):
    """Resample whole pairs, then compare the two nearest-rank p95s."""
    baseline, candidate = ([row["feedback_ms"] for row in runs[name]] for name in STRATEGIES)
    size = len(baseline)
    require(size == len(candidate) and size > 0 and min(baseline + candidate) > 0,
            "Incomplete interactive pairs")
    if size < 20:
        return dict(verdict="smoke", ratio=None, ratio_ci95=None)
    rank = math.ceil(.95 * size) - 1

    def ratio(indices):
        return (sorted(candidate[i] for i in indices)[rank] /
                sorted(baseline[i] for i in indices)[rank])

    observed = ratio(range(size))
    rng = random.Random(33)
    estimates = sorted(ratio(rng.choices(range(size), k=size)) for _ in range(2000))
    interval = [estimates[49], estimates[1949]]
    if size < 100:
        verdict = "smoke"
    elif observed > LIMIT:
        verdict = "over_budget"
    elif interval[1] > LIMIT:
        verdict = "inconclusive"
    else:
        verdict = "within_budget"
    return dict(verdict=verdict, ratio=observed, ratio_ci95=interval)


def verdict(summary):
    results = {scenario["verdict"] for scenario in summary.values()}
    for result in ("over_budget", "inconclusive", "smoke"):
        if result in results:
            return result
    require(results == {"within_budget"}, "Missing interactive results")
    return "within_budget" if set(summary) == set(SCENARIOS) else "partial"


def validate(events, identity, strategy, task, seen, session=None, generation=None):
    first, final = events
    details = final["details"]
    request = details["request_id"]
    run = final["run_id"]
    require(first["status"] == "running" and final["status"] == "passed"
            and final["exit_code"] == 0 and final["checks"]["fast" if task == "check" else task] == "passed"
            and first["run_id"] == run and first["details"]["request_id"] == request
            and all(event["task"] == task and (event["project"], event["source_hash"]) == identity
                    for event in events), "Unexpected status, task or source")
    require(("adaptive" in details) == (strategy == "adaptive"), "Unexpected scheduler strategy")
    require(type(request) is int and type(run) is int and ("request", request) not in seen
            and ("run", run) not in seen, "Repeated or missing execution")
    watch = details.get("watch")
    require(first["details"].get("watch") == watch, "Watch identity changed")
    if generation is None:
        require(watch is None, "Unexpected watch execution")
    else:
        require(watch and watch["session_id"] and (session is None or watch["session_id"] == session)
                and watch["generation"] == generation and watch["superseded_generation"] is None
                and watch["superseded_request_id"] is None, "Missing, stale or superseded watch edit")
    seen.update([("request", request), ("run", run)])
    return details


def snapshot(pid):
    states = _tree(pid)
    cpu = sum(s.user + s.system + s.child_user + s.child_system for s in states.values())
    return states, _ticks(), cpu


def receive(job, pid, baseline, start):
    # The light tree includes the driver, build and check. For a live edit sample
    # only its watcher and descendants, excluding the other idle watcher.
    states, initial, cpu = baseline
    require(states and not states[pid].exit, "No live sample baseline")
    previous = initial
    samples = []
    missed = 0
    data = bytearray()
    target = start + INTERVAL
    while data.count(b"\n") < 2:
        now = time.monotonic()
        require(now - start < TIMEOUT, "Interactive check timed out")
        if select.select([job.stdout], [], [], max(0, target - now))[0]:
            chunk = os.read(job.stdout.fileno(), 16384)
            feedback = time.monotonic()
            require(chunk and len(data) < 1024 * 1024, "Missing or excessive check output")
            data.extend(chunk)
            if data.count(b"\n") >= 2:
                break
        if time.monotonic() >= target:
            states, ticks, total = snapshot(pid)
            if states and not states[pid].exit and total >= cpu:
                samples.append(_sample(states, initial, previous, ticks, total - cpu))
                previous, cpu = ticks, total
            else:
                missed += 1
            target += INTERVAL
            now = time.monotonic()
            if target <= now:
                missed += 1 + int((now - target) / INTERVAL)
                target = now + INTERVAL
    require(data.endswith(b"\n") and data.count(b"\n") == 2, "Unexpected check events")
    row = dict(feedback_ms=(feedback - start) * 1000, samples=samples, missed_samples=missed)
    row["wall_ms"] = row["feedback_ms"]
    return data, row


class Client:
    def __init__(self, queue, strategy):
        self.q = queue
        self.strategy = strategy
        self.seen = set()
        policy = dict(POLICY, strategy=strategy)
        (queue.state / "config.json").write_text(json.dumps(dict(scheduler=policy)))
        self.project = project(queue, "check", "node --check file.js")
        self.file = self.project / "file.js"
        self.file.write_text(source(0))
        build = queue.root / "build"
        self.expected = fixture(build, True)
        script = build / "build.mjs"
        script.write_text(MARKERS + script.read_text())
        plan = cli(queue, "inspect", build)
        task = plan["tasks"]["build"]
        self.build = [queue.binary, "build", build, "--approve", task["approval"]]
        self.build_identity = (plan["project"], task["source_hash"])

    def inspect(self):
        plan = cli(self.q, "inspect", self.project)
        check = plan["tasks"]["check"]
        return (plan["project"], check["source_hash"]), check["approval"]

    def checked(self, data, identity, row, generation=None):
        events = [json.loads(part) for part in data.splitlines()]
        session = self.session if generation else None
        details = validate(events, identity, self.strategy, "check", self.seen, session, generation)
        row.update(queue_ms=details["queue_ms"], queued_ms=details["queued_ms"],
                   source_hash=identity[1])
        return row

    def light(self):
        q = self.q
        with running(self.build, q.env) as build:
            prefix = [startup_event(build.stderr), startup_event(build.stderr)]
            require(prefix[-1] == "fixture.start", "Build worker did not start")
            pid = os.getpid()
            baseline = snapshot(pid)
            require(not select.select([build.stderr], [], [], 0)[0], "Build ended before request")
            start = time.monotonic()
            identity, approval = self.inspect()
            command = [q.binary, "run", self.project, "check", "--approve", approval]
            with running(command, q.env) as check:
                data, row = receive(check, pid, baseline, start)
                extra, errors = check.communicate(timeout=5)
                row["wall_ms"] = (time.monotonic() - start) * 1000
                require(check.returncode == 0 and not extra and not errors, "Light check failed")
            row["build_active_at_exit"] = not select.select([build.stderr], [], [], 0)[0]
            output, tail = build.communicate(timeout=15)
            row["through_both_exits_ms"] = (time.monotonic() - start) * 1000
            lines = prefix + tail.decode().splitlines()
            require(build.returncode == 0 and lines.count("fixture.start") == 1
                    and lines.count("fixture.complete") == 1, "Incomplete build")
            worker(lines)
            validate([json.loads(part) for part in output.splitlines()], self.build_identity,
                     self.strategy, "build", self.seen)
            check_build(output, q.state, self.expected)
        return self.checked(data, identity, row)

    def start_watch(self, stack):
        identity, approval = self.inspect()
        command = [self.q.binary, "watch", self.project, "check", "--approve", approval]
        self.watch = stack.enter_context(running(command, self.q.env))
        events = [json.loads(startup_event(self.watch.stdout)) for _ in range(2)]
        details = validate(events, identity, self.strategy, "check", self.seen, generation=1)
        self.session = details["watch"]["session_id"]
        self.last = identity[1]

    def edit(self, index):
        pending = self.q.root / "next.js"
        pending.write_text(source(index))
        baseline = snapshot(self.watch.pid)
        start = time.monotonic()
        pending.replace(self.file)
        data, row = receive(self.watch, self.watch.pid, baseline, start)
        identity, _ = self.inspect()
        require(identity[1] != self.last, "Unchanged edit")
        self.last = identity[1]
        return self.checked(data, identity, row, index + 1)

    def stop_watch(self):
        self.watch.terminate()
        extra, errors = self.watch.communicate(timeout=5)
        require(self.watch.returncode == 130 and not extra and not errors, "Unexpected watch shutdown")


def summarize(rows):
    samples = [sample for row in rows for sample in row["samples"]]
    result = {key: distribution(row[key] for row in rows)
              for key in ("feedback_ms", "wall_ms", "queue_ms", "queued_ms")}
    result.update(samples=len(samples), usage=usage(samples),
                  missed_samples=sum(row["missed_samples"] for row in rows),
                  unsampled=sum(not row["samples"] for row in rows),
                  max_interval_ms=max((s["interval_ms"] for s in samples), default=None))
    if "through_both_exits_ms" in rows[0]:
        result["through_both_exits_ms"] = distribution(row["through_both_exits_ms"] for row in rows)
        result["build_active_at_exit"] = sum(row["build_active_at_exit"] for row in rows)
    return result


def compare(binary, report):
    report["node"] = subprocess.check_output(["node", "-p", "process.versions.node"],
                                             env={"PATH": os.environ["PATH"]}, text=True, timeout=5).strip()
    with ExitStack() as stack:
        clients = {key: Client(stack.enter_context(trial(binary)), key) for key in STRATEGIES}
        require(len({c.build_identity[1] for c in clients.values()}) == 1, "Different build inputs")
        rng = random.Random(33)
        for scenario in report["scenarios"]:
            report["current"] = dict(scenario=scenario, pair=0)
            runs = report["runs"][scenario] = {key: [] for key in STRATEGIES}
            for client in clients.values():
                if scenario == "watch_edit":
                    client.start_watch(stack)
                else:
                    client.light()
            for index in range(1, report["pairs"] + 1):
                for key in STRATEGIES if index % 2 else reversed(STRATEGIES):
                    report["current"] = dict(scenario=scenario, pair=index, strategy=key)
                    client = clients[key]
                    if scenario == "watch_edit":
                        # Vary save phase over the watcher's 150 ms poll period.
                        time.sleep(rng.random() * .15)
                        row = client.edit(index)
                    else:
                        row = client.light()
                    runs[key].append(row)
                require(len({rows[-1]["source_hash"] for rows in runs.values()}) == 1,
                        "Different check inputs")
            if scenario == "watch_edit":
                for client in clients.values():
                    client.stop_watch()
            for client in clients.values():
                require(not client.q.requests() and not any((client.q.root / "tmp").iterdir()),
                        "Requests or snapshots remained")
            report["summary"][scenario] = dict(comparison(runs),
                                               strategies={k: summarize(v) for k, v in runs.items()})
    del report["current"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--pairs", type=int, default=100)
    parser.add_argument("--scenario", choices=SCENARIOS, help="Diagnose one scenario independently")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private report")
    binary = args.binary.resolve(strict=True)
    report = dict(schema_version=1, pairs=args.pairs, interval_ms=1000 * INTERVAL, policy=POLICY,
                  sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), limit_ratio=LIMIT,
                  scenarios=[args.scenario] if args.scenario else SCENARIOS,
                  runs={}, summary={}, verdict="invalid")
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        try:
            report["before"] = host()
            compare(binary, report)
            report["after"] = host()
            report["verdict"] = verdict(report["summary"])
        except InvalidTrial as error:
            report["failure"] = str(error)
        except (RuntimeError, ValueError, KeyError, TypeError, IndexError, OSError, struct.error,
                subprocess.SubprocessError) as error:
            report["failure"] = type(error).__name__
        json.dump(report, stream, indent=2)
        stream.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return int(report["verdict"] == "invalid")


if __name__ == "__main__":
    sys.exit(main())
