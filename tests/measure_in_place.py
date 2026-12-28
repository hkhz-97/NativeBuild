"""Compare npm and explicit in-place builds or verification of a trusted disposable Next.js app on macOS.

Each runner gets a separate fresh clone. NativeBuild totals include inspection
and publication through process exit. Optional direct Node verification sums
five program launches. Input comparisons and export checks are outside the
clocks. The JSON is private and includes raw process-tree samples.
"""
import argparse
import hashlib
import json
import os
import random
from pathlib import Path
import shutil
import subprocess
import tempfile

from benchmark_log import TYPECHECK_CLOCKS, VITEST_CLOCKS, valid_order_seed, valid_rounds
from measure_app import (VERIFY_STAGES, build, check_launchers, check_vitest_results, npm_verify,
                         require_cold_typecheck, require_cold_vitest, verification_tools, vitest, write_edit)
from measure_mixed import InvalidTrial, require
from measure_pilot import digest
from measure_scheduler import PHASES, distribution, trace
from measure_speed import order
from measure_workflow import paired_summary
from standalone_probe import clone, probe_export
from process_usage import measure, usage


TASK = "build-in-place"
VERIFY = "verify-in-place"
ROUTE = "nb-measure-in-place"
RUNNERS = ("npm", "nativebuild")
INTERVAL_MS = 100


def prepare(source, project):
    require(not project.is_relative_to(source), "Keep the app separate from the temporary directory")
    modules = source / "node_modules"
    require(not os.path.lexists(source / ".next") and modules.is_dir() and not modules.is_symlink(),
            "Use a fresh disposable app with installed modules and no .next output")
    app = Path("app") if (source / "app").exists() else Path("src/app")
    require((source / app).is_dir() and (source / app).resolve() == source / app,
            "Expected a real app or src/app directory")
    clone(source, project)
    check_launchers(project, ("next",))
    route = project / app / ROUTE
    route.mkdir()
    (route / "route.ts").write_text(
        'import { version } from "./version";\n'
        'export const dynamic = "force-static";\n'
        'export function GET() { return new Response(version); }\n'
    )
    return route / "version.ts"


def invoke(command, project, env, *, timeout=1200):
    row = measure(command, project, env, timeout=timeout, interval=INTERVAL_MS / 1000)
    stdout, stderr = row.pop("stdout"), row.pop("stderr")
    if row["returncode"]:
        raise RuntimeError(f"{command[1]} exited {row['returncode']}\n{(stdout + stderr)[-1000:]}")
    return row, stdout, stderr


def inspect(binary, project, env, name=TASK, *, timeout=1200):
    row, stdout, _ = invoke([binary, "inspect", "."], project, env, timeout=timeout)
    task = json.loads(stdout)["tasks"].get(name)
    require(task and task.get("application") is True and task.get("in_place") is True
            and task.get("install") is False and task.get("approval") and task.get("source_hash"),
            "Missing explicitly approved in-place application task")
    if name == VERIFY:
        require(task.get("database") is False, "Expected non-database application verification")
    return task, row


def published(row, stdout, stderr, state, source_hash, warm, seen, workers=None):
    task = VERIFY if workers else TASK
    start, end = map(json.loads, stdout.splitlines())
    run_id = end["run_id"]
    details = end["details"]
    require(type(run_id) is int and run_id > 0 and run_id not in seen
            and start["run_id"] == run_id and start["status"] == "running" and end["status"] == "passed"
            and all(event["task"] == task and event["source_hash"] == source_hash for event in (start, end))
            and end["checks"]["build"] == "passed" and end["artifact"] == f"builds/{run_id}",
            "Expected a fresh published build of the approved source")
    require(details.get("in_place") is True and details.get("workspace_cache_present") is warm
            and not {"cache_restored", "modules_ms", "reused_from_run_id"}.intersection(details),
            "Expected in-place execution with the matching workspace cache state")
    phases = trace(stderr)
    if workers:
        require(phases["children"] == 5, "Expected five verification processes")
        require(details.get("workers") == workers and details.get("pool", "forks") == "forks",
                "Unexpected test worker settings")
        require(details.get("typecheck_cache_restored") is warm, "Unexpected typecheck cache state")
        stages = details["durations_ms"]
        require(all(end["checks"].get(k) == "passed" and details["completed"].get(k) is True
                    and k in stages for k in VERIFY_STAGES), "Expected all verification stages to complete")
        if "typecheck_timings_ns" in details:
            timings = details["typecheck_timings_ns"]
            require(isinstance(timings, dict) and timings.keys() == set(TYPECHECK_CLOCKS)
                    and all(type(ns) is int and ns >= 0 for ns in timings.values()),
                    "Invalid typecheck timings")
            row["typecheck_timings_ms"] = {key: ns / 1e6 for key, ns in timings.items()}
        if "vitest_timings_ns" in details:
            timings = details["vitest_timings_ns"]
            require(isinstance(timings, dict) and timings.keys() == set(VITEST_CLOCKS)
                    and all(type(ns) is int and ns >= 0 for ns in timings.values())
                    and type(stages["test"]) is int and stages["test"] >= 0
                    and sum(timings.values()) < (stages["test"] + 1) * 1_000_000,
                    "Invalid Vitest timings")
            row["vitest_timings_ms"] = {key: ns / 1e6 for key, ns in timings.items()}
        row.update(stages_ms=stages, tests=details["tests"], typecheck_cache_restored=warm)
    else:
        require("vitest_timings_ns" not in details, "Unexpected Vitest timings for a build")
        require(phases["children"] == 1, "Expected exactly one build process")
    row.update(workspace_cache_present=warm, children=phases["children"], reused=False,
               phases_ms={k.removesuffix("_ns"): phases[k] / 1e6 for k in PHASES})
    seen.add(run_id)
    return state / end["artifact"]


