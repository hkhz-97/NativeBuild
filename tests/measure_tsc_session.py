"""Compare fresh and retained TypeScript compilers or screen memory settings on disposable snapshots."""
import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import shutil
from statistics import median
import sys

import measure_tsc_layout as layout
from measure_preflight import check_compilation, quick_app, quick_types, require, type_graph_files
from measure_speed import order
if sys.platform == "darwin":
    from process_usage import _read
    from session_process import Session


HOST = Path(__file__).with_name("tsc_session.cjs").resolve()
INFO = "tsconfig.tsbuildinfo"
MEMORY = {
    "screen": {"default": (), "small": ("--max-semi-space-size=2",), "collect": ("--expose-gc",)},
    "limits": {"default": (), "four": ("--max-semi-space-size=4",), "eight": ("--max-semi-space-size=8",)},
}


def check(checkout, host, files, request, phase, index):
    _, node, project, root = checkout
    snapshot = root / f"snapshot-{request}"
    shutil.copytree(project, snapshot, symlinks=True)
    layout.edit(snapshot, phase, index)
    if host:
        row = host.request(dict(id=request))
        result = row.pop("reply")
        require(result["compilations"] == 1, "Expected exactly one TypeScript compilation")
    else:
        env = quick_app.focused_env(node, root, "node", str(request))
        env["NODE_COMPILE_CACHE"] = str(root / "bytecode")
        command = [node, root / "deps/node_modules/typescript/bin/tsc",
                   "--noEmit", "--incremental", "--tsBuildInfoFile", INFO]
        result = quick_app.measure(command, snapshot, env, timeout=90, interval=0.01)
        row = {key: result[key] for key in ("wall_ms", "samples", "missed_samples")}
        quick_app.fixture.node_cache_files(root / "bytecode")
    code, errors = quick_types.outcome([result], phase)
    check_compilation(snapshot, None, files)
    program = layout.inputs(snapshot)
    if code == 0:
        (snapshot / INFO).replace(project / INFO)
    shutil.rmtree(snapshot)
    row.update(runner="session" if host else "tsc", phase=phase, round=index,
               files=len(program), returncode=code, diagnostics=len(errors))
    return row, (code, errors, program)


def compare(source, edits, idle, collect, memory=None):
    flags = MEMORY[memory] if memory else {"tsc": None, "session": ("--expose-gc",) if collect else ()}
    names = tuple(flags)
    node = quick_app.fixture.node_path()
    files = type_graph_files()
    with ExitStack() as stack:
        copies = {name: stack.enter_context(quick_app.checkout(node, source)) for name in names}
        hosts = {}
        with ExitStack() as sessions:
            for name, copy in copies.items():
                layout.prepare(copy, "symlink", files)
                if flags[name] is None:
                    continue
                root = copy[3]
                env = quick_app.focused_env(node, root, "node", "host")
                env["NODE_COMPILE_CACHE"] = str(root / "bytecode")
                if name == "collect":
                    env["NATIVEBUILD_GC_ON_SUCCESS"] = "1"
                command = [node, *flags[name], HOST]
                hosts[name] = sessions.enter_context(Session(command, root, env, timeout=90))
            for request, (phase, index) in enumerate(layout.phases(edits), 1):
                sequence = names if request % 2 else names[::-1]
                if memory and phase == "edited":
                    sequence = order(names, index)
                rows = []
                for name in sequence:
                    host = hosts.get(name)
                    row, outcome = check(copies[name], host, files, request, phase, index)
                    if memory:
                        row.update(runner=name, after_bytes=_read(host.process.pid).rss)
                    if not rows:
                        expected = outcome
                    require(outcome == expected, "Different diagnostics, input paths or versions")
                    rows.append(row)
                yield from rows
            if idle:
                for name, host in hosts.items():
                    yield dict(runner=name, phase="idle", **host.idle(idle))
        for name, host in hosts.items():
            quick_app.fixture.node_cache_files(copies[name][3] / "bytecode")
            yield dict(runner=name, phase="exit", **host.teardown)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edits", type=int, default=12)
    parser.add_argument("--idle", type=int, default=10, help="Idle sampling time in seconds")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--collect", action="store_true", help="Include a garbage collection before each reply")
    mode.add_argument("--memory", choices=MEMORY, help="Compare three retained hosts in all six edit orders")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    require(1 <= args.edits <= 100 and 0 <= args.idle <= 120, "Use 1 to 100 edits and 0 to 120 idle seconds")
    require(not args.memory or args.edits % 6 == 0, "Use a multiple of six edits for --memory")
    with redirect_stdout(io.StringIO()):
        source = quick_app.fixture.prepare(offline=True)
    rows = []
    for row in compare(source, args.edits, args.idle, args.collect, args.memory):
        print(json.dumps(row if args.memory else dict(row, collect=args.collect)), flush=True)
        rows.append(row)
    quick_app.fixture.validate(source)
    if not args.memory:
        layout.report(rows, "tsc", "session", sys.stderr)
        return
    reference, *alternatives = MEMORY[args.memory]
    for name in alternatives:
        pair = [row for row in rows if row["runner"] in (reference, name)]
        layout.report(pair, reference, name, sys.stderr)
        rss = {(r["runner"], r["round"]): r["after_bytes"] for r in pair if r["phase"] == "edited"}
        changes = [rss[name, i] - rss[reference, i] for i in range(1, args.edits + 1)]
        print(f"{name} minus {reference}, post-check RSS paired median {median(changes)/2**20:+.1f} MiB",
              file=sys.stderr)


if __name__ == "__main__":
    main()
