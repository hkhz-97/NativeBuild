"""Check approved verification, publication and retained compiler failures on the offline quick app."""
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

from check_preflight_session import isolated_state
from check_test_session import Peer, check_locked, check_unlocked
from measure_app import build
from measure_in_place import VERIFY
from measure_preflight import ROOT, invoke, quick_app as app, quick_types, require
from measure_verify_recovery import BODY, check_probe, private_info, snapshot
from verify_session import check_result
from verify_type_failure import DIAGNOSTIC


class VerifyPeer(Peer):
    reply_timeout = 120

    def inspect(self):
        self.send("inspect")
        review = json.loads(self.read())
        require(review["event"] == "review" and review["task"] == VERIFY and review["workers"] == 2
                and review["verify_session"] is True and review["in_place"] is True
                and review.get("pool", "forks") == ("threads" if self.threads else "forks")
                and review.get("native_imports", False) is self.native_imports
                and review.get("prime_vitest", False) is self.prime_vitest
                and ("--experimental.viteModuleRunner=false" in review["command"]) is self.native_imports
                and review["session_reused"] is bool(self.seen) and "TypeScript 5.9.3" in review["command"]
                and all(re.fullmatch("[0-9a-f]{64}", review[k]) for k in ("approval", "source_hash")),
                "Unexpected verification review")
        self.source = review["source_hash"]
        check_unlocked(self.project)
        return review["approval"]

    def run(self, phase, expected=None):
        from process_usage import _tree

        reused = bool(self.seen)
        grant = self.inspect()
        offset = os.fstat(self.errors.fileno()).st_size
        self.send("run " + grant)
        stdout = self.read() + b"\n" + self.read()
        check_unlocked(self.project)
        end = check_result(stdout, self.source, self.seen, reused, phase, threads=self.threads,
                           native_imports=self.native_imports)
        self.last = end
        errors = os.pread(self.errors.fileno(), 1024 * 1024, offset).decode(errors="replace")
        _, diagnostics = quick_types.outcome([dict(returncode=end["exit_code"], stdout="", stderr=errors)], phase)
        require(diagnostics == ((DIAGNOSTIC,) if phase == "error" else ()), "Unexpected TypeScript diagnostics")
        check_probe(self.project, self.project / ".next/cache/.tsbuildinfo", "../../")
        if phase != "error":
            self.export = self.state / end["artifact"]
            require(build(self.export, True) == build(self.project, False)
                    and app.fixture.regular(self.export / BODY) == expected, "Missing or stale published output")
            check_probe(self.project, private_info(self.state), "../../")
        tree = _tree(self.process.pid)
        tree.pop(self.process.pid, None)
        require(len(tree) == 1, "Expected only the compiler between requests")
        if reused:
            require(tree.keys() == self.host.keys() and all(tree[p].start == self.host[p].start for p in tree),
                    "Compiler restarted between requests")
        self.host = tree
        return grant


@contextmanager
def session(binary, project, env, idle=120, *, share_typescript=False, threads=False, native_imports=False,
            prime_vitest=False):
    from process_usage import _read, _stop

    args = [binary, "verify-session", ".", "--workers", "2", "--idle-seconds", str(idle)]
    if share_typescript:
        args.append("--share-typescript")
    if threads:
        args.append("--threads")
    if native_imports:
        require(threads, "Native imports require isolated Vitest threads")
        args.append("--native-imports")
    if prime_vitest:
        require(share_typescript and native_imports, "Vitest priming requires compiler sharing and native imports")
        args.append("--prime-vitest")
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
            args, cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, start_new_session=True, bufsize=0) as process:
        peer = VerifyPeer(process, errors)
        peer.threads = threads
        peer.native_imports = native_imports
        peer.prime_vitest = prime_vitest
        peer.project, peer.state, peer.host = project, Path(env["NATIVEBUILD_HOME"]), {}
        try:
            yield peer
            require(process.poll() is not None, "Session did not exit")
            for pid, child in peer.host.items():
                try:
                    current = _read(pid)
                except ProcessLookupError:
                    continue
                require(current.start != child.start or current.exit, "Verification child survived session exit")
            check_unlocked(project)
        finally:
            if process.poll() is None:
                _stop(process, peer.host)


