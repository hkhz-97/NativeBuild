"""Exercise approval, invalidation and cleanup on a disposable Vitest checkout."""
import argparse
from contextlib import contextmanager
import fcntl
from itertools import product
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import tempfile
import time

import measure_vitest_session as fixture
from measure_vitest_session import ROOT, app, require, tests


class Peer:
    reply_timeout = 30

    def __init__(self, process, errors):
        self.process, self.errors = process, errors
        self.pending = b""
        self.seen = set()

    def send(self, command):
        data = (command + "\n").encode()
        require(self.process.stdin.write(data) == len(data), "Incomplete test session command")

    def read(self):
        deadline = time.monotonic() + self.reply_timeout
        while b"\n" not in self.pending:
            left = deadline - time.monotonic()
            require(left > 0 and select.select([self.process.stdout], [], [], left)[0], "Session reply timed out")
            data = os.read(self.process.stdout.fileno(), 65536)
            require(data and len(self.pending) < 1024 * 1024, "Missing or oversized session reply")
            self.pending += data
        line, self.pending = self.pending.split(b"\n", 1)
        return line

    def inspect(self):
        self.send("inspect")
        review = json.loads(self.read())
        require(review["event"] == "review" and review["task"] == tests.THREADS_TASK
                and review["test_session"] is True and review["session_reused"] is bool(self.seen),
                "Unexpected test session review")
        self.source = review["source_hash"]
        return review["approval"]

    def run(self, expected):
        offset = os.fstat(self.errors.fileno()).st_size
        grant = self.inspect()
        self.send("run " + grant)
        stdout = self.read() + b"\n" + self.read()
        command = dict(stdout=stdout.decode(), returncode=expected["failed"],
                       stderr=os.pread(self.errors.fileno(), 1024 * 1024, offset).decode(errors="replace"))
        actual = tests.checked_event(command, tests.THREADS_TASK, self.source, self.seen)
        tests.check_vitest_results(expected, actual)
        tests.check_preview(command, expected["failed"])
        return grant

    def finish(self, command=None, error=None):
        if command is None:
            self.process.stdin.close()
        else:
            self.send(command)
        require(self.process.wait(timeout=10) == int(error is not None), "Unexpected session exit")
        require(not self.pending and select.select([self.process.stdout], [], [], 2)[0]
                and not os.read(self.process.stdout.fileno(), 1), "Unexpected session event")
        if error:
            require(error.encode() in os.pread(self.errors.fileno(), 1024 * 1024, 0), "Wrong session refusal")


@contextmanager
def session(binary, project, env, idle=30, *, options=()):
    from process_usage import _stop
    argv = [binary, "test-session", ".", "--idle-seconds", str(idle), *options]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            argv, cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True, bufsize=0) as process:
        try:
            yield Peer(process, errors)
        finally:
            if process.poll() is None:
                _stop(process, {})


def check_unlocked(project):
    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def check_locked(project):
    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        raise ValueError("An active test must hold the checkout lock")
    finally:
        os.close(fd)


def active_checks(binary, project, env, fixed, success):
    """Cancel active runs and check for source changes while a test is blocked."""
    ready = project / ".next/session-ready"
    release = project / ".next/session-release"
    hold = b"""
import { existsSync, mkdirSync, writeFileSync } from "node:fs";
mkdirSync(".next", { recursive: true });
writeFileSync(".next/session-ready", "ready");
while (!existsSync(".next/session-release")) await new Promise(resolve => setTimeout(resolve, 25));
"""
    # Reach the descriptor reuse threshold with approved files Vitest never imports.
    extras = {Path(f"active-{i:02}.mjs"): b"export default 0;\n" for i in range(64)}
    target = next(iter(extras))
    base = {**fixed, **extras}
    fixture.install(project, fixed, base)
    blocked = {**base, tests.PROBE: hold + fixed[tests.PROBE]}
    for action, warm in product(("stop", "interrupt", "change", "replace", "overwrite"), (False, True)):
        current = blocked
        with session(binary, project, env) as peer:
            if warm:
                peer.run(success)
                check_unlocked(project)
            fixture.install(project, base, blocked)
            peer.send("run " + peer.inspect())
            start = json.loads(peer.read())
            require(start["status"] == "running" and start["details"]["session_reused"] is warm,
                    "Expected the requested cold or warm session run")
            deadline = time.monotonic() + 15
            while not ready.exists():
                require(time.monotonic() < deadline and peer.process.poll() is None, "Blocked test did not start")
                time.sleep(0.02)
            check_locked(project)
            if action == "stop":
                result = subprocess.run([binary, "stop", str(start["run_id"])], env=env, cwd=project,
                                        capture_output=True, timeout=10, check=True)
                require(json.loads(result.stdout)["stop_requested"] is True, "Missing stop request")
            elif action == "interrupt":
                peer.process.send_signal(signal.SIGINT)
            else:
                if action == "change":
                    current = base
                    fixture.install(project, blocked, current)
                else:
                    path = project / target
                    before = path.stat()
                    current = {**blocked, target: b"export default 1;\n"}
                    if action == "replace":
                        fixture.install(project, blocked, current)
                    else:
                        with path.open("r+b") as file:
                            file.write(current[target])
                        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                    after = path.stat()
                    require(after.st_size == before.st_size and after.st_mtime_ns == before.st_mtime_ns
                            and (after.st_ino == before.st_ino) == (action == "overwrite"),
                            "Expected a same-size edit with the old timestamp")
                release.touch(exist_ok=False)
            end = json.loads(peer.read())
            expected, code = ("cancelled", 130) if action in ("stop", "interrupt") else ("failed", 1)
            require(end["run_id"] == start["run_id"] and end["status"] == expected
                    and end["exit_code"] is None and peer.process.wait(timeout=10) == code,
                    "Unexpected result after cancellation or source change")
            if expected == "failed":
                require(b"Application source changed after approval" in os.pread(peer.errors.fileno(), 1024 * 1024, 0),
                        "Expected source validation to reject the active edit")
        check_unlocked(project)
        fixture.install(project, current, base)
        ready.unlink()
        release.unlink(missing_ok=True)
    for path in extras:
        (project / path).unlink()


