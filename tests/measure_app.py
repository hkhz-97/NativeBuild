"""Measure npm and NativeBuild on a trusted disposable Next.js app outside Git (macOS).

Both execute project code. Start with installed dependencies and no .next output.
Tests and verification start with separate installations and no Vitest cache.
Subsequent pairs alternate order and reuse whatever caches each tool retained.
The temporary NativeBuild input and state are removed, npm's project outputs remain.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import tempfile
import time

from measure_pilot import digest
from measure_scheduler import PHASES, trace
from measure_speed import order
from measure_workflow import paired_summary
from standalone_probe import probe_export
from process_usage import measure, usage

COMPILER_TASK = "build-reuse-compiler"
BUILD_TASKS = ("build", "build-reuse", COMPILER_TASK)
VERIFY_STAGES = ("lint", "typecheck", "test", "build")
VERIFY_TASKS = ("verify", "verify-threads")
TEST_TASKS = ("test", "test-threads", *VERIFY_TASKS)
UUID_V4 = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
                     re.ASCII | re.IGNORECASE)


def fingerprint(lines):
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


def vitest(path, started, project, *, success=True, allow_empty=False):
    """Check npm evidence against the actual exit. Failed or empty runs are diagnostic only."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise RuntimeError("Missing or oversized npm Vitest JSON report")
    report = json.loads(path.read_text())

    def count(key):
        value = report.get(key)
        if type(value) is not int or value < 0:
            raise RuntimeError(f"Invalid npm Vitest count {key}")
        return value

    if (report["success"] is not success or not started <= count("startTime") <= time.time_ns() // 10**6
            or success and report.get("snapshot", {}).get("failure")):
        raise RuntimeError("Failed or stale npm Vitest report")
    files = report["testResults"]
    if not isinstance(files, list):
        raise RuntimeError("Missing npm Vitest file results")
    statuses = Counter(file["status"] for file in files)
    suites = count("numTotalTestSuites")
    failures = count("numFailedTestSuites")
    pending = count("numPendingTestSuites")
    passed = count("numPassedTestSuites")
    if (files and (success != (failures == 0) or success != (statuses["failed"] == 0))
            or failures < statuses["failed"] or passed < statuses["passed"]
            or suites < len(files) or (not files and suites) or passed + pending + failures != suites):
        raise RuntimeError("Inconsistent npm Vitest suite counts")
    counts = Counter()
    identities = []
    empty = []
    nonpassing = []
    masked = {}
    for file in files:
        status = file["status"]
        if status not in ("passed", "failed", "skipped"):
            raise RuntimeError("Unexpected npm Vitest file status")
        relative = Path(file["name"]).relative_to(project)
        if not relative.parts or ".." in relative.parts:
            raise RuntimeError("Expected a Vitest file inside the application")
        relative = str(relative)
        if not isinstance(file["assertionResults"], list):
            raise RuntimeError("Missing npm Vitest assertions")
        if status != "passed":
            nonpassing.append(json.dumps([relative, status], ensure_ascii=False, separators=(",", ":")))
        if not file["assertionResults"]:
            empty.append(json.dumps([relative, status], ensure_ascii=False, separators=(",", ":")))
        for test in file["assertionResults"]:
            if (test["status"] not in ("passed", "failed", "skipped", "todo")
                    or status == "skipped" and test["status"] == "passed"
                    or status != "failed" and test["status"] == "failed"):
                raise RuntimeError("Inconsistent or unfinished npm test")
            parts = UUID_V4.split(test["fullName"])
            if len(parts) > 1:
                masked[len(identities)] = json.dumps([relative, parts, test["status"]],
                                                     ensure_ascii=False, separators=(",", ":"))
            identities.append(json.dumps([relative, test["fullName"], test["status"]],
                                         ensure_ascii=False, separators=(",", ":")))
            counts[test["status"]] += 1
    result = dict(total=count("numTotalTests"), passed=count("numPassedTests"),
                  skipped=count("numPendingTests"), todo=count("numTodoTests"),
                  failed=count("numFailedTests"), files=len(files))
    if ((success and not allow_empty and not counts["passed"])
            or result["total"] != sum(counts.values())
            or any(result[k] != counts[k] for k in ("failed", "passed", "skipped", "todo"))):
        raise RuntimeError("Empty or inconsistent npm test counts")
    result.update(identity_sha256=fingerprint(identities), pending_suites=pending,
                  skipped_files=statuses["skipped"])
    if nonpassing:
        result["nonpassing_files_sha256"] = fingerprint(nonpassing)
    if empty:
        result["empty_files_sha256"] = fingerprint(empty)
    if masked:
        for index, row in masked.items():
            identities[index] = row
        result.update(uuid_v4_titles=len(masked), identity_without_uuid_v4_sha256=fingerprint(identities))
    return result