def interrupt_compiler(binary, project, env, root, *, cancel):
    from process_usage import _tree

    fault, ready = root / "fault", root / "ready"
    with session(binary, project, env) as peer:
        quick_types.edit(project / quick_types.PROBE, '"003"')
        peer.run("cold" if cancel else "warm", b"003")
        previous = snapshot(project, peer.state, peer.export)
        pid, = peer.host
        fault.write_text(json.dumps(dict(pid=pid, cancel=cancel)))
        quick_types.edit(project / quick_types.PROBE, '"004"')
        peer.send("run " + peer.inspect())
        start = json.loads(peer.read())
        require(start["status"] == "running", "Missing verification start")
        if cancel:
            deadline = time.monotonic() + 30
            while not ready.exists() or not ready.stat().st_size:
                require(time.monotonic() < deadline and peer.process.poll() is None, "Compiler did not block")
                time.sleep(0.02)
            require(int(ready.read_text()) == pid, "Expected the retained compiler to block")
            check_locked(project)
            active = _tree(peer.process.pid)
            active.pop(peer.process.pid, None)
            require(pid in active, "Lost the blocked compiler")
            peer.host.update(active)
            stop = invoke([binary, "stop", str(start["run_id"])], project, env, timeout=10)
            require(json.loads(stop.stdout)["stop_requested"] is True, "Stop request was not recorded")
        end = json.loads(peer.read())
        check_unlocked(project)
        status = "cancelled" if cancel else "failed"
        require(end["run_id"] == start["run_id"] and end["status"] == status and end["exit_code"] is None
                and all(e["task"] == VERIFY and e["source_hash"] == peer.source for e in (start, end))
                and end["checks"]["test"] == end["checks"]["build"] == "pending" and end.get("artifact") is None
                and end["details"]["completed"] == {"lint": True}
                and end["details"]["verify_session"] is True and end["details"]["session_reused"] is True,
                "Unexpected later stage or publication after losing the compiler")
        if cancel:
            require(peer.process.wait(timeout=10) == 130, "Cancellation did not terminate verification")
        else:
            peer.finish(error="Compiler host closed")
        require(previous == snapshot(project, peer.state, peer.export), "Compiler interruption changed the last build")
    fault.unlink()


def check_threads(binary, *, native_imports=False):
    """Prove that the two test files run in different worker threads on every successful edit."""
    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "verify-session")
        isolated_state(Path(env["NATIVEBUILD_HOME"]))
        observed = root / "workers"
        for name in ("cart", "shipping"):
            test = project / "test" / f"{name}.test.mjs"
            test.write_bytes(app.fixture.regular(test) + f"""
import {{ appendFileSync }} from "node:fs";
import {{ isMainThread, threadId }} from "node:worker_threads";
import {{ pid }} from "node:process";
// Vitest 4.1.12 appends a cache-busting query to specs only in the native loader.
const nativeLoader = import.meta.url.includes("?vitest=");
appendFileSync({json.dumps(str(observed))}, JSON.stringify(["{name}", pid, isMainThread, threadId, nativeLoader]) + "\\n");
""".encode())
        with session(binary, project, env, share_typescript=True, threads=True, native_imports=native_imports) as peer:
            for phase, value in (("cold", '"001"'), ("error", "10002"), ("repair", '"002"')):
                quick_types.edit(project / quick_types.PROBE, value)
                peer.run(phase, value.strip('"').encode())
                if phase == "error":
                    require(not observed.exists(), "Vitest started after a failed type check")
                    continue
                rows = [json.loads(line) for line in observed.read_text().splitlines()]
                require(len(rows) == 2 and {r[0] for r in rows} == {"cart", "shipping"}
                        and len({r[1] for r in rows}) == 1 and len({r[3] for r in rows}) == 2
                        and all(not r[2] and r[3] > 0 for r in rows), "Expected two isolated Vitest threads")
                require(all(r[4] is native_imports for r in rows), "Unexpected Vitest module loader")
                require(peer.last["details"]["next_typescript"] == "shared", "Missing shared compiler")
                observed.unlink()
            peer.finish()
    app.fixture.validate(source)
    loader = "native imports" if native_imports else "Vite module runner"
    print(f"PASS  isolated Vitest workers, {loader}, shared compiler, failed type check and recovery")


