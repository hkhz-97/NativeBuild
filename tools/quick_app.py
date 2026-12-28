"""Verify the bundled Next.js fixture, then rebuild and serve a real edit on macOS."""
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tests"))
import prepare_quick_app as fixture
if sys.platform == "darwin":
    from benchmark_log import TYPECHECK_CLOCKS, number, validate_typecheck_timings
    from measure_app import COMPILER_TASK, VERIFY_STAGES, build, check_launchers, check_vitest_results
    from measure_app import compare as compare_build, verify_event
    from measure_in_place import VERIFY as IN_PLACE, quick_verification
    from measure_scheduler import TRACE, trace
    from process_usage import measure, usage
    from standalone_probe import clone, probe_export


ROUTE = "nb-measure-quick"
INTERVAL_MS = 100


def executable(binary):
    if sys.platform != "darwin":
        raise RuntimeError("The quick app check requires macOS process sampling and APFS clones")
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise RuntimeError("Build NativeBuild first or pass --binary with an executable path")
    return binary.resolve(strict=True)


def inspect_tasks(stdout):
    tasks = json.loads(stdout)["tasks"]
    for name in ("verify", "build"):
        task = tasks.get(name, {})
        if (task.get("application") is not True or task.get("database") is not False
                or task.get("install") is not False or task.get("in_place")
                or not all(re.fullmatch("[0-9a-f]{64}", task.get(k, "")) for k in ("approval", "source_hash"))):
            raise RuntimeError(f"Expected an isolated {name} task with installed fixture dependencies")
    if tasks["verify"]["source_hash"] != tasks["build"]["source_hash"]:
        raise RuntimeError("Build and verification describe different app sources")
    return tasks


def check_fixture_tests(tests):
    expected = dict(total=6, passed=6, skipped=0, failed=0, todo=0, files=2,
                    pending_suites=0, skipped_files=0, identity_sha256=fixture.EXPECTED_TESTS_SHA256)
    check_vitest_results(expected, tests)


def check_run(task, plan, stdout, stderr, seen):
    event = verify_event(stdout, task, plan["source_hash"], seen)
    details = event["details"]
    verify = task == "verify"
    if (details.get("application") is not True or details.get("in_place")
            or "reused_from_run_id" in details or event["artifact"] != f"builds/{event['run_id']}"
            or trace(stderr)["children"] != (5 if verify else 1)):
        raise RuntimeError(f"Expected a fresh isolated {task} run with all child processes")
    for stage in VERIFY_STAGES if verify else ("build",):
        if (event["checks"].get(stage) != "passed" or details["completed"].get(stage) is not True
                or stage not in details["durations_ms"]):
            raise RuntimeError(f"NativeBuild did not complete {stage}")
    if verify:
        if (details.get("workers") != 2 or details.get("pool", "forks") != "forks"
                or details.get("cache_restored") is not False or details.get("typecheck_cache_restored") is not False):
            raise RuntimeError("Expected cold verification with two Vitest workers")
        check_fixture_tests(details["tests"])
    return event


@contextmanager
def checkout(binary, source):
    binary = executable(binary)
    fixture.validate(source)
    source = source.resolve(strict=True)
    node = fixture.node_path()
    if (node.parent / "node").resolve() != node:
        raise RuntimeError("The pinned Node directory must provide the same node executable")
    with tempfile.TemporaryDirectory(prefix="nativebuild-quick-") as scratch:
        root = Path(scratch).resolve()
        project = root / "app"
        if root.is_relative_to(source):
            raise ValueError("Keep the temporary directory outside the prepared fixture")
        clone(source, project)
        fixture.validate_sources(project)
        yield binary, node, project, root


def npm_cli():
    npm = fixture.executable("npm")
    if npm.name != "npm-cli.js" or json.loads((npm.parents[1] / "package.json").read_bytes())["name"] != "npm":
        raise ValueError("Use the npm CLI shipped with Node")
    return npm


def focused_projects(project, root, compare, tools):
    projects = {"nativebuild": project}
    if not compare:
        return projects, None
    npm = npm_cli()
    for name in ("node", "npm"):
        projects[name] = root / name
        clone(project, projects[name])
    check_launchers(projects["npm"], tools)
    return projects, npm


