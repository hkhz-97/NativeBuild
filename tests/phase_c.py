"""Opt-in release checks for the bundled suite. Requires npm access and PostgreSQL 18 on PATH."""
import argparse
import fcntl
import json
import os
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from measure_phase_b import approved, line, running
from measure_scheduler import trace

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"


@contextmanager
def replace(file, old, new):
    original = file.read_text()
    assert old in original, file
    file.write_text(original.replace(old, new))
    try:
        yield
    finally:
        file.write_text(original)


def no_wait_fallback(tmp, project, env):
    command = [*approved(project, "fast"), "--changed", "routes.ts", "--no-wait"]

    def read(*args):
        return json.loads(subprocess.check_output([CLI, *args], env=env, timeout=5))

    # Leave light capacity available. Only the potential broad fallback is blocked.
    with open(tmp / "state/heavy.lock", "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        before = read("history", project)
        assert not read("queue", "--json")["requests"]
        busy = subprocess.run(command, env=dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1"),
                              capture_output=True, timeout=5)
        assert busy.returncode == 75 and not busy.stdout and b"busy" in busy.stderr.lower(), busy
        assert trace(busy.stderr.decode())["children"] == 0, busy.stderr
        assert not read("queue", "--json")["requests"] and read("history", project) == before

        # A regular narrow check can still run, then time out waiting for broad capacity.
        deadline = subprocess.run([*command[:-1], "--queue-timeout", "1"], env=env,
                                  capture_output=True, timeout=15)
        assert deadline.returncode == 1 and b"timeout" in deadline.stderr, deadline
        first, last = map(json.loads, deadline.stdout.splitlines())
        assert last["stage"] == "broad" and last["status"] == "failed", last
        assert last["run_id"] == first["run_id"] and last["details"]["queued_ms"] >= 950, last
        assert last["details"]["wait_reason"] == "legacy_lock", last
        assert not read("queue", "--json")["requests"]

    # Pausing new admissions makes a second attempt to acquire capacity observable.
    with running(command, env) as proc:
        first = json.loads(line(proc.stdout))
        assert first["status"] == "running", first
        initial = first["details"]
        assert initial["admitted_at_ms"] > 0, first
        try:
            subprocess.check_output([CLI, "queue", "pause"], env=env, timeout=5)
            logs = []
            stages = ("Vitest related: routes.ts", "Vitest broad: all tests")
            for stage in stages:
                while not logs or logs[-1] != stage:
                    logs.append(line(proc.stderr))
                queue = read("queue", "--json")
                assert queue["paused"] is True, queue
                [row] = queue["requests"]
                assert row["status"] == "running" and row["heavy"] is True, row
                assert row["run_id"] == first["run_id"], row
                assert row["request_id"] == initial["request_id"], row
                assert row["admitted_at_ms"] == initial["admitted_at_ms"], row
            out, err = proc.communicate(timeout=30)
            logs.extend(err.decode().splitlines())
            assert proc.returncode == 0, logs
            final = json.loads(out)
            assert final["status"] == "passed" and final["run_id"] == first["run_id"], final
            assert final["stage"] == "broad", final
            details = final["details"]
            assert details["request_id"] == initial["request_id"], details
            assert details["admitted_at_ms"] == initial["admitted_at_ms"], details
            assert details["related"]["tests"] == 0 and details["broad"]["tests"] == 7, details
            assert all(logs.count(stage) == 1 for stage in stages), logs
            assert "direct" not in details and not read("queue", "--json")["requests"], details
        finally:
            subprocess.check_output([CLI, "queue", "resume"], env=env, timeout=5)
    print("PASS: busy fast starts no children and broad fallback keeps its heavy permit", flush=True)


def verify(tmp, strategy=None):
    project = shutil.copytree(ROOT / "fixtures/postgres-suite", tmp / "suite",
                              ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp), "NATIVEBUILD_HOME": str(tmp / "state")}

    if strategy:
        (tmp / "state").mkdir(mode=0o700)
        scheduler = dict(enabled=True, strategy=strategy)
        if strategy == "adaptive":
            scheduler.update(cpu=dict(adaptive_workers=True), max_workers=2)
        (tmp / "state/config.json").write_text(json.dumps(dict(scheduler=scheduler)))

    def queued_request(task):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            queue = json.loads(subprocess.check_output([CLI, "queue", "--json"], env=env, timeout=5))
            for row in queue["requests"]:
                if row["task"] == task and row["status"] == "queued":
                    return row
            time.sleep(.01)
        raise TimeoutError("Expected queued " + task)

    def run(task, changed=None, *, fail=False, foreign=False, workers=None):
        plan = json.loads(subprocess.check_output([CLI, "inspect", project], env=env))
        command = [CLI, "run", project, task, "--approve", plan["tasks"][task]["approval"]]
        if changed:
            command += ["--changed", changed]
        if workers is not None:
            command += ["--workers", str(workers)]
        settings = env.copy()
        if foreign:
            settings["DATABASE_URL"] = "postgresql://127.0.0.1:1/forbidden"
        proc = subprocess.run(command, env=settings, text=True, capture_output=True, timeout=180)
        assert proc.returncode > 0 if fail else proc.returncode == 0, (task, proc.stderr)
        if foreign:
            assert "DATABASE_URL" in proc.stderr, proc.stderr
            return
        event = json.loads(proc.stdout.splitlines()[-1])
        assert event["source_hash"] == plan["source_hash"], event
        assert event["status"] == ("failed" if fail else "passed"), (event, proc.stderr)
        if strategy == "adaptive" and task in ("full", "fast"):
            details = event["details"]
            assert details["adaptive"]["memory_mib"] > 0
            assert details["requested_workers"] == workers
            assert details["effective_workers"] == details["workers"] == (workers or 1)
        return event

    cold = subprocess.run(approved(project, "fast"), env=env, capture_output=True, timeout=15)
    assert cold.returncode and b"Fast checks are offline" in cold.stderr, cold
    assert not list((tmp / "state/dependencies").glob("*/vitest"))
    assert run("full")["details"]["tests"] == 7
    if strategy == "adaptive":
        assert run("full", workers=2)["details"]["tests"] == 7
        denied = subprocess.run([*approved(project, "full"), "--workers", "3"],
                                env=env, capture_output=True, timeout=15)
        assert denied.returncode and not denied.stdout and b"configured maximum" in denied.stderr
        print("PASS: fixed worker counts and rejection above the machine cap", flush=True)
    leaf = run("fast", "leaf.mjs")["details"]
    assert leaf["direct"]["tests"] == leaf["related"]["tests"] == 1, leaf
    price = run("fast", "pricing/price.mjs")["details"]
    assert price["related"]["tests"] == 3 and price["broad"]["tests"] == 7, price
    assert run("fast", "shared.mjs")["details"]["broad"]["tests"] == 7
    empty = run("fast", "routes.ts")["details"]
    assert empty["related"]["tests"] == 0 and empty["broad"]["tests"] == 7
    print("PASS: direct, related, computed import and shared module selection", flush=True)

    if strategy:
        no_wait_fallback(tmp, project, env)
        with open(tmp / "state/heavy.lock", "rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            command = [*approved(project, "fast"), "--changed", "routes.ts"]
            with running(command, env) as narrow:
                first = json.loads(line(narrow.stdout))
                request = queued_request("fast")
                assert request["run_id"] == first["run_id"] and request["heavy"]
                assert request["request_id"] == first["details"]["request_id"]
                with replace(project / "total.test.mjs", "toBe(19)", "toBe(18)"):
                    fcntl.flock(lock, fcntl.LOCK_UN)
                    assert narrow.wait(timeout=10) == 1
                    assert b"inputs changed" in narrow.stderr.read()
                    assert json.loads(line(narrow.stdout))["status"] == "failed"
        print("PASS: stale inputs block broad fallback after an empty selection", flush=True)

    with replace(project / "total.test.mjs", "toBe(19)", "toBe(18)"):
        run("fast", "leaf.mjs")
        run("full", fail=True)
    with replace(project / "routes.json", "/invoices", "/removed"):
        run("full", fail=True)
    full = project / "full.mjs"
    reports = project / ".nativebuild"
    reports.mkdir()
    (reports / "vitest.json").write_text('{"success":true,"numTotalTests":7,"numPassedTests":7,"numFailedTests":0}')
    with replace(full, full.read_text(), "process.exit(0);"):
        run("full", fail=True)
    with replace(full, full.read_text(), """
        import { mkdirSync, writeFileSync } from "node:fs";
        mkdirSync(".nativebuild", {recursive: true});
        writeFileSync(".nativebuild/vitest.json",
          '{"success":true,"numTotalTests":0,"numPassedTests":0,"numFailedTests":0}');
    """):
        run("full", fail=True)
    print("PASS: independent failure, route mismatch, stale and empty reports", flush=True)

    run("integration", fail=True, foreign=True)
    with replace(project / "migrations/001_sales.sql", "CREATE TABLE", "BROKEN SQL"):
        run("integration", fail=True)
    assert run("integration")["checks"]["database"] == "passed"
    print("PASS: foreign connection rejection, failed migration and clean retry")

    # Keep a real transaction in progress while another heavy job queues.
    pause = """
        await client.query("BEGIN");
        console.log(JSON.stringify({data: process.env.NATIVEBUILD_PGDATA}));
        await client.query("SELECT pg_sleep(30)");
    """
    with replace(project / "integration.mjs", 'await stage("migration",', pause + 'await stage("migration",'):
        with running(approved(project, "integration"), env) as db:
            run_id = json.loads(line(db.stdout))["run_id"]
            while True:
                msg = line(db.stderr)
                if msg.startswith('{"data":'):
                    data = Path(json.loads(msg)["data"])
                    break
            assert (data / "postmaster.pid").is_file()
            with running(approved(project, "full"), env) as queued:
                if strategy:
                    request = queued_request("full")
                    assert request["run_id"] is None
                else:
                    waiting = json.loads(line(queued.stdout))["run_id"]
                run("fast", "leaf.mjs")
                assert queued.poll() is None and db.poll() is None
                if strategy:
                    subprocess.check_output([CLI, "queue", "cancel", str(request["request_id"])],
                                            env=env, timeout=5)
                    assert queued.wait(timeout=10) == 130 and not queued.stdout.read()
                for proc, ident in ([(db, run_id)] if strategy else [(queued, waiting), (db, run_id)]):
                    subprocess.check_output([CLI, "stop", str(ident)], env=env, timeout=5)
                    assert proc.wait(timeout=10) == 130
                    assert json.loads(line(proc.stdout))["status"] == "cancelled"
            assert not data.parent.exists()
    print("PASS: priority for fast tests, queue cancellation and database cleanup")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Run without Python optimization to keep acceptance checks enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    for mode in ("static", "adaptive"):
        modes.add_argument("--" + mode, action="store_const", const=mode, dest="strategy",
                           help=f"Exercise the opt-in {mode} queue")
    with tempfile.TemporaryDirectory() as directory:
        verify(Path(directory).resolve(), parser.parse_args().strategy)