def check(binary):
    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "verify-session")
        state = isolated_state(Path(env["NATIVEBUILD_HOME"]))
        probe = project / quick_types.PROBE
        tsc = project / "node_modules/typescript/lib/tsc.js"
        tsc.write_bytes(b"""
if ([...process.execArgv, ...(process.env.NODE_OPTIONS ?? "").split(" ")].includes("--max-semi-space-size=8")) {
  throw new Error("One-shot tsc inherited the verification session heap setting");
}
""" + app.fixture.regular(tsc))

        def plan():
            return json.loads(invoke([binary, "inspect", "."], project, env, timeout=15).stdout)["tasks"][VERIFY]

        single = plan()
        with session(binary, project, env) as peer:
            require(peer.inspect() != single["approval"] and peer.source == single["source_hash"],
                    "Session review did not bind the same inputs to a fresh approval")
            peer.finish("run " + single["approval"], "approval")
        with session(binary, project, env) as peer:
            old = peer.inspect()
            require(peer.inspect() != old, "Repeated approval on unchanged sources")
            peer.finish("run " + old, "approval")
        with session(binary, project, env) as peer:
            old = peer.inspect()
            quick_types.edit(probe, '"001"')
            peer.finish("run " + old, "Approval does not match")
        with session(binary, project, env) as peer:
            peer.run("cold", b"001")
            peer.run("warm", b"001")
            saved = snapshot(project, state, peer.export)
            quick_types.edit(probe, "10001")
            peer.run("error")
            require(saved == snapshot(project, state, peer.export), "Type error changed the last good build")
            quick_types.edit(probe, '"002"')
            used = peer.run("repair", b"002")
            peer.finish("run " + used, "approval")

        config = project / "tsconfig.json"
        original = config.read_bytes()
        with session(binary, project, env) as peer:
            peer.inspect()
            config.write_bytes(original + b"\n")
            peer.finish("inspect", "changed")
        config.write_bytes(original)
        with session(binary, project, env, idle=1) as peer:
            peer.inspect()
            peer.process.stdin.write(b"inspe")
            peer.process.wait(timeout=10)
            peer.finish()

        previous = private_info(state)
        saved = app.fixture.regular(previous)
        single = plan()
        result = invoke([binary, "run", ".", VERIFY, "--workers", "2", "--approve", single["approval"]],
                        project, env, timeout=120)
        end = app.verify_event(result.stdout, VERIFY, single["source_hash"], set())
        app.check_fixture_tests(end["details"]["tests"])
        require(not end["details"].get("verify_session") and not end["details"]["typecheck_cache_restored"]
                and app.fixture.regular(previous) == saved
                and app.fixture.regular(state / end["artifact"] / BODY) == b"002",
                "One-shot fallback did not run independent verification")
        other, = set((state / "incremental").glob("*.tsbuildinfo")) - {previous}
        check_probe(project, other, "../../")
        check_unlocked(project)

        manifest = project / "node_modules/typescript/package.json"
        package = json.loads(app.fixture.regular(manifest))
        package["version"] = "5.9.4"
        manifest.write_text(json.dumps(package))
        with session(binary, project, env) as peer:
            peer.finish(error="require typescript@5.9.3")

    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "verify-interruption")
        isolated_state(Path(env["NATIVEBUILD_HOME"]))
        compiler = project / "node_modules/typescript/lib/typescript.js"
        original = app.fixture.regular(compiler)
        compiler.write_bytes(original + f"""
;(() => {{
  const fs = require("node:fs");
  const fault = {json.dumps(str(root / "fault"))};
  const read = module.exports.sys.readFile;
  module.exports.sys.readFile = (...args) => {{
    if (fs.existsSync(fault)) {{
      const action = JSON.parse(fs.readFileSync(fault, "utf8"));
      if (action.pid === process.pid) {{
        if (!process.execArgv.includes("--max-semi-space-size=8")) {{
          throw new Error("Missing verification session heap setting");
        }}
        if (!action.cancel) process.exit(19);
        fs.writeFileSync({json.dumps(str(root / "ready"))}, String(process.pid));
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 30000);
        throw new Error("Expected compiler cancellation");
      }}
    }}
    return read(...args);
  }};
}})();
""".encode())
        interrupt_compiler(binary, project, env, root, cancel=True)
        interrupt_compiler(binary, project, env, root, cancel=False)

    app.fixture.validate(source)
    print("PASS  verification approvals, host reuse, type failure and repair, publication, invalidation, "
          "idle expiry, stop, compiler loss and independent one-shot fallback")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    parser.add_argument("--threads", action="store_true", help="Check isolated Vitest threads with compiler sharing")
    parser.add_argument("--native-imports", action="store_true", help="Check native test module loading with --threads")
    args = parser.parse_args()
    if args.native_imports and not args.threads:
        parser.error("--native-imports requires --threads")
    if args.threads:
        check_threads(args.binary, native_imports=args.native_imports)
    else:
        check(args.binary)
