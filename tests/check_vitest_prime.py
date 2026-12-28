"""Verify that cold Vitest bytecode preparation never starts the suite early."""
import argparse
import json
from pathlib import Path
import sys
import time

from check_preflight_session import isolated_state
from check_test_session import check_locked, check_unlocked
from check_verify_session import session
from measure_in_place import VERIFY
from measure_preflight import ROOT, invoke, quick_app as app, quick_types, require


def install(project, root):
    # The cold children must meet before any can finish. All evidence
    # stays outside the reviewed checkout and the per-request source snapshot.
    common = """
  const fs = process.getBuiltinModule("node:fs");
  const path = name => """ + json.dumps(str(root) + "/") + """ + name;
  const mark = name => fs.writeFileSync(path(name), String(process.pid), {flag: "wx"});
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
  waitFor("primed");
  if (fs.existsSync(path("block"))) {
    waitFor("compiler");
    mark("blocked");
    waitFor("release");
    if (!fs.existsSync(path("hold-import"))) process.exit(17);
    process.once("exit", code => { if (code === 0) mark("generated"); });
  }
}
"""
    launcher.write_bytes(header + gate.encode() + original[len(header):])
    entry = project / "node_modules/vitest/dist/node.js"
    cache = project / app.fixture.NODE_CACHE
    prime = """
if (process.execArgv.includes("--eval")) {
""" + common + """
  if (process.argv[1] !== import.meta.filename || !process.execArgv.includes("--input-type=module") ||
      process.env.NODE_COMPILE_CACHE !== """ + json.dumps(str(cache)) + """) {
    throw new Error("Unexpected Vitest bytecode command");
  }
  waitFor("typegen");
  mark("primed");
  if (fs.existsSync(path("block"))) {
    waitFor("fail");
    process.exit(19);
  }
}
"""
    entry.write_bytes(app.fixture.regular(entry) + prime.encode())

    compiler = project / "node_modules/typescript/lib/typescript.js"
    checked = root / "checked"
    probe = """
;if (process.execArgv.includes("--eval") && process.argv.includes(__filename)) {
""" + common + """
  if (fs.existsSync(path("block"))) {
    mark("compiler");
    if (fs.existsSync(path("hold-import"))) {
      waitFor("crash");
      process.exit(19);
    }
  }
  const api = module.exports;
  module.exports = Object.create(api, { executeCommandLine: { value(system, done, args) {
    const result = api.executeCommandLine(system, done, args);
    if (args[0] === "--noEmit") mark("checked");
    return result;
  } } });
}
"""
    compiler.write_bytes(app.fixture.regular(compiler) + probe.encode())
    for name in ("cart", "shipping"):
        test = project / "test" / f"{name}.test.mjs"
        test.write_bytes(app.fixture.regular(test) + f"""
import {{ appendFileSync, existsSync }} from "node:fs";
import {{ isMainThread, threadId }} from "node:worker_threads";
import process from "node:process";
if (!existsSync({json.dumps(str(checked))}) || isMainThread || !import.meta.url.includes("?vitest=") ||
    [...process.execArgv, ...process.argv].some(arg => arg === "--eval" ||
      arg === "--input-type=module" || arg.includes("/vitest/dist/node.js"))) {{
  throw new Error("Expected native Vitest threads after the project compiler");
}}
appendFileSync({json.dumps(str(root / "workers"))}, JSON.stringify(["{name}", process.pid, threadId]) + "\\n");
""".encode())


def passing(peer, root):
    workers = root / "workers"
    primer = None
    for phase, value in (("cold", '"001"'), ("error", "10002"), ("repair", '"002"')):
        quick_types.edit(peer.project / quick_types.PROBE, value)
        peer.run(phase, value.strip('"').encode())
        details = peer.last["details"]
        pid = int((root / "primed").read_text())
        require(pid != int((root / "typegen").read_text()) and pid not in peer.host,
                "Expected a distinct Vitest preparation child")
        if phase == "cold":
            require(details.get("vitest_primed") is True, "Missing cold Vitest preparation")
            primer = pid
        else:
            require("vitest_primed" not in details and pid == primer, "Unexpected repeated Vitest preparation")
        if phase == "error":
            require(not workers.exists(), "Vitest ran after a type error")
        else:
            rows = [json.loads(line) for line in workers.read_text().splitlines()]
            require(len(rows) == 2 and {r[0] for r in rows} == {"cart", "shipping"}
                    and len({r[1] for r in rows}) == 1 and rows[0][1] != primer
                    and len({r[2] for r in rows}) == 2 and all(r[2] > 0 for r in rows),
                    "Expected the full suite in two isolated worker threads")
            workers.unlink()
        (root / "checked").unlink()
        (root / "typegen").unlink()
    peer.finish()


