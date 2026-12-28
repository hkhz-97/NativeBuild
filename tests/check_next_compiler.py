"""Verify Next.js configuration, type checking, fallback and stop on disposable apps."""
import argparse
import json
import os
from pathlib import Path
import re
import sys
import time

from check_preflight_session import isolated_state
from check_test_session import check_locked, check_unlocked
from check_verify_session import session
from measure_in_place import VERIFY
from measure_next_tsc import BAD_ROUTE
from measure_preflight import ROOT, invoke, quick_app as app, quick_types, require
from measure_verify_recovery import BODY


def install_probe(project, root):
    # Only the disposable API receives the fault. The project check must finish first.
    compiler = project / "node_modules/typescript/lib/typescript.js"
    compiler.write_bytes(app.fixture.regular(compiler) + f"""
;(() => {{
  const fs = require("node:fs");
  const api = module.exports;
  const fault = {json.dumps(str(root / "fault"))};
  const config = {json.dumps(str(root / "show-config"))};
  module.exports = Object.create(api, {{ executeCommandLine: {{ value(system, done, args) {{
    if (args.includes("--showConfig")) {{
      const write = system.write;
      const read = system.readFile;
      if (fs.existsSync(fault) && fs.readFileSync(fault, "utf8") === "config") {{
        system.readFile = (file, ...rest) => file === args[2]
          ? JSON.stringify({{compilerOptions: {{module: "invalid-module-kind"}}}})
          : read.call(system, file, ...rest);
      }}
      let output = "";
      system.write = text => {{ output += text; return write.call(system, text); }};
      try {{ return api.executeCommandLine(system, done, args); }}
      finally {{
        // The host implements system.exit with a throw, including on success.
        system.write = write;
        system.readFile = read;
        const call = {{ pid: process.pid, cwd: process.cwd(), args, output }};
        fs.writeFileSync(config, JSON.stringify(call), {{ flag: "wx" }});
      }}
    }}
    if (args.includes("--project") && args.includes("--noEmit")) {{
      if (!fs.existsSync(config)) throw new Error("Missing shared --showConfig before --noEmit");
      const action = fs.existsSync(fault) ? fs.readFileSync(fault, "utf8") : "";
      fs.writeFileSync({json.dumps(str(root / "called"))}, String(process.pid), {{ flag: "wx" }});
      if (action === "stop") {{
        Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, 120000);
        throw new Error("Expected compiler cancellation");
      }}
      if (action === "error") {{
        const path = ".next/types/validator.ts";
        const original = fs.readFileSync(path);
        fs.appendFileSync(path, {json.dumps(BAD_ROUTE.decode())});
        try {{ return api.executeCommandLine(system, done, args); }}
        finally {{ fs.writeFileSync(path, original); }}
      }}
    }}
    return api.executeCommandLine(system, done, args);
  }} }} }});
}})();
""".encode())


def publication(peer):
    # A failed build can change local .next files. The published output must survive.
    builds = {(p.name, p.stat().st_ino) for p in (peer.state / "builds").iterdir()}
    return builds, [app.fixture.regular(peer.export / path) for path in (BODY, ".next/BUILD_ID", "server.js")]


def edit(project, version):
    quick_types.edit(project / quick_types.PROBE, f'"{version}"')
    # A content edit alone leaves the list of files in --showConfig unchanged.
    with (project / "src" / f"config-{version}.ts").open("x") as probe:
        probe.write("export {};\n")


def check_call(peer, root, node, env):
    called = root / "called"
    config = root / "show-config"
    call = json.loads(app.fixture.regular(config))
    pid, = peer.host
    require(int(called.read_text()) == call["pid"] == pid, "Expected both Next.js calls in the retained compiler")
    args = ["--showConfig", "--project", str(peer.project / "tsconfig.json"), "--pretty", "false"]
    require(call["cwd"] == str(peer.project) and call["args"] == args, "Unexpected Next.js --showConfig invocation")
    # The CLI loads _tsc.js independently of the instrumented typescript.js API.
    cli = peer.project / "node_modules/typescript/bin/tsc"
    reference = invoke([node, cli, *args], peer.project, dict(env, NODE_ENV="production"), timeout=30)
    observed = json.loads(call["output"])
    require(observed == json.loads(reference.stdout), "Shared --showConfig differs from the installed CLI")
    probes = {p.relative_to(peer.project) for p in (peer.project / "src").glob("config-*.ts")}
    require(probes and probes <= {Path(name) for name in observed["files"]}, "Missing fresh --showConfig inputs")
    config.unlink()
    called.unlink()


def check_timings(peer):
    details = peer.last["details"]
    calls = details["next_compiler_timings_ns"]
    require(calls.keys() == {"show_config", "no_emit"} and min(calls.values()) > 0
            and details["publication_ns"] > 0, "Missing shared compiler or publication timings")


