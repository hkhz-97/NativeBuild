"""Compare two trusted NativeBuild release binaries on generated offline Node builds."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

if sys.platform == "darwin":
    from process_usage import measure, usage


TRACE = "nativebuild.scheduler.v1 "
PHASES = ("prepare_ns", "admission_ns", "wait_ns", "execute_ns", "publish_ns",
          "cleanup_ns", "other_ns")
FIELDS = (*PHASES, "total_ns", "children")
VARIANTS = ("baseline", "candidate")
INTERVAL = 0.01
BUILD = """import fs from 'node:fs';
fs.writeSync(2, 'fixture.start\\n');
let total = 0;
for (const name of fs.readdirSync('src').sort()) {
  total += (await import('./src/' + name)).default;
}
fs.mkdirSync('dist');
fs.writeFileSync('dist/index.html', '<p>' + total + '</p>');
fs.writeSync(2, 'fixture.complete\\n');
"""


def fixture(project, full):
    source = project / "src"
    source.mkdir(parents=True)
    (project / "package.json").write_text('{"scripts":{"build":"node build.mjs"}}')
    (project / "build.mjs").write_text(BUILD)
    modules, functions = (128, 1024) if full else (1, 1)
    for index in range(modules):
        first = index * functions + 1
        values = ",\n".join(f"() => {i}" for i in range(first, first + functions))
        (source / f"{index}.mjs").write_text(
            f"export default [{values}].reduce((sum, f) => sum + f(), 0);\n")
    n = modules * functions
    return f"<p>{n * (n + 1) // 2}</p>"


def trace(stderr):
    lines = [line[len(TRACE):] for line in stderr.splitlines() if line.startswith(TRACE)]
    if len(lines) != 1:
        raise ValueError("Expected one scheduler trace")
    data = json.loads(lines[0])
    if (not isinstance(data, dict) or set(data) != set(FIELDS)
            or any(type(n) is not int or n < 0 for n in data.values())):
        raise ValueError("Invalid scheduler fields")
    if sum(data[key] for key in PHASES) != data["total_ns"]:
        raise ValueError("Scheduler phases do not sum to total")
    return data


def distribution(values):
    ordered = sorted(values)
    size = len(ordered)
    return dict(count=size, low=ordered[0], median=statistics.median(ordered),
                peak=ordered[-1], p95=ordered[math.ceil(0.95 * size) - 1] if size >= 20 else None)


def invoke(argv, project, env, sample):
    if sample and sys.platform == "darwin":
        return measure(argv, project, env, interval=INTERVAL)
    started = time.monotonic_ns()
    proc = subprocess.run(argv, cwd=project, env=env, capture_output=True, timeout=180)
    elapsed = time.monotonic_ns() - started
    return dict(wall_ms=elapsed / 1e6, returncode=proc.returncode, samples=[],
                stdout=proc.stdout.decode(errors="replace"), stderr=proc.stderr.decode(errors="replace"))


def approval(stdout):
    token = json.loads(stdout)["tasks"]["build"]["approval"]
    if not isinstance(token, str) or not token:
        raise ValueError("Build unavailable")
    return token


def check_build(stdout, home, expected):
    start, end = map(json.loads, stdout.splitlines())
    run_id = end["run_id"]
    if (start["status"] != "running" or end["status"] != "passed"
            or start["run_id"] != run_id or type(run_id) is not int
            or end["task"] != "build" or end["checks"]["build"] != "passed"
            or end["artifact"] != f"builds/{run_id}"):
        raise ValueError("Invalid build events")
    output = Path(home) / "builds" / str(run_id) / "index.html"
    if output.read_text() != expected:
        raise ValueError("Wrong published output")
    # Remove each verified artifact outside the timed interval so stale results cannot pass.
    output.unlink()
    output.parent.rmdir()


def record(result, scenario, variant, pair, env, expected):
    lines = result["stderr"].splitlines()
    row = dict(scenario=scenario, variant=variant, pair=pair, wall_ms=result["wall_ms"],
               returncode=result["returncode"], starts=lines.count("fixture.start"),
               completions=lines.count("fixture.complete"), errors=[],
               remaining_snapshots=sum(1 for _ in Path(env["TMPDIR"]).glob(".nativebuild-snapshot-*")))
    errors = row["errors"]
    if row["returncode"]:
        errors.append("Nonzero exit")
    if row["remaining_snapshots"]:
        errors.append("Snapshot left after exit")
    if scenario == "full" and sys.platform == "darwin":
        row.update(samples=result["samples"], missed_samples=result["missed_samples"],
                   usage=usage(result["samples"]))
        if not result["samples"]:
            errors.append("No live resource samples")
    build = scenario in ("short", "full")
    if (row["starts"], row["completions"]) != ((1, 1) if build else (0, 0)):
        errors.append("Unexpected fixture execution count")
    traced = any(line.startswith(TRACE) for line in lines)
    if (variant == "candidate" or env.get("NATIVEBUILD_MEASURE_SCHEDULER") == "1") and (build or traced):
        try:
            row["trace"] = trace(result["stderr"])
            if row["trace"]["children"] != row["starts"]:
                errors.append("Child count disagrees with fixture")
            if row["trace"]["total_ns"] > round(row["wall_ms"] * 1e6):
                errors.append("Internal duration exceeds external wall time")
        except ValueError as exc:
            errors.append(str(exc))
    elif variant == "baseline" and traced:
        errors.append("Baseline emitted instrumentation")
    try:
        if build:
            check_build(result["stdout"], env["NATIVEBUILD_HOME"], expected)
        elif scenario == "inspect":
            approval(result["stdout"])
        elif "Usage:" not in result["stdout"]:
            errors.append("Help unavailable")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        errors.append(str(exc))
    return row


def summarize(rows):
    report = dict(wall_ms=distribution(r["wall_ms"] for r in rows),
                  errors=sum(bool(r["errors"]) for r in rows),
                  starts=sum(r["starts"] for r in rows),
                  completions=sum(r["completions"] for r in rows),
                  remaining_snapshots=rows[-1]["remaining_snapshots"])
    traces = [r["trace"] for r in rows if "trace" in r]
    if traces:
        report["trace"] = {k: distribution(t[k] for t in traces) for k in FIELDS}
        report["children"] = sum(t["children"] for t in traces)
    if "samples" in rows[0]:
        samples = [s for row in rows for s in row["samples"]]
        report.update(sample_count=len(samples), missed_samples=sum(r["missed_samples"] for r in rows),
                      usage=usage(samples))
    return report


def qualify(args, delta, failed):
    if failed or delta is None:
        return "invalid"
    if args.short < 1000 or args.starts < 20 or args.full < 20:
        return "smoke"
    return "over_budget" if delta > 1 else "within_budget"


def paired_builds(runs):
    # The first binary alternates, so pair by ID even when a trace is missing.
    for scenario in ("short", "full"):
        pairs = {}
        for row in runs:
            if row["scenario"] == scenario and not row["errors"] and "trace" in row:
                pairs.setdefault(row["pair"], {})[row["variant"]] = row
        complete = [(pair["baseline"], pair["candidate"]) for pair in pairs.values()
                    if "candidate" in pair and "baseline" in pair]
        if complete:
            yield scenario, complete


def paired_admission(runs):
    return {scenario: distribution(after["trace"]["admission_ns"] - before["trace"]["admission_ns"]
                                   for before, after in pairs)
            for scenario, pairs in paired_builds(runs)}


def paired_wall_ms(runs):
    report = {}
    for scenario, pairs in paired_builds(runs):
        wall = [after["wall_ms"] - before["wall_ms"] for before, after in pairs]
        execution = [(after["trace"]["execute_ns"] - before["trace"]["execute_ns"]) / 1e6
                     for before, after in pairs]
        report[scenario] = dict(wall=distribution(wall), execution=distribution(execution),
                                outside_execution=distribution(w - e for w, e in zip(wall, execution)))
    return report


def compare(args, scratch):
    binaries = {key: getattr(args, key).resolve(strict=True) for key in VARIANTS}
    static = getattr(args, "static", False)
    trace_baseline = getattr(args, "trace_baseline", False)
    counts = dict(help=args.starts, inspect=args.starts, short=args.short, full=args.full)
    runs, interruption = [], None
    try:
        for scenario, count in counts.items():
            variant, pair = None, None
            project = scratch / scenario
            expected = fixture(project, scenario == "full")
            commands, envs = {}, {}
            for variant, binary in binaries.items():
                state = scratch / f"{scenario}-{variant}"
                tmp = state / "temp"
                tmp.mkdir(parents=True)
                env = envs[variant] = dict(PATH=os.environ["PATH"], HOME=str(state),
                                          TMPDIR=str(tmp), NATIVEBUILD_HOME=str(state))
                if variant == "candidate" or trace_baseline:
                    env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
                if static and variant == "candidate":
                    (state / "config.json").write_text('{"scheduler":{"enabled":true}}')
                inspect = [binary, "inspect", "."]
                if scenario in ("short", "full"):
                    token = approval(subprocess.check_output(
                        inspect, cwd=project, env=env, stderr=subprocess.PIPE, timeout=30))
                    commands[variant] = [binary, "run", ".", "build", "--approve", token]
                else:
                    commands[variant] = inspect if scenario == "inspect" else [binary, "--help"]
            for pair in range(1, count + 1):
                for variant in VARIANTS if pair % 2 else reversed(VARIANTS):
                    env = envs[variant]
                    result = invoke(commands[variant], project, env, scenario == "full")
                    runs.append(record(result, scenario, variant, pair, env, expected))
                    if static and variant == "candidate" and scenario in ("short", "full"):
                        events = [json.loads(line) for line in result["stdout"].splitlines()]
                        ids = [e.get("details", {}).get("request_id") for e in events]
                        if ids != [pair, pair]:
                            runs[-1]["errors"].append("Missing or repeated scheduler request")
            if static and scenario in ("short", "full"):
                last = subprocess.check_output([binaries["candidate"], "queue", "--json"],
                                               env=envs["candidate"], timeout=10)
                if json.loads(last)["requests"]:
                    runs[-1]["errors"].append("Scheduler claims left after completion")
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        # Keep the samples already collected. Exception text can contain approval arguments.
        interruption = dict(scenario=scenario, variant=variant, pair=pair, reason=type(exc).__name__)
        if isinstance(exc, subprocess.TimeoutExpired):
            interruption["timeout_s"] = exc.timeout

    summary = {}
    for scenario in counts:
        for variant in VARIANTS:
            rows = [r for r in runs if r["scenario"] == scenario and r["variant"] == variant]
            if rows:
                summary.setdefault(scenario, {})[variant] = summarize(rows)
    delta = None
    if interruption is None:
        base, candidate = [summary["full"][v]["wall_ms"]["median"] for v in VARIANTS]
        if base:
            delta = (candidate - base) * 100 / base
    verdict = qualify(args, delta, any(row["errors"] for row in runs))
    report = dict(schema_version=1, static_scheduler=static, trace_baseline=trace_baseline,
                  counts_per_variant=counts, summary=summary, runs=runs, interruption=interruption,
                  sha256={k: hashlib.sha256(v.read_bytes()).hexdigest() for k, v in binaries.items()},
                  sample_interval_ms=INTERVAL * 1000 if sys.platform == "darwin" else None,
                  full_overhead_percent=delta, verdict=verdict)
    if trace_baseline:
        report["added_admission_ns"] = paired_admission(runs)
        report["paired_wall_ms"] = paired_wall_ms(runs)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True, help="New private JSON file")
    parser.add_argument("--short", type=int, default=1000)
    parser.add_argument("--starts", type=int, default=20, help="Starts per help and inspect scenario")
    parser.add_argument("--full", type=int, default=20)
    parser.add_argument("--static", action="store_true", help="Enable static scheduling on the candidate")
    parser.add_argument("--trace-baseline", action="store_true",
                        help="Trace both binaries and report paired admission time differences")
    args = parser.parse_args()
    if min(args.short, args.starts, args.full) < 1:
        parser.error("All counts must be positive")
    if args.output.exists():
        parser.error("Use a new output file")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args, Path(work).resolve())
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({key: value for key, value in report.items() if key != "runs"}, indent=2))
    return int(report["verdict"] in ("invalid", "over_budget"))


if __name__ == "__main__":
    sys.exit(main())