def direct_commands(project, *, verify=True):
    """Translate only script shapes approved for local builds or verification."""
    scripts = json.loads((project / "package.json").read_text())["scripts"]
    modules = project / "node_modules"

    def option(stage, plain, extended):
        value = scripts.get(stage)
        require(isinstance(value, str) and value.strip() in (plain, extended)
                and f"pre{stage}" not in scripts and f"post{stage}" not in scripts,
                f"Unsupported direct Node {stage} script or lifecycle hook")
        return value.strip() == extended

    turbo = option("build", "next build", "next build --turbopack")
    build_command = [modules / "next/dist/bin/next", "build"] + (["--turbopack"] if turbo else [])
    if not verify:
        return dict(build=build_command), False

    strict = option("lint", "eslint", "eslint --max-warnings=0")
    heap = option("typecheck", "next typegen && tsc --noEmit",
                  "next typegen && NODE_OPTIONS=--max-old-space-size=4096 tsc --noEmit")
    unit = option("test", "vitest run", "vitest run --project unit")
    return dict(
        lint=[modules / "eslint/bin/eslint.js"] + (["--max-warnings=0"] if strict else []),
        typegen=[modules / "next/dist/bin/next", "typegen"],
        typecheck=[modules / "typescript/bin/tsc", "--noEmit"],
        test=[modules / "vitest/vitest.mjs", "run"] + (["--project", "unit"] if unit else []),
        build=build_command,
    ), heap


def reference_verify(node, npm, project, env, workers, output, *, direct=False, timeout=1200, threads=False,
                     native_imports=False):
    require(not native_imports or threads, "Native imports require isolated Vitest threads")
    if direct:
        commands, heap = direct_commands(project)
        typecheck_timings = {}
    missed = 0
    unsampled = []

    def execute(stage, argv, settings):
        nonlocal missed
        row, _, _ = invoke([node, *argv], project, settings, timeout=timeout)
        missed += row.get("missed_samples", 0)
        if not row["samples"]:
            unsampled.append(stage)
        return row

    def run(argv, overrides=None):
        stage = argv[2]
        if not direct:
            return execute(stage, [npm, *argv[1:]], env), None
        if stage != "typecheck":
            # Only the test script has arguments after npm's '--' separator.
            return execute(stage, [*commands[stage], *argv[4:]], env), None
        generated = execute("typegen", commands["typegen"], env)
        for path in (project / "next-env.d.ts", project / ".next/types/routes.d.ts"):
            require(not path.is_symlink() and path.is_file() and path.stat().st_size,
                    "Missing generated Next types")
        compiler_env = dict(env, NODE_OPTIONS="--max-old-space-size=4096") if heap else env
        compiled = execute(stage, commands[stage], compiler_env)
        typecheck_timings.update(typegen=generated["wall_ms"], tsc=compiled["wall_ms"])
        generated["samples"].extend(dict(s, elapsed_ms=generated["wall_ms"] + s["elapsed_ms"])
                                    for s in compiled["samples"])
        generated["wall_ms"] += compiled["wall_ms"]
        return generated, None

    command = ["npm", "run", "test", "--", f"--maxWorkers={workers}", "--reporter=default",
               "--reporter=json", f"--outputFile.json={output}"]
    if threads:
        command.extend(["--pool=threads", "--isolate"])
    if native_imports:
        command.append("--experimental.viteModuleRunner=false")
    row, started = npm_verify(run, project, command, {})
    if threads:
        row["pool"] = "threads"
    if native_imports:
        row["native_imports"] = True
    if direct:
        row["typecheck_timings_ms"] = typecheck_timings
    row.update(tests=vitest(output, started, project), missed_samples=missed, unsampled=unsampled)
    return row


