"""Check preflight session approval, compiler recovery and shutdown on the offline quick app."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from check_test_session import Peer, check_locked, check_unlocked
from measure_preflight import (POLICY, ROOT, WORKFLOW_TASK as TASK, check_compilation, check_workflow,
                               checked_plan, invoke, quick_app as app, quick_tests, quick_types,
                               require, type_graph_files)


class PreflightPeer(Peer):
    def inspect(self):
        self.send("inspect")
        review = json.loads(self.read())
        require(review["event"] == "review" and review["task"] == TASK and review["workers"] == 4
                and review["preflight_session"] is True and review["in_place"] is True
                and review["session_reused"] is bool(self.seen) and "TypeScript 5.9.3" in review["command"]
                and "vitest@4.1.12 run --no-cache" in review["command"]
                and all(re.fullmatch("[0-9a-f]{64}", review[k]) for k in ("approval", "source_hash")),
                "Unexpected preflight session review")
        self.source = review["source_hash"]
        return review["approval"]


@contextmanager
def session(binary, project, env, idle=120):
    from process_usage import _read, _stop

    argv = [binary, "preflight-session", ".", "--workers", "4", "--idle-seconds", str(idle)]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            argv, cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True, bufsize=0) as process:
        peer = PreflightPeer(process, errors)
        peer.host = {}
        peer.state = Path(env["NATIVEBUILD_HOME"])
        try:
            yield peer
            require(process.poll() is not None, "Session did not exit")
            for pid, child in peer.host.items():
                try:
                    current = _read(pid)
                except ProcessLookupError:
                    continue
                require(current.start != child.start or current.exit, "Preflight child survived the session")
            check_unlocked(project)
        finally:
            if process.poll() is None:
                _stop(process, peer.host)


def isolated_state(path):
    path.mkdir(mode=0o700)
    (path / "config.json").write_text(json.dumps({"scheduler": POLICY}))
    return path


def check(binary, *, type_graph=False):
    from process_usage import _tree

    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        generated = type_graph_files() if type_graph else {}
        quick_tests.generated_files(project, generated)
        probe = project / quick_types.PROBE
        env = app.focused_env(node, root, "nativebuild", "preflight-session")

        state = isolated_state(Path(env["NATIVEBUILD_HOME"]))
        history = project / "node_modules" / ".vite" / quick_tests.RESULTS
        history.parent.mkdir(parents=True)
        history.write_text(json.dumps({"version": "4.1.12", "results": [
            [":test/cart.test.mjs", {"duration": 111, "failed": True}]]}))

        def result_state():
            meta = history.lstat()
            return meta.st_ino, meta.st_mtime_ns, app.fixture.regular(history)

        initial = result_state()

        def plan(environment):
            return checked_plan(invoke([binary, "inspect", "."], project, environment, timeout=15).stdout, TASK)[0]

        def run(peer, phase, *, overlap=True):
            offset = os.fstat(peer.errors.fileno()).st_size
            reused = bool(peer.seen)
            approval = peer.inspect()
            check_unlocked(project)
            peer.send("run " + approval)
            start, finish = peer.read(), peer.read()
            diagnostics = os.pread(peer.errors.fileno(), 1024 * 1024, offset).decode(errors="replace")
            require("Program time:" in diagnostics, "Missing extended compiler diagnostics")
            if phase == "error":
                first, end = map(json.loads, (start, finish))
                require(first["status"] == "running" and first["run_id"] == end["run_id"]
                        and end["run_id"] not in peer.seen and end["status"] == "failed"
                        and all(e["task"] == TASK and e["source_hash"] == peer.source for e in (first, end))
                        and end["checks"]["typecheck"] == "failed" and end["checks"]["fast"] != "passed",
                        "Expected a failing type check on the approved edit")
                peer.seen.add(end["run_id"])
                quick_types.outcome([dict(returncode=end["exit_code"], stdout="", stderr=diagnostics)], phase)
            else:
                end = app.verify_event(start + b"\n" + finish, TASK, peer.source, peer.seen)
                check_workflow(end, phase, overlap=overlap)
                require(end["details"]["vitest_no_cache"] is True, "Missing Vitest results policy")
                check_compilation(project, peer.state, generated)
            require(result_state() == initial, "Preflight session overwrote project Vitest history")
            details = end["details"]
            require(details["preflight_session"] is True and details["session_reused"] is reused
                    and end["checks"]["full"] == end["checks"]["database"] == "pending",
                    "Unexpected compiler reuse or completed verification")
            check_unlocked(project)
            tree = _tree(peer.process.pid)
            tree.pop(peer.process.pid, None)
            require(len(tree) == 1, "Expected only the compiler to survive a request")
            if reused:
                require(tree.keys() == peer.host.keys() and all(tree[p].start == peer.host[p].start for p in tree),
                        "Compiler restarted between edits")
            peer.host = tree
            return approval

        config = project / "tsconfig.json"
        original = config.read_bytes()
        with session(binary, project, env) as peer:
            peer.inspect()
            config.write_bytes(original + b"\n")
            peer.finish("inspect", "changed")
        settings = json.loads(original)
        settings["compilerOptions"]["extendedDiagnostics"] = True
        config.write_text(json.dumps(settings))
        single = plan(env)
        with session(binary, project, env) as peer:
            require(peer.inspect() != single["approval"] and peer.source == single["source_hash"],
                    "Session review must bind the same inputs to a fresh approval")
            peer.finish("run " + single["approval"], "approval")
        with session(binary, project, env) as peer:
            old = peer.inspect()
            require(peer.inspect() != old, "Repeated approval on unchanged sources")
            peer.finish("run " + old, "approval")
        with session(binary, project, env) as peer:
            grant = peer.inspect()
            quick_types.edit(probe, '"001"')
            peer.finish("run " + grant, "Approval does not match")
        with session(binary, project, env) as peer:
            run(peer, "cold")
            saved = quick_types.saved_state(state)
            quick_types.edit(probe, "12345")
            run(peer, "error")
            require(quick_types.saved_state(state) == saved, "A failed compilation replaced the last good state")
            quick_types.edit(probe, '"002"')
            used = run(peer, "repair")
            peer.finish("run " + used, "approval")
        with session(binary, project, env, idle=1) as peer:
            run(peer, "warm")
            peer.process.stdin.write(b"inspe")
            peer.process.wait(timeout=10)
            peer.finish()
        with session(binary, project, env) as peer:
            peer.inspect()
            peer.finish("quit")
        compiler = project / "node_modules/typescript/lib/typescript.js"
        original = app.fixture.regular(compiler)
        block, ready, crash = root / "block", root / "ready", root / "crash"
        with session(binary, project, env) as peer:
            run(peer, "warm")
            compiler.write_bytes(original + f"""
