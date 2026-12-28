"""Check single-approval preflight cancellation, source validation and recovery offline."""
import argparse
import json
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time

from check_test_session import check_locked, check_unlocked
from measure_preflight import (POLICY, ROOT, check_compilation, quick_app as app, quick_tests,
                               quick_types, read_review, require, type_graph_files)


TASK = "preflight-in-place"
STAGES = ("lint", "typecheck", "test")


def check(binary, *, type_graph=False):
    from process_usage import _stop

    source = app.fixture.prepare(offline=True)
    with app.checkout(binary, source) as (binary, node, project, root):
        generated = type_graph_files() if type_graph else {}
        quick_tests.generated_files(project, generated)
        probe = project / quick_types.PROBE
        version = probe.read_bytes()
        env = app.focused_env(node, root, "nativebuild", "preflight")
        state = Path(env["NATIVEBUILD_HOME"])
        state.mkdir(mode=0o700)
        (state / "config.json").write_text(json.dumps({"scheduler": POLICY}))
        cart = project / "src/cart.mjs"
        test = project / "test/cart.test.mjs"
        config = project / "eslint.config.mjs"
        original, suite, rules = (p.read_text() for p in (cart, test, config))
        ready, release, ran = (root / name for name in ("ready", "release", "tested"))
        seen = set()

        damage = root / "change-declaration"
        launcher = project / "node_modules/typescript/bin/tsc"
        require(not launcher.samefile(source / "node_modules/typescript/bin/tsc"), "Expected a private compiler")
        original_compiler = app.fixture.regular(launcher)
        first, rest = original_compiler.decode().split("\n", 1)
        launcher.write_text(first + f"""
process.on("exit", code => {{
  const fs = require("node:fs");
  if (code || !fs.existsSync({json.dumps(str(damage))})) return;
  const path = ".next/types/routes.d.ts";
  const data = fs.readFileSync(path);
  data[0] ^= 1;
  fs.writeFileSync(path, data);
}});
""" + rest)

        def cli(*args):
            result = subprocess.run([binary, *args], cwd=project, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, check=True, timeout=15)
            return json.loads(result.stdout)

        def plans():
            tasks = cli("inspect", ".")["tasks"]
            plan = tasks[TASK]
            require(plan["in_place"] is True and not plan["install"] and not plan["database"],
                    "Expected the trusted preflight with installed dependencies")
            require("bytecode" in plan["command"], "Missing compiler cache disclosure")
            require("vitest@4.1.12 run --no-cache" in plan["command"]
                    and all("--no-cache" not in tasks[k]["command"] for k in ("test-in-place", "verify-in-place")),
                    "Expected the Vitest results policy only on plain preflight")
            return tasks

        def compiler_state():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes())
                    for p in (state / "incremental").glob("*.tsbuildinfo")}

        def run(plan, expected, action=None, *, failure="lint", overlap=True, inline=False, edit_during_review=False):
            previous = compiler_state()
            token = "-" if inline else plan["approval"]
            argv = [binary, "run", ".", TASK, "--approve", token, "--workers", "4"]
            stdin = subprocess.PIPE if inline else subprocess.DEVNULL
            with tempfile.TemporaryFile() as errors, subprocess.Popen(
                    argv, cwd=project, env=env, stdin=stdin, stdout=subprocess.PIPE,
                    stderr=errors, start_new_session=True) as process:
                try:
                    if inline:
                        reviewed = json.loads(read_review(process, time.perf_counter_ns()))
                        require(reviewed["tasks"][TASK] == plan, "Inline review changed the approval")
                        check_unlocked(project)
                        if edit_during_review:
                            require(list(state.iterdir()) == [state / "config.json"], "State opened before approval")
                            cart.write_text(original + "\n")
                        process.stdin.write((plan["approval"] + "\n").encode())
                        process.stdin.flush()
                    if action:
                        deadline = time.monotonic() + 15
                        while not ready.exists():
                            require(process.poll() is None and time.monotonic() < deadline, "ESLint did not start")
                            time.sleep(0.02)
                        check_locked(project)
                        require(select.select([process.stdout], [], [], 2)[0], "Missing running event")
                        start = json.loads(process.stdout.readline())
                        if action == "stop":
                            result = cli("stop", str(start["run_id"]))
                            require(result["stop_requested"] is True, "Stop request was not recorded")
                        else:
                            if type_graph:
                                quick_types.edit(probe, '"123"')
                            else:
                                cart.write_text(original + "\n")
                            release.touch(exist_ok=False)
                    stdout, _ = process.communicate(timeout=45)
                finally:
                    if process.poll() is None:
                        _stop(process, {})
                errors.seek(0)
                diagnostics = errors.read().decode(errors="replace")
            check_unlocked(project)
            if expected == "rejected":
                require(process.returncode and not stdout and "Approval does not match" in diagnostics,
                        "Expected rejection before starting a run")
                return
            if action:
                end = json.loads(stdout)
            else:
                start, end = map(json.loads, stdout.splitlines())
            require(start["status"] == "running" and start["run_id"] == end["run_id"]
                    and end["run_id"] not in seen
                    and all(e["task"] == TASK and e["source_hash"] == plan["source_hash"] for e in (start, end))
                    and end["status"] == expected and end.get("artifact") is None
                    and process.returncode == {"passed": 0, "failed": 2 if failure == "compiler" else 1,
                                               "cancelled": 130}[expected],
                    f"Unexpected preflight result for {action or expected}. {diagnostics[-500:]}")
            seen.add(end["run_id"])
            checks, details = end["checks"], end["details"]
            require(all(not (project / "node_modules" / name).exists() for name in (".vite", ".vite-temp")),
                    "Plain preflight left a Vitest cache in installed dependencies")
            require(checks["full"] == checks["database"] == "pending" and checks.get("build") != "passed",
                    "Preflight promoted an unrequested check")
            if expected != "passed":
                require(checks["fast"] != "passed" and compiler_state() == previous,
                        "An unsuccessful preflight changed the last good compiler state")
                if action == "edit":
                    require("changed after approval" in diagnostics, "Missing source change diagnostic")
                elif failure == "test":
                    require(checks["test"] == "failed" and details["tests"]["failed"] == 1
                            and details["vitest_no_cache"] is True,
                            "Missing Vitest failure evidence")
                elif failure == "compiler":
                    require(checks["typecheck"] == "failed" and "TS2322" in diagnostics,
                            "Missing compiler diagnostic")
                elif failure == "typegen":
                    require(checks["typecheck"] == "failed" and "compiler_ms" not in details,
                            "TypeScript ran after type generation failed")
                elif failure == "declarations":
                    require(previous and checks["typecheck"] == "failed" and "compiler_ms" in details
                            and "Next declarations changed" in diagnostics,
                            "Changed compiler inputs escaped the final type check")
                elif not action:
                    require("no-debugger" in diagnostics and not ran.exists(), "Lint failure did not block Vitest")
                return
            require(details["overlap"] is overlap and details.get("effective_workers", details["workers"]) == 4
                    and checks["fast"] == "passed" and details["vitest_no_cache"] is True
                    and all(checks[k] == "passed" and details["completed"][k] is True for k in STAGES),
                    "Expected three completed checks under one approval")
            app.check_fixture_tests(details["tests"])
            check_compilation(project, state, generated)

        def reject_review(*options, reply=b""):
            result = subprocess.run([binary, "run", ".", TASK, "--approve", "-", *options], cwd=project,
                                    env=env, input=reply, capture_output=True, timeout=15)
            require(result.returncode and list(state.iterdir()) == [state / "config.json"],
                    "Invalid review started a run or opened scheduler state")
            check_unlocked(project)
            return result.stdout.splitlines()

        package = project / "package.json"
        manifest = package.read_bytes()
        for name in (TASK, "preflight", "prelint", "posttest", "db:migrate"):
            data = json.loads(manifest)
            data["scripts"][name] = "echo reserved"
            package.write_text(json.dumps(data))
            require(TASK not in cli("inspect", ".")["tasks"], "Overrode a project-owned check")
            require(not reject_review(), "Inline review offered an unavailable preflight")
        package.write_bytes(manifest)
        tasks = plans()
        for name in ("vite.config.mjs", "vitest.config.ts", "pnpm-workspace.yaml"):
            marker = project / name
            marker.touch(exist_ok=False)
            configured = cli("inspect", ".")["tasks"][TASK]
            require("--no-cache" not in configured["command"] and configured["approval"] != tasks[TASK]["approval"],
                    "Configured project lost its own cache settings")
            marker.unlink()
        data = json.loads(manifest)
        data["workspaces"] = ["apps/*"]
        package.write_text(json.dumps(data))
        require("--no-cache" not in cli("inspect", ".")["tasks"][TASK]["command"],
                "Workspace lost its own cache settings")
        package.write_bytes(manifest)
        for args in (["--port", "3000"], ["--changed", "src/cart.mjs"], ["--incremental"]):
            require(not reject_review(*args), "Inline review accepted incompatible options")
        for answer in (b"", tasks[TASK]["approval"].encode(), (tasks["verify-in-place"]["approval"] + "\n").encode()):
            report, = reject_review(reply=answer)
            require(json.loads(report)["tasks"] == tasks, "Unexpected inline inspection")
        run(tasks[TASK], "rejected", inline=True, edit_during_review=True)
        cart.write_text(original)
        run(tasks["verify-in-place"], "rejected")
        cart.write_text(original + "\ndebugger;\n")
        test.write_text('import { writeFileSync } from "node:fs";\n'
                        f'writeFileSync({json.dumps(str(ran))}, "ran");\n' + suite)
        run(tasks[TASK], "rejected")
        run(plans()[TASK], "failed")
        test.write_text(suite)
        config.write_text(f"""
import {{ existsSync, writeFileSync }} from "node:fs";
writeFileSync({json.dumps(str(ready))}, "ready");
const deadline = Date.now() + 20000;
while (!existsSync({json.dumps(str(release))})) {{
  if (Date.now() > deadline) throw new Error("Preflight check timed out");
  await new Promise(resolve => setTimeout(resolve, 20));
}}
""" + rules)
        for action, expected in (("stop", "cancelled"), ("edit", "failed")):
            cart.write_text(original)
            run(plans()[TASK], expected, action)
            ready.unlink()
        probe.write_bytes(version)
        cart.write_text(original)
        config.write_text(rules)
        next_config = project / "next.config.mjs"
        settings = next_config.read_bytes()
        next_config.write_text('throw new Error("failed type generation");')
        run(plans()[TASK], "failed", failure="typegen")
        next_config.write_bytes(settings)
        probe.write_text("export const version: string = false;")
        run(plans()[TASK], "failed", failure="compiler")
        probe.write_bytes(version)
        test.write_text(suite.replace("toBe(1857)", "toBe(1858)"))
        run(plans()[TASK], "failed", failure="test")
        config.write_text("""
import { getCompileCacheDir } from "node:module";
if (process.env.NODE_DISABLE_COMPILE_CACHE !== "1" || getCompileCacheDir() !== undefined) {
  throw new Error("ESLint should not write disposable bytecode");
}
""" + rules)
        check_scope = """
import { env } from "node:process";
if ("NODE_DISABLE_COMPILE_CACHE" in env) throw new Error("Lint policy leaked to another tool");
"""
        next_config.write_text(check_scope + settings.decode())
        test.write_text(check_scope + suite)
        plan = plans()[TASK]
        run(plan, "passed", inline=True)
        damage.touch()
        run(plan, "failed", failure="declarations")
        damage.unlink()
        info, = (state / "incremental").glob("*.tsbuildinfo")
        cache = info.with_suffix(".node")
        files = app.fixture.node_cache_files(cache)
        probe.write_text("export const version: string = false;")
        run(plans()[TASK], "failed", failure="compiler")
        probe.write_bytes(version)
        for scheduler in (dict(enabled=True, max_concurrent=1, max_per_project=1), dict(enabled=False)):
            (state / "config.json").write_text(json.dumps({"scheduler": scheduler}))
            run(plan, "passed", overlap=False)
            require(app.fixture.node_cache_files(cache) == files, "Compiler bytecode grew across snapshots")
        require(not any((project / f).exists() for f in (".next", "next-env.d.ts", ".nativebuild.tsbuildinfo")),
                "Type generation or compiler state leaked into the checkout")
        require(not list((state / "builds").glob("*")), "Preflight created a build artifact")
    app.fixture.validate(source)
    print("PASS  split and inline approvals, five failures, cancellation, source drift, recovery and serial fallback")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--type-graph", action="store_true", help="Check edits across 273 TypeScript modules")
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    args = parser.parse_args()
    check(args.binary, type_graph=args.type_graph)
