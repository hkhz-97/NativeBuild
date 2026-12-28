"""Time the first TypeScript error and recovery under one preflight approval per edit."""
import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import time

from measure_preflight import (POLICY, ROOT, WORKFLOW_TASK, check_compilation, check_workflow,
                               checked_plan, quick_app as app, quick_types, repository, require)


class FirstError:
    marker = f"{quick_types.PROBE}(1,14): error TS2322: ".encode()

    def __init__(self):
        self.tail = b""
        self.elapsed = None

    def observe(self, stream, chunk, elapsed_ms):
        if stream == "stderr" and self.elapsed is None:
            data = self.tail + chunk
            if self.marker in data:
                self.elapsed = elapsed_ms
            self.tail = data[1 - len(self.marker):]


def check_failure(result, plan, seen):
    start, end = map(json.loads, result["stdout"].splitlines())
    run = end["run_id"]
    checks, details = end["checks"], end["details"]
    require(type(run) is int and run > 0 and start["run_id"] == run and run not in seen and start["status"] == "running"
            and all(e["task"] == WORKFLOW_TASK and e["source_hash"] == plan["source_hash"] for e in (start, end))
            and end["status"] == "failed" and end["exit_code"] == result["returncode"] == 2
            and checks["typecheck"] == "failed" and checks["fast"] != "passed"
            and checks["full"] == "pending" and end.get("artifact") is None
            and details["application"] is True and details["in_place"] is True and "reused_from_run_id" not in details
            and details["overlap"] is True and details["workers"] == 4
            and details["typecheck_cache_restored"] is True and "compiler_ms" in details,
            "Expected a fresh compiler failure on the inspected edit")
    if checks["test"] == "passed" or details.get("completed", {}).get("test") is True:
        app.check_fixture_tests(details["tests"])
    seen.add(run)
    return end


def trial(checkout, phase, index, seen):
    binary, node, project, root = checkout
    env = app.focused_env(node, root, "nativebuild", f"{phase}-{index}")
    env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
    env["NATIVEBUILD_TYPESCRIPT_ROOT"] = str(ROOT / "tools/typescript")
    state = Path(env["NATIVEBUILD_HOME"])
    error = phase == "error"
    if phase == "cold":
        repository(project, env, False)
        state.mkdir(mode=0o700)
        (state / "config.json").write_text(json.dumps(dict(scheduler=POLICY)))
    else:
        previous = quick_types.saved_state(state)
        quick_types.edit(project / quick_types.PROBE, str(10000 + index) if error else f'"{index:03d}"')

    def measure(args, observe=None):
        return app.measure([binary, *args], project, env, timeout=90, interval=0.01,
                           stdin=subprocess.DEVNULL, observe=observe)

    def observe(stream, chunk, _elapsed_ms):
        first.observe(stream, chunk, (time.monotonic() - before) * 1000)

    first = FirstError()
    before = time.monotonic()
    inspection = measure(["inspect", "."])
    require(inspection["returncode"] == 0, "Inspection failed")
    plan, _ = checked_plan(inspection["stdout"], WORKFLOW_TASK)
    run = measure(["run", ".", WORKFLOW_TASK, "--workers", "4", "--approve", plan["approval"]], observe)
    elapsed = (time.monotonic() - before) * 1000
    quick_types.outcome([run], phase)
    children = app.trace(run["stderr"])["children"]
    if error:
        end = check_failure(run, plan, seen)
        require(first.elapsed is not None and children in (3, 4)
                and quick_types.saved_state(state) == previous, "Missing diagnostic or changed compiler state")
    else:
        end = app.verify_event(run["stdout"], WORKFLOW_TASK, plan["source_hash"], seen)
        check_workflow(end, phase)
        check_compilation(project, state)
        require(first.elapsed is None and children == 4, "Expected four successful commands")
    commands = [inspection, run]
    return dict(phase=phase, round=index, wall_ms=elapsed, first_ms=first.elapsed,
                children=children, queued_ms=end["details"]["queued_ms"],
                samples=[sample for cmd in commands for sample in cmd["samples"]],
                missed_samples=sum(cmd["missed_samples"] for cmd in commands),
                unsampled=sum(not cmd["samples"] for cmd in commands))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--previous", type=Path, help="Alternate with another release on identical edits")
    parser.add_argument("--edits", type=int, default=6, help="Number of failure and repair pairs per release")
    args = parser.parse_args()
    require(sys.platform == "darwin" and 1 <= args.edits <= 100, "Use macOS and 1 to 100 edits")
    with redirect_stdout(io.StringIO()):
        source = app.fixture.prepare(offline=True)
    binaries = {"current": args.binary}
    if args.previous:
        binaries["previous"] = args.previous
    with ExitStack() as stack:
        copies = {name: stack.enter_context(app.checkout(binary, source)) for name, binary in binaries.items()}
        seen = {name: set() for name in copies}
        for index in range(args.edits + 1):
            for phase in (("error", "repair") if index else ("cold",)):
                for name in (reversed(copies) if index % 2 else copies):
                    row = trial(copies[name], phase, index, seen[name])
                    print(json.dumps(dict(runner=name, **row)), flush=True)
    app.fixture.validate(source)


if __name__ == "__main__":
    main()