def late_failure(peer, binary, node, env, root, action):
    from process_usage import _tree

    saved = publication(peer)
    fault = root / "fault"
    cancel = action == "stop"
    fault.write_text(action)
    offset = os.fstat(peer.errors.fileno()).st_size
    peer.send("run " + peer.inspect())
    start = json.loads(peer.read())
    require(start["status"] == "running" and start["run_id"] not in peer.seen, "Missing new verification run")
    if cancel:
        ready = root / "called"
        deadline = time.monotonic() + 90
        while not ready.exists() or not ready.stat().st_size:
            require(time.monotonic() < deadline and peer.process.poll() is None, "Compiler did not block")
            time.sleep(0.02)
        check_call(peer, root, node, env)
        check_locked(peer.project)
        active = _tree(peer.process.pid)
        active.pop(peer.process.pid, None)
        require(peer.host.keys() < active.keys(), "Missing compiler or build process")
        peer.host.update(active)
        stop = invoke([binary, "stop", str(start["run_id"])], peer.project, env, timeout=10)
        require(json.loads(stop.stdout)["stop_requested"] is True, "Stop request was not recorded")
    end = json.loads(peer.read())
    details = end["details"]
    status = "cancelled" if cancel else "failed"
    require(end["run_id"] == start["run_id"] and end["status"] == end["checks"]["build"] == status
            and all(e["task"] == VERIFY and e["source_hash"] == peer.source for e in (start, end))
            and details["stage"] == "build" and details["session_reused"] is True
            and details["completed"] == {"lint": True, "typecheck": True, "test": True}
            and end.get("artifact") is None, "Expected a late build failure without publication")
    require(not {"next_compiler_timings_ns", "publication_ns"}.intersection(details),
            "Incomplete build retained success timings")
    app.check_fixture_tests(details["tests"])
    if cancel:
        require("next_typescript" not in details, "Cancelled check reported a completed compiler command")
        require(peer.process.wait(timeout=10) == 130, "Cancellation did not terminate verification")
    elif action == "config":
        config = root / "show-config"
        call = json.loads(app.fixture.regular(config))
        pid, = peer.host
        errors = os.pread(peer.errors.fileno(), 1024 * 1024, offset)
        require(call["pid"] == pid and details.get("next_show_config") == "shared"
                and "next_typescript" not in details
                and "TS6046" in call["output"] and b"TS6046" in errors
                and not (root / "called").exists(), "Expected configuration error before --noEmit")
        config.unlink()
        peer.seen.add(end["run_id"])
    else:
        require(details.get("next_typescript") == "shared", "Missing shared compiler failure")
        check_call(peer, root, node, env)
        errors = os.pread(peer.errors.fileno(), 1024 * 1024, offset)
        require(re.search(rb"\.next/types/validator\.ts\(\d+,7\): error TS2322:", errors)
                and len(re.findall(rb"\berror TS\d+:", errors)) == 1, "Missing or unexpected validator diagnostic")
        peer.seen.add(end["run_id"])
    fault.unlink()
    check_unlocked(peer.project)
    require(saved == publication(peer), "Late failure changed published output")


def check(binary):
    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "compiler-sharing")
        env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
        isolated_state(Path(env["NATIVEBUILD_HOME"]))
        install_probe(project, root)
        with session(binary, project, env, share_typescript=True) as peer:
            edit(project, "001")
            peer.run("cold", b"001")
            require("compiler_preloaded" not in peer.last["details"], "Preloaded under scheduled admission")
            require(peer.last["details"]["next_typescript"] == "shared", "Missing shared compiler")
            require(peer.last["details"].get("next_show_config") == "shared", "Missing shared configuration")
            check_timings(peer)
            check_call(peer, root, node, env)
            edit(project, "002")
            late_failure(peer, binary, node, env, root, "config")
            edit(project, "003")
            late_failure(peer, binary, node, env, root, "error")
            edit(project, "004")
            peer.run("repair", b"004")
            require(peer.last["details"]["next_typescript"] == "shared", "Lost shared compiler on recovery")
            require(peer.last["details"].get("next_show_config") == "shared", "Lost shared configuration on recovery")
            check_timings(peer)
            check_call(peer, root, node, env)
            edit(project, "005")
            late_failure(peer, binary, node, env, root, "stop")

    with app.checkout(binary, source) as (binary, node, project, root):
        env = app.focused_env(node, root, "nativebuild", "compiler-fallback")
        isolated_state(Path(env["NATIVEBUILD_HOME"]))
        launcher = project / "node_modules/next/dist/lib/typescript/runTypeCheckCli.js"
        launcher.write_bytes(app.fixture.regular(launcher) + b"\n")
        marker = root / "stock"
        cli = project / "node_modules/typescript/lib/tsc.js"
        cli.write_bytes(f"""
if (process.argv.includes("--project")) {{
  const mode = process.argv.filter(arg => arg === "--showConfig" || arg === "--noEmit").join(" ");
  require("node:fs").appendFileSync({json.dumps(str(marker))}, mode + "\\n");
}}
""".encode() + app.fixture.regular(cli))
        quick_types.edit(project / quick_types.PROBE, '"006"')
        with session(binary, project, env, share_typescript=True) as peer:
            peer.run("cold", b"006")
            require(peer.last["details"]["next_typescript"] == "stock"
                    and "next_show_config" not in peer.last["details"]
                    and marker.read_text().splitlines() == ["--showConfig", "--noEmit"],
                    "Unexpected launcher did not use the installed CLI")
            peer.finish()
    app.fixture.validate(source)
    print("PASS  shared --showConfig parity, configuration and route errors, recovery, "
          "cancellation, publication and stock fallback")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    check(parser.parse_args().binary)