def focused_env(node, root, name, phase):
    home = root / f"{name}-home"
    # Node can use TMPDIR for bytecode. Start each command group with a fresh directory.
    temp = home / phase
    temp.mkdir(parents=True)
    env = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=str(home), TMPDIR=f"{temp}/",
               CI="1", NEXT_TELEMETRY_DISABLED="1")
    if name == "nativebuild":
        env["NATIVEBUILD_HOME"] = str(root / "state")
    elif name == "npm":
        env.update(npm_config_offline="true", npm_config_update_notifier="false",
                   npm_config_globalconfig=str(home / "global.npmrc"))
    return env


def focused_summary(commands, inspection):
    wall = sum(c["wall_ms"] for c in commands)
    inspect = inspection["wall_ms"] if inspection else 0
    all_commands = [inspection, *commands] if inspection else commands
    samples = [s for c in all_commands for s in c["samples"]]
    return dict(wall_ms=wall, inspect_ms=inspect, total_ms=wall + inspect, usage=usage(samples),
                sample_count=len(samples), missed_samples=sum(c["missed_samples"] for c in all_commands),
                unsampled_commands=sum(not c["samples"] for c in all_commands))


def run(binary: Path, source: Path) -> dict:
    """Run only the prepared public fixture. Wall time includes copying, probes and cleanup."""
    started = time.monotonic()
    steps, samples, seen = [], [], set()
    with checkout(binary, source) as (binary, node, project, root):
        state = root / "state"
        env = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=str(root), TMPDIR=f"{root}/",
                   CI="1", NEXT_TELEMETRY_DISABLED="1", NATIVEBUILD_HOME=str(state))

        def invoke(label, *args, stale=False):
            settings = dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1") if args[0] == "run" else env
            result = measure([binary, *args], project, settings, interval=INTERVAL_MS / 1000,
                             timeout=60, stdin=subprocess.DEVNULL)
            stdout, stderr = result["stdout"], result["stderr"]
            if stale:
                if result["returncode"] <= 0 or stdout.strip() or "Approval does not match" not in stderr:
                    raise RuntimeError("Expected the old build approval to be rejected before starting a task")
            elif result["returncode"]:
                message = "\n".join(line for line in stderr.splitlines() if not line.startswith(TRACE))
                raise RuntimeError(f"{label} exited {result['returncode']}\n{message[-1200:]}")
            samples.extend(result["samples"])
            steps.append(dict(step=label, wall_ms=result["wall_ms"], sample_count=len(result["samples"]),
                              missed_samples=result["missed_samples"], usage=usage(result["samples"])))
            return stdout, stderr

        def execute(task, plan, version):
            flags = ["--workers", "2"] if task == "verify" else []
            stdout, stderr = invoke(task, "run", ".", task, "--approve", plan["approval"], *flags)
            event = check_run(task, plan, stdout, stderr, seen)
            out = state / event["artifact"]
            build(out, True)
            expected = hashlib.sha256(version.encode()).hexdigest()
            body = out / ".next/server/app" / f"{ROUTE}.body"
            if body.read_bytes() != version.encode() or os.path.lexists(project / ".next"):
                raise RuntimeError(f"Expected an isolated {task} export containing {version}")
            probe_export(out, ROUTE, expected, root, env["PATH"])
            steps[-1].update(stages_ms=event["details"]["durations_ms"],
                             cache_restored=event["details"]["cache_restored"])

        first = inspect_tasks(invoke("inspect", "inspect", ".")[0])
        execute("verify", first["verify"], "nb-quick-v1")
        if sys.stdout.isatty():
            print("PASS  six assertions and first HTTP response. Testing an edit.", flush=True)
        fixture.validate_sources(project)
        (project / "app" / ROUTE / "version.ts").write_text('export const version = "nb-quick-v2";\n')
        edited = inspect_tasks(invoke("inspect edit", "inspect", ".")[0])["build"]
        if any(edited[k] == first["build"][k] for k in ("source_hash", "approval")):
            raise RuntimeError("Editing the imported GET value did not change the build source and approval")
        invoke("stale approval", "run", ".", "build", "--approve", first["build"]["approval"], stale=True)
        execute("build", edited, "nb-quick-v2")

    return dict(wall_ms=(time.monotonic() - started) * 1000, measured_ms=sum(s["wall_ms"] for s in steps),
                interval_ms=INTERVAL_MS, usage=usage(samples), sample_count=len(samples),
                missed_samples=sum(s["missed_samples"] for s in steps),
                unsampled_commands=sum(not s["sample_count"] for s in steps),
                steps=steps, tests=6, http_checks=2, stale_approval_rejected=True)


