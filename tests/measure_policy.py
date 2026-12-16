"""Measure NB-23 resolution separately from CLI startup on generated configurations."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

from measure_scheduler import distribution, invoke, trace


def fixture(work, configured):
    home = work / "state"
    project = work / "app"
    project.mkdir(parents=True)
    home.mkdir(mode=0o700)
    if configured:
        policy = {"scheduler": {"max_concurrent": 6, "max_heavy": 3, "max_per_project": 3,
                                "max_priority": "high", "cpu": {"target_utilization_percent": 85},
                                "queue": {"max_pending": 50}, "memory": {"max_usage_percent": 80}}}
        overrides = {"scheduler": {"max_concurrent": 2, "max_heavy": 1},
                     "tasks": {"test": {"max_workers": 2, "priority": "high"},
                               "integration": {"exclusive": ["project-database"]}}}
        (home / "config.json").write_text(json.dumps(policy))
        (project / "nativebuild.json").write_text(json.dumps(overrides))
    env = dict(PATH=os.environ["PATH"], HOME=str(work), NATIVEBUILD_HOME=str(home),
               NATIVEBUILD_MEASURE_SCHEDULER="1")
    return project, env


def run(binary, project, env, configured):
    result = invoke([binary, "scheduler", "config", ".", "--task", "test-threads",
                     "--workers", "2"], project, env, False)
    if result["returncode"]:
        raise RuntimeError(result["stderr"])
    preview = json.loads(result["stdout"])
    clock = trace(result["stderr"])
    task = preview["task"]
    if (preview["mode"] != "preview" or preview["project"]["max_heavy"] != 1
            or preview["scheduler"]["max_heavy"] != (3 if configured else 1)
            or task["max_workers"] != (2 if configured else 4) or task["workers"] != 2
            or task["priority"] != ("high" if configured else "normal")
            or any(clock[key] for key in ("children", "wait_ns", "execute_ns", "publish_ns"))):
        raise ValueError("Unexpected policy resolution or execution")
    return {"wall_ms": result["wall_ms"], "resolution_ms": clock["admission_ns"] / 1e6}


def compare(binary, pairs, scratch):
    cases = {"defaults": fixture(scratch / "a", False), "configured": fixture(scratch / "b", True)}
    rows = {name: [] for name in cases}
    for i in range(pairs):
        for name in (cases if i % 2 == 0 else reversed(cases)):
            rows[name].append(run(binary, *cases[name], name == "configured"))
    for _, env in cases.values():
        if any(f.name != "config.json" for f in Path(env["NATIVEBUILD_HOME"]).iterdir()):
            raise ValueError("Preview wrote scheduler state")
    summary = {k: {field: distribution(row[field] for row in group) for field in group[0]}
               for k, group in rows.items()}
    verdict = "smoke"
    if pairs >= 1000:
        good = all(s["resolution_ms"]["median"] <= 1 and s["resolution_ms"]["p95"] <= 3
                   for s in summary.values())
        verdict = "within_budget" if good else "over_budget"
    return dict(schema_version=1, sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                summary=summary, verdict=verdict, runs=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--pairs", type=int, default=1000)
    args = parser.parse_args()
    if args.pairs < 1 or args.output.exists():
        parser.error("Use a positive pair count and a new private output file")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args.binary.resolve(strict=True), args.pairs, Path(work).resolve())
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return int(report["verdict"] == "over_budget")


if __name__ == "__main__":
    raise SystemExit(main())
