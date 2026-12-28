"""Measure trusted releases on macOS. The workflow probe executes a disposable fixture."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure as sample_process, usage

INTERVAL = 0.001
TASKS = {"check", "build", "test", "typecheck", "preview", "journey", "verify"}
SIDES = ("baseline", "candidate")


def workspace(root):
    project = root / "sqlite-web"
    shutil.copytree(ROOT / "fixtures/sqlite-web", project,
                    ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    for name in ("bin", "home", "tmp"):
        (root / name).mkdir()
    # Inspection may discover tools. A probe that actually invokes one must fail.
    for name in ("node", "npm", "tsc", "buildctl", "docker", "container"):
        tool = root / "bin" / name
        tool.write_text('#!/bin/sh\n: > "$HOME/tool-called"\nexit 1\n')
        tool.chmod(0o700)
    env = dict(PATH=str(root / "bin"), HOME=str(root / "home"), TMPDIR=str(root / "tmp"),
               NATIVEBUILD_HOME=str(root / "state"))
    return project, env


def snapshot(root):
    files = {}
    for path in [root, *root.rglob("*")]:
        info = path.lstat()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("unexpected workspace entry")
        files[path] = (info.st_mode, info.st_mtime_ns, path.read_bytes() if path.is_file() else None)
    return files


def check_output(case, text):
    if case == "help":
        if "Usage:" not in text or "inspect" not in text:
            raise ValueError("missing help")
        return
    report = json.loads(text)
    if case == "inspect":
        tasks = report["tasks"]
        if (set(tasks) != TASKS or not report["source_hash"]
                or any(not task["approval"] or task["source_hash"] != report["source_hash"]
                       for task in tasks.values())):
            raise ValueError("unexpected fixture tasks")
    elif (type(report["schema_version"]) is not int or report["schema_version"] != 1
          or not isinstance(report["fingerprint"], str) or not report["fingerprint"]):
        raise ValueError("invalid catalog")


def readings(runs):
    samples = [s for row in runs for s in row["samples"]]
    return dict(wall_ms=distribution([row["wall_ms"] for row in runs]), usage=usage(samples),
                sample_count=len(samples), missed_samples=sum(row["missed_samples"] for row in runs),
                unsampled_commands=sum(not row["samples"] for row in runs))


def summarize(runs):
    return dict(**readings(runs), first=readings(runs[:1]), later=readings(runs[1:]))


def comparison(baseline, candidate):
    first, second = summarize(baseline), summarize(candidate)
    base = first["wall_ms"]["median"]
    increase = second["wall_ms"]["median"] - base
    limit = max(1.0, 0.05 * base)
    deltas = [b["wall_ms"] - a["wall_ms"] for a, b in zip(baseline, candidate)]
    return dict(baseline=first, candidate=second, paired_delta_ms=distribution(deltas),
                median_increase_ms=increase, limit_ms=limit, passed=increase <= limit)


def probe(root, binaries, pairs):
    project, env = workspace(root)
    original = snapshot(root)

    def launch(which, case, args, cwd=project):
        row = sample_process([binaries[which], *args], cwd, env, stdin=subprocess.DEVNULL,
                             interval=INTERVAL, timeout=30)
        if row["returncode"] or row.pop("stderr") or snapshot(root) != original:
            raise ValueError("command failed or changed the workspace")
        text = row.pop("stdout")
        check_output(case, text)
        return row, text

    results = {}
    for case, args in [("help", ["--help"]), ("inspect", ["inspect", "."])]:
        rows = {side: [] for side in SIDES}
        for index in range(pairs):
            for side in (SIDES if index % 2 == 0 else SIDES[::-1]):
                row, _ = launch(side, case, args)
                rows[side].append(row)
        results[case] = comparison(**rows)

    # Every invocation starts a new process. Alternate between a project and an
    # empty directory to ensure discovery is independent of the current checkout.
    catalogs = []
    expected = None
    for index in range(pairs):
        row, output = launch("candidate", "catalog", ["capabilities", "--json"],
                             project if index % 2 == 0 else root / "home")
        if expected is not None and output != expected:
            raise ValueError("unstable catalog")
        expected = output
        catalogs.append(row)
    passed = all(result["passed"] for result in results.values())
    return dict(probe="cli", pairs=pairs, interval_ms=1000 * INTERVAL, fresh_processes=True,
                queue_ms=None, execution_ms=None, cleanup_ms=None, **results,
                catalog=dict(output_bytes=len(expected.encode()), **summarize(catalogs)), passed=passed)


def measure_coverage(binary, runs, previous=None):
    interval = 0.005
    rows = []
    first = None
    args = [sys.executable, "-B", ROOT / "tests/agent/coverage.py", "--binary", binary, "--live-tools"]
    if previous:
        args.extend(["--previous", previous])
    for _ in range(runs):
        row = sample_process(args,
                             ROOT, dict(os.environ), stdin=subprocess.DEVNULL, interval=interval, timeout=31)
        if row["returncode"] or row.pop("stderr"):
            raise ValueError("coverage check failed")
        counts = json.loads(row.pop("stdout"))
        if (counts["routes"] <= 0 or counts["pending"] + counts["local"] + counts["covered"] != counts["routes"]
                or (first is not None and counts != first)):
            raise ValueError("unstable coverage register")
        first = counts
        rows.append(row)
    return dict(probe="coverage", runs=runs, interval_ms=1000 * interval, fresh_processes=True,
                queue_ms=None, execution_ms=None, cleanup_ms=None, inventory=first,
                check=summarize(rows), passed=all(row["wall_ms"] <= 30000 for row in rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    probes = parser.add_subparsers(dest="probe", required=True)
    cli = probes.add_parser("cli")
    cli.add_argument("--baseline", required=True, type=Path)
    cli.add_argument("--pairs", type=int, default=20)
    coverage = probes.add_parser("coverage")
    coverage.add_argument("--runs", type=int, default=20)
    coverage.add_argument("--previous", required=True, type=Path)
    request = probes.add_parser("request")
    request.add_argument("--pairs", type=int, default=20)
    workflow = probes.add_parser("workflow")
    workflow.add_argument("--pairs", type=int, default=20)
    contention = probes.add_parser("contention")
    contention.add_argument("--pairs", type=int, default=20)
    bench = probes.add_parser("bench")
    bench.add_argument("--pairs", type=int, default=20)
    image = probes.add_parser("image")
    image.add_argument("--pairs", type=int, default=20)
    container = probes.add_parser("container")
    container.add_argument("--pairs", type=int, default=20)
    context = probes.add_parser("context")
    session = probes.add_parser("session")
    session.add_argument("--prepared", type=Path, required=True, help="Prepared public quick-app")
    session.add_argument("--edits", type=int, default=24)
    session.add_argument("--only", action="append", help="Mode label, watch or idle. Repeat for several")
    session.add_argument("--control", action="store_true", help="Compare the direct CLI with itself")
    for probe_parser in (cli, coverage, request, workflow, contention, bench, image, container, context, session):
        probe_parser.add_argument("--candidate", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Process sampling requires macOS")
    if args.probe in ("cli", "request", "workflow", "contention", "bench", "image", "container") and (args.pairs < 20 or args.pairs % 2):
        parser.error("Use an even number of at least 20 pairs")
    if args.probe == "session" and (args.edits < 24 or args.edits % 6):
        parser.error("Use at least 24 edits in multiples of 6 to balance both orders and outcomes")
    if args.probe == "coverage" and args.runs < 20:
        parser.error("Use at least 20 launches")
    try:
        sides = SIDES if args.probe == "cli" else ("candidate",)
        binaries = {name: getattr(args, name).resolve(strict=True) for name in sides}
        if not all(path.is_file() and os.access(path, os.X_OK) for path in binaries.values()):
            raise ValueError("invalid binary")
        if args.probe == "coverage":
            result = measure_coverage(binaries["candidate"], args.runs, args.previous.resolve(strict=True))
        else:
            with tempfile.TemporaryDirectory() as work:
                root = Path(work).resolve()
                if args.probe == "cli":
                    result = probe(root, binaries, args.pairs)
                else:
                    import measure_mcp
                    if args.probe == "session":
                        import measure_sessions
                        result = measure_sessions.session(root, binaries["candidate"], args.prepared.resolve(),
                                                          args.edits, args.only, args.control)
                    elif args.probe == "workflow":
                        result = measure_mcp.workflow(root, binaries["candidate"], args.pairs)
                    elif args.probe == "contention":
                        result = measure_mcp.contention(root, binaries["candidate"], args.pairs)
                    elif args.probe == "image":
                        result = measure_mcp.images(root, binaries["candidate"], args.pairs)
                    elif args.probe == "container":
                        result = measure_mcp.containers(binaries["candidate"], args.pairs)
                    elif args.probe == "bench":
                        result = measure_mcp.batches(root, binaries["candidate"], args.pairs)
                    elif args.probe == "request":
                        result = measure_mcp.requests(root, binaries["candidate"], args.pairs, workspace, snapshot)
                    else:
                        result = measure_mcp.context(root, binaries["candidate"], workspace)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        # Never publish local paths, command output, approvals or project IDs.
        result = dict(probe=args.probe, passed=False, error="Check binaries, fixture, discovery and workspace integrity")
    print(json.dumps(result, allow_nan=False))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
