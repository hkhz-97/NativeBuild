"""Compare a real node_modules directory and a symlink with the pinned compiler."""
import argparse
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
from statistics import median
import sys

import measure_preflight as preflight
from measure_preflight import quick_app, quick_tests, quick_types, require


LAYOUTS = ("directory", "symlink")
PROBE = Path(__file__).with_name("measure_tsc_fs.cjs").resolve()


def inputs(project):
    info = json.loads(quick_app.fixture.regular(project / "tsconfig.tsbuildinfo"))
    modules = (project / "node_modules").resolve(strict=True)
    require(len(info["fileNames"]) == len(info["fileInfos"]), "Incomplete TypeScript file list")
    result = {}
    for name, entry in zip(info["fileNames"], info["fileInfos"]):
        path = (project / name).resolve(strict=True)
        if path.is_relative_to(modules):
            path = Path("node_modules") / path.relative_to(modules)
        else:
            path = path.relative_to(project)
        require(path not in result, "Duplicate compiler input")
        result[path] = entry["version"] if isinstance(entry, dict) else entry
    return result


def profile(stderr, wall):
    totals = json.loads(stderr)
    require(set(totals) == {"program", "parse", "resolve", "read", "stat", "readdir", "realpath"},
            "Missing compiler timings")
    program = totals["program"]
    require(program["calls"] == 1 and 0 < program["ms"] <= wall, "Expected one compiler program")
    for value in totals.values():
        require(type(value["calls"]) is int and value["calls"] > 0
                and 0 <= value["ms"] <= program["ms"], "Incomplete compiler probe")
    return totals


def prepare(checkout, layout, files):
    _, node, project, root = checkout
    quick_tests.generated_files(project, files)
    commands, _ = preflight.direct_commands(project)
    env = quick_app.focused_env(node, root, "node", "setup")
    preflight.invoke([node, *commands["typegen"]], project, env, timeout=90)
    for name in ("next-env.d.ts", ".next/types/routes.d.ts"):
        require(quick_app.fixture.regular(project / name), "Missing Next.js declarations")
    if layout == "symlink":
        modules = project / "node_modules"
        destination = root / "deps" / "node_modules"
        destination.parent.mkdir()
        modules.rename(destination)
        modules.symlink_to(destination, target_is_directory=True)


def edit(project, phase, index):
    if phase in ("edited", "error", "repair"):
        value = {"error": "12345", "repair": '"fix"'}.get(phase, f'"{index:03d}"')
        quick_types.edit(project / quick_types.PROBE, value)


def run(checkout, layout, phase, index, files, diagnose):
    _, node, project, root = checkout
    edit(project, phase, index)
    env = quick_app.focused_env(node, root, "node", f"{phase}-{index}")
    cache = root / "bytecode"
    env["NODE_COMPILE_CACHE"] = str(cache)
    compiler = (project / "node_modules/typescript/bin/tsc").resolve(strict=True)
    command = [node, compiler, "--noEmit", "--incremental", "--tsBuildInfoFile", "tsconfig.tsbuildinfo"]
    if diagnose:
        command[1:1] = ["--require", PROBE]
        command.append("--extendedDiagnostics")
    result = quick_app.measure(command, project, env, timeout=90, interval=0.01)
    code, _ = quick_types.outcome([result], phase)
    preflight.check_compilation(project, None, files)
    row = dict(runner=layout, phase=phase, round=index, returncode=code,
               wall_ms=result["wall_ms"], samples=result["samples"], missed_samples=result["missed_samples"],
               cache_files=quick_app.fixture.node_cache_files(cache))
    if diagnose:
        row["profile"] = profile(result["stderr"], result["wall_ms"])
    return row, inputs(project)


def phases(edits):
    yield "cold", 1
    yield "warm", 1
    for index in range(1, edits + 1):
        yield "edited", index
    yield "error", 1
    yield "repair", 1


def trials(source, edits, files, diagnose):
    node = quick_app.fixture.node_path()
    with ExitStack() as stack:
        copies = {k: stack.enter_context(quick_app.checkout(node, source)) for k in LAYOUTS}
        for layout, copy in copies.items():
            prepare(copy, layout, files)
        for request, (phase, index) in enumerate(phases(edits), 1):
            order = LAYOUTS if request % 2 else LAYOUTS[::-1]
            pair = [run(copies[k], k, phase, index, files, diagnose) for k in order]
            require(pair[0][1] == pair[1][1], "Different compiler inputs or versions")
            for row, program in pair:
                yield dict(row, files=len(program), modules=len(files))


def report(rows, reference, candidate, stream):
    def triple(info, scale=1):
        if info["low"] is None:
            return "unavailable"
        return "/".join(f"{info[k] / scale:.1f}" for k in ("low", "median", "peak"))

    groups = {}
    times = {reference: {}, candidate: {}}
    for row in rows:
        key = row["runner"]
        groups.setdefault((row["phase"], key), []).append(row)
        if row["phase"] == "edited":
            require(row["round"] not in times[key], "Duplicate edit")
            times[key][row["round"]] = row["wall_ms"]
    a, b = times[reference], times[candidate]
    require(a and a.keys() == b.keys(), "Incomplete edit pairs")
    print("Medians in ms. CPU % and RSS MiB show sampled low/median/peak.", file=stream)
    for (phase, runner), group in groups.items():
        usage = quick_app.usage([sample for row in group for sample in row["samples"]])
        wall = median(row["wall_ms"] for row in group)
        print(f"{phase:7} {runner:10} {wall:8.1f}  {triple(usage['cpu_pct']):20} "
              f"{triple(usage['rss_bytes'], 2**20)}", file=stream)
    deltas = [b[i] - a[i] for i in a]
    wins = sum(d < 0 for d in deltas)
    print(f"{candidate} minus {reference}, {wins}/{len(deltas)} edits faster, "
          f"paired median {median(deltas):+.1f} ms", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--edits", type=int, default=6)
    parser.add_argument("--type-graph", action="store_true", help="Add 273 TypeScript modules")
    parser.add_argument("--diagnose", action="store_true", help="Measure compiler phases and filesystem calls")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    require(1 <= args.edits <= 100, "Use 1 to 100 edits")
    with redirect_stdout(io.StringIO()):
        source = quick_app.fixture.prepare(offline=True)
    files = preflight.type_graph_files() if args.type_graph else {}
    rows = []
    for row in trials(source, args.edits, files, args.diagnose):
        print(json.dumps(row), flush=True)
        rows.append(row)
    quick_app.fixture.validate(source)
    if args.diagnose:
        print("Diagnostic only. Instrumentation affects wall time.", file=sys.stderr)
    report(rows, *LAYOUTS, sys.stderr)


if __name__ == "__main__":
    main()
