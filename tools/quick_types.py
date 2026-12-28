"""Check an incremental Next.js type error and recovery on disposable fixture copies."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import quick_app
from prepare_quick_app import regular, require
if sys.platform == "darwin":
    from measure_in_place import direct_commands
    from process_usage import measure


INTERVAL_MS = 20
PROBE = Path("app", quick_app.ROUTE, "version.ts")
GENERATED = (".next", "next-env.d.ts", "tsconfig.tsbuildinfo", ".nativebuild.tsbuildinfo")


def edit(path, value):
    before = path.stat()
    data = f"export const version: string = {value};\n".encode()
    require(len(data) == before.st_size, "Expected a constant-size type check probe")
    path.write_bytes(data)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    require(path.stat().st_mtime_ns == before.st_mtime_ns, "Could not preserve the probe timestamp")


def outcome(commands, phase):
    lines = [line for cmd in commands for key in ("stdout", "stderr")
             for line in cmd[key].splitlines() if re.search(r"\bTS\d+:", line)]
    code = commands[-1]["returncode"]
    if phase == "error":
        require(code in (1, 2) and len(lines) == 1
                and lines[0].startswith(f"{PROBE}(1,14): error TS2322: "),
                "Expected only TS2322 at the edited version declaration")
    else:
        require(code == 0 and not lines, f"The {phase} type check failed")
    return code, tuple(lines)


def check_event(result, plan, phase, seen):
    start, end = map(json.loads, result["stdout"].splitlines())
    run_id = end["run_id"]
    status = "failed" if phase == "error" else "passed"
    details = end["details"]
    require(type(run_id) is int and run_id > 0 and run_id not in seen and start["run_id"] == run_id
            and all(e["task"] == "typecheck" and e["source_hash"] == plan["source_hash"] for e in (start, end))
            and start["status"] == "running" and end["status"] == end["checks"]["fast"] == status
            and end["exit_code"] == result["returncode"], "Expected a fresh type check of the approved source")
    seen.add(run_id)
    require(details["native"] is False and details["incremental_restored"] is (phase != "cold"),
            "Unexpected compiler or incremental state")
    require(all(type(details[key]) is int and details[key] >= 0 for key in ("typegen_ms", "compiler_ms")),
            "Invalid type check timing")
    return {key: details[key] for key in ("typegen_ms", "compiler_ms", "incremental_restored")}


def saved_state(state):
    path, = (state / "incremental").glob("*.tsbuildinfo")
    data = regular(path)
    require(f"./{PROBE}" in json.loads(data)["fileNames"], "The edited file was outside the compilation")
    stat = path.stat()
    return path, stat.st_ino, stat.st_mtime_ns, hashlib.sha256(data).digest()


def run(binary: Path, source: Path, compare=False) -> dict:
    started = time.monotonic()
    rows, seen, approvals, hashes = {}, set(), set(), set()
    with quick_app.checkout(binary, source) as (binary, node, project, root):
        projects, npm = quick_app.focused_projects(project, root, compare, ("next", "tsc"))
        state = root / "state"
        if compare:
            direct, heap = direct_commands(projects["node"])
            require(not heap, "Expected the bundled type check without a heap override")

        def invoke(*args):
            return measure(args, cwd, env, timeout=60, interval=INTERVAL_MS / 1000, stdin=subprocess.DEVNULL)

        names = list(projects)
        for index, (phase, value) in enumerate((("cold", None), ("error", "false"), ("fixed", '"fix"'))):
            rows[phase], results = {}, set()
            for name in names[index:] + names[:index]:
                cwd = projects[name]
                env = quick_app.focused_env(node, root, name, phase)
                if value:
                    edit(cwd / PROBE, value)
                inspection, extra = None, {}
                if name == "nativebuild":
                    inspection = invoke(binary, "inspect", ".")
                    require(inspection["returncode"] == 0, "Could not inspect the Next.js fixture")
                    plan = json.loads(inspection["stdout"])["tasks"]["typecheck"]
                    token, digest = plan["approval"], plan["source_hash"]
                    require(all(re.fullmatch("[0-9a-f]{64}", s) for s in (token, digest))
                            and token not in approvals and digest not in hashes and plan["install"] is False,
                            "Expected new type check approval and source hash without installation")
                    approvals.add(token)
                    hashes.add(digest)
                    command = invoke(binary, "run", ".", "typecheck", "--approve", token)
                    commands = [command]
                    extra = check_event(command, plan, phase, seen)
                    require(not any(os.path.lexists(cwd / path) for path in GENERATED),
                            "NativeBuild left generated files in the checkout")
                    saved = saved_state(state)
                    if phase == "cold":
                        good = saved
                    elif phase == "error":
                        require(saved == good, "A failed check replaced successful compiler state")
                    else:
                        require(saved[-1] != good[-1], "Recovery did not publish updated compiler state")
                elif name == "node":
                    generated = invoke(node, *direct["typegen"])
                    require(generated["returncode"] == 0, "Direct Next.js type generation failed")
                    compiler = invoke(node, *direct["typecheck"])
                    commands = [generated, compiler]
                    extra = dict(typegen_ms=generated["wall_ms"], compiler_ms=compiler["wall_ms"])
                else:
                    commands = [invoke(node, npm, "run", "typecheck")]
                results.add(outcome(commands, phase))
                rows[phase][name] = dict(quick_app.focused_summary(commands, inspection), **extra)
            require(len(results) == 1, "The compilers disagreed on exit code or diagnostics")
    return dict(wall_ms=(time.monotonic() - started) * 1000, interval_ms=INTERVAL_MS, rows=rows)
