#!/usr/bin/env python3
"""Check scheduled workflows, distinct manual runs and watch generations with a release CLI."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

from fair_queue import trial
from measure_phase_b import line, running
from measure_sqlite import PROFILE, RUNNER


def cli(q, *args):
    return json.loads(subprocess.check_output([q.binary, *args], env=q.env, timeout=5))


def single_slot(q):
    config = {"enabled": True, "max_concurrent": 1, "max_heavy": 1, "max_full_checks": 1}
    (q.state / "config.json").write_text(json.dumps({"scheduler": config}))


def project(q, task, script):
    root = q.root / "project"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"scripts": {task: script}}))
    return root


def nested_claims(binary):
    # A child-only resource must exclude other projects even with a free heavy slot.
    with trial(binary, slots=2) as q:
        q.submit("gate", resources=["catalog"], queued=False)
        root = shutil.copytree(PROFILE, q.root / "web",
                               ignore=shutil.ignore_patterns("node_modules", ".nativebuild", "dist"))
        (root / "nativebuild.json").write_text(json.dumps({
            "tasks": {"journey": {"exclusive": ["catalog"]}}}))
        token = cli(q, "inspect", root)["tasks"]["verify"]["approval"]
        command = [binary, "verify", root, "--approve", token, "--no-wait"]
        denied = subprocess.run(command, env=q.env, capture_output=True, timeout=5)
        assert denied.returncode == 75 and not denied.stdout and b"resource_conflict" in denied.stderr
        assert cli(q, "history", root) == [] and len(q.requests()) == 1
        q.finish("gate")
        ready = subprocess.run(command, env=q.env, capture_output=True, timeout=15, check=True)
        started, done = map(json.loads, ready.stdout.splitlines())
        assert done["status"] == "passed" and done["details"]["workflow_id"] == started["run_id"]
        assert not q.requests()
    print("PASS a child resource blocks the whole workflow until the other owner releases it",
          flush=True)


def manual(binary):
    with trial(binary) as q:
        single_slot(q)
        root = project(q, "test", "node test.mjs")
        log = q.root / "executions"
        (root / "test.mjs").write_text(f"""
import {{ appendFileSync }} from 'node:fs';
import assert from 'node:assert/strict';
const answer = 6 * 7;
assert.equal(answer, 42);
appendFileSync({json.dumps(str(log))}, JSON.stringify([process.ppid, "six times seven", answer]) + '\\n');
""")
        task = cli(q, "inspect", root)["tasks"]["test"]
        cli(q, "queue", "pause", "--json")
        for i in range(10):
            q.jobs[i] = subprocess.Popen([binary, "test", root, "--approve", task["approval"]],
                                         env=q.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        q.wait("ten manual requests", lambda: len(q.requests()) == 10)
        pending = q.requests()
        assert all(row["status"] == "queued" and row["run_id"] is None for row in pending.values())
        assert not log.exists()
        cli(q, "queue", "resume", "--json")
        runs = set()
        expected = []
        for i in range(10):
            job = q.jobs[i]
            out, err = job.communicate(timeout=15)
            assert job.returncode == 0, err
            first, final = map(json.loads, out.splitlines())
            assert first["status"] == "running" and final["status"] == "passed", final
            assert first["run_id"] == final["run_id"]
            assert first["source_hash"] == final["source_hash"] == task["source_hash"]
            request = first["details"]["request_id"]
            assert final["details"]["request_id"] == request
            pending.pop(request)
            runs.add(final["run_id"])
            expected.append([job.pid, "six times seven", 42])
            del q.jobs[i]
        assert not pending and len(runs) == 10
        assert sorted(map(json.loads, log.read_text().splitlines())) == sorted(expected)
        assert {event["run_id"] for event in cli(q, "history", root)} == runs
    print("PASS ten equivalent requests ran ten independent tests", flush=True)


def responses(stderr):
    lines = stderr.decode().splitlines()
    report = json.loads(lines[-1])
    assert report == {"result": {"books": 1, "published": 1}, "routes": 6, "posts": 3}, report
    routes = [re.sub(r" \([0-9.]+ ms\)$", "", line) for line in lines if " → " in line]
    assert len(routes) == 9, routes
    return routes


def verify(binary):
    with trial(binary) as q:
        single_slot(q)
        ignore = shutil.ignore_patterns("node_modules", ".nativebuild", "dist")
        direct = shutil.copytree(PROFILE, q.root / "reference", ignore=ignore)
        original = subprocess.run(["node", "--input-type=module", "--eval", RUNNER, "verify", "0"],
                                  cwd=direct, env=q.env, capture_output=True, check=True, timeout=10)
        reference = responses(original.stderr)
        root = shutil.copytree(PROFILE, q.root / "project", ignore=ignore)
        module = root / "web.mjs"
        source = module.read_text()
        release = q.root / "release"
        routes = q.root / "routes"
        # Pause inside an owned transaction, before the first database write.
        gate = f"""
  db.exec("BEGIN");
  console.error(JSON.stringify({{database:db.location()}}));
  const deadline = Date.now() + 15000;
  while (!existsSync({json.dumps(str(release))})) {{
    if (Date.now() > deadline) throw Error('Fixture gate timed out');
    await new Promise(resolve => setTimeout(resolve, 10));
  }}
  db.exec("ROLLBACK");