def summarize(report, runners=RUNNERS):
    grouped = {name: [r for r in report["runs"] if r["runner"] == name] for name in runners}
    summary = report["summary"] = {}
    period_name = "warm" if report["warm"] else "edited"
    for period, indices in (("first", slice(1)), (period_name, slice(1, None))):
        summary[period] = {}
        for name, rows in grouped.items():
            subset = rows[indices]
            samples = [s for row in subset for s in row["inspect_samples"] + row["samples"]]
            stats = {key: distribution(r[key] for r in subset) for key in ("total_ms", "inspect_ms", "wall_ms")}
            run_samples = [s for row in subset for s in row["samples"]]
            missed = sum(r.get("missed_samples", 0) for r in subset)
            total_missed = missed + sum(r["inspect_missed_samples"] for r in subset)
            stats["usage"] = dict(count=len(run_samples), missed_samples=missed, **usage(run_samples))
            stats["usage_total"] = dict(count=len(samples), missed_samples=total_missed, **usage(samples))
            stats["unsampled_commands"] = sum(len(r["unsampled"]) for r in subset)
            if name == "nativebuild":
                stats["phases_ms"] = {key: distribution(r["phases_ms"][key] for r in subset)
                                      for key in subset[0]["phases_ms"]}
            if "stages_ms" in subset[0]:
                stats["stages_ms"] = {key: distribution(r["stages_ms"][key] for r in subset)
                                      for key in VERIFY_STAGES}
            summary[period][name] = stats
    report["comparisons"] = comparisons(grouped["npm"][1:], grouped["nativebuild"][1:])
    if "node" in grouped:
        reference, native = grouped["node"][1:], grouped["nativebuild"][1:]
        report["node_comparisons"] = dict(comparisons(reference, native),
                                          usage_delta=usage_delta(reference, native, False),
                                          usage_total_delta=usage_delta(reference, native, True))


def comparisons(reference, native):
    pairs = list(zip(reference, native))
    return dict(
        total_delta_ms=paired_summary([b["total_ms"] - a["total_ms"] for a, b in pairs]),
        total_change_pct=paired_summary([100 * (b["total_ms"] / a["total_ms"] - 1) for a, b in pairs]),
        wall_delta_ms=paired_summary([b["wall_ms"] - a["wall_ms"] for a, b in pairs]))


def usage_delta(reference, native, total):
    """Pair per-round extrema and medians, independently of sample counts."""
    def resources(row):
        return usage(row["inspect_samples"] + row["samples"] if total else row["samples"])

    pairs = [(resources(a), resources(b)) for a, b in zip(reference, native)]
    return {key: {stat: paired_summary([b[key][stat] - a[key][stat] for a, b in pairs])
                  for stat in ("low", "median", "peak")} for key in ("cpu_pct", "rss_bytes")}


def round_schedule(runners, rounds, warm, seed):
    """Yield the input number and the execution order for each chronological round."""
    if seed is None:
        for i in range(rounds):
            yield 0 if warm else i, order(runners, i if "node" in runners else i % 2)
        return
    yield 0, runners
    # Separate streams keep runner order independent of the number of edited inputs.
    edits = list(range(1, rounds))
    random.Random(f"edits/{seed}").shuffle(edits)
    rng = random.Random(f"runners/{seed}")
    orders = [order(runners, i) for i in range(1, 7)]
    for start in range(0, len(edits), 6):
        rng.shuffle(orders)
        yield from zip(edits[start:start + 6], orders)


def runner_names(args):
    seed = getattr(args, "order_seed", None)
    if seed is not None:
        require(valid_order_seed(seed) and getattr(args, "include_node", False)
                and getattr(args, "probe_http", False) and not args.warm,
                "--order-seed requires a nonnegative integer, --include-node, --probe-http and edited inputs")
    if not getattr(args, "include_node", False):
        return RUNNERS
    require((not args.verify or args.workers in range(1, 5)) and valid_rounds(args.runs),
            "--include-node requires a first round plus complete groups of six")
    return RUNNERS + ("node",)


def compare(args, work, report):
    runners = runner_names(args)
    _run_rounds(args, work, report, runners)
    summarize(report, runners)


