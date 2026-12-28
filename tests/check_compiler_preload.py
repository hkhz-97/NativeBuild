"""Check cold compiler import, generation ordering and cleanup on disposable apps."""
import argparse
import json
from pathlib import Path
import sys
import time

from check_test_session import check_locked, check_unlocked
from check_verify_session import session
from measure_in_place import VERIFY
from measure_preflight import ROOT, invoke, quick_app as app, quick_types, require


def install(project, root):
    # Both processes must enter their probes before either can finish. All
    # markers stay outside the approved inputs and the compiler's snapshot.
    common = """
  const fs = require("node:fs");
  const path = name => """ + json.dumps(str(root) + "/") + """ + name;
  const mark = name => fs.writeFileSync(path(name), String(process.pid), { flag: "wx" });
  const waitFor = name => {
    const deadline = Date.now() + 30000;
    const cell = new Int32Array(new SharedArrayBuffer(4));
    while (!fs.existsSync(path(name))) {
      if (Date.now() > deadline) throw new Error("Missing " + name);
      Atomics.wait(cell, 0, 0, 10);
    }
  };
"""
    launcher = project / "node_modules/next/dist/bin/next"
    original = app.fixture.regular(launcher)
    header = b'#!/usr/bin/env node\n"use strict";\n'
    require(original.startswith(header), "Unexpected Next.js entry point")
    gate = """if (process.argv[2] === "typegen") {
""" + common + """
  mark("typegen");
  waitFor("imported");
  if (fs.existsSync(path("block"))) {
    mark("blocked");
    waitFor("release");
    process.exit(17);
  }
  process.once("exit", code => { if (code === 0) mark("generated"); });
}
"""
    launcher.write_bytes(header + gate.encode() + original[len(header):])
    compiler = project / "node_modules/typescript/lib/typescript.js"
    # Only instrument the retained --eval host, even if another tool imports TypeScript.
    probe = """
;if (process.execArgv.includes("--eval") && process.argv.includes(__filename)) {
""" + common + """
  waitFor("typegen");
  mark("imported");
  if (fs.existsSync(path("block"))) {
    // Keep the import and its lock holder active until the supervisor
    // cancels them or the test simulates losing the compiler.
    waitFor("crash");
    process.exit(19);
  }
  const api = module.exports;
  module.exports = Object.create(api, { executeCommandLine: { value(system, done, args) {
    const kind = args.includes("--showConfig") ? "config" : args.includes("--project") ? "next" : "project";
    fs.appendFileSync(path("calls"), JSON.stringify([kind, process.pid]) + "\\n");
    if (!fs.existsSync(path("generated"))) throw new Error("Compilation before successful typegen");
    return api.executeCommandLine(system, done, args);
  } } });
}
"""
    compiler.write_bytes(app.fixture.regular(compiler) + probe.encode())


def passing(peer, root):
    for phase, value in (("cold", "001"), ("warm", "002")):
        quick_types.edit(peer.project / quick_types.PROBE, f'"{value}"')
        peer.run(phase, value.encode())
        details = peer.last["details"]
        if phase == "cold":
            require(details.get("compiler_preloaded") is True, "Missing cold compiler import")
        else:
            require("compiler_preloaded" not in details, "Unexpected second import")
        pid, = peer.host
        calls = [json.loads(line) for line in (root / "calls").read_text().splitlines()]
        require(int((root / "imported").read_text()) == pid
                and calls == [["project", pid], ["config", pid], ["next", pid]]
                and details.get("next_show_config") == details.get("next_typescript") == "shared",
                "Expected all checks in the preloaded compiler")
        require((root / "typegen").read_text() == (root / "generated").read_text(), "Missing generation exit")
        for marker in ("typegen", "generated", "calls"):
            (root / marker).unlink()
    peer.finish()


def interrupted(peer, root, binary, env, grant, action):
    from process_usage import _tree

    peer.send("run " + grant)
    start = json.loads(peer.read())
    require(start["status"] == "running", "Missing verification start")
    deadline = time.monotonic() + 30
    while not (root / "blocked").exists():
        require(time.monotonic() < deadline and peer.process.poll() is None, "Missing concurrent compiler import")
        time.sleep(0.02)
    check_locked(peer.project)
    children = _tree(peer.process.pid)
    children.pop(peer.process.pid, None)
    pids = {int((root / marker).read_text()) for marker in ("typegen", "imported")}
    require(len(pids) == 2 and pids <= children.keys(), "Expected distinct live compiler and typegen processes")
    peer.host.update(children)
    if action == "cancel":
        stop = invoke([binary, "stop", str(start["run_id"])], peer.project, env, timeout=10)
        require(json.loads(stop.stdout)["stop_requested"] is True, "Missing stop request")
    else:
        (root / action).touch(exist_ok=False)
    end = json.loads(peer.read())
    details = end["details"]
    status = "cancelled" if action == "cancel" else "failed"
    require("compiler_preloaded" not in details, "Reported a completed preload after interrupted generation")
    require(end["run_id"] == start["run_id"] and end["status"] == status
            and all(e["task"] == VERIFY and e["source_hash"] == peer.source for e in (start, end))
            and end["exit_code"] == (17 if action == "release" else None)
            and details["stage"] == "typecheck" and details["completed"] == {"lint": True}
            and end["checks"]["test"] == end["checks"]["build"] == "pending" and end.get("artifact") is None,
            "Expected interruption during type generation without later stages or publication")
    check_unlocked(peer.project)
    if action == "cancel":
        require(peer.process.wait(timeout=10) == 130, "Cancellation did not terminate verification")
    elif action == "crash":
        peer.finish(error="Compiler host closed")
    else:
        require(_tree(peer.process.pid).keys() == {peer.process.pid}, "Compiler survived failed type generation")
    require(not (root / "calls").exists(), "Compilation ran despite interrupted type generation")


def check(binary):
    from process_usage import _tree

    source = app.fixture.prepare(offline=True)
    for action in ("pass", "crash", "cancel"):
        with app.checkout(binary, source) as (binary, node, project, root):
            env = app.focused_env(node, root, "nativebuild", "compiler-preload")
            # Use default admission without enabling the optional scheduler.
            Path(env["NATIVEBUILD_HOME"]).mkdir(mode=0o700)
            install(project, root)
            if action != "pass":
                (root / "block").touch()
            with session(binary, project, env, share_typescript=True) as peer:
                grant = peer.inspect()
                require(_tree(peer.process.pid).keys() == {peer.process.pid}, "Compiler started before approval")
                if action == "pass":
                    passing(peer, root)
                elif action == "crash":
                    interrupted(peer, root, binary, env, grant, action)
                else:
                    interrupted(peer, root, binary, env, grant, "release")
                    for marker in ("imported", "typegen", "blocked", "release"):
                        (root / marker).unlink()
                    # The next approval must start another cold host on the same connection.
                    retry = peer.inspect()
                    require(retry != grant, "Replayed approval after failed generation")
                    interrupted(peer, root, binary, env, retry, action)
    app.fixture.validate(source)
    print("PASS  concurrent import, ordered checks, warm reuse and cleanup on typegen error, host loss and stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    check(parser.parse_args().binary)
