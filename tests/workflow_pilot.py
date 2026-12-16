#!/usr/bin/env python3
"""Check v1 workflow failure, cancellation, single admission and rollback on macOS."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from measure_phase_b import line, running
from measure_pilot import Trial, check_ports
from measure_repeat import RepeatTrial

TEST_CALL = "await group.suite.test(group.request);"
FAULT = 'assert.fail("broken");'


def failing_reference(trial):
    script = trial.project / "workflow.mjs"
    script.write_text(trial.source.replace(TEST_CALL, FAULT))
    cmd, _ = trial.command()
    result = subprocess.run(cmd, cwd=trial.project, env=trial.env, capture_output=True,
                            text=True, timeout=15)
    assert result.returncode and "broken" in result.stderr
    states = sorted(json.loads(p.read_text())["state"] for p in trial.queue.glob("jobs/*.json"))
    assert states == ["failed", "passed"]
    assert not list(trial.project.glob("workflow-*"))
    check_ports(result.stderr)
    trial.drained()
    script.write_text(trial.source)
    print("PASS known failing edit blocked the reference export")


def isolated(trial):
    # Prove this route runs with only the reviewed CLI and Node executable.
    paths = (trial.binary, Path(shutil.which("node")).resolve())
    rules = " ".join(f"(require-not (literal {json.dumps(str(p))}))" for p in paths)
    sandbox = ["/usr/bin/sandbox-exec", "-p",
               f"(version 1)(allow default)(deny process-exec (require-all {rules}))"]
    probe = subprocess.run([*sandbox, "/usr/bin/true"], capture_output=True, timeout=5)
    assert probe.returncode and b"Operation not permitted" in probe.stderr
    cmd, task = trial.command()
    env = dict(trial.env, NATIVEBUILD_MEASURE_SCHEDULER="1")
    run = subprocess.run([*sandbox, *cmd], cwd=trial.project, env=env, capture_output=True,
                         text=True, timeout=15, check=True)
    trial.record(vars(run), task, set())
    print("PASS one grant, one Node entry point, all other executables denied")


def failures(trial):
    restart = "for (const group of groups) await group.start(2);"
    cases = [
        ("migration", "PRAGMA user_version = 1", "PRAGMA user_version = 0", "failed", 1),
        ("service loss", restart, restart + "\n  await groups[0].stop();", "failed", 4),
        ("test failure", TEST_CALL, FAULT, "failed", 4),
        ("worker loss", 'new URL("./worker.mjs"', 'new URL("./absent.mjs"', "failed", 4),
        ("missing identity", "tests: passed,", "tests: passed.slice(1),", "incomplete", 4),
        ("extra skip", "skipped: 0,", "skipped: 1,", "incomplete", 4),
        ("bad output", '"workflow-output.txt", output,', '"workflow-output.txt", "bad",', "incomplete", 4),
    ]
    script = trial.project / "workflow.mjs"
    for name, old, new, status, ports in cases:
        assert trial.source.count(old) == 1
        script.write_text(trial.source.replace(old, new))
        cmd, _ = trial.command()
        result = subprocess.run(cmd, env=trial.env, text=True, capture_output=True, timeout=15)
        first, end = map(json.loads, result.stdout.splitlines())
        assert result.returncode and end["status"] == status, (name, end)
        assert end["run_id"] == first["run_id"]
        assert end["checks"]["full"] != "passed" and end["checks"]["database"] != "passed"
        assert "workflow_result" not in end["details"]
        assert trial.cli("history", trial.project)[0] == end
        check_ports(result.stderr, ports)
        trial.drained()
        print(f"PASS {name} reported as {status} and cleaned up")
    script.write_text(trial.source)


def cancel_and_drain(trial):
    ready = 'console.error("workflow ready");'
    assert trial.source.count(ready) == 1
    script = trial.project / "workflow.mjs"
    script.write_text(trial.source.replace(ready, ready + "\n  await new Promise(r => setTimeout(r, 30000));"))
    cmd, _ = trial.command()
    with running(cmd, trial.env) as job:
        start = json.loads(line(job.stdout))
        messages = []
        while not messages or messages[-1] != "workflow ready":
            messages.append(line(job.stderr))
        row, = trial.cli("queue", "--json")["requests"]
        assert row["heavy"] and row["full"] and row["run_id"] == start["run_id"]
        trial.cli("queue", "pause", "--json")
        begin = time.monotonic_ns()
        trial.cli("stop", str(start["run_id"]))
        out, err = job.communicate(timeout=10)
        latency = (time.monotonic_ns() - begin) / 1e6
        end = json.loads(out)
        assert end["status"] == "cancelled" and job.returncode == 130
        assert end["run_id"] == start["run_id"] and "workflow_result" not in end["details"]
        if trial.repetitions > 1:
            assert end["details"]["workflow_repetitions"] == 0
            assert end["details"]["workflow_repetitions_requested"] == trial.repetitions
        check_ports("\n".join(messages) + "\n" + err.decode(), 2)
    trial.drained()
    script.write_text(trial.source)
    print(f"PASS stopped active services and drained paused queue in {latency:.2f} ms")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--herdr-ci", type=Path, required=True)
    args = parser.parse_args()
    if not __debug__ or sys.platform != "darwin":
        parser.error("Use macOS with Python assertions enabled")
    args.binary = args.binary.resolve(strict=True)
    args.herdr_ci = args.herdr_ci.resolve(strict=True)
    with tempfile.TemporaryDirectory() as work:
        base = Path(work).resolve()
        original = Trial(base / "original", args, "herdr-ci")
        original.run()
        failing_reference(original)
        trial = Trial(base / "candidate", args, "static")
        isolated(trial)
        failures(trial)
        cancel_and_drain(trial)
        batch = RepeatTrial(base / "batch", argparse.Namespace(binary=args.binary, count=3, runtime=None),
                            "candidate")
        isolated(batch)
        cancel_and_drain(batch)
        original.run()
        assert len(list(original.queue.glob("jobs/*.json"))) == 3
        print("PASS original queue before switch and after drain with identical evidence")


if __name__ == "__main__":
    main()