def quick_verification(binary, project, work, tools):
    """Two smoke rounds only. Keep the six-order benchmark and recording rules separate."""
    args = argparse.Namespace(binary=binary, disposable=project, verify=True, workers=2, warm=False,
                              npm_compile_cache=True, probe_http=True, runs=2)
    report = {}
    _run_rounds(args, work, report, RUNNERS + ("node",), pinned=tools, timeout=60)
    return report


def _run_rounds(args, work, report, runners, *, pinned=None, timeout=1200):
    if "node" in runners:
        report["include_node"] = True
    source, binary = args.disposable.resolve(strict=True), args.binary.resolve(strict=True)
    tools = [shutil.which(name) for name in ("node", "npm")]
    require(all(tools), "Expected node and npm on PATH")
    node, npm = (Path(path).resolve(strict=True) for path in tools)
    if pinned is not None:
        require(pinned == dict(node=node, npm=npm), "Expected the pinned Node and npm executables")
    if args.verify:
        require_cold_typecheck(source)
        require_cold_vitest(source)
    selected = VERIFY if args.verify else TASK
    workers = args.workers if args.verify else None
    programs = dict(node=node, npm=npm, nativebuild=binary)
    hashes = {name: digest(path) for name, path in programs.items()}
    roots, markers, envs = {}, {}, {}
    for name in runners:
        base = work / name
        base.mkdir()
        roots[name] = base / "app"
        markers[name] = prepare(source, roots[name])
        if args.verify:
            require(verification_tools(roots[name]) == dict(node=node, npm=npm), "Unexpected verification tools")
        envs[name] = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=str(base), TMPDIR=f"{base}/",
                          CI="1", NEXT_TELEMETRY_DISABLED="1", NATIVEBUILD_HOME=str(base / "state"))
    if "node" in runners:
        commands, _ = direct_commands(roots["node"], verify=args.verify)
    matched_cache = args.npm_compile_cache
    if matched_cache:
        for name in runners:
            if name != "nativebuild":
                envs[name]["NODE_COMPILE_CACHE"] = str(roots[name] / ".next/cache/nativebuild-node")
    report.update(task=selected, rounds=args.runs, warm=args.warm, workers=workers, npm_compile_cache=matched_cache,
                  probe_http=getattr(args, "probe_http", False),
                  node=subprocess.check_output([node, "--version"], text=True, env={}, timeout=5).strip(),
                  npm=json.loads((npm.parents[1] / "package.json").read_text())["version"],
                  next=json.loads((source / "node_modules/next/package.json").read_text())["version"],
                  sha256=hashes, interval_ms=INTERVAL_MS, runs=[])
    sources, ids = set(), set()
    seed = getattr(args, "order_seed", None)
    if seed is not None:
        report["order_seed"] = seed
    for i, (edit, sequence) in enumerate(round_schedule(runners, args.runs, args.warm, seed)):
        plans, caches = {}, {}
        for name in runners:
            caches[name] = (roots[name] / ".next/cache").is_dir()
            require(caches[name] == (i > 0),
                    "Expected fresh initial builds followed by persistent workspace caches")
            if not args.warm or i == 0:
                with markers[name].open("wb") as marker:
                    expected = write_edit(marker, True, edit)
            plans[name] = inspect(binary, roots[name], envs[name], selected, timeout=timeout)
        source_hash = plans["nativebuild"][0]["source_hash"]
        require(all(plan["source_hash"] == source_hash for plan, _ in plans.values())
                and (source_hash in sources) == (args.warm and i > 0),
                "Different source trees or unexpected edit")
        sources.add(source_hash)
        outputs = {}
        for name in sequence:
            project, env = roots[name], envs[name]
            task, check = plans[name]
            if name == "nativebuild":
                argv = [binary, "run", ".", selected, "--approve", task["approval"]]
                if workers:
                    argv += ["--workers", str(workers)]
                row, stdout, stderr = invoke(argv, project, dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1"),
                                              timeout=timeout)
                artifact = published(row, stdout, stderr, Path(env["NATIVEBUILD_HOME"]), source_hash, i > 0, ids, workers)
                outputs[name] = build(artifact, True)
                require(outputs[name] == build(project, False), "Publication differs from the in-place build")
            else:
                # The npm CLI and its lifecycle script use the very same Node executable as NativeBuild.
                if workers:
                    row = reference_verify(node, npm, project, env, workers, work / f"tests-{name}-{i}.json",
                                           direct=name == "node", timeout=timeout)
                elif name == "node":
                    row, _, _ = invoke([node, *commands["build"]], project, env, timeout=timeout)
                else:
                    row, _, _ = invoke([node, npm, "run", "build"], project, env, timeout=timeout)
                check = dict(wall_ms=0, samples=[])
                artifact = project / ".next/standalone"
                outputs[name] = build(project, False)
            response = artifact / ".next/server/app" / f"{ROUTE}.body"
            require(digest(response) == expected, "Export did not include the current edited response")
            if report["probe_http"]:
                probe_export(artifact, ROUTE, expected, work, env["PATH"])
                row["http_verified"] = True
            if getattr(args, "record", None):
                cache = project / ".next/cache"
                row["workspace_cache_present"] = caches[name]
                row["workers"] = workers
                row["compile_cache_requested"] = (name == "nativebuild"
                                                  or env.get("NODE_COMPILE_CACHE") == str(cache / "nativebuild-node"))
                row["isolated_cache"] = cache.is_dir() and all(
                    path.resolve() == path for path in (project / "node_modules", cache, cache / "nativebuild-node"))
            require(row["samples"], "Missing process-tree samples")
            row.setdefault("unsampled", [])
            if name == "nativebuild" and not check["samples"]:
                row["unsampled"].append("inspect")
            row.update(runner=name, pair=i + 1, source_hash=source_hash, response_sha256=expected,
                       inspect_ms=check["wall_ms"], total_ms=check["wall_ms"] + row["wall_ms"],
                       inspect_missed_samples=check.get("missed_samples", 0),
                       inspect_samples=check["samples"], result={k: len(v) for k, v in outputs[name].items()},
                       output_sha256=hashlib.sha256(json.dumps(outputs[name], sort_keys=True).encode()).hexdigest())
            if seed is not None:
                row["edit"] = edit
            if workers:
                row["result"]["tests"] = row.pop("tests")
            report["runs"].append(row)
            print(f"Pair {i + 1} {name} {row['total_ms']:.1f} ms", flush=True)
        if workers:
            tests = {r["runner"]: r["result"]["tests"] for r in report["runs"][-len(runners):]}
            for name in runners[1:]:
                check_vitest_results(tests["npm"], tests[name])
        require(all(output == outputs["npm"] for output in outputs.values()), "Different Next routes or public assets")
        for name in runners:
            require(inspect(binary, roots[name], envs[name], selected, timeout=timeout)[0] == plans[name][0],
                    "Build changed the approved inputs")
    require(all(digest(path) == hashes[name] for name, path in programs.items()), "Tool changed during comparison")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--disposable", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=25, help="First build plus an even number of edits")
    parser.add_argument("--probe-http", action="store_true",
                        help="After each build, start a private copy of the trusted standalone server on loopback")
    parser.add_argument("--verify", action="store_true", help="Run the full local verification sequence")
    parser.add_argument("--include-node", action="store_true",
                        help="Also run direct Node for builds or verification in a first round plus sets of six")
    parser.add_argument("--order-seed", type=int, metavar="N",
                        help="Shuffle edits and each set of six runner orders with --include-node --probe-http")
    parser.add_argument("--workers", type=int, default=2, choices=range(1, 5), help="Vitest workers with --verify")
    parser.add_argument("--warm", action="store_true", help="Repeat the first inputs without further edits")
    parser.add_argument("--npm-compile-cache", action="store_true",
                        help="Also enable the project-local Node compile cache for npm and direct Node")
    parser.add_argument("--record", choices=("homebrew", "standalone"),
                        help="Append a matched three-way comparison to the trusted benchmark history")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.record and not (args.include_node and args.probe_http):
        parser.error("--record requires --include-node and --probe-http")
    if args.runs < 3 or args.runs % 2 == 0:
        parser.error("Use a first build and at least two balanced edits")
    try:
        runner_names(args)
    except InvalidTrial as error:
        parser.error(str(error))
    source = args.disposable.resolve(strict=True)
    if (any(os.path.lexists(p / ".git") for p in (source, *source.parents))
            or args.output.resolve().is_relative_to(source)):
        parser.error("Use a disposable app outside Git and keep the JSON separate from the app")
    report = dict(task=VERIFY if args.verify else TASK, rounds=args.runs)
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        try:
            with tempfile.TemporaryDirectory() as work:
                compare(args, Path(work).resolve(), report)
        except Exception as error:
            report["failure"] = type(error).__name__
            raise
        finally:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    if args.record:
        from benchmark_log import record_trusted
        record_trusted(report, args.record)
    print(json.dumps({key: report[key] for key in ("summary", "comparisons", "node_comparisons")
                      if key in report}, indent=2))


if __name__ == "__main__":
    main()
