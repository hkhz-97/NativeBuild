"""Opt-in live session checks and timings. Use only a disposable copy of quick-app."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from review_host import connected, data, wait
from test_sessions import FLAGS, children, modes

ROOT = Path(__file__).resolve().parents[2]
TEST = "test/cart.test.mjs"


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def label(options):
    flags = [flag for flag in FLAGS if flag in options]
    return " ".join([options["action"], *flags])


def checkout(prepared, root, name):
    """Clone the prepared public app. Never write to the shared copy."""
    require((prepared / "package.json").read_bytes() == (ROOT / "fixtures/quick-app/package.json").read_bytes(),
            "Expected the public quick-app fixture")
    require((prepared / "node_modules").is_dir(), "Prepare quick-app first")
    project = root / name
    subprocess.run(["cp", "-cR", prepared, project], check=True)
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root),
               NATIVEBUILD_HOME=str(root / (name + "-state")))
    return project, env


def edit(project, number):
    """Cycle through a passing edit, a failed assertion and its repair."""
    path = project / TEST
    original = (ROOT / "fixtures/quick-app" / TEST).read_text()
    failing = number % 3 == 1
    if failing:
        original = original.replace("toBe(1857)", "toBe(1856)")
    path.write_text(original + f"// Edit {number}\n")
    return int(failing)


class Direct:
    """Drive the CLI session protocol without MCP."""
    def __init__(self, binary, project, env, options):
        argv = [binary, options["action"] + "-session", ".", "--idle-seconds", "120"]
        for flag in FLAGS:
            if flag == "file" and flag in options:
                argv += ["--file", *options["file"]]
            elif flag in options:
                argv.append("--" + flag.replace("_", "-"))
        self.proc = subprocess.Popen(argv, cwd=project, env=env, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.pending = b""

    def read(self):
        while b"\n" not in self.pending:
            require(select.select([self.proc.stdout], [], [], 120)[0], "Direct session timed out")
            part = os.read(self.proc.stdout.fileno(), 65536)
            require(part, "Direct session ended")
            self.pending += part
        line, self.pending = self.pending.split(b"\n", 1)
        return json.loads(line)

    def request(self):
        self.proc.stdin.write(b"inspect\n")
        review = self.read()
        self.proc.stdin.write(("run " + review["approval"] + "\n").encode())
        require(self.read()["status"] == "running", "Missing start event")
        event = self.read()
        details = event["details"]
        return dict(status=event["status"], source=review["source_hash"], checks=event["checks"],
                    tests=details.get("tests", {}), execution=event["elapsed_ms"], queue=details.get("queue_ms"),
                    reuse={k: details[k] for k in ("session_reused", "source_reused", "modules_reused")
                           if isinstance(details.get(k), bool)})

    def close(self):
        self.proc.stdin.close()
        try:
            require(self.proc.wait(timeout=20) == 0, "Direct session failed to stop")
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()


def request(client, host, project, options, key):
    job = data(client.call("session", project=str(project), request_key=key, **options))
    host.decide(job)
    job = wait(client, job, 180)
    result = job["result"]
    require("run_id" in result, f"No terminal result: {job['status']}")
    return dict(status=job["status"], source=job["review"]["source_hash"], checks=result["checks"],
                tests=result["tests"], execution=result["execution_ms"], queue=result["queue_ms"],
                reuse=result["reuse"], handle=job["handle"])


def agree(direct, via, failed, options):
    status = "failed" if failed else "passed"
    require(direct["status"] == via["status"] == status, f"Expected {status}: {direct['status']} {via['status']}")
    for key in ("identity_sha256", "total", "failed", "skipped", "passed", "files"):
        require(direct["tests"].get(key) == via["tests"].get(key), f"Different test {key}")
    selected = "file" in options
    require(via["tests"]["total"] == (3 if selected else 6) and via["tests"]["failed"] == failed,
            "Stale or incomplete tests")
    require(direct["reuse"] == via["reuse"], "Different reuse evidence")
    for key, value in direct["checks"].items():
        if key in via["checks"]:
            require(via["checks"][key] == value, f"Different {key} check")
    if options["action"] != "verify":
        require(via["checks"].get("build") in (None, "pending"), "A test session cannot prove a build")
    if selected:
        require(via["checks"].get("full") != "passed", "Selected files cannot prove the full suite")


def private_copies():
    # The CLI child has no TMPDIR, so check the user and system folders.
    return {path for base in {tempfile.gettempdir(), "/tmp"} for path in Path(base).glob(".nativebuild-snapshot-*")}


def unlocked(project):
    import fcntl
    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)


def descendants(pid):
    rows = subprocess.check_output(["ps", "-Ao", "pid=,ppid="], text=True).splitlines()
    parents = [tuple(map(int, row.split())) for row in rows]
    found, queue = [], [pid]
    while queue:
        parent = queue.pop()
        below = [child for child, owner in parents if owner == parent]
        found += below
        queue += below
    return found


def alive(pids):
    result = []
    for pid in pids:
        try:
            os.kill(pid, 0)
            result.append(pid)
        except ProcessLookupError:
            pass
    return result


@contextmanager
def pair(binary, prepared, options):
    """One direct and one connected session on separate copies of the same app."""
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        first, first_env = checkout(prepared, root, "direct")
        second, second_env = checkout(prepared, root, "connected")
        with connected(binary, [second], second_env, root) as (client, host):
            direct = Direct(binary, first, first_env, options)
            try:
                yield direct, client, host, first, second
            finally:
                if direct.proc.poll() is None:
                    direct.close()


def live(binary, prepared, options):
    with pair(binary, prepared, options) as (direct, client, host, first, second):
        copies = private_copies()
        for number in range(4):
            failed = edit(first, number)
            edit(second, number)
            row = direct.request()
            via = request(client, host, second, options, str(number))
            agree(row, via, failed, options)
            if options["action"] == "verify":
                standalone = second / ".next/standalone"
                require(via["checks"]["build"] == ("pending" if failed else "passed"), "Wrong production build state")
                require(failed or standalone.is_dir(), "Missing production output")
        helpers = descendants(client.proc.pid)
        require(helpers, "Expected a retained session")
        if options["action"] == "test" and "isolated" not in options:
            require(via["reuse"]["session_reused"] is True, "Expected a warm host")
        data(client.call("request", handle=via["handle"], cancel=True))
        require(not alive(helpers) and not children(client.proc), "A closed session left helpers")
        unlocked(second)
        # The next session ends with its connection instead.
        request(client, host, second, options, "again")
        helpers = descendants(client.proc.pid)
        client.proc.stdin.close()
        require(client.proc.wait(timeout=20) == 0 and not alive(helpers), "Disconnect left helpers")
        unlocked(second)
        direct.close()
        left = private_copies() - copies
        require(not left or os.environ.get("NATIVEBUILD_PARALLEL_CHECK"), "Left a private workspace")
    print("PASS", label(options), "four edits, warm reuse, close and disconnect", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--prepared", type=Path, required=True)
    parser.add_argument("--action", choices=["test", "preflight", "verify"])
    args = parser.parse_args()
    for _, options in modes():
        if args.action in (None, options["action"]):
            live(args.binary.resolve(), args.prepared.resolve(), options)


if __name__ == "__main__":
    sys.exit(main())