"""
        source = ('import { existsSync, writeFileSync } from "node:fs";\n' + source).replace(
            "export function routes(db) {",
            "export function routes(db) {\n  writeFileSync(" + json.dumps(str(routes)) + ", 'called');")
        for state, code in (("passed", 0), ("failed", 1), ("cancelled", 130)):
            release.unlink(missing_ok=True)
            routes.unlink(missing_ok=True)
            fail = '  throw Error("Injected prerequisite failure");\n' if code == 1 else ""
            start = "export async function journey({ request, db }) {"
            module.write_text(source.replace(start, start + gate + fail))
            plan = cli(q, "inspect", root)["tasks"]["verify"]
            with running([binary, "verify", root, "--approve", plan["approval"]], q.env) as job:
                first = json.loads(line(job.stdout))
                assert first["status"] == "running", first
                while True:
                    message = line(job.stderr)
                    if message.startswith('{"database":'):
                        break
                database = Path(json.loads(message)["database"])
                assert database.is_file() and q.root / "tmp" in database.parents
                [row] = q.requests().values()
                assert row["heavy"] and row["full"] and row["run_id"] == first["run_id"], row
                assert not routes.exists()
                # A nested stage asking for a second permit would now deadlock.
                cli(q, "queue", "pause", "--json")
                if code == 130:
                    cli(q, "stop", str(first["run_id"]))
                else:
                    release.touch()
                out, err = job.communicate(timeout=10)
                assert job.returncode == code, (state, err)
                final = json.loads(out)
                assert final["status"] == state and final["run_id"] == first["run_id"], final
                for event in (first, final):
                    assert event["source_hash"] == plan["source_hash"]
                    assert event["details"]["request_id"] == row["request_id"]
                    assert event["details"].get("workflow_id") == first["run_id"], event
                if code == 0:
                    assert routes.read_text() == "called" and responses(err) == reference
                    assert final["checks"]["full"] == final["checks"]["database"] == "passed"
                else:
                    assert not routes.exists() and final["checks"]["full"] != "passed"
                    if code == 1:
                        assert b"Injected prerequisite failure" in err, err
                assert not database.parent.exists() and not q.requests()
                assert cli(q, "history", root)[0] == final
                cli(q, "queue", "resume", "--json")
    print("PASS one-slot verification matched direct HTTP checks and cleaned up on failure and stop",
          flush=True)


def watch(binary):
    with trial(binary) as q:
        single_slot(q)
        root = project(q, "check", "node --check file.js")
        path = root / "file.js"

        def edit(index):
            pending = q.root / "next.js"
            pending.write_text(f"const version = '{index:03d}';\n")
            os.replace(pending, path)

        edit(0)
        plan = cli(q, "inspect", root)["tasks"]["check"]
        with running([binary, "watch", root, "check", "--approve", plan["approval"]], q.env) as job:
            def completed(digest):
                first, final = [json.loads(line(job.stdout)) for _ in range(2)]
                assert first["status"] == "running" and final["status"] == "passed", final
                assert first["source_hash"] == final["source_hash"] == digest
                assert first["run_id"] == final["run_id"]
                assert first["details"].get("watch") == final["details"].get("watch")
                return final

            initial = completed(plan["source_hash"])
            cli(q, "queue", "pause", "--json")
            edit(1)
            q.wait("first pending generation", lambda: bool(q.requests()))
            [request] = q.requests()
            for index in range(2, 101):
                edit(index)
            latest = cli(q, "inspect", root)["tasks"]["check"]["source_hash"]
            assert latest != plan["source_hash"]
            assert list(q.requests()) == [request] and not any((q.root / "tmp").iterdir())
            cli(q, "queue", "resume", "--json")
            final = completed(latest)
            assert final["details"]["request_id"] == request
            job.terminate()
            out, err = job.communicate(timeout=5)
            assert job.returncode == 130 and not out, (out, err)
        assert cli(q, "history", root) == [final, initial]
        before = initial["details"]["watch"]
        after = final["details"]["watch"]
        assert before["session_id"] and before["session_id"] == after["session_id"]
        assert before["generation"] == 1 and before["superseded_generation"] is None
        assert before["generation"] < after["superseded_generation"] < after["generation"]
        assert after["superseded_request_id"] == request
    print("PASS 100 same-size watch edits retained the request and ran only the latest snapshot",
          flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    if not __debug__:
        parser.error("Keep Python assertions enabled")
    binary = parser.parse_args().binary.resolve(strict=True)
    manual(binary)
    nested_claims(binary)
    verify(binary)
    watch(binary)
