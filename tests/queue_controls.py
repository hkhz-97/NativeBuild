#!/usr/bin/env python3
"""Exercise scheduler controls from independent CLI processes against gated Node builds."""
import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import time
from unittest.mock import patch

from fair_queue import trial
from measure_scheduler import approval, check_build, trace


def run(q, *args, reject=False):
    result = subprocess.run([q.binary, *args], env=q.env, cwd=q.root / "gate",
                            capture_output=True, timeout=5)
    if reject:
        if result.returncode <= 0 or not result.stderr:
            raise RuntimeError(f"Expected a CLI error: {result}")
    elif result.returncode:
        raise RuntimeError(f"{args} failed: {result.stderr.decode()}")
    return result


def diagnostics(q, used, *project):
    status = json.loads(run(q, "scheduler", "status", *project, "--json").stdout)
    heavy = status["slots"]["heavy"]
    if (heavy["limit"], heavy["used"], heavy["available"]) != (1, used, 1 - used):
        raise RuntimeError(f"Unexpected heavy slot accounting: {status}")
    doctor = json.loads(run(q, "scheduler", "doctor", *project, "--json").stdout)
    if doctor["ok"] is not True:
        raise RuntimeError(f"Unexpected scheduler diagnosis: {doctor}")


def snapshot(line):
    data = json.loads(line)
    fields = {"request_id", "priority", "status", "reason"}
    if data["schema_version"] != 1 or any(fields - row.keys() for row in data["requests"]):
        raise RuntimeError(f"Invalid queue snapshot: {data}")
    return data["paused"], {row["request_id"]: row for row in data["requests"]}


@contextmanager
def watch(q):
    # Bound reads even if a writer fails to flush a complete NDJSON record.
    with subprocess.Popen([q.binary, "queue", "--json", "--watch"], env=q.env,
                          stdout=subprocess.PIPE) as process:
        pending = b""

        def until(paused):
            nonlocal pending
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if b"\n" not in pending:
                    if not select.select([process.stdout], [], [], .1)[0]:
                        continue
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise RuntimeError("Queue watch exited early")
                    pending += chunk
                    continue
                line, pending = pending.split(b"\n", 1)
                state, rows = snapshot(line)
                if state is paused and rows.keys() == set(q.ids.values()):
                    return rows
            raise TimeoutError(f"Missing watch snapshot for paused={paused}, requests={q.ids}")

        try:
            yield until
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


def finish_promoted(q):
    # Keep the fixture's artifact and request-ID checks, and inspect its two JSON events.
    with patch("fair_queue.check_build", wraps=check_build) as checked:
        q.finish("urgent")
    for event in map(json.loads, checked.call_args.args[0].splitlines()):
        details = event["details"]
        if (details["priority"] != "high" or not event["stage"]
                or details["admitted_at_ms"] <= 0 or details["queued_ms"] < 0
                or "wait_reason" not in details):
            raise RuntimeError(f"Incorrect scheduling details on promoted build: {event}")


def queue_flags(q, request):
    def state():
        paused, rows = snapshot(run(q, "queue", "--json").stdout)
        return paused, {key: (row["status"], row["priority"], row["reason"])
                        for key, row in rows.items()}

    before = state()
    explanation = run(q, "queue", "--json", "explain", request)
    if json.loads(explanation.stdout)["request_id"] != int(request) or state() != before:
        raise RuntimeError("The global --json option must work before explain")
    result = run(q, "queue", "--watch", "pause", reject=True)
    if result.stdout or state() != before:
        raise RuntimeError(f"Invalid flags produced output or changed the queue: {result}")