def interrupted(peer, root, binary, env, grant, action):
    from process_usage import _tree

    peer.send("run " + grant)
    start = json.loads(peer.read())
    require(start["status"] == "running", "Missing verification start")
    deadline = time.monotonic() + 30
    while not (root / "blocked").exists():
        require(time.monotonic() < deadline and peer.process.poll() is None, "Missing concurrent Vitest preparation")
        time.sleep(0.02)
    check_locked(peer.project)
    children = _tree(peer.process.pid)
    children.pop(peer.process.pid, None)
    generator, primer, compiler = (int((root / name).read_text()) for name in ("typegen", "primed", "compiler"))
    pids = {generator, primer, compiler}
    require(len(pids) == 3 and pids <= children.keys(), "Expected generation and both imports to be alive")
    peer.host.update(children)
    if action == "cancel":
        stop = invoke([binary, "stop", str(start["run_id"])], peer.project, env, timeout=10)
        require(json.loads(stop.stdout)["stop_requested"] is True, "Missing stop request")
    elif action == "fail":
        (root / "fail").touch(exist_ok=False)
    else:
        (root / "release").touch(exist_ok=False)
        if action == "crash":
            # Only crash the compiler once the supervisor has reaped a successful
            # typegen. Both the import and the primer must still be pending.
            while True:
                live = _tree(peer.process.pid)
                if generator not in live and {primer, compiler} <= live.keys():
                    break
                require(time.monotonic() < deadline and peer.process.poll() is None, "Typegen did not exit")
                time.sleep(0.02)
            require(int((root / "generated").read_text()) == generator, "Expected successful typegen")
            check_locked(peer.project)
            (root / "crash").touch(exist_ok=False)
    peer.reply_timeout = 10
    end = json.loads(peer.read())
    details = end["details"]
    require(end["run_id"] == start["run_id"] and end["status"] == ("cancelled" if action == "cancel" else "failed")
            and all(e["task"] == VERIFY and e["source_hash"] == peer.source for e in (start, end))
            and end["exit_code"] == (17 if action == "typegen" else None) and end.get("artifact") is None
            and details["stage"] == "typecheck" and details["completed"] == {"lint": True}
            and "vitest_primed" not in details and "tests" not in details
            and end["checks"]["test"] == end["checks"]["build"] == "pending",
            "Expected interruption before the project check, tests and publication")
    check_unlocked(peer.project)
    require(not any((root / name).exists() for name in ("checked", "workers")), "Early project check or tests")
    if action == "cancel":
        require(peer.process.wait(timeout=10) == 130, "Cancellation did not terminate verification")
    elif action == "typegen":
        require(_tree(peer.process.pid).keys() == {peer.process.pid}, "Children survived typegen failure")
    elif action == "crash":
        peer.finish(error="Compiler host closed")
    else:
        peer.finish(error="Vitest bytecode preparation failed")


def scheduled(binary, source):
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "scheduled-vitest")
        isolated_state(Path(env["NATIVEBUILD_HOME"]))
        entry = project / "node_modules/vitest/dist/node.js"
        entry.write_bytes(app.fixture.regular(entry) + b'\nif (process.execArgv.includes("--eval")) process.exit(19);\n')
        with session(binary, project, env, share_typescript=True, threads=True, native_imports=True,
                     prime_vitest=True) as peer:
            quick_types.edit(project / quick_types.PROBE, '"001"')
            peer.run("cold", b"001")
            require(not {"vitest_primed", "compiler_preloaded"}.intersection(peer.last["details"]),
                    "Scheduled verification must not start extra processes during generation")
            peer.finish()


def check(binary):
    from process_usage import _tree

    source = app.fixture.prepare(offline=True)
    scheduled(binary, source)
    for action in ("pass", "fail", "crash", "cancel"):
        with app.checkout(binary, source) as (binary, node, project, root):
            env = app.focused_env(node, root, "nativebuild", "vitest-prime")
            Path(env["NATIVEBUILD_HOME"]).mkdir(mode=0o700)
            install(project, root)
            if action != "pass":
                (root / "block").touch()
            if action == "crash":
                (root / "hold-import").touch()
            with session(binary, project, env, share_typescript=True, threads=True, native_imports=True,
                         prime_vitest=True) as peer:
                grant = peer.inspect()
                require(_tree(peer.process.pid).keys() == {peer.process.pid} and not (root / "primed").exists(),
                        "A child started before approval")
                if action == "pass":
                    passing(peer, root)
                else:
                    if action == "cancel":
                        interrupted(peer, root, binary, env, grant, "typegen")
                        for name in ("typegen", "compiler", "primed", "blocked", "release"):
                            (root / name).unlink()
                        retry = peer.inspect()
                        require(retry != grant, "Expected a new approval after failed generation")
                        grant = retry
                    interrupted(peer, root, binary, env, grant, action)
    app.fixture.validate(source)
    print("PASS  cold Vitest bytecode, scheduling, isolated workers, repair, typegen retry, host loss, failure and stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    check(parser.parse_args().binary)
