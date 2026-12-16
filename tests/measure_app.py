"""Measure npm and NativeBuild on a trusted disposable Next.js app outside Git (macOS).

Both execute project code. Start with installed dependencies and no .next output.
Subsequent pairs alternate order and reuse whatever caches each tool retained.
The temporary NativeBuild state is removed, npm's project outputs remain.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import tempfile
import time

from process_usage import measure, usage

VERIFY_STAGES = ("lint", "typecheck", "test", "build")
UUID_V4 = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b",
                     re.ASCII | re.IGNORECASE)


def fingerprint(lines):
    return hashlib.sha256("\n".join(sorted(lines)).encode()).hexdigest()


def vitest(path, started, project):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("Missing fresh npm Vitest JSON report")
    report = json.loads(path.read_text())
    if not (report["success"] is True and started <= report["startTime"] <= time.time_ns() // 10**6
            and report["numFailedTestSuites"] == 0 and not report.get("snapshot", {}).get("failure")):
        raise RuntimeError("Failed or stale npm Vitest report")
    files = report["testResults"]
    counts = Counter()
    identities = []
    masked = {}
    for file in files:
        status = file["status"]
        if status not in ("passed", "skipped"):
            raise RuntimeError("Unsuccessful npm Vitest file")
        for test in file["assertionResults"]:
            if test["status"] not in ("passed", "skipped", "todo") or (
                    status == "skipped" and test["status"] == "passed"):
                raise RuntimeError("Failed or unfinished npm test")
            relative = str(Path(file["name"]).relative_to(project))
            parts = UUID_V4.split(test["fullName"])
            if len(parts) > 1:
                masked[len(identities)] = json.dumps([relative, parts, test["status"]],
                                                     ensure_ascii=False, separators=(",", ":"))
            identities.append(json.dumps([relative, test["fullName"], test["status"]],
                                         ensure_ascii=False, separators=(",", ":")))
            counts[test["status"]] += 1
    result = dict(total=report["numTotalTests"], passed=report["numPassedTests"],
                  skipped=report["numPendingTests"], todo=report["numTodoTests"],
                  failed=report["numFailedTests"], files=len(files))
    if not counts["passed"] or result != dict(total=sum(counts.values()), files=len(files), failed=0,
                                             passed=counts["passed"], skipped=counts["skipped"],
                                             todo=counts["todo"]):
        raise RuntimeError("Empty or inconsistent npm test counts")
    result.update(identity_sha256=fingerprint(identities),
                  pending_suites=report["numPendingTestSuites"],
                  skipped_files=sum(f["status"] == "skipped" for f in files))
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


def npm_verify(run, project, test_command, test_env):
    row = dict(returncode=0, wall_ms=0, samples=[], stages_ms={})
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
        row["wall_ms"] += result["wall_ms"]
    marker = project / ".next/BUILD_ID"
    if (marker.is_symlink() or not marker.is_file() or not marker.stat().st_size
            or marker.stat().st_mtime_ns // 10**6 < starts["build"]):
        raise RuntimeError("Missing or stale npm build ID")
    return row, starts["test"]


def measure_pairs(args, scratch, project, marker=None):
    nb = str(args.binary.resolve(strict=True))
    prefix = ["/usr/bin/sandbox-exec", "-f", str(args.profile.resolve(strict=True))] if args.profile else []
    state = scratch / "state"
    env = dict(PATH=os.environ["PATH"], HOME=str(scratch), TMPDIR=str(scratch) + "/",
               NATIVEBUILD_HOME=str(state), CI="1", NEXT_TELEMETRY_DISABLED="1")
    verifying = args.task in ("verify", "verify-threads")
    testing = verifying or args.task in ("test", "test-threads")
    building = verifying or args.task in ("build", "build-reuse")
    threaded = args.task.endswith("-threads")
    reuse = args.task == "build-reuse"
    report = dict(task=args.task, edit_asset=args.edit_asset, edit_route=args.edit_route,
                  workers=args.workers if testing else None, interval_ms=100,
                  node=subprocess.check_output(["node", "--version"], env=env, cwd="/", text=True).strip(),
                  runs=[], summary={})
    for package, used in (("vitest", testing), ("next", building)):
        if used:
            version = project / "node_modules" / package / "package.json"
            report[package] = json.loads(version.read_text())["version"]

    def run(argv, overrides=None):
        result = measure(prefix + argv, project, {**env, **(overrides or {})}, timeout=1200, interval=report["interval_ms"] / 1000)
        stdout, stderr = result.pop("stdout"), result.pop("stderr")
        if result["returncode"]:
            raise RuntimeError(f"{argv[1]} exited {result['returncode']}\n{(stdout + stderr)[-1000:]}")
        return result, stdout

    def inspect():
        check, stdout = run([nb, "inspect", "."])
        plan = json.loads(stdout)
        task = plan["tasks"].get(args.task)
        if not task or not task.get("approval"):
            raise RuntimeError(f"NativeBuild does not support this {args.task} task")
        if verifying and (task.get("application") is not True or task.get("database") is not False):
            raise RuntimeError("Verification comparison requires a generated non-database application workflow")
        return task["approval"], check

    approval = None
    for index in range(args.runs):
        if marker is not None:
            expected = write_edit(marker, args.edit_route, index)
        token, inspection = inspect()
        if approval is not None:
            if marker is not None and approval == token:
                raise RuntimeError("Edit did not invalidate the approval")
            if marker is None and approval != token:
                raise RuntimeError("Approval changed between pairs")
        approval = token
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
        tests, builds = {}, {}
        for runner, cmd in pair[::-1] if index % 2 else pair:
            started = time.time_ns() // 10**6
            published = runner == "nativebuild"
            standalone = project / ".next/standalone"
            if verifying and not published:
                row, started = npm_verify(run, project, cmd, npm_env)
            else:
                row, stdout = run(cmd, None if published else npm_env)
            row["reused"] = False
            if published:
                event = json.loads(stdout.splitlines()[-1])
                if event["status"] != "passed" or event["task"] != args.task:
                    raise RuntimeError("Expected a passed NativeBuild event for the requested task")
                details = event["details"]
                row["timeline_ms"] = event["elapsed_ms"]
                row["stages_ms"] = details.get("durations_ms", {})
                row["prepare_ms"] = details["prepare_ms"]
                row["modules_ms"] = details.get("modules_ms")
                row["cache_restored"] = details.get("cache_restored")
                if verifying:
                    if details["workers"] != args.workers or (details.get("pool") == "threads") != threaded:
                        raise RuntimeError("NativeBuild test worker settings differ from the requested task")
                    for stage in VERIFY_STAGES:
                        if event["checks"].get(stage) != "passed" or details["completed"].get(stage) is not True:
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
                    standalone = state / artifact
            if testing:
                tests[runner] = details["tests"] if published else vitest(output, started, project)
            if building:
                builds[runner] = build(standalone if published else project, published)
            if marker is not None:
                if args.edit_route:
                    body = standalone / ".next/server/app" / (Path(marker.name).parent.name + ".body")
                    digest = hashlib.sha256(body.read_bytes()).hexdigest()
                    field = "response_sha256"
                else:
                    digest = builds[runner]["public"].get(Path(marker.name).name)
                    field = "asset_sha256"
                if row["reused"] or digest != expected:
                    raise RuntimeError(f"{runner} did not build the current edit")
                row[field] = expected
            if building:
                result = {k: len(v) for k, v in builds[runner].items()}
                if verifying:
                    result["tests"] = tests[runner]
            else:
                result = tests[runner]
            check = inspection if published else {"wall_ms": 0, "samples": []}
            row.update(runner=runner, pair=index + 1, inspect_ms=check["wall_ms"],
                       total_ms=row["wall_ms"] + check["wall_ms"], inspect_samples=check["samples"],
                       usage=usage(row["samples"]), usage_total=usage(check["samples"] + row["samples"]),
                       result=result)
            report["runs"].append(row)
            print(f"Pair {index+1} {runner} {row['wall_ms']/1000:.3f}s, including inspection "
                  f"{row['total_ms']/1000:.3f}s", row["result"], flush=True)
        if testing:
            check_vitest_results(tests["npm"], tests["nativebuild"])
        if building and builds["npm"] != builds["nativebuild"]:
            raise RuntimeError("Next routes or public assets differ")
        if inspect()[0] != token:
            raise RuntimeError("Approval changed during the pair")

    for runner in ("npm", "nativebuild", "nativebuild-reuse"):
        rows = [r for r in report["runs"]
                if ("nativebuild-reuse" if r["reused"] else r["runner"]) == runner]
        if not rows:
            continue
        summary = {k: statistics.median(r[k] for r in rows) for k in ("wall_ms", "inspect_ms", "total_ms")}
        summary["runs"] = len(rows)
        summary["usage"] = usage([s for r in rows for s in r["samples"]])
        summary["usage_total"] = usage([s for r in rows for s in r["inspect_samples"] + r["samples"]])
        report["summary"][runner] = summary
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable", type=Path, required=True, help="Trusted scratch copy outside Git")
    parser.add_argument("--binary", type=Path, default=Path("target/release/nativebuild"))
    parser.add_argument("--task", choices=("test", "test-threads", "build", "build-reuse",
                                          "verify", "verify-threads"), required=True)
    parser.add_argument("--workers", type=int, default=4, choices=range(1, 5))
    parser.add_argument("--runs", type=int, default=1)
    edit = parser.add_mutually_exclusive_group()
    edit.add_argument("--edit-asset", action="store_true",
                      help="Change a temporary public file before every build pair")
    edit.add_argument("--edit-route", action="store_true",
                      help="Change a TypeScript import and check the exported static route response")
    parser.add_argument("--profile", type=Path, help="macOS sandbox-exec profile used for both runners")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if (args.edit_asset or args.edit_route) and (args.task not in ("build", "build-reuse") or args.runs < 2):
        parser.error("Edit comparisons require a build task and at least two runs")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args, Path(work).resolve())
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
