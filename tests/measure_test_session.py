"""Compare approved NativeBuild test commands and a test session on disposable quick apps."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import permutations
import json
import os
from pathlib import Path
import re
import statistics
import sys
import time

import measure_vitest_session as fixture
from measure_vitest_session import INTERVAL, ROOT, app, require, tests

if sys.platform == "darwin":
    from measure_scheduler import distribution
    from measure_workflow import paired_summary
    from process_usage import usage
    from session_process import Session
else:
    Session = object

RUNNERS = ("nativebuild", "session")
COMPARISON = ("node", "npm", "session")
EXTRA_INPUTS = 1536
OVERFLOW_INPUTS = EXTRA_INPUTS + 256
INPUT_DEPTHS = (1, 2, 4, 8)


class TestCommandSession(Session):
    """Time one review and its matching run in the same sampling window."""

    source_hash = None
    trace = False

    def request(self, expected, seen):
        self.last_id = len(seen) + 1
        self.reviewed = False
        self.events = []
        if self.trace:
            self.started = time.monotonic()
        row = self._measure(data=b"inspect\n")
        stdout = row.pop("reply")
        command = dict(stdout=stdout, returncode=expected["failed"])
        counts = tests.checked_event(command, tests.THREADS_TASK, self.source_hash, seen,
                                     timing_row=row if self.trace else None)
        if self.trace:
            row["review_ms"] = self.review_ms
        tests.check_vitest_results(expected, counts)
        details = json.loads(self.events[-1])["details"]
        require(details.get("test_session") is True
                and details.get("session_reused") is (self.last_id > 1),
                "Expected a new session host on the first request and reuse thereafter")
        return row

    def _read(self, expected):
        chunk = os.read(self.process.stdout.fileno(), 65536)
        if not chunk:
            require(expected is None and not self.pending, "Incomplete session response")
            return False
        require(expected is not None, "Unexpected output between session requests")
        *lines, self.pending = (self.pending + chunk).split(b"\n")
        require(len(self.pending) <= 1024 * 1024, "Oversized session response")
        if not lines:
            return None
        if not self.reviewed:
            require(len(lines) == 1 and not self.pending, "Unexpected output before approval")
            review = json.loads(lines[0])
            require(isinstance(review, dict) and review.get("event") == "review"
                    and review.get("task") == tests.THREADS_TASK
                    and all(isinstance(review.get(k), str) and re.fullmatch("[0-9a-f]{64}", review[k])
                            for k in ("approval", "source_hash"))
                    and review["source_hash"] != self.source_hash, "Expected a new test session review")
            if self.trace:
                self.review_ms = (time.monotonic() - self.started) * 1000
            self.source_hash = review["source_hash"]
            self.reviewed = True
            response = f"run {review['approval']}\n".encode()
            require(self.process.stdin.write(response) == len(response), "Incomplete session approval")
            return None

        self.events.extend(lines)
        if len(self.events) < 2:
            return None
        require(len(self.events) == 2 and not self.pending, "Unexpected extra session event")
        return b"\n".join(self.events)


def reference(name, node, npm, project, env, phase, expected):
    """Launch a fresh CLI with the same JSON and first-failure reporters as the session."""
    env["NODE_COMPILE_CACHE"] = str(project / tests.NODE_CACHE)
    report = Path(env["TMPDIR"]) / ".nativebuild/app-all.json"
    report.parent.mkdir(mode=0o700)
    reporter = report.parent / "first_failure.mjs"
    with reporter.open("xb") as file:
        file.write((ROOT / "src/node/first_failure.mjs").read_bytes())
    args = tests.direct_commands(project)[0]["test"] if name == "node" else [npm, "run", "test", "--"]
    argv = [node, *args, "--maxWorkers=2", "--pool=threads", "--isolate", "--reporter=json",
            f"--outputFile.json={report}", f"--reporter={reporter}"]
    started = time.time_ns() // 10**6
    command = app.measure(argv, project, env, timeout=60, interval=INTERVAL)
    require(command["returncode"] == expected["failed"], f"Unexpected {name} exit in {phase}")
    results = tests.vitest(report, started, project, success=command["returncode"] == 0)
    tests.check_vitest_results(expected, results)
    if phase != "dependency-failed":
        tests.check_preview(command, expected["failed"])
    app.fixture.node_cache_files(project / tests.NODE_CACHE)
    return {k: command[k] for k in ("wall_ms", "samples", "missed_samples")}


def run(binary, edits, idle, reverse=False, compare=False):
    started = time.monotonic()
    runners = COMPARISON if compare else RUNNERS
    orders = tuple(permutations(runners))
    require(edits % len(orders) == 0, "Use a whole number of runner order blocks")
    if reverse:
        orders = orders[::-1]
    source = app.fixture.prepare(offline=True)
    rows, plan = [], {}
    seen = {name: set() for name in runners if name in RUNNERS}
    with app.checkout(binary, source) as (binary, node, cli, root):
        if compare:
            projects, npm = app.focused_projects(cli, root, True, ("vitest",))
            projects["session"] = projects.pop("nativebuild")
        else:
            projects = {"nativebuild": cli, "session": root / "run"}
            app.clone(cli, projects["session"])
        env = app.focused_env(node, root / "warm", "nativebuild", "host")
        argv = [binary, "test-session", ".", "--workers", "2", "--idle-seconds", "60"]
        previous = fixture.template()
        with TestCommandSession(argv, projects["session"], env, interval=INTERVAL) as session:
            for index, (phase, files, expected) in enumerate(fixture.cases(edits)):
                row = dict(phase=phase, tests=expected, runners={})
                for name in orders[index % len(orders)]:
                    project = projects[name]
                    fixture.install(project, previous, files)
                    if name == "session":
                        result = session.request(expected, seen[name])
                    elif compare:
                        env = app.focused_env(node, root, name, phase)
                        result = reference(name, node, npm, project, env, phase, expected)
                    else:
                        env = app.focused_env(node, root / "cold", name, phase)
                        result, stale = fixture.native(binary, project, env, phase, expected, seen[name], plan)
                        if stale is not None:
                            row["stale_refusal"] = stale
                    fixture.verify(project, files)
                    row["runners"][name] = result
                if not compare:
                    require(session.source_hash == plan["source_hash"], "Runners reviewed different sources")
                rows.append(row)
                previous = files
            if idle:
                rows[-1]["idle"] = session.idle(idle)
        require(len(rows) == edits + 5 and all(len(ids) == len(rows) for ids in seen.values()),
                "Incomplete CLI comparison")
    app.fixture.validate(source)
    return dict(rows=rows, teardown=session.teardown, elapsed_ms=(time.monotonic() - started) * 1000)


def warm_cases(edits, idle, *, prices=False, wide_inputs=False, nested_inputs=False, overflow_inputs=False,
               long_inputs=False, input_depth=None, suite_files=12, failure_order=False):
    if input_depth is not None:
        require(type(input_depth) is int and input_depth in INPUT_DEPTHS and nested_inputs and not long_inputs,
                "--input-depth must be 1, 2, 4 or 8 with --nested-inputs and without --long-inputs")
    require(wide_inputs or not (nested_inputs or overflow_inputs or long_inputs),
            "--nested-inputs, --overflow-inputs and --long-inputs require --wide-inputs")
    require(not wide_inputs or prices, "--wide-inputs requires --rerun --prices")
    cases = list(fixture.cases(edits, prices=prices, suite_files=suite_files))
    if wide_inputs:
        extras = {}
        suffix = "x" * 80 if long_inputs else ""
        root = Path("src")
        if input_depth is not None:
            # Keep the extra path width at 16 bytes, including separators.
            root /= ("d" * (16 // input_depth - 1) + "/") * input_depth
        for i in range(OVERFLOW_INPUTS if overflow_inputs else EXTRA_INPUTS):
            folder = root / f"area-{i // 64 + 1:02}/items" if nested_inputs else root
            extras[folder / f"extra-{i:04}{suffix}.mjs"] = b"export default 0;\n"
        for _, files, _ in cases:
            files.update(extras)
    if failure_order:
        cases = list(fixture.order_cases(cases))
    if idle:
        # Return to the fixed inputs after sampling. Keep this recovery out of the edit median.
        _, files, expected = next(case for case in cases if case[0] == "fixed")
        cases.append(("resume", files, expected))
    return cases


def changed_paths(previous, files):
    require(previous.keys() == files.keys(), "Warm reference requires a fixed set of files")
    paths = sorted(str(path) for path in files if previous[path] != files[path])
    require(paths, "Expected a new edit")
    return paths


def rerun_host(node, project, env, *, preview=False):
    (project / ".nativebuild").mkdir()
    for path, target in [(Path(__file__).with_name("vitest_rerun.mjs"), fixture.RUNTIME),
                         (ROOT / "src/node/first_failure.mjs", Path("node_modules/.nativebuild-preview.mjs"))]:
        with (project / target).open("xb") as file:
            file.write(fixture.regular(path))
    env["NODE_COMPILE_CACHE"] = str(project / tests.NODE_CACHE)
    return Session([node, project / fixture.RUNTIME], project, env, interval=INTERVAL, preview=preview)


ORDER_FAILURES = {"direct": "failed", "direct-again": "failed",
                  "shared": "dependency-failed", "shared-again": "dependency-failed"}


def check_failure_preview(result, phase):
    expected = phase if phase in ("failed", "dependency-failed") else ORDER_FAILURES.get(phase.rpartition("-")[0])
    require(result.pop("preview_kind", None) == expected, "Unexpected or missing Vitest failure preview")
    if expected:
        require(0 <= result.get("preview_ms", -1) <= result["wall_ms"], "Invalid Vitest preview time")
    else:
        require("preview_ms" not in result, "Unexpected Vitest preview time")


def run_warm(binary, edits, idle, reverse=False, previous_binary=None, timings=False, *,
             prices=False, wide_inputs=False, nested_inputs=False, overflow_inputs=False, long_inputs=False,
             input_depth=None, suite_files=12, failure_order=False):
    """Match complete warm reruns, including an optional previous NativeBuild release."""
    timings = timings or failure_order
    started = time.monotonic()
    runners = ("vitest", "session") if previous_binary is None else ("vitest", "previous", "session")
    orders = tuple(permutations(runners))
    require(edits % len(orders) == 0, "Use a whole number of runner order blocks")
    cases = warm_cases(edits, idle, prices=prices, wide_inputs=wide_inputs,
                       nested_inputs=nested_inputs, overflow_inputs=overflow_inputs, long_inputs=long_inputs,
                       input_depth=input_depth, suite_files=suite_files, failure_order=failure_order)
    if reverse:
        orders = orders[::-1]
    source = app.fixture.prepare(offline=True)
    rows, resting, hosts = [], {}, {}
    seen = {name: set() for name in runners if name != "vitest"}
    with app.checkout(binary, source) as (binary, node, cli, root):
        projects = {"session": cli}
        for name in runners[:-1]:
            # Equal-length roots keep the old absolute-path message size comparable.
            folder = {"previous": "old", "vitest": "ref"}[name] if wide_inputs else name
            projects[name] = root / folder
            app.clone(cli, projects[name])
        previous = fixture.template()
        with ExitStack() as stack:
            for name in runners:
                role = "node" if name == "vitest" else "nativebuild"
                env = app.focused_env(node, root / ("env-" + name), role, "host")
                if name == "vitest":
                    peer = rerun_host(node, projects[name], env, preview=timings)
                else:
                    exe = binary if name == "session" else app.executable(previous_binary)
                    args = [exe, "test-session", ".", "--workers", "2", "--idle-seconds", "60"]
                    if timings:
                        env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
                    peer = TestCommandSession(args, projects[name], env, interval=INTERVAL, preview=timings)
                    peer.trace = timings
                hosts[name] = stack.enter_context(peer)
            for i, (phase, files, expected) in enumerate(cases):
                if phase == "resume":
                    # Sample the same quiet window for all processes. Run requests serially.
                    with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                        windows = {name: pool.submit(host.idle, idle) for name, host in hosts.items()}
                        resting = {name: future.result() for name, future in windows.items()}
                changed = changed_paths(previous, files) if i else []
                row = dict(phase=phase, tests=expected, runners={})
                for name in orders[i % len(orders)]:
                    project = projects[name]
                    fixture.install(project, previous, files)
                    if name == "vitest":
                        result = fixture.request(hosts[name], project, i + 1, expected, changed=changed)
                    else:
                        result = hosts[name].request(expected, seen[name])
                    if timings:
                        check_failure_preview(result, phase)
                    fixture.verify(project, files)
                    row["runners"][name] = result
                require(len({hosts[name].source_hash for name in seen}) == 1, "Different reviewed sources")
                rows.append(row)
                previous = files
        for project in projects.values():
            app.fixture.node_cache_files(project / tests.NODE_CACHE)
        expected_rows = 5 + edits * (7 if failure_order else 1) + bool(idle)
        require(len(rows) == expected_rows and all(len(ids) == len(rows) for ids in seen.values()),
                "Incomplete warm comparison")
    app.fixture.validate(source)
    result = dict(rows=rows, resting=resting, shutdown={name: host.teardown for name, host in hosts.items()},
                  comparison="full-suite-warm-reruns", elapsed_ms=(time.monotonic() - started) * 1000)
    if failure_order:
        result["failure_order"] = True
    if suite_files != 12:
        result["suite_files"] = suite_files
    if prices:
        result["price_modules"] = True
    if wide_inputs:
        result["extra_inputs"] = OVERFLOW_INPUTS if overflow_inputs else EXTRA_INPUTS
    if nested_inputs:
        result["nested_inputs"] = True
    if input_depth is not None:
        result["input_depth"] = input_depth
    if long_inputs:
        result["long_inputs"] = True
    return result


def timing_parts(row):
    times = row["test_timings_ms"]
    remaining = row["wall_ms"] - row["review_ms"] - sum(times.values())
    require(remaining >= 0, "Overlapping session timing windows")
    return dict(times, review=row["review_ms"], other=remaining,
                outside_host=row["wall_ms"] - times["vitest"])


def timing_medians(windows):
    values = [timing_parts(row) for row in windows]
    return {key: statistics.median(row[key] for row in values) for key in values[0]}


def summarize(result):
    rows = result["rows"]
    repeats = [r["runners"] for r in rows if r["phase"].startswith("repeat")]
    if "shutdown" in result:
        runners = tuple(result["shutdown"])
        require(set(runners) in ({"vitest", "session"}, {"vitest", "session", "previous"}),
                "Incomplete warm runner set")
    else:
        runners = COMPARISON if "node" in rows[0]["runners"] else RUNNERS
    totals, edits = {}, {}
    for name in runners:
        totals[name] = sum(r["runners"][name]["wall_ms"] for r in rows)
        windows = [pair[name] for pair in repeats]
        samples = [s for window in windows for s in window["samples"]]
        edits[name] = dict(wall_ms=distribution([r["wall_ms"] for r in windows]), usage=usage(samples),
                           samples=len(samples), missed=sum(r["missed_samples"] for r in windows),
                           unsampled=sum(not r["samples"] for r in windows))
        if any("review_ms" in r for r in windows):
            edits[name]["median_timings_ms"] = timing_medians(windows)
    # One-shot requests already include exit. The session shuts down once after all replies.
    if "shutdown" in result:
        for name, shutdown in result["shutdown"].items():
            totals[name] += shutdown["wall_ms"]
        idle = {name: fixture.idle_summary(window) for name, window in result["resting"].items()}
    else:
        totals["session"] += result["teardown"]["wall_ms"]
        idle = {r["phase"]: fixture.idle_summary(r["idle"]) for r in rows if "idle" in r}
    summary = dict(idle=idle, suite_requests=len(runners) * len(rows),
                   outcomes=len(runners) * sum(r["tests"]["total"] for r in rows),
                   mismatches=0, stale_refusals=sum("stale_refusal" in r for r in rows),
                   active_ms=totals, passing_edits=edits)
    feedback = {}
    for row in rows:
        values = row["runners"]
        if any("preview_ms" in value for value in values.values()):
            feedback[row["phase"]] = {
                name: dict(preview_ms=values[name]["preview_ms"], wall_ms=values[name]["wall_ms"])
                for name in runners
            }
    if feedback:
        summary["failure_feedback"] = feedback
    if "suite_files" in result:
        summary["suite_files"] = result["suite_files"]
    if result.get("price_modules"):
        summary["price_modules"] = True
    if result.get("extra_inputs"):
        summary["extra_inputs"] = result["extra_inputs"]
    if result.get("nested_inputs"):
        summary["nested_inputs"] = True
    if result.get("input_depth") is not None:
        summary["input_depth"] = result["input_depth"]
    if result.get("long_inputs"):
        summary["long_inputs"] = True
    comparisons = {}
    for reference_name in runners:
        if reference_name == "session":
            continue
        pairs = [(r[reference_name]["wall_ms"], r["session"]["wall_ms"]) for r in repeats]
        comparisons[reference_name] = dict(session_faster=sum(b < a for a, b in pairs),
                                           paired_ms=paired_summary([b - a for a, b in pairs]),
                                           paired_percent=statistics.median(100 * (b / a - 1) for a, b in pairs))
        if result.get("failure_order"):
            groups = {}
            for group in ORDER_FAILURES:
                trials = [values for phase, values in feedback.items() if phase.rpartition("-")[0] == group]
                require(len(trials) == len(repeats), "Incomplete failure order comparison")
                groups[group] = {
                    key: paired_summary([r["session"][key] - r[reference_name][key] for r in trials])
                    for key in ("preview_ms", "wall_ms")
                }
            comparisons[reference_name]["failure_order"] = groups
    if "previous" in edits and all("median_timings_ms" in edits[name] for name in ("previous", "session")):
        stages = [(timing_parts(r["previous"]), timing_parts(r["session"])) for r in repeats]
        comparisons["previous"]["paired_timings_ms"] = {
            key: paired_summary([current[key] - previous[key] for previous, current in stages])
            for key in ("outside_host", "vitest", "review", "other")
        }
    if runners == RUNNERS:
        summary.update(comparisons["nativebuild"])
    else:
        summary["comparisons"] = comparisons
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--edits", type=int, choices=(2, 6, 12, 18, 24), default=24)
    parser.add_argument("--idle", type=int, default=10, help="seconds to sample at rest after the edits")
    routes = parser.add_mutually_exclusive_group()
    routes.add_argument("--rerun", action="store_true", help="compare full-suite warm Vitest reruns")
    parser.add_argument("--failure-order", action="store_true",
                        help="time direct and shared-import failures after each passing edit with --rerun")
    parser.add_argument("--suite-files", type=int, choices=fixture.SUITE_FILES,
                        help="test file count for --rerun (default 12). Larger suites exclude --prices")
    parser.add_argument("--prices", action="store_true", help="add 282 generated imports with --rerun")
    parser.add_argument("--wide-inputs", action="store_true",
                        help=f"add {EXTRA_INPUTS} unimported source files with --rerun --prices")
    parser.add_argument("--nested-inputs", action="store_true",
                        help="spread --wide-inputs across source directories of 64 files each")
    parser.add_argument("--overflow-inputs", action="store_true",
                        help=f"increase --wide-inputs to {OVERFLOW_INPUTS} files to exceed 2048 total inputs")
    paths = parser.add_mutually_exclusive_group()
    paths.add_argument("--input-depth", type=int, choices=INPUT_DEPTHS,
                       help="add this many shared directories to --nested-inputs at a fixed cost of 16 path bytes")
    paths.add_argument("--long-inputs", action="store_true",
                       help="extend each extra --wide-inputs filename by 80 bytes to exceed 256 KiB")
    parser.add_argument("--timings", action="store_true", help="time failure previews, CLI review and test stages with --rerun")
    parser.add_argument("--previous", type=Path, help="include an earlier test-session binary with --rerun")
    routes.add_argument("--compare", action="store_true",
                        help="compare one retained session against repeated direct Node and npm launches")
    parser.add_argument("--reverse", action="store_true", help="reverse the runner orders")
    parser.add_argument("--output", type=Path, help="write raw observations to a new private JSON file")
    args = parser.parse_args()
    if sys.platform != "darwin" or not 0 <= args.idle <= 45:
        parser.error("Use macOS and an idle interval between 0 and 45 seconds")
    if args.failure_order and not args.rerun:
        parser.error("--failure-order requires --rerun")
    if args.suite_files is not None and not args.rerun:
        parser.error("--suite-files requires --rerun")
    if args.prices and args.suite_files not in (None, 12):
        parser.error("--suite-files must be 12 with --prices")
    if args.input_depth is not None and not args.nested_inputs:
        parser.error("--input-depth requires --nested-inputs")
    if (args.nested_inputs or args.overflow_inputs or args.long_inputs) and not args.wide_inputs:
        parser.error("--nested-inputs, --overflow-inputs and --long-inputs require --wide-inputs")
    if args.wide_inputs and not (args.rerun and args.prices):
        parser.error("--wide-inputs requires --rerun --prices")
    if (args.previous or args.timings or args.prices) and not args.rerun:
        parser.error("--previous, --timings and --prices require --rerun")
    if (args.compare or args.previous) and args.edits % 6:
        parser.error("Three runners require a multiple of six edits")
    if args.output and os.path.lexists(args.output):
        parser.error("Choose a new output file")
    os.umask(0o077)
    if args.rerun:
        result = run_warm(args.binary, args.edits, args.idle, args.reverse, args.previous, args.timings,
                          prices=args.prices, wide_inputs=args.wide_inputs,
                          nested_inputs=args.nested_inputs, overflow_inputs=args.overflow_inputs,
                          long_inputs=args.long_inputs, input_depth=args.input_depth,
                          suite_files=args.suite_files or 12, failure_order=args.failure_order)
    else:
        result = run(args.binary, args.edits, args.idle, args.reverse, args.compare)
    if args.compare:
        result["comparison"] = "retained-session-vs-repeated-launches"
    result.update(summary=summarize(result), reverse=args.reverse, interval_ms=1000 * INTERVAL)
    if args.output:
        with args.output.open("x") as output:
            json.dump(result, output)
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