def compare(binary: Path, source: Path, *, reuse_compiler=False, in_place=False) -> dict:
    """Compare a first run and a route edit on independent disposable copies."""
    if reuse_compiler and in_place:
        raise ValueError("Choose either isolated compiler reuse or in-place verification")
    started = time.monotonic()
    with checkout(binary, source) as (binary, node, project, root):
        pinned = dict(node=node, npm=npm_cli())
        with redirect_stdout(sys.stdout if sys.stdout.isatty() else io.StringIO()):
            if in_place:
                task = IN_PLACE
                trial = quick_verification(binary, project, root, pinned)
            else:
                task = COMPILER_TASK if reuse_compiler else "build"
                args = SimpleNamespace(binary=binary, disposable=project, task=task, runs=2, profile=None,
                                       edit_route=True, edit_asset=False, probe_http=True, pinned_tools=pinned)
                trial = compare_build(args, root)
    rows = trial["runs"]
    runners = ("npm", "nativebuild", "node") if in_place else ("npm", "nativebuild")
    order = [(i, name) for i, group in enumerate((runners, runners[::-1]), 1) for name in group]
    if (trial["node"] != "v" + fixture.NODE_VERSION or trial["task"] != task
            or [(r["pair"], r["runner"]) for r in rows] != order
            or any(r.get("http_verified") is not True for r in rows)):
        raise RuntimeError("Expected complete first and edited runs with fresh HTTP responses")
    for row in rows:
        if row["runner"] == "nativebuild" and row.get("reused") is not False:
            raise RuntimeError("Expected NativeBuild to compile and publish a fresh build")
        if in_place and "stages_ms" in row and number(row["stages_ms"]["typecheck"]) < 0:
            raise ValueError("Invalid typecheck duration")
    if in_place:
        validate_typecheck_timings(rows, True)
    report = dict(task=task, wall_ms=(time.monotonic() - started) * 1000, interval_ms=trial["interval_ms"],
                  measured_ms=sum(r["total_ms"] for r in rows), http_checks=len(rows), first={}, edited={})
    if in_place:
        report["tests_per_run"] = 6
    for row in rows:
        phase = "first" if row["pair"] == 1 else "edited"
        if in_place:
            check_fixture_tests(row["result"]["tests"])
            unsampled = len(row["unsampled"])
        else:
            unsampled = int(not row["samples"]) + int(row["runner"] == "nativebuild" and not row["inspect_samples"])
        samples = row["inspect_samples"] + row["samples"]
        report[phase][row["runner"]] = dict(
            wall_ms=row["wall_ms"], inspect_ms=row["inspect_ms"], total_ms=row["total_ms"],
            http_verified=True, usage=usage(samples), sample_count=len(samples),
            missed_samples=row["missed_samples"] + row["inspect_missed_samples"],
            unsampled_commands=unsampled)
        if in_place and "stages_ms" in row:
            result = report[phase][row["runner"]]
            result["typecheck_ms"] = row["stages_ms"]["typecheck"]
            if "typecheck_timings_ms" in row:
                clocks = row["typecheck_timings_ms"]
                result["typecheck_timings_ms"] = {key: clocks[key] for key in TYPECHECK_CLOCKS if key in clocks}
        if row["runner"] == "nativebuild":
            edited = phase == "edited"
            key = "workspace_cache_present" if in_place else "cache_restored"
            if row[key] is not edited:
                raise RuntimeError("Unexpected Next.js build cache state")
            report[phase]["nativebuild"][key] = edited
            if reuse_compiler:
                if row.get("swc_restored") is not edited:
                    raise RuntimeError("Expected a fresh SWC package and then a confirmed private restore on edit")
                report[phase]["nativebuild"]["swc_restored"] = edited
    return report