def check_vitest_results(reference, candidate):
    diagnostics = {"uuid_v4_titles", "identity_without_uuid_v4_sha256"}
    differing = {key for key in reference.keys() | candidate.keys()
                 if key not in reference or key not in candidate or reference[key] != candidate[key]}
    if differing == {"identity_sha256"} and diagnostics <= reference.keys():
        raise RuntimeError("Exact Vitest identities differ. Masking UUIDv4 tokens in "
                           f"{reference['uuid_v4_titles']} titles per run reconciled the digests.")
    differing -= diagnostics
    if differing == {"identity_sha256"}:
        raise RuntimeError("Counts match but test paths, titles or outcomes differ. "
                           "Check for generated test names before comparing speed.")
    if differing:
        raise RuntimeError(f"Different Vitest results in {', '.join(sorted(differing))}")


def build(root, published):
    server = root / ("server.js" if published else ".next/standalone/server.js")
    static = root / ".next/static"
    if not server.is_file() or not server.stat().st_size or not any(p.is_file() for p in static.rglob("*")):
        raise RuntimeError("Missing standalone server or static assets")
    base = root / ".next/server"
    routes = json.loads((base / "app-paths-manifest.json").read_text())
    if not isinstance(routes, dict) or not routes:
        raise RuntimeError("Empty Next app route manifest")
    for route in routes.values():
        path = (base / route).resolve(strict=True)
        if not path.is_relative_to(base) or not path.is_file():
            raise RuntimeError("Invalid Next route output")
    public = root / "public"
    assets = {str(p.relative_to(public)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in public.rglob("*") if p.is_file()}
    return dict(routes=routes, public=assets)


def compare(args, scratch):
    project = args.disposable.resolve(strict=True)
    if any((p / ".git").exists() or (p / ".git").is_symlink() for p in (project, *project.parents)):
        raise SystemExit("Expected a disposable project outside Git")
    if not (project / "package.json").is_file() or not (project / "node_modules").is_dir():
        raise SystemExit("Expected a trusted disposable app with installed dependencies")
    if (project / ".next").exists() or (project / ".next").is_symlink():
        raise SystemExit("Start with a fresh disposable copy without .next")
    if args.edit_asset:
        public = project / "public"
        if public.is_symlink() or not public.is_dir():
            raise SystemExit("--edit-asset requires a real public directory")
        with tempfile.NamedTemporaryFile(dir=public, prefix="nb-measure-", suffix=".txt") as marker:
            return measure_pairs(args, scratch, project, marker)
    if args.edit_route:
        app = project / "app"
        if not app.exists():
            app = project / "src/app"
        if not app.is_dir() or app.resolve() != app:
            raise SystemExit("--edit-route requires a real app or src/app directory")
        with tempfile.TemporaryDirectory(dir=app, prefix="nb-measure-") as route:
            (Path(route) / "route.ts").write_text(
                'import { version } from "./version";\n'
                'export const dynamic = "force-static";\n'
                'export function GET() { return new Response(version); }\n'
            )
            with (Path(route) / "version.ts").open("xb") as marker:
                return measure_pairs(args, scratch, project, marker)
    return measure_pairs(args, scratch, project)


def write_edit(marker, route, index):
    if route:
        expected = f"NativeBuild route {index:08d}"
        source = f"export const version = {json.dumps(expected)};\n"
    else:
        expected = source = f"NativeBuild asset {index:08d}\n"
    marker.seek(0)
    marker.write(source.encode())
    marker.truncate()
    marker.flush()
    return hashlib.sha256(expected.encode()).hexdigest()


def require_cold_typecheck(project):
    def on_error(error):
        raise error

    for _, dirs, files in os.walk(project, onerror=on_error):
        dirs[:] = [name for name in dirs if name not in (".git", "node_modules")]
        if any(name.endswith(".tsbuildinfo") for name in files):
            raise RuntimeError("Start verification without existing project .tsbuildinfo state")


def require_cold_vitest(project):
    modules = project / "node_modules"
    if modules.is_symlink() or not modules.is_dir():
        raise RuntimeError("Expected a real node_modules installation")
    for root in (project, modules):
        for cache in (".vitest-cache", ".vitest", ".vite", ".vite-temp", ".cache/vitest", ".cache/vite"):
            if os.path.lexists(root / cache):
                path = (root / cache).relative_to(project)
                raise RuntimeError(f"Start without existing Vitest or Vite state in {path}")


def check_launchers(project, names):
    # npm prepends .bin directories to PATH when it launches scripts.
    if any(os.path.lexists(p / "node_modules/.bin/node") for p in (project, *project.parents)):
        raise RuntimeError("An npm script could use a different Node executable")
    modules = project / "node_modules"
    for name, tool in (("next", "next/dist/bin/next"), ("tsc", "typescript/bin/tsc"),
                       ("eslint", "eslint/bin/eslint.js"), ("vitest", "vitest/vitest.mjs")):
        if name in names and (modules / ".bin" / name).resolve(strict=True) != modules / tool:
            raise RuntimeError(f"npm and NativeBuild could run different {name} versions")


def verification_tools(project):
    check_launchers(project, ("next", "tsc", "eslint", "vitest"))
    programs = {}
    for name in ("node", "npm"):
        path = shutil.which(name)
        if not path or Path(path).resolve().is_relative_to(project):
            raise RuntimeError(f"Expected a trusted {name} on PATH")
        programs[name] = Path(path).resolve(strict=True)
    return programs


def npm_verify(run, project, test_command, test_env):
    row = dict(returncode=0, wall_ms=0, samples=[], stages_ms={}, missed_samples=0)
    starts = {}
    for stage in VERIFY_STAGES:
        starts[stage] = time.time_ns() // 10**6
        if stage == "test":
            result, _ = run(test_command, test_env)
        else:
            result, _ = run(["npm", "run", stage])
        for sample in result["samples"]:
            row["samples"].append(dict(sample, elapsed_ms=sample["elapsed_ms"] + row["wall_ms"]))
        row["stages_ms"][stage] = result["wall_ms"]
        row["missed_samples"] += result.get("missed_samples", 0)
        row["wall_ms"] += result["wall_ms"]
    marker = project / ".next/BUILD_ID"
    if (marker.is_symlink() or not marker.is_file() or not marker.stat().st_size
            or marker.stat().st_mtime_ns // 10**6 < starts["build"]):
        raise RuntimeError("Missing or stale npm build ID")
    return row, starts["test"]


def verify_event(stdout, task, source, seen):
    start, end = map(json.loads, stdout.splitlines())
    run_id = end["run_id"]
    if (type(run_id) is not int or run_id < 1 or run_id in seen or start["run_id"] != run_id
            or start["status"] != "running" or end["status"] != "passed"
            or any(e["task"] != task or e["source_hash"] != source for e in (start, end))):
        raise RuntimeError("Expected a fresh run of the inspected source")
    seen.add(run_id)
    return end


def summarize(rows):
    summary = {k: statistics.median(r[k] for r in rows) for k in ("wall_ms", "inspect_ms", "total_ms")}
    summary["runs"] = len(rows)
    for field in ("phases_ms", "stages_ms"):
        if rows[0].get(field) and all(r[field].keys() == rows[0][field].keys() for r in rows):
            summary[field] = {k: statistics.median(r[field][k] for r in rows) for k in rows[0][field]}
    summary["usage"] = usage([s for r in rows for s in r["samples"]])
    summary["usage_total"] = usage([s for r in rows for s in r["inspect_samples"] + r["samples"]])
    missed = sum(r.get("missed_samples", 0) for r in rows)
    summary["usage"]["missed_samples"] = missed
    summary["usage_total"]["missed_samples"] = missed + sum(r["inspect_missed_samples"] for r in rows)
    return summary


def verify_periods(grouped, edited):
    periods = {"first": dict(summary={name: summarize(rows[:1]) for name, rows in grouped.items()})}
    if len(grouped["npm"]) > 1:
        repeated = {name: rows[1:] for name, rows in grouped.items()}
        changes = {}
        for name, rows in repeated.items():
            if name != "nativebuild":
                pairs = [(r["total_ms"], n["total_ms"]) for r, n in zip(rows, repeated["nativebuild"])]
                changes[name] = dict(total_delta_ms=paired_summary([b - a for a, b in pairs]),
                                     total_change_pct=paired_summary([100 * (b / a - 1) for a, b in pairs]))
        periods["edited" if edited else "warm"] = dict(
            summary={name: summarize(rows) for name, rows in repeated.items()}, comparisons=changes)
    return periods


def measure_pairs(args, scratch, project, marker=None):
    if args.task not in TEST_TASKS:
        return _measure_pairs(args, scratch, project, project, marker)
    if scratch.resolve().is_relative_to(project.resolve()):
        raise RuntimeError("Keep the temporary directory outside the disposable application")
    require_cold_vitest(project)
    if args.task in VERIFY_TASKS:
        require_cold_typecheck(project)
    # Copy once before either runner starts. npm keeps its outputs in the
    # original. Both CLIs take their own snapshots from this clean installation.
    with tempfile.TemporaryDirectory(dir=scratch) as root:
        native_project = shutil.copytree(project, Path(root) / "app", symlinks=True)
        return _measure_pairs(args, scratch, project, native_project, marker)


def _measure_pairs(args, scratch, project, native_project, marker):
    nb = str(args.binary.resolve(strict=True))
    binaries = {"nativebuild": nb}
    verifying = args.task in VERIFY_TASKS
    if getattr(args, "baseline", None):
        if args.task == "build-reuse" and marker is None:
            raise ValueError("Cache miss comparisons require edits")
        if args.task not in BUILD_TASKS and not verifying:
            raise ValueError("--baseline requires a build or verification task")
        binaries["baseline"] = str(args.baseline.resolve(strict=True))
    prefix = ["/usr/bin/sandbox-exec", "-f", str(args.profile.resolve(strict=True))] if args.profile else []
    states = {"nativebuild": scratch / "state", "baseline": scratch / "baseline-state"}
    env = dict(PATH=os.environ["PATH"], HOME=str(scratch), TMPDIR=str(scratch) + "/",
               CI="1", NEXT_TELEMETRY_DISABLED="1")
    pinned = getattr(args, "pinned_tools", None)
    pin_tools = verifying or pinned is not None
    if pin_tools:
        tools = verification_tools(project)
        if pinned is not None and tools != pinned:
            raise RuntimeError("The prepared app and measurement must use the same Node and npm")
        if native_project != project and verification_tools(native_project) != tools:
            raise RuntimeError("Different verification tools in the private copy")
        env["PATH"] = f"{tools['node'].parent}:/usr/bin:/bin"
        tools.update({name: Path(binary) for name, binary in binaries.items()})
    else:
        for root in {project, native_project}:
            check_launchers(root, ("vitest",) if args.task in TEST_TASKS else ("next",))
    ids = {name: set() for name in binaries}
    testing = args.task in TEST_TASKS
    building = verifying or args.task in BUILD_TASKS
    threaded = args.task.endswith("-threads")
    reuse = args.task == "build-reuse"
    compiler = args.task == COMPILER_TASK
    # Compare optional compiler reuse against the ordinary isolated build on the other release.
    tasks = {name: "build" if name == "baseline" and compiler else args.task for name in binaries}
    separate = compiler or (reuse and marker is not None)
    check_build = "baseline" in binaries or pin_tools or separate
    check_source = testing or separate or pinned is not None
    report = dict(task=args.task, edit_asset=args.edit_asset, edit_route=args.edit_route,
                  workers=args.workers if testing else None, interval_ms=100,
                  node=subprocess.check_output(["node", "--version"], env=env, cwd="/", text=True).strip(),
                  runs=[], summary={})
    if pin_tools:
        report["sha256"] = {name: digest(path) for name, path in tools.items()}
        report["npm"] = json.loads((tools["npm"].parents[1] / "package.json").read_text())["version"]
    for package, used in (("vitest", testing), ("next", building)):
        if used:
            version = project / "node_modules" / package / "package.json"
            report[package] = json.loads(version.read_text())["version"]

    def run(argv, overrides=None, *, root=project):
        if pin_tools and argv[0] == "npm":
            argv = [str(tools["node"]), str(tools["npm"]), *argv[1:]]
        result = measure(prefix + argv, root, {**env, **(overrides or {})}, timeout=60 if pinned else 1200,
                         interval=report["interval_ms"] / 1000)
        stdout, stderr = result.pop("stdout"), result.pop("stderr")
        if result["returncode"]:
            raise RuntimeError(f"{argv[1]} exited {result['returncode']}\n{(stdout + stderr)[-1000:]}")
        if overrides and overrides.get("NATIVEBUILD_MEASURE_SCHEDULER"):
            phases = trace(stderr)
            if verifying and phases["children"] != 5:  # ESLint, Next typegen, tsc, Vitest, Next build.
                raise RuntimeError("Expected five supervised verification processes")
            if not verifying and phases["children"] != 1:
                raise RuntimeError("Expected one build process")
            result["phases_ms"] = {k.removesuffix("_ns"): phases[k] / 1e6 for k in PHASES}
        return result, stdout

    def inspect(runner, root=native_project):
        check, stdout = run([binaries[runner], "inspect", "."], {"NATIVEBUILD_HOME": str(states[runner])}, root=root)
        plan = json.loads(stdout)
        task = plan["tasks"].get(tasks[runner])
        if not task or not task.get("approval"):
            raise RuntimeError(f"NativeBuild does not support this {tasks[runner]} task")
        if verifying and (task.get("application") is not True or task.get("database") is not False):
            raise RuntimeError("Verification comparison requires a generated non-database application workflow")
        if pinned and (task.get("database") is not False or task.get("install") is not False or task.get("in_place")):
            raise RuntimeError("Expected an isolated build with installed fixture dependencies")
        if (check_build or testing) and (task.get("application") is not True or not task.get("source_hash")):
            raise RuntimeError("Expected an application task with a source hash")
        return (task["approval"], task.get("source_hash")), check

    approvals = {}
    seen_sources = set()
    for index in range(args.runs):
        if marker is not None:
            expected = write_edit(marker, args.edit_route, index)
            if testing:
                target = native_project / Path(marker.name).relative_to(project)
                if target.resolve(strict=True) != target:
                    raise RuntimeError("The private edit marker was replaced")
                with target.open("r+b") as copy:
                    write_edit(copy, args.edit_route, index)
        inspections = {name: inspect(name) for name in binaries}
        identity = inspections["nativebuild"][0]
        token, source_hash = identity
        # A release that describes protected compiler reuse has its own approval.
        if any(pair[1] != source_hash or (not separate and pair != identity)
               for pair, _ in inspections.values()):
            raise RuntimeError("Build approvals or source hashes differ")
        if testing:
            # Approvals include the project path. Compare hashes across roots
            # and recheck each approval against its own root after execution.
            npm_identity = inspect("nativebuild", project)[0]
            if npm_identity[1] != source_hash:
                raise RuntimeError("npm and NativeBuild source hashes differ")
        if check_source:
            if marker is not None and source_hash in seen_sources:
                raise RuntimeError("Edit repeated a verification source hash")
            if marker is None and seen_sources and source_hash not in seen_sources:
                raise RuntimeError("Verification source hash changed between warm runs")
            seen_sources.add(source_hash)
        for name, ((approved, _), _) in inspections.items():
            if name in approvals:
                if marker is not None and approvals[name] == approved:
                    raise RuntimeError("Edit did not invalidate the approval")
                if marker is None and approvals[name] != approved:
                    raise RuntimeError("Approval changed between pairs")
            approvals[name] = approved
        output = scratch / f"vitest-{index}.json"
        npm = ["npm", "run", "test" if testing else "build"]
        npm_env = {}
        native = [nb, "run", ".", args.task, "--approve", token]
        if testing:
            npm += ["--", f"--maxWorkers={args.workers}", "--reporter=default",
                    "--reporter=json", f"--outputFile.json={output}"]
            native += ["--workers", str(args.workers)]
            if threaded:
                npm += ["--pool=threads", "--isolate"]
                npm_env["NODE_COMPILE_CACHE"] = str(scratch / f"node-compile-{index}")
        pair = [("npm", npm), ("nativebuild", native)]
        if "baseline" in binaries:
            prior = [binaries["baseline"], *native[1:]]
            prior[3] = tasks["baseline"]
            prior[prior.index("--approve") + 1] = approvals["baseline"]
            pair.append(("baseline", prior))
        tests, builds = {}, {}
        cache_states = set()
        sequence = order(pair, index) if len(pair) == 3 else (pair[::-1] if index % 2 else pair)
        for runner, cmd in sequence:
            started = time.time_ns() // 10**6
            published = runner in binaries
            standalone = project / ".next/standalone"
            if published:
                overrides = {"NATIVEBUILD_HOME": str(states[runner])}
                if check_build:
                    overrides["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
                row, stdout = run(cmd, overrides, root=native_project)
            elif verifying:
                row, started = npm_verify(run, project, cmd, npm_env)
            else:
                row, stdout = run(cmd, npm_env)
            row["reused"] = False
            if published:
                event = (verify_event(stdout, tasks[runner], source_hash, ids[runner])
                         if check_source else json.loads(stdout.splitlines()[-1]))
                if event["status"] != "passed" or event["task"] != tasks[runner]:
                    raise RuntimeError("Expected a passed NativeBuild event for the requested task")
                details = event["details"]
                if compiler and {"lookup_ms", "modules_digest", "artifact_digest", "reuse_key"}.intersection(details):
                    raise RuntimeError("Unexpected artifact lookup or fingerprint during isolated compilation")
                row["timeline_ms"] = event["elapsed_ms"]
                row["stages_ms"] = details.get("durations_ms", {})
                row["prepare_ms"] = details["prepare_ms"]
                row["modules_ms"] = details.get("modules_ms")
                row["cache_restored"] = details.get("cache_restored")
                for key in ("swc_restored", "swc_setup_ms", "lookup_ms", "modules_restored"):
                    if key in details:
                        row[key] = details[key]
                if check_build:
                    if event.get("source_hash") != source_hash or event["checks"].get("build") != "passed":
                        raise RuntimeError("Expected a fresh build of the inspected source")
                    if type(row["cache_restored"]) is not bool:
                        raise RuntimeError("Missing build cache status")
                    cache_states.add(row["cache_restored"])
                if testing and (details.get("workers") != args.workers
                                or details.get("pool", "forks") != ("threads" if threaded else "forks")):
                    raise RuntimeError("NativeBuild test worker settings differ from the requested task")
                if verifying:
                    row["typecheck_cache_restored"] = details.get("typecheck_cache_restored")
                    if any(row[key] is not (index > 0) for key in ("cache_restored", "typecheck_cache_restored")):
                        raise RuntimeError("Unexpected verification cache state")
                    for stage in VERIFY_STAGES:
                        if (event["checks"].get(stage) != "passed" or details["completed"].get(stage) is not True
                                or stage not in row["stages_ms"]):
                            raise RuntimeError(f"NativeBuild did not complete {stage}")
                if building:
                    origin = event["details"].get("reused_from_run_id")
                    row["reused"] = origin is not None
                    if row["reused"] != (event["checks"]["build"] == "cached"):
                        raise RuntimeError("Inconsistent build reuse event")
                    if row["reused"] and (not reuse or not 0 < origin < event["run_id"]):
                        raise RuntimeError("Unexpected build reuse")
                    artifact = f"builds/{int(origin or event['run_id'])}"
                    if event["artifact"] != artifact:
                        raise RuntimeError("Unexpected build artifact")
                    standalone = states[runner] / artifact
            if testing:
                tests[runner] = details["tests"] if published else vitest(output, started, project)
            if building:
                builds[runner] = build(standalone if published else project, published)
            if marker is not None:
                if args.edit_route:
                    body = standalone / ".next/server/app" / (Path(marker.name).parent.name + ".body")
                    edited_digest = digest(body)
                    field = "response_sha256"
                else:
                    edited_digest = builds[runner]["public"].get(Path(marker.name).name)
                    field = "asset_sha256"
                if row["reused"] or edited_digest != expected:
                    raise RuntimeError(f"{runner} did not build the current edit")
                row[field] = expected
                if getattr(args, "probe_http", False):
                    probe_export(standalone, Path(marker.name).parent.name, expected, scratch, env["PATH"], prefix)
                    row["http_verified"] = True
            if building:
                result = {k: len(v) for k, v in builds[runner].items()}
                if verifying:
                    result["tests"] = tests[runner]
            else:
                result = tests[runner]
            check = inspections[runner][1] if published else {"wall_ms": 0, "samples": []}
            if check_source:
                row["source_hash"] = source_hash
            if verifying or separate:
                row["output_sha256"] = hashlib.sha256(json.dumps(builds[runner], sort_keys=True).encode()).hexdigest()
            row.update(runner=runner, pair=index + 1, inspect_ms=check["wall_ms"],
                       inspect_missed_samples=check.get("missed_samples", 0),
                       total_ms=row["wall_ms"] + check["wall_ms"], inspect_samples=check["samples"],
                       usage=usage(row["samples"]), usage_total=usage(check["samples"] + row["samples"]),
                       result=result)
            report["runs"].append(row)
            print(f"Pair {index+1} {runner} {row['wall_ms']/1000:.3f}s, including inspection "
                  f"{row['total_ms']/1000:.3f}s", row["result"], flush=True)
        if testing:
            for name in binaries:
                check_vitest_results(tests["npm"], tests[name])
        if len(cache_states) > 1:
            raise RuntimeError("NativeBuild cache states differ")
        if building and any(v != builds["npm"] for v in builds.values()):
            raise RuntimeError("Next routes or public assets differ")
        if (any(inspect(name)[0] != inspections[name][0] for name in binaries)
                or testing and inspect("nativebuild", project)[0] != npm_identity):
            raise RuntimeError("Approval changed during the pair")
        if testing:
            require_cold_vitest(native_project)

    grouped = {}
    for runner in ("npm", *binaries, "nativebuild-reuse"):
        rows = [r for r in report["runs"]
                if ("nativebuild-reuse" if r["reused"] else r["runner"]) == runner]
        if not rows:
            continue
        grouped[runner] = rows
        report["summary"][runner] = summarize(rows)
    if pin_tools and (any(digest(path) != report["sha256"][name] for name, path in tools.items())
                      or any(tools[name] != path for name, path in verification_tools(project).items())):
        raise RuntimeError("A verification tool changed during measurement")
    if verifying:
        report["periods"] = verify_periods(grouped, marker is not None)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable", type=Path, required=True, help="Trusted scratch copy outside Git")
    parser.add_argument("--binary", type=Path, default=Path("target/release/nativebuild"))
    parser.add_argument("--baseline", type=Path, help="Compare a prior release on build, verify or verify-threads")
    parser.add_argument("--record", choices=("homebrew", "standalone"),
                        help="Record a matched edited build in docs/benchmarks.md using this Node build label")
    parser.add_argument("--task", choices=("test", "test-threads", *BUILD_TASKS,
                                          "verify", "verify-threads"), required=True)
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 5))
    parser.add_argument("--runs", type=int, default=1)
    edit = parser.add_mutually_exclusive_group()
    edit.add_argument("--edit-asset", action="store_true",
                      help="Change a temporary public file before every build pair")
    edit.add_argument("--edit-route", action="store_true",
                      help="Change a TypeScript import and check the exported static route response")
    parser.add_argument("--probe-http", action="store_true",
                        help="After each --edit-route build, start the trusted standalone server on loopback")
    parser.add_argument("--profile", type=Path, help="macOS sandbox-exec profile used for both runners")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.probe_http and not args.edit_route:
        parser.error("--probe-http requires --edit-route")
    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.baseline and args.task == "build-reuse" and not (args.edit_route or args.edit_asset):
        parser.error("Cache miss comparisons require edits")
    if args.baseline and args.task not in (*BUILD_TASKS, *VERIFY_TASKS):
        parser.error("--baseline requires a build or verification task")
    if (args.edit_asset or args.edit_route) and (
            args.task not in (*BUILD_TASKS, *VERIFY_TASKS) or args.runs < 2):
        parser.error("Edit comparisons require a build or verification task and at least two runs")
    if args.task in TEST_TASKS and (os.path.lexists(args.output)
                                    or args.output.resolve().is_relative_to(args.disposable.resolve())):
        parser.error("Tests and verification require a new private JSON output file outside the disposable app")
    compare_protected = args.baseline and args.task in ("build-reuse", COMPILER_TASK)
    if args.record:
        from benchmark_log import record_application, valid_rounds
        if not (args.task in BUILD_TASKS and args.baseline and args.edit_route
                and valid_rounds(args.runs)):
            parser.error("--record requires --baseline, a build task, --edit-route and 7, 13, 19, ... runs")
        if compare_protected and not args.probe_http:
            parser.error("Recording compiler or artifact reuse comparisons requires --probe-http")
    if args.record or compare_protected:
        programs = dict(nativebuild=args.binary, baseline=args.baseline)
        hashes = {name: digest(path) for name, path in programs.items()}
        if hashes["baseline"] == hashes["nativebuild"]:
            parser.error("--record requires distinct release binaries")
        if args.output.exists() or args.output.is_symlink():
            parser.error("--record requires a new private JSON output file")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args, Path(work).resolve())
    if args.record or compare_protected:
        if any(digest(path) != hashes[name] for name, path in programs.items()):
            raise RuntimeError("Release binary changed during measurement")
        report.update(rounds=args.runs, sha256=hashes, sandboxed=bool(args.profile))
    if args.record or compare_protected or args.task in TEST_TASKS:
        with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            json.dump(report, stream, indent=2)
            stream.write("\n")
        if args.record:
            record_application(report, args.record)
    else:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report.get("periods", report["summary"]), indent=2))


if __name__ == "__main__":
    main()
