#!/usr/bin/env python3
"""Exercise the disposable v1 workflow. Never use an existing project or queue home."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

from measure_mixed import InvalidTrial
from measure_scheduler import INTERVAL, distribution, trace
from measure_workflow import host, timed

if sys.platform == "darwin":
    from process_usage import measure, usage


FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "workflow"
STAGES = ["migrate", "ready", "restart", "test", "worker", "output", "cleanup"]
ROUTES = ("node", "herdr-ci", "legacy", "static", "adaptive")
ENTRY = ["node", "workflow.mjs"]


def expected_proof(spec):
    return dict(version=1, stages=STAGES, skipped=0, pending=0,
                tests=[dict(test, status="passed") for test in spec["tests"]],
                output_sha256=spec["output_sha256"])


def check_proof(result, expected):
    if json.dumps(result, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError("Coverage, stage or output mismatch")


def check_job(job):
    times = [job.get(key) for key in ("createdAt", "startedAt", "finishedAt")]
    if (job["command"] != " ".join(ENTRY) or job["state"] != "passed" or job["exitCode"] != 0
            or job["lane"] != "ci" or any(type(t) is not int for t in times)
            or not times[0] <= times[1] <= times[2]):
        raise ValueError("Expected one completed, queued reference job")
    return times[1] - times[0]


def check_ports(stderr, expected=4):
    ports = re.findall(r"^workflow port (\d+)$", stderr, re.M)
    if len(ports) != expected or any(a == b for a, b in zip(ports[::2], ports[1::2])):
        raise ValueError("Missing or shared service ports")
    for port in ports:
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex(("127.0.0.1", int(port))) == 0:
                raise ValueError("Service still running after exit")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Trial:
    repetitions = 1

    def __init__(self, base, args, route):
        self.binary, self.route = args.binary, route
        self.external = args.herdr_ci
        self.scheduled = route in ("static", "adaptive")
        self.native = route not in ("node", "herdr-ci")
        self.seen = set()
        self.requests = set()
        self.project = base / "project"
        self.state, self.queue, self.tmp = (base / key for key in ("state", ".local/state/herdr-ci", "tmp"))
        for path in (self.state, self.queue, self.tmp):
            path.mkdir(mode=0o700, parents=True)
        self.env = dict(PATH=os.environ["PATH"], HOME=str(base), TMPDIR=str(self.tmp),
                        HERDR_CI_HOME=str(self.queue),
                        NATIVEBUILD_HOME=str(self.state), CI="1")
        if self.scheduled:
            config = dict(scheduler=dict(enabled=True, strategy=route, max_concurrent=1,
                                         max_heavy=1, max_full_checks=1, max_per_project=1))
            (self.state / "config.json").write_text(json.dumps(config))
        if route == "herdr-ci":
            (self.queue / "lanes.json").write_text('{"ci":1}')
        shutil.copytree(FIXTURE, self.project)
        self.source = (self.project / "workflow.mjs").read_text()
        self.manifest = json.loads((self.project / "package.json").read_text())
        self.expected = expected_proof(self.manifest["nativebuild"]["workflow"])
        self.notes = (self.project / "notes.test.mjs").read_text()

    def edit(self, index):
        # Change the persisted value, its HTTP assertion and the independently
        # expected export. A stale snapshot cannot satisfy the new contract.
        value = f"note-{index:06d}"
        if self.notes.count('"paper"') != 2:
            raise ValueError("Update the driver for the new note fixture")
        (self.project / "notes.test.mjs").write_text(self.notes.replace('"paper"', json.dumps(value)))
        output = f"notes:{value}\nphotos:cloud\n".encode()
        spec = self.manifest["nativebuild"]["workflow"]
        spec["output_sha256"] = hashlib.sha256(output).hexdigest()
        (self.project / "package.json").write_text(json.dumps(self.manifest))
        self.expected = expected_proof(spec)

    def cli(self, *args):
        return json.loads(subprocess.check_output([self.binary, *args], env=self.env, timeout=10))

    def command(self):
        if self.route == "node":
            return ENTRY, None
        if self.route == "herdr-ci":
            return [self.external, "run", "--lane", "ci", "--max-wait", "10", "--", *ENTRY], None
        task = self.cli("inspect", self.project)["tasks"]["verify"]
        return [self.binary, "run", self.project, "verify", "--approve", task["approval"]], task

    def drained(self):
        if any(self.tmp.iterdir()) or list(self.project.glob(".workflow-*")):
            raise ValueError("Workflow left temporary data")
        if self.native and self.cli("queue", "--json")["requests"]:
            raise ValueError("Workflow did not release its reservation")

    def record(self, out, task, jobs):
        if out["returncode"] or out["stderr"].splitlines().count("workflow ready") != self.repetitions:
            raise ValueError("Unexpected number of successful service startups")
        check_ports(out["stderr"], expected=4 * self.repetitions)
        record = {}
        if self.native:
            start, end = map(json.loads, out["stdout"].splitlines())
            details = end["details"]
            if self.repetitions > 1 and details["workflow_repetitions"] != self.repetitions:
                raise ValueError("Incomplete workflow batch")
            if (start["status"] != "running" or end["status"] != "passed"
                    or start["run_id"] != end["run_id"] or end["task"] != "verify"
                    or end["source_hash"] != task["source_hash"]
                    or end["checks"]["full"] != "passed" or end["checks"]["database"] != "passed"
                    or end["run_id"] in self.seen):
                raise ValueError("Unverified or repeated workflow")
            self.seen.add(end["run_id"])
            if self.scheduled:
                request = details["request_id"]
                if (request in self.requests or start["details"]["request_id"] != request
                        or details["workflow_id"] != end["run_id"]
                        or details["workflow_stages"] != STAGES):
                    raise ValueError("Workflow admission changed")
                self.requests.add(request)
                record["request_id"] = request
            check_proof(details["workflow_result"], self.expected)
            phases = trace(out["stderr"])
            if phases["children"] != 1:
                raise ValueError("Expected exactly one supervised entry point")
            record.update(queue_ms=details["queue_ms"], admission_ms=phases["admission_ns"] / 1e6,
                          run_id=end["run_id"], execute_ms=phases["execute_ns"] / 1e6)
        else:
            report = self.project / "workflow-result.json"
            output = self.project / "workflow-output.txt"
            check_proof(json.loads(report.read_text()), self.expected)
            if digest(output) != self.expected["output_sha256"]:
                raise ValueError("Wrong reference output bytes")
            report.unlink()
            output.unlink()
        new = set(self.queue.glob("jobs/*.json")) - jobs
        if self.route == "herdr-ci":
            job, = new
            record["queue_ms"] = check_job(json.loads(job.read_text()))
        elif new:
            raise ValueError("Unexpected external queue entry")
        self.drained()
        return dict(record, output_sha256=self.expected["output_sha256"])

    def run(self, edit=None, sample=False):
        if edit is not None:
            self.edit(edit)
        jobs = set(self.queue.glob("jobs/*.json"))
        begin = time.monotonic_ns()
        cmd, task = self.command()
        approval_ms = (time.monotonic_ns() - begin) / 1e6 if self.native else 0
        env = dict(self.env, NATIVEBUILD_MEASURE_SCHEDULER="1") if self.native else self.env
        if sample:
            out = measure(cmd, self.project, env, timeout=30, interval=INTERVAL)
            self.record(out, task, jobs)
            if not out["samples"]:
                raise ValueError("Missing resource samples")
            return out["samples"]
        out = timed(cmd, env, cwd=self.project, feedback=b"workflow ready")
        wall = (time.monotonic_ns() - begin) / 1e6
        return dict(self.record(out, task, jobs), wall_ms=wall, run_ms=out["wall_ms"],
                    inspection_ms=approval_ms, feedback_ms=approval_ms + out["feedback_ms"])


def compare(args, base, report):
    trials = {name: Trial(base / name, args, name) for name in ROUTES}
    report.update(host_before=host(), expected=trials["node"].expected,
                  node=subprocess.check_output(["node", "--version"], text=True).strip(),
                  sha256=dict(binary=digest(args.binary), herdr_ci=digest(args.herdr_ci)),
                  rows={}, summary={}, resources={})
    for scenario, count in (("fresh", min(args.runs, 5)), ("warm", args.runs), ("edited", args.runs)):
        rows = report["rows"][scenario] = {name: [] for name in ROUTES}
        if scenario == "warm":
            for trial in trials.values():
                trial.run()
        for i in range(count):
            offset = i % len(ROUTES)
            for name in ROUTES[offset:] + ROUTES[:offset]:
                trial = (Trial(base / f"fresh-{i}-{name}", args, name)
                         if scenario == "fresh" else trials[name])
                rows[name].append(trial.run(i if scenario == "edited" else None))
            if len({rows[name][-1]["output_sha256"] for name in ROUTES}) != 1:
                raise ValueError("Different output across routes")
        report["summary"][scenario] = {}
        for name, records in rows.items():
            if scenario == "edited" and len({r["output_sha256"] for r in records}) != count:
                raise ValueError("Repeated export across changed inputs")
            report["summary"][scenario][name] = {
                field: distribution(row[field] for row in records)
                for field in records[0] if field.endswith("_ms")}
    report["host_after_timing"] = host()
    report["sample_scope"] = "run_only_warm_final_edit"
    samples = {name: [] for name in ROUTES}
    for i in range(min(args.runs, 6)):
        for name in ROUTES[::1 if i % 2 == 0 else -1]:
            samples[name].extend(trials[name].run(sample=True))
    for name, observed in samples.items():
        report["resources"][name] = dict(count=len(observed), **usage(observed))
    report["host_after"] = host()
    report["verdict"] = "completed" if args.runs >= 20 else "smoke"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--herdr-ci", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.runs < 1:
        parser.error("Use macOS and a positive number of trials")
    args.binary = args.binary.resolve(strict=True)
    args.herdr_ci = args.herdr_ci.resolve(strict=True)
    report = dict(schema_version=1, verdict="invalid", runs=args.runs, interval_ms=INTERVAL * 1000)
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        try:
            with tempfile.TemporaryDirectory() as work:
                compare(args, Path(work).resolve(), report)
        except (InvalidTrial, ValueError, OSError, KeyError, subprocess.SubprocessError) as error:
            report["failure"] = type(error).__name__
            raise
        finally:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    main()
