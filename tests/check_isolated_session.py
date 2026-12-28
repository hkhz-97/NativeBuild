"""Exercise reusable isolated workspaces only on the disposable quick app."""
import argparse
import json
from pathlib import Path
import signal
import subprocess
import sys

from check_test_session import ROOT, app, check_unlocked, require, session, tests

CART = "test/cart.test.mjs"
OPTIONS = ("--isolated", "--file", CART)


def review(peer, files):
    peer.send("inspect")
    event = json.loads(peer.read())
    task = "test-files" if files else "test"
    require(event["event"] == "review" and event["task"] == task and event["files"] == files
            and event["isolated_test_session"] is True and event["in_place"] is False
            and event["node_compile_cache"] is False and event["workers"] == 2,
            "Expected an isolated review with the exact requested selection")
    return event


def request(peer, *, source, modules, files=(CART,), failed=0):
    plan = review(peer, list(files))
    peer.send("run " + plan["approval"])
    output = (peer.read() + b"\n" + peer.read()).decode()
    events = list(map(json.loads, output.splitlines()))
    counts = tests.checked_event(dict(stdout=output, returncode=failed), plan["task"],
                                 plan["source_hash"], peer.seen)
    details = events[-1]["details"]
    require(details["source_reused"] is source and details["modules_reused"] is modules
            and details["modules_available"] is plan["modules_available"]
            and details["isolated_test_session"] is True, "Incorrect workspace reuse evidence")
    require(counts["files"] == (len(files) or 2) and counts["failed"] == failed
            and counts["total"] == (3 if files else 6), "Expected complete, fresh test results")
    return plan


def clean(env):
    require(not list(Path(env["TMPDIR"]).glob(".nativebuild-snapshot-*")), "Left a private workspace")


def check(binary):
    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "isolated-session")
        cart = project / CART
        original = cart.read_bytes()
        with session(binary, project, env, options=OPTIONS) as peer:
            first = request(peer, source=False, modules=False)
            check_unlocked(project)
            second = request(peer, source=True, modules=True)
            require(first["source_hash"] == second["source_hash"] and first["approval"] != second["approval"],
                    "Expected fresh approval for an unchanged request")
            cart.write_bytes(original.replace(b"toBe(1857)", b"toBe(1856)"))
            request(peer, source=False, modules=True, failed=1)
            cart.write_bytes(original)
            request(peer, source=False, modules=False)
            # Writes to ignored names and dependencies must never reach the next request.
            poison = b"""
import { existsSync, writeFileSync } from 'node:fs'
for (const name of ['.env', 'node_modules/stale-file']) {
  if (existsSync(name)) throw Error('stale private data')
  writeFileSync(name, 'poison')
}
"""
            cart.write_bytes(original + poison)
            request(peer, source=False, modules=True)
            request(peer, source=False, modules=False)
            require(not (project / ".env").exists() and not (project / "node_modules/stale-file").exists(),
                    "A private write reached the checkout")
            cart.write_bytes(original)
            peer.finish("quit")
        clean(env)
        with session(binary, project, env, options=("--isolated",)) as peer:
            request(peer, source=False, modules=False, files=())
            request(peer, source=True, modules=True, files=())
            grant = review(peer, [])["approval"]
            cart.write_bytes(original + b"// stale after review\n")
            peer.finish("run " + grant, "Approval does not match")
            cart.write_bytes(original)
        clean(env)
        with session(binary, project, env, options=OPTIONS) as peer:
            plan = request(peer, source=False, modules=False)
            peer.finish("run " + plan["approval"], "latest unused test session approval")
        clean(env)
        with session(binary, project, env, idle=1, options=OPTIONS) as peer:
            request(peer, source=False, modules=False)
            peer.process.stdin.write(b"inspe")
            peer.process.wait(timeout=12)
            peer.finish()
        clean(env)
        with session(binary, project, env, options=OPTIONS) as peer:
            request(peer, source=False, modules=False)
            peer.process.send_signal(signal.SIGINT)
            require(peer.process.wait(timeout=12) == 130, "Expected cancellation on interruption")
        clean(env)
        policy = Path(env["NATIVEBUILD_HOME"]) / "config.json"
        policy.write_text(json.dumps({"scheduler": dict(enabled=True, max_concurrent=1, max_per_project=1)}))
        with session(binary, project, env, options=OPTIONS) as peer:
            request(peer, source=False, modules=False)
            plan = review(peer, [CART])
            peer.send("run " + plan["approval"])
            start = json.loads(peer.read())
            require(start["status"] == "running" and start["details"]["source_reused"] is True,
                    "Expected the scheduler to admit a rechecked snapshot")
            result = subprocess.run([binary, "stop", str(start["run_id"])], cwd=project, env=env,
                                    capture_output=True, check=True, timeout=10)
            end = json.loads(peer.read())
            require(json.loads(result.stdout)["stop_requested"] is True
                    and end["run_id"] == start["run_id"] and end["status"] == "cancelled"
                    and peer.process.wait(timeout=12) == 130, "A stopped request must end the session")
        clean(env)
        with session(binary, project, env, options=OPTIONS) as peer:
            request(peer, source=False, modules=False)
            request(peer, source=True, modules=True)
            peer.finish()
        clean(env)
        app.fixture.validate_sources(project)
    app.fixture.validate(source)
    print("PASS  isolated selected and full tests, reuse, edits, failure, repair, private writes, "
          "stale and replayed approvals, idle timeout, interruption, scheduled stop, EOF and cleanup")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    check(parser.parse_args().binary)
