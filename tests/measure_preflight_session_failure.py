"""Time the first downstream TypeScript error and its repair across two approved preflight sessions."""
import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import sys

from measure_preflight import ROOT, check_compilation, quick_app as app, quick_types, require, type_graph_files
from measure_preflight_failure import check_failure
import measure_preflight_session as approved


CONSUMER = Path("src/consumer.ts")
CHECK = (b'import { group0 } from "./catalog";\n'
         b'export const checked: `nb-${string}` = group0.item0.version;\n')


def edit(path, phase, index):
    value = f"xx-fail-{index:03d}" if phase == "error" else f"nb-good-{index:03d}"
    before = path.stat()
    data = f'export const version = "{value}";\n'.encode()
    require(len(data) == before.st_size, "Expected a constant-size upstream edit")
    path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    require(path.stat().st_mtime_ns == before.st_mtime_ns, "Changed upstream timestamp")


class FailureSession(approved.PreflightSession):
    def __init__(self, binary, project, env):
        super().__init__(binary, project, env)
        self.preview = True

    def _preview_chunk(self, row, chunk, elapsed_ms):
        *lines, self.preview_pending = (self.preview_pending + chunk).split(b"\n")
        require(len(self.preview_pending) <= 65536, "Oversized diagnostic")
        for line in lines:
            if re.search(rb"\bTS[0-9]+:", line):
                require(row is not None and self.phase == "error" and "first_error_ms" not in row
                        and line.startswith(f"{CONSUMER}(2,14): error TS2322: ".encode())
                        and self.literal in line, "Unexpected TypeScript diagnostic")
                row["first_error_ms"] = elapsed_ms

    def result(self):
        if self.phase != "error":
            return super().result()
        run = dict(stdout=b"\n".join(self.events), returncode=json.loads(self.events[-1])["exit_code"])
        end = check_failure(run, dict(source_hash=self.source), self.seen)
        details = end["details"]
        require(details["preflight_session"] is True and details["session_reused"] is True,
                "Expected a failure from the retained compiler")
        completed = details.get("completed", {})
        return dict(queue_ms=details["queue_ms"], queued_ms=details["queued_ms"], reason=details["wait_reason"],
                    test_pending=completed.get("lint") is True and completed.get("test") is not True)

    def request(self, phase, index):
        self.literal = f'"xx-fail-{index:03d}"'.encode()
        row = super().request(phase, index)
        require(("first_error_ms" in row) is (phase == "error"), "Missing downstream diagnostic")
        stage = row["stages"]["workflow"]
        require(stage["queued_ms"] == 0 and stage["reason"] is None, "Preflight waited in the queue")
        result = {key: row[key] for key in ("wall_ms", "samples", "missed_samples")}
        if phase == "error":
            result.update(first_error_ms=row["first_error_ms"], test_pending=stage["test_pending"])
        return result


def schedule(rounds):
    yield "cold", 0, approved.PAIRED
    for index in range(1, rounds + 1):
        for phase in ("error", "repair"):
            yield phase, index, approved.PAIRED if index % 2 else approved.PAIRED[::-1]


def delay_test_on_error(project):
    test = project / "test/cart.test.mjs"
    test.write_text(f"""
import {{ readFileSync }} from "node:fs";
import {{ setTimeout as pause }} from "node:timers/promises";
if (readFileSync("{quick_types.PROBE}", "utf8").includes("xx-fail-")) await pause(3000);
""" + test.read_text())


def trials(binary, previous, source, rounds, pending_test=False):
    files = type_graph_files()
    files[CONSUMER] = CHECK
    with ExitStack() as stack:
        hosts, states = {}, {}
        for runner, exe in (("previous", previous), ("session", binary)):
            checkout = stack.enter_context(app.checkout(exe, source))
            if pending_test:
                delay_test_on_error(checkout[2])
            env, states[runner] = approved.session_env(checkout, files)
            hosts[runner] = stack.enter_context(FailureSession(checkout[0], checkout[2], env))

        for phase, index, order in schedule(rounds):
            pair = []
            for runner in order:
                host, state = hosts[runner], states[runner]
                if phase != "cold":
                    edit(host.cwd / quick_types.PROBE, phase, index)
                if phase == "error":
                    saved = quick_types.saved_state(state)
                row = host.request(phase, index)
                if phase == "error":
                    require(not pending_test or row["test_pending"], "Expected Vitest to be pending on failure")
                    require(quick_types.saved_state(state) == saved, "A failed edit changed compiler state")
                else:
                    check_compilation(host.cwd, state, files)
                pair.append(dict(runner=runner, phase=phase, round=index, **row))
            require(hosts["session"].source == hosts["previous"].source, "Different reviewed sources")
            yield from pair
    for runner, host in hosts.items():
        yield dict(runner=runner, phase="exit", round=0, **host.teardown)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=6, help="Failure and repair pairs per release")
    parser.add_argument("--pending-test", action="store_true", help="Delay Vitest on failing edits to test shutdown")
    args = parser.parse_args()
    require(sys.platform == "darwin" and 1 <= args.rounds <= 100, "Use macOS and 1 to 100 rounds")
    with redirect_stdout(io.StringIO()):
        source = app.fixture.prepare(offline=True)
    for row in trials(args.binary, args.previous, source, args.rounds, args.pending_test):
        print(json.dumps(dict(row, pending_test_fixture=args.pending_test)), flush=True)
    app.fixture.validate(source)


if __name__ == "__main__":
    main()