def check(binary):
    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "session")
        cases = list(fixture.cases(2))
        _, failed, failure = cases[0]
        _, fixed, success = cases[2]
        _, changed, _ = cases[3]
        fixture.install(project, fixture.template(), failed)
        unused = "latest unused test session approval"
        with session(binary, project, env) as peer:
            peer.finish("run " + "0" * 64, unused)
        with session(binary, project, env) as peer:
            grant = peer.inspect()
            peer.finish("quit")
        with session(binary, project, env) as peer:
            require(peer.inspect() != grant, "Repeated approval across sessions")
            peer.finish("run " + grant, unused)
        with session(binary, project, env) as peer:
            old = peer.inspect()
            require(old != peer.inspect(), "Repeated approval in one session")
            peer.finish("run " + old, unused)
        with session(binary, project, env) as peer:
            peer.run(failure)
            check_unlocked(project)
            peer.run(failure)
            fixture.install(project, failed, fixed)
            peer.run(success)
            grant = peer.inspect()
            fixture.install(project, fixed, changed)
            peer.finish("run " + grant, "Approval does not match")
        fixture.install(project, changed, fixed)
        with session(binary, project, env) as peer:
            peer.run(success)
            # Superseding a review must not tell the host that it ran those inputs.
            fixture.install(project, fixed, failed)
            peer.inspect()
            peer.run(failure)
            fixture.install(project, failed, fixed)
            peer.run(success)

            # Vitest 4.1.12 numbers specs before dispatch. Check order without racing two threads.
            cart, shipping = tests.BASE_TESTS
            first = b'if (process.env.VITEST_WORKER_ID !== "0") throw Error("Cart must run first");\n'
            ordered = {**failed, cart: first + failed[cart]}
            fixture.install(project, fixed, ordered)
            peer.inspect()
            peer.run(failure)
            # Changing a passing test must not displace Vitest's previous failure.
            other = {**ordered, shipping: ordered[shipping] + b"// Shipping edit\n"}
            fixture.install(project, ordered, other)
            peer.run(failure)
            fixture.install(project, other, fixed)
            peer.run(success)
            extra = project / "test" / "new.test.mjs"
            with extra.open("x") as file:
                file.write('import { it } from "vitest"; it("discovered after startup", () => {});\n')
            peer.send("run " + peer.inspect())
            events = peer.read() + b"\n" + peer.read()
            counts = tests.checked_event(dict(stdout=events.decode(), returncode=0), tests.THREADS_TASK,
                                         peer.source, peer.seen)
            require(counts["files"] == success["files"] + 1 and counts["passed"] == success["passed"] + 1,
                    "Expected the newly discovered test file")
            extra.unlink()
            peer.run(success)
            peer.finish("quit")
        with session(binary, project, env) as peer:
            used = peer.run(success)
            peer.finish("run " + used, unused)
        with session(binary, project, env) as peer:
            peer.run(success)
            config = project / "vitest.config.mjs"
            with config.open("x") as file:
                file.write("export default {}\n")
            peer.finish("inspect", "without Vitest or Vite configuration")
            config.unlink()
        with session(binary, project, env, idle=2) as peer:
            peer.run(success)
            peer.process.stdin.write(b"inspe")
            peer.process.wait(timeout=8)
            peer.finish()
        with session(binary, project, env) as peer:
            peer.run(success)
            peer.finish()
        # Glob expansion can change even when no tracked module changed.
        images = project / "images"
        glob = b"""
import { readdirSync } from "node:fs";
const found = import.meta.glob("../images/*.png", {query: "?raw"});
if (Object.keys(found).length !== readdirSync("images").length) throw Error("Stale glob");
"""
        globbed = {**fixed, tests.PROBE: glob + fixed[tests.PROBE]}
        fixture.install(project, fixed, globbed)
        images.mkdir()
        with session(binary, project, env) as peer:
            peer.run(success)
            asset = images / "extra.png"
            asset.touch(exist_ok=False)
            peer.run(success)
            asset.unlink()
            peer.run(success)
            peer.finish("quit")
        images.rmdir()
        fixture.install(project, globbed, fixed)
        active_checks(binary, project, env, fixed, success)
        fixture.verify(project, fixed)
    app.fixture.validate(source)
    print("PASS  per-review approval, fresh failure previews, test ordering, recovery, file discovery, glob expansion, checkout lock, stale source, "
          "configuration invalidation, idle expiry, cold and warm cancellation, mid-run edits, replacement, overwrite, quit and EOF")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    check(parser.parse_args().binary)