def controls(binary):
    with trial(binary, slots=1) as q:
        with watch(q) as until:
            if until(False) or (q.state / "timeline.sqlite3").exists():
                raise RuntimeError("Observing an unused home created scheduler state")
    with trial(binary, slots=1) as q:
        q.submit("gate", queued=False)
        q.submit("early")
        q.submit("urgent", "low")
        q.submit("remove")
        diagnostics(q, 1)
        urgent = str(q.ids["urgent"])
        explanation = json.loads(run(q, "queue", "explain", urgent, "--json").stdout)
        if explanation["request_id"] != int(urgent) or explanation["reason"] != "heavy_limit":
            raise RuntimeError(f"Unexpected wait explanation: {explanation}")
        with watch(q) as until:
            if until(False)[int(urgent)]["priority"] != "low":
                raise RuntimeError("Missing initial project priority")
            queue_flags(q, urgent)
            run(q, "queue", "explain", "invalid", "--json", reject=True)
            run(q, "queue", "pause", "--bogus", reject=True)
            run(q, "queue", "priority", urgent, "unknown", reject=True)
            run(q, "queue", "priority", urgent, "high")
            q.cancel("remove")
            run(q, "queue", "pause")
            q.finish("gate")
            # With no occupied slots, a fresh client still has to wait for resume.
            q.submit("late", "low")
            q.wait("paused reasons", lambda: all(
                row["reason"] == "paused" for row in q.requests().values()))
            paused, rows = snapshot(run(q, "queue", "--json").stdout)
            if paused is not True or any(row["status"] != "queued" for row in rows.values()):
                raise RuntimeError(f"Pause did not persist across clients: {rows}")
            diagnostics(q, 0, q.root / "gate")
            if until(True)[int(urgent)]["priority"] != "high":
                raise RuntimeError("Missing priority update in queue watch")
            run(q, "queue", "resume")
            finish_promoted(q)
            run(q, "queue", "cancel", urgent, reject=True)
            q.finish("early")
            q.finish("late")
            until(False)
    print("PASS diagnostics, watch, priority order, cancellation and persistent pause")


def saturated_fifo(binary):
    with trial(binary, policy="fifo", slots=1) as q:
        path = q.state / "config.json"
        config = json.loads(path.read_text())
        config["scheduler"]["max_concurrent"] = 1
        path.write_text(json.dumps(config))
        q.submit("gate", queued=False)
        q.submit("waiting")
        request = str(q.ids["waiting"])
        report = json.loads(run(q, "queue", "explain", request, "--json").stdout)
        if (report["reason"] != "global_limit"
                or report["blocking_request_ids"] != [q.ids["gate"]]):
            raise RuntimeError(f"Incorrect global capacity explanation: {report}")
        for value in ("0", "-1", "unknown"):
            run(q, "queue", "cancel", value, reject=True)
        run(q, "queue", "priority", request, "high", reject=True)
        run(q, "queue", "priority", str(q.ids["gate"]), "normal", reject=True)
        public = run(q, "queue").stdout
        if b"global_limit" not in public or not public.startswith(b"REQUEST"):
            raise RuntimeError(f"Missing human-readable queue: {public}")
        diagnostics(q, 1)
        if len(list(q.root.glob("*.started"))) != 1 or len(q.requests()) != 2:
            raise RuntimeError("Inspecting a saturated queue started extra work")
        # Existing callers put the global --json option before cancel.
        result = json.loads(run(q, "queue", "--json", "cancel", request).stdout)
        job = q.jobs.pop("waiting")
        out, _ = job.communicate(timeout=5)
        if job.returncode != 130 or out or result["request_id"] != q.ids.pop("waiting"):
            raise RuntimeError(f"Global JSON cancellation failed: {result}")
        q.finish("gate")
    print("PASS saturated FIFO diagnostics, invalid IDs and JSON cancellation")