;(() => {{
  const fs = require("node:fs");
  const read = module.exports.sys.readFile;
  module.exports.sys.readFile = (...args) => {{
    if (fs.existsSync({json.dumps(str(crash))})) process.exit(19);
    if (fs.existsSync({json.dumps(str(block))})) {{
      fs.writeFileSync({json.dumps(str(ready))}, String(process.pid));
      Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 30000);
      throw new Error("Expected compiler cancellation");
    }}
    return read(...args);
  }};
}})();
""".encode())
            peer.finish("inspect", "changed")
        cancel_state = isolated_state(root / "cancel-state")
        cancel_env = dict(env, NATIVEBUILD_HOME=str(cancel_state))
        with session(binary, project, cancel_env) as peer:
            run(peer, "cold")
            saved = quick_types.saved_state(cancel_state)
            block.touch()
            quick_types.edit(probe, '"003"')
            peer.send("run " + peer.inspect())
            start = json.loads(peer.read())
            deadline = time.monotonic() + 30
            while not ready.exists() or not ready.stat().st_size:
                require(time.monotonic() < deadline and peer.process.poll() is None, "Compiler did not block")
                time.sleep(0.02)
            require(start["status"] == "running" and int(ready.read_text()) in peer.host,
                    "Expected the retained compiler to read the new snapshot")
            active = _tree(peer.process.pid)
            active.pop(peer.process.pid, None)
            require(peer.host.keys() <= active.keys(), "Missing blocked compiler process")
            peer.host.update(active)
            check_locked(project)
            stopped = invoke([binary, "stop", str(start["run_id"])], project, cancel_env, timeout=10)
            require(json.loads(stopped.stdout)["stop_requested"] is True, "Stop request was not recorded")
            end = json.loads(peer.read())
            require(end["run_id"] == start["run_id"] and end["status"] == "cancelled"
                    and all(e["task"] == TASK and e["source_hash"] == peer.source for e in (start, end))
                    and end["exit_code"] is None and peer.process.wait(timeout=10) == 130
                    and quick_types.saved_state(cancel_state) == saved, "Cancellation changed the last good state")
        block.unlink()
        policy = cancel_state / "config.json"
        policy.write_text(json.dumps({"scheduler": dict(enabled=True, max_concurrent=1, max_per_project=1)}))
        with session(binary, project, cancel_env) as peer:
            run(peer, "warm", overlap=False)
            saved = quick_types.saved_state(cancel_state)
            crash.touch()
            quick_types.edit(probe, '"004"')
            peer.send("run " + peer.inspect())
            start, end = json.loads(peer.read()), json.loads(peer.read())
            require(start["status"] == "running" and start["run_id"] == end["run_id"]
                    and end["status"] == "failed" and end["exit_code"] is None
                    and end["details"]["overlap"] is False and "test" not in end["details"]["completed"]
                    and quick_types.saved_state(cancel_state) == saved,
                    "Unexpected success, later stage or publication after losing the compiler")
            peer.finish(error="Compiler host closed")
        crash.unlink()
        policy.write_text(json.dumps({"scheduler": POLICY}))
        single = plan(cancel_env)
        result = invoke([binary, "run", ".", TASK, "--workers", "4", "--approve", single["approval"]],
                        project, cancel_env, timeout=60)
        end = app.verify_event(result.stdout, TASK, single["source_hash"], set())
        check_workflow(end, "cold")
        require(not end["details"].get("preflight_session")
                and len(list((cancel_state / "incremental").glob("*.tsbuildinfo"))) == 2,
                "One-shot fallback did not use independent compiler state")
        compiler.write_bytes(original)
        manifest = compiler.parents[1] / "package.json"
        package = json.loads(app.fixture.regular(manifest))
        package["version"] = "5.9.4"
        manifest.write_text(json.dumps(package))
        with session(binary, project, env) as peer:
            peer.finish(error="require typescript@5.9.3")
        check_unlocked(project)
        require(not any((project / f).exists() for f in quick_types.GENERATED), "Compiler output leaked")
    app.fixture.validate(source)
    print("PASS  preflight approvals, TypeScript error and repair, idle expiry, invalidation, stop, serial execution, host loss and fallback")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--type-graph", action="store_true", help="Check edits across 273 TypeScript modules")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    args = parser.parse_args()
    check(args.binary, type_graph=args.type_graph)
