#!/usr/bin/env python3
"""Opt-in NB-62 check of two MCP clients that share one state directory and run real work.

Uses only disposable copies of the bundled SQLite fixture. No container or model is used.
"""
import argparse
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import tempfile
from contextlib import closing

from check_runs import closed, ready, require
from review_host import connected, data, wait
from sessions import alive, descendants

ROOT = Path(__file__).resolve().parents[2]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def recorded(state):
    with closing(sqlite3.connect(f"file:{state}/timeline.sqlite3?mode=ro", uri=True)) as db:
        return db.execute("SELECT count(*) FROM runs").fetchone()[0]


def refused(call):
    try:
        data(call)
    except (KeyError, ValueError) as error:
        return str(error)
    raise ValueError("Expected a refusal")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    binary = parser.parse_args().binary.resolve(strict=True)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        state = root / "state"
        env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root), NATIVEBUILD_HOME=str(state))
        ignore = shutil.ignore_patterns("node_modules", ".nativebuild", "dist")
        one, two = (Path(shutil.copytree(ROOT / "fixtures/sqlite-web", root / name, ignore=ignore))
                    for name in ("one", "two"))
        port = free_port()
        with connected(binary, [two], env, root) as (second, second_host):
            with connected(binary, [one], env, root) as (first, first_host):
                def preview(key):
                    return data(first.call("run_task", project=str(one), task="preview", port=port, request_key=key))

                job = preview("preview")
                first_host.decide(job)
                require(ready(port)[0] == 200, "Missing preview")
                again = preview("preview")
                require(again["handle"] == job["handle"], "A repeated request started more work")
                print("PASS a repeated request returned the same handle")

                direct = json.loads(subprocess.check_output([binary, "inspect", two], env=env))["tasks"]["test"]["approval"]
                reference = json.loads(subprocess.run([binary, "run", two, "test", "--approve", direct], env=env, check=True,
                                                      capture_output=True).stdout.splitlines()[-1])
                test = data(second.call("test", project=str(two), request_key="test"))
                second_host.decide(test)
                test = wait(second, test)
                require(test["status"] == reference["status"] == "passed", "CLI and MCP disagree")
                require(ready(port)[0] == 200, "The other client's run stopped the preview")
                print("PASS a test in the second client left the first client's preview running")

                refused(second.call("request", handle=job["handle"], cancel=True))
                refused(second.call("test", project=str(one), request_key="foreign"))
                require(ready(port)[0] == 200, "A foreign cancel stopped the preview")
                print("PASS the second client could not cancel or reach the first client's work")

                denied = data(second.call("test", project=str(two), request_key="denied"))
                before = recorded(state)
                second_host.decide(denied, allow=False)
                denied = wait(second, denied)
                require(denied["status"] != "passed" and recorded(state) == before, "A denied request ran")
                print("PASS a denied request ran nothing:", denied["status"])

                helpers = descendants(first.proc.pid)
                require(helpers, "Missing preview process")
            require(not alive(helpers), "The first client left processes behind")
            closed(port)
            test = data(second.call("test", project=str(two), request_key="after"))
            second_host.decide(test)
            require(wait(second, test)["status"] == "passed", "The second client stopped working")
            print("PASS a disconnect stopped only the first client's preview")

            (one / "app.js").write_text((one / "app.js").read_text() + "// changed while away\n")
            before = recorded(state)
            with connected(binary, [one], env, root) as (first, first_host):
                refused(first.call("request", handle=job["handle"]))
                fresh = data(first.call("test", project=str(one), request_key="preview"))
                require(not fresh["done"] and recorded(state) == before, "A restarted client reused an approval")
                first_host.decide(fresh)
                require(wait(first, fresh)["status"] == "passed", "The restarted client could not run a check")
            print("PASS a restarted client kept no handle or approval")


if __name__ == "__main__":
    main()