def execution_flags(binary):
    with trial(binary, slots=1) as q:
        q.submit("gate", queued=False)
        project = q.root / "gate"
        build = ["build", project, "--approve", approval(run(q, "inspect", project).stdout)]
        run(q, *build, "--priority", "unknown", reject=True)
        run(q, *build, "--queue-timeout", "-1", reject=True)
        busy = run(q, *build, "--no-wait", reject=True)
        if busy.returncode != 75 or busy.stdout or b"busy" not in busy.stderr.lower():
            raise RuntimeError(f"Invalid busy result: {busy}")

        # Observe the CLI override on a live request before its deadline expires.
        cmd = [binary, *build, "--priority", "high", "--queue-timeout", "1"]
        with subprocess.Popen(cmd, env=q.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as job:
            try:
                waiting = []

                def registered():
                    waiting.extend(row for row in q.requests().values() if row["status"] == "queued")
                    return waiting or job.poll() is not None

                q.wait("timed request", registered)
                out, err = job.communicate(timeout=5)
            finally:
                if job.poll() is None:
                    job.kill()
        if len(waiting) != 1 or waiting[0]["priority"] != "high":
            raise RuntimeError(f"Missing CLI priority override: {waiting}, {err.decode()}")
        expected = f"queue timeout ({waiting[0]['reason']})".encode()
        if job.returncode != 1 or out or expected not in err.lower():
            raise RuntimeError(f"Invalid timeout result: {job.returncode}, {out}, {err}")
        if set(q.requests()) != {q.ids["gate"]} or len(list(q.root.glob("*.started"))) != 1:
            raise RuntimeError("Rejected builds started work or left pending requests")
        q.finish("gate")
    print("PASS busy exit 75, CLI priority, timeout exit 1 and cleanup")


def rejected_before_start(q, args, code, message, timeout):
    result = subprocess.run([q.binary, *args], env=dict(q.env, NATIVEBUILD_MEASURE_SCHEDULER="1"),
                            capture_output=True, timeout=timeout)
    if (result.returncode != code or result.stdout or message not in result.stderr.lower()
            or trace(result.stderr.decode())["children"] != 0):
        raise RuntimeError(f"Expected {message!r} before any child started: {result}")


def benchmark(binary):
    with trial(binary, slots=1) as q:
        project = q.root / "gate"
        project.mkdir()
        (project / "package.json").write_text('{"scripts":{"check":"node --check file.js"}}')
        (project / "file.js").write_text("const value = 42;")
        plan = json.loads(run(q, "inspect", project).stdout)
        bench = ["bench", project, "check", "--approve", plan["tasks"]["check"]["approval"],
                 "--runs", "3"]
        run(q, "queue", "pause")
        try:
            rejected_before_start(q, [*bench, "--no-wait"], 75, b"busy", 2)
            q.jobs["check"] = subprocess.Popen([binary, *bench], env=q.env,
                                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            q.wait("paused benchmark", lambda: bool(q.requests()))
            [row] = q.requests().values()
            if row["task"] != "check" or row["status"] != "queued" or row["reason"] != "paused":
                raise RuntimeError(f"Benchmark bypassed pause: {row}")
            q.ids["check"] = row["request_id"]
            q.cancel("check")  # Requires exit 130 and empty stdout.
        finally:
            run(q, "queue", "resume")

        def sequence():
            with closing(sqlite3.connect(q.state / "timeline.sqlite3")) as db:
                return db.execute("SELECT seq FROM sqlite_sequence WHERE name='scheduler_tasks'").fetchone()[0]

        before = sequence()
        result = subprocess.run([binary, *bench, "--no-wait"], capture_output=True, timeout=10,
                                env=dict(q.env, NATIVEBUILD_MEASURE_SCHEDULER="1"))
        if (result.returncode or json.loads(result.stdout)["runs"] != 3
                or trace(result.stderr.decode())["children"] != 3 or sequence() - before != 1):
            raise RuntimeError(f"Expected three checks under one benchmark permit: {result}")
    print("PASS benchmark busy, cancellation and three checks under one permit")


def sqlite_contention(binary):
    with trial(binary, slots=1) as q:
        # Seed the timeline and release all slots before blocking only SQLite writers.
        q.submit("gate", queued=False)
        q.finish("gate")
        project = q.root / "gate"
        build = ["build", project, "--approve", approval(run(q, "inspect", project).stdout)]
        history = run(q, "history", project).stdout
        started = set(q.root.glob("*.started"))
        with closing(sqlite3.connect(q.state / "timeline.sqlite3")) as db:
            db.execute("BEGIN IMMEDIATE")
            rejected_before_start(q, [*build, "--no-wait"], 75, b"busy", 2)
            rejected_before_start(q, [*build, "--queue-timeout", "1"], 1, b"queue timeout (scheduler_lock)", 3)
            rejected_before_start(q, [*build, "--queue-timeout", "30"], 1,
                                  b"scheduler lock wait failed (scheduler_lock)", 9)
        if run(q, "history", project).stdout != history or set(q.root.glob("*.started")) != started:
            raise RuntimeError("SQLite contention started a build or changed history")
    print("PASS no-wait and queue timeout bound SQLite writer contention")


def ceiling(binary):
    with trial(binary, slots=1) as q:
        config = q.state / "config.json"
        settings = json.loads(config.read_text())
        settings["scheduler"]["max_priority"] = "normal"
        config.write_text(json.dumps(settings))
        q.submit("gate", queued=False)
        q.submit("waiting", "low")
        request = q.ids["waiting"]
        run(q, "queue", "priority", str(request), "high", reject=True)
        if q.requests()[request]["priority"] != "low":
            raise RuntimeError("Rejected priority change modified the request")
        q.cancel("waiting")
        q.finish("gate")
    print("PASS policy ceiling prevents escalation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    binary = parser.parse_args().binary.resolve(strict=True)
    controls(binary)
    saturated_fifo(binary)
    execution_flags(binary)
    ceiling(binary)
    benchmark(binary)
    sqlite_contention(binary)
