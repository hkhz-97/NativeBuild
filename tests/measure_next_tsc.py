"""Replay Next.js's second TypeScript call on a disposable, prechecked app."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
from statistics import median
import sys
import time

import measure_tsc_layout as layout
from measure_preflight import invoke, quick_app as app, quick_types, require
from measure_tsc_session import HOST
if sys.platform == "darwin":
    from session_process import Session


INFO = Path(".next/cache/.tsbuildinfo")
VALIDATOR = Path(".next/types/validator.ts")
ROUTE = f'\nconst nbRoute: AppRouteHandlerRoutes = "/{app.ROUTE}";\n'.encode()
BAD_ROUTE = ROUTE.replace(app.ROUTE.encode(), (app.ROUTE[:-1] + "x").encode())
RUNNERS = ("tsc", "session")
PROJECT_PHASES = ("cold", "warm", "edited")


def edit(project, phase, index):
    if phase in ("cold", "edited", "error", "repair"):
        layout.edit(project, "edited" if phase == "cold" else phase, index)
    elif phase.startswith("route"):
        path = project / VALIDATOR
        content = app.fixture.regular(path)
        if phase == "route":
            require(b"nbRoute" not in content, "Duplicate generated route probe")
            path.write_bytes(content + ROUTE)
            return
        before, after = (ROUTE, BAD_ROUTE) if phase == "route-error" else (BAD_ROUTE, ROUTE)
        require(content.endswith(before) and len(before) == len(after), "Unexpected generated route probe")
        stamp = path.stat()
        path.write_bytes(content[:-len(before)] + after)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        require(path.stat().st_mtime_ns == stamp.st_mtime_ns, "Changed validator timestamp")


def outcome(project, phase, result):
    code, lines = result["returncode"], result["stdout"].splitlines()
    require(not result["stderr"], "Unexpected TypeScript stderr")
    if phase in ("error", "route-error"):
        expected = f"{quick_types.PROBE}(1,14)"
        if phase == "route-error":
            number = len(app.fixture.regular(project / VALIDATOR).splitlines())
            expected = f"{VALIDATOR}({number},7)"
        require(code in (1, 2) and len(lines) == 1 and lines[0].startswith(expected + ": error TS2322: "),
                "Expected only TS2322 at the edited declaration")
    else:
        require(code == 0 and not lines, f"Unexpected {phase} compiler output")
    return code, lines


def check_versions(project, raw):
    info = json.loads(raw)
    names, files = info["fileNames"], info["fileInfos"]
    require(info["version"] == "5.9.3" and len(set(names)) == len(names) == len(files),
            "Incomplete or duplicate compiler inputs")
    for path, name in ((quick_types.PROBE, "../../" + str(quick_types.PROBE)), (VALIDATOR, "../types/validator.ts")):
        require(name in names, "Missing compiler input")
        entry = files[names.index(name)]
        version = entry["version"] if isinstance(entry, dict) else entry
        require(version == hashlib.sha256(app.fixture.regular(project / path)).hexdigest(),
                "Stale compiler input version")
    return len(names)


def phases(edits):
    yield "cold", 0
    yield "warm", 0
    for index in range(1, edits + 1):
        yield "edited", index
    for phase in ("error", "repair", "route", "route-error", "route-repair"):
        yield phase, 0


def request(host, **fields):
    row = host.request(dict(id=(host.last_id or 0) + 1, **fields))
    reply = row.pop("reply")
    require(reply["compilations"] == 1, "Expected one completed compiler call")
    return row, reply


def combine(first, second):
    """Concatenate command clocks without counting validation between replies."""
    offset = first["wall_ms"]
    return dict(project_ms=offset, next_ms=second["wall_ms"], wall_ms=offset + second["wall_ms"],
                missed_samples=first["missed_samples"] + second["missed_samples"],
                samples=first["samples"] + [dict(s, elapsed_ms=s["elapsed_ms"] + offset) for s in second["samples"]])


def pair(project, phase, index, order, hosts, command, envs, checkpoint, project_first):
    info = project / INFO
    rows = []
    for name in order:
        # Neither runner may benefit from the other's writes.
        if checkpoint is None:
            info.unlink(missing_ok=True)
        else:
            info.write_bytes(checkpoint)
        host = hosts.get(name)
        first, seed = None, checkpoint
        if project_first and phase in PROJECT_PHASES:
            first, reply = request(host, project=True)
            outcome(project, "project", reply)
            seed = app.fixture.regular(info)
            check_versions(project, seed)
        if host is None:
            result = app.measure(command, project, envs[name], timeout=90, interval=0.01)
            row = {k: result[k] for k in ("wall_ms", "samples", "missed_samples")}
        else:
            row, result = request(host)
        if first is not None:
            row = combine(first, row)
        code, errors = outcome(project, phase, result)
        raw = app.fixture.regular(info)
        count = check_versions(project, raw)
        if phase in PROJECT_PHASES:
            row["next_changed_checkpoint"] = raw != seed
        if not rows:
            expected = seed, code, errors, raw
        require(expected == (seed, code, errors, raw), "Different checkpoints, diagnostics, status or compiler state")
        rows.append(dict(row, runner=name, phase=phase, round=index, returncode=code,
                         files=count, diagnostics=len(errors)))
    # verify-session publishes the project checkpoint before tests and Next.
    # The late-change controls have only the second command and use their last good state.
    if phase in PROJECT_PHASES:
        return rows, seed
    return rows, checkpoint if code else raw


def compare(source, edits, idle, project_first):
    with app.checkout(app.fixture.node_path(), source) as checkout:
        _, node, project, root = checkout
        layout.prepare(checkout, "directory", {})
        info = project / INFO
        info.parent.mkdir(exist_ok=True)
        require(not info.exists() and not info.is_symlink(), "Expected an empty compiler checkpoint")
        tsc = project / "node_modules/typescript/bin/tsc"
        config = project / "tsconfig.json"
        # Next 16.5.1 runTypeCheckCli on the fixture's incremental configuration.
        args = ["--project", config, "--noEmit", "--declarationMap", "false", "--emitDeclarationOnly", "false",
                "--tsBuildInfoFile", info]
        setup = app.focused_env(node, root, "project", "seed")
        setup["NODE_COMPILE_CACHE"] = str(root / "project-cache")
        envs = {}
        for name in RUNNERS:
            env = app.focused_env(node, root, name, "next")
            env.update(NODE_ENV="production", NODE_COMPILE_CACHE=str(root / (name + "-cache")))
            # The real build runs the CLI for --showConfig before launching --noEmit.
            result = invoke([node, tsc, "--showConfig", "--project", config, "--pretty", "false"],
                            project, env, timeout=90)
            require(json.loads(result.stdout)["compilerOptions"]["incremental"] is True, "Expected incremental tsc")
            app.fixture.node_cache_files(Path(env["NODE_COMPILE_CACHE"]))
            envs[name] = env

        checkpoint = None
        hosts = {}
        with ExitStack() as sessions:
            modes = {"session": "--next"}
            flags = []
            if project_first:
                modes["tsc"] = "--next-fresh"
                flags = ["--max-semi-space-size=8"]  # verify-session's checkout compiler
            for name, mode in modes.items():
                command = [node, *flags, HOST, mode, *args]
                hosts[name] = sessions.enter_context(Session(command, project, envs[name], timeout=90))
            for request_id, (phase, index) in enumerate(phases(edits), 1):
                edit(project, phase, index)
                if not project_first and phase in ("cold", "edited"):
                    # Reproduce the successful project check before Next starts.
                    if checkpoint is not None:
                        info.write_bytes(checkpoint)
                    invoke([node, tsc, "--noEmit", "--incremental", "--tsBuildInfoFile", info],
                           project, setup, timeout=90)
                    checkpoint = app.fixture.regular(info)
                    check_versions(project, checkpoint)
                order = RUNNERS if request_id % 2 else RUNNERS[::-1]
                rows, checkpoint = pair(project, phase, index, order, hosts, [node, tsc, *args],
                                        envs, checkpoint, project_first)
                yield from rows
            if idle:
                with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                    windows = {name: pool.submit(host.idle, idle) for name, host in hosts.items()}
                    for name, window in windows.items():
                        yield dict(runner=name, phase="idle", **window.result())
        for name, host in hosts.items():
            yield dict(runner=name, phase="exit", **host.teardown)


def report(rows, project_first, stream):
    if project_first:
        print("Project + Next.js on cold, warm and edited. Other requests replay only Next.js.", file=stream)
    layout.report(rows, *RUNNERS, stream)
    for name in RUNNERS:
        active = [r for r in rows if r["runner"] == name and r["phase"] != "idle"]
        details = ""
        if project_first:
            edits = [r for r in active if r["phase"] == "edited"]
            project = median(r["project_ms"] for r in edits)
            second = median(r["next_ms"] for r in edits)
            details = f", separate edit medians: project {project:.1f} ms, Next.js {second:.1f} ms"
        total = sum(r["wall_ms"] for r in active)
        print(f"{name} active including shutdown {total:.1f} ms{details}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edits", type=int, default=6)
    parser.add_argument("--idle", type=int, default=5, help="Idle sampling time in seconds")
    parser.add_argument("--project-first", action="store_true",
                        help="Time the retained project check and the Next.js check on cold, warm and edited inputs")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    require(2 <= args.edits <= 100 and not args.edits % 2 and 0 <= args.idle <= 120,
            "Use an even number of edits from 2 to 100 and 0 to 120 idle seconds")
    with redirect_stdout(io.StringIO()):
        source = app.fixture.prepare(offline=True)
    started = time.monotonic()
    rows = []
    for row in compare(source, args.edits, args.idle, args.project_first):
        print(json.dumps(dict(row, project_first=args.project_first)), flush=True)
        rows.append(row)
    app.fixture.validate(source)
    print(f"Replay including setup and cleanup: {time.monotonic() - started:.2f} s", file=sys.stderr)
    report(rows, args.project_first, sys.stderr)


if __name__ == "__main__":
    main()
