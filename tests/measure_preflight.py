"""Time three concurrent application prerequisites on disposable, offline quick apps."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import select
import stat
from statistics import median
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import quick_app
import quick_types
import quick_tests
from prepare_quick_app import require
if sys.platform == "darwin":
    from measure_app import vitest
    from measure_in_place import direct_commands
    from process_usage import _stop

TASKS = ("lint", "typecheck", "test")
TYPE_TIMINGS = ("typegen_ms", "compiler_ms")
MAX_TRACE_BYTES = 16 * 1024 * 1024
GATE_TIMEOUT = 90
RUNNERS = ("nativebuild", "node", "linked", "npm", "trusted")
WORKFLOW_RUNNERS = ("nativebuild", "node", "trusted", "npm", "workflow")
THREE_WAY_RUNNERS = ("node", "npm", "workflow")
WORKFLOW_TASK = "preflight-in-place"
POLICY = dict(enabled=True, max_concurrent=3, max_per_project=3, max_heavy=2)


def invoke(argv, project, env, *, timeout=None):
    return subprocess.run(argv, cwd=project, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, check=True, timeout=timeout)


def inspect(binary, project, env, task):
    start = time.perf_counter_ns()
    result = invoke([binary, "inspect", "."], project, env)
    plan, hashes = checked_plan(result.stdout, task)
    return plan, hashes, (time.perf_counter_ns() - start) / 1e6


def checked_plan(stdout, task):
    tasks = json.loads(stdout)["tasks"]
    require(task in tasks, f"The CLI did not offer {task} for the quick app")
    plan = tasks[task]
    task_source_hashes = tuple(tasks[name]["source_hash"] for name in TASKS)
    in_place = task in ("test-in-place", WORKFLOW_TASK)
    if in_place:
        require(plan.get("application") is True and plan["source_hash"] == tasks["test"]["source_hash"],
                "Unexpected in-place application inputs")
    require(plan["install"] is False and not plan.get("database")
            and plan.get("in_place", False) is in_place
            and all(re.fullmatch("[0-9a-f]{64}", plan[k]) for k in ("approval", "source_hash")),
            "Unexpected task or installation mode")
    return plan, task_source_hashes


def check_workflow(end, phase, *, overlap=True):
    details, checks = end["details"], end["checks"]
    require(end["exit_code"] == 0 and end.get("artifact") is None
            and checks.get("full") == "pending" and checks.get("build") in (None, "pending")
            and all(checks.get(name) == "passed" for name in (*TASKS, "fast")),
            "Expected passing prerequisites without a build or full verification")
    require(details.get("application") is True and details.get("in_place") is True
            and details.get("overlap") is overlap and details.get("workers") == 4
            and details.get("pool", "forks") == "forks"
            and details.get("typecheck_cache_restored") is (phase != "cold"),
            "Unexpected preflight execution or compiler cache state")
    completed, durations = details["completed"], details["durations_ms"]
    require(completed.keys() == durations.keys() == set(TASKS)
            and all(completed[name] is True and type(durations[name]) is int and durations[name] >= 0
                    for name in TASKS), "Invalid preflight stage evidence")
    timings = {key: details.get(key) for key in TYPE_TIMINGS}
    require(all(type(ms) is int and ms >= 0 for ms in timings.values())
            and sum(timings.values()) <= durations["typecheck"], "Invalid preflight typecheck timings")
    quick_app.check_fixture_tests(details["tests"])
    return dict(durations_ms=durations, overlap=details["overlap"], **timings)


def read_review(process, start):
    report = bytearray()
    while b"\n" not in report:
        left = 15 - (time.perf_counter_ns() - start) / 1e9
        require(left > 0 and select.select([process.stdout], [], [], left)[0], "Inline inspection timed out")
        chunk = os.read(process.stdout.fileno(), 4096)
        require(chunk and len(report) + len(chunk) <= 1024 * 1024, "Missing or oversized inline inspection")
        report.extend(chunk)
    require(report.endswith(b"\n") and report.count(b"\n") == 1, "Unexpected output before inline approval")
    return report


def run_inline(argv, project, env, start):
    with subprocess.Popen(argv, cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as process:
        try:
            report = read_review(process, start)
            plan, hashes = checked_plan(report, WORKFLOW_TASK)
            process.stdin.write((plan["approval"] + "\n").encode())
            process.stdin.flush()
            review_ms = (time.perf_counter_ns() - start) / 1e6
            stdout, stderr = process.communicate(timeout=60)
        finally:
            if process.poll() is None:
                _stop(process, {})
    result = subprocess.CompletedProcess(argv, process.returncode, stdout.decode(), stderr.decode())
    result.check_returncode()
    return plan, hashes, result, review_ms


def native(binary, task, project, env, phase, inline=False):
    options = ["--workers", "4"] if task in ("test", "test-in-place", WORKFLOW_TASK) else []
    argv = [binary, "run", ".", task, *options, "--approve"]
    if inline:
        require(task == WORKFLOW_TASK, "Inline review requires preflight")
        inspect_ms = 0
        start = time.perf_counter_ns()
        plan, task_source_hashes, result, review_ms = run_inline([*argv, "-"], project, env, start)
    else:
        plan, task_source_hashes, inspect_ms = inspect(binary, project, env, task)
        start = time.perf_counter_ns()
        result = invoke([*argv, plan["approval"]], project, env)
    wall_ms = (time.perf_counter_ns() - start) / 1e6
    end = quick_app.verify_event(result.stdout, task, plan["source_hash"], set())
    details = end["details"]
    trace = quick_app.trace(result.stderr)
    expected_children = {"typecheck": 2, WORKFLOW_TASK: 4}.get(task, 1)
    require("reused_from_run_id" not in details and trace["children"] == expected_children,
            "Expected a new invocation of every tool")
    command = dict(stdout=result.stdout, returncode=result.returncode)
    extra = {}
    if task == WORKFLOW_TASK:
        extra = check_workflow(end, phase)
        if inline:
            extra.update(inline=True, inline_review_ms=review_ms)
        for name in ("prepare", "admission", "wait", "publish", "other", "total"):
            extra[f"{name}_ms"] = trace[f"{name}_ns"] / 1e6
    elif task == "typecheck":
        quick_types.check_event(command, plan, phase, set())
    elif task == "lint":
        require(details["application"] is True and not details.get("in_place")
                and end["checks"]["lint"] == "passed" and details["completed"]["lint"] is True,
                "Incomplete isolated lint")
    else:
        tests = quick_tests.checked_event(command, task, plan["source_hash"], set(), workers=4)
        require(details["effective_workers"] == 4 and details["completed"]["test"] is True,
                "Unexpected Vitest worker limit or incomplete test run")
        quick_app.check_fixture_tests(tests)
    return dict(inspect_ms=inspect_ms, wall_ms=wall_ms, task_source_hashes=task_source_hashes, run=end["run_id"],
                reason=details["wait_reason"], queue_ms=details["queue_ms"], queued_ms=details["queued_ms"],
                execute_ms=trace["execute_ns"] / 1e6, modules_ms=details.get("modules_ms"),
                cleanup_ms=trace["cleanup_ns"] / 1e6, **extra)


def reference(runner, task, node, npm, project, env, report, phase="cold"):
    require(runner in ("node", "npm") and task in ("lint", "typecheck", "test"), "Unknown check")
    commands, heap = direct_commands(project)
    require(not heap, "Expected the quick app's default compiler options")
    generated = (project / "next-env.d.ts", project / ".next/types/routes.d.ts")
    if task == "typecheck" and phase == "cold":
        require(not any(p.exists() or p.is_symlink() for p in generated), "Expected clean Next types")
    args = commands[task] if runner == "node" else [npm, "run", task]
    if task == "test":
        require(not report.exists() and not report.is_symlink(), "Expected a new Vitest report")
        if runner == "npm":
            args.append("--")
        args.extend(["--maxWorkers=4", "--reporter=default", "--reporter=json", f"--outputFile.json={report}"])
    compiler_start = None
    before = time.time_ns() // 10**6
    start = time.perf_counter_ns()
    if runner == "node" and task == "typecheck":
        invoke([node, *commands["typegen"]], project, env)
        compiler_start = time.perf_counter_ns()
    invoke([node, *args], project, env)
    finish = time.perf_counter_ns()
    row = dict(wall_ms=(finish - start) / 1e6)
    if compiler_start is not None:
        row.update(typegen_ms=(compiler_start - start) / 1e6, compiler_ms=(finish - compiler_start) / 1e6)
    if task == "typecheck":
        require(all(not p.is_symlink() and p.is_file() and p.stat().st_size for p in generated),
                "Missing generated Next types")
    elif task == "test":
        quick_app.check_fixture_tests(vitest(report, before, project))
    return row


def gate():
    runner, binary, node, npm, directory, phase, index, *flags = sys.argv[1:]
    require(not flags or (flags == ["--inline"] and runner == "workflow"), "Invalid preflight options")
    root = Path(directory)
    env = dict(os.environ)

    def check(task):
        project = root / ("lint" if runner == "linked" and task == "lint" else "app")
        if runner == "trusted" and task == "test":
            task = "test-in-place"
        if runner in ("nativebuild", "linked", "trusted"):
            return native(binary, task, project, env, phase)
        return reference(runner, task, node, npm, project, env, root / f"tests-{phase}-{index}.json", phase)

    start = time.perf_counter_ns()
    if runner == "workflow":
        stages = dict(workflow=native(binary, WORKFLOW_TASK, root / "app", env, phase, inline=bool(flags)))
    else:
        with ThreadPoolExecutor(max_workers=3) as pool:
            stages = dict(zip(TASKS, pool.map(check, TASKS)))
    elapsed = (time.perf_counter_ns() - start) / 1e6
    if runner not in ("node", "npm"):
        validate(stages, ("workflow",) if runner == "workflow" else TASKS)
    print(json.dumps(dict(gate_ms=elapsed, stages=stages)))


def validate(stages, expected=TASKS):
    require(stages.keys() == set(expected) and len({row["task_source_hashes"] for row in stages.values()}) == 1
            and len({row["run"] for row in stages.values()}) == len(expected),
            "Expected independent runs on identical sources")
    for row in stages.values():
        del row["task_source_hashes"], row["run"]
        for key in ("queue_ms", "queued_ms"):
            require(type(row[key]) is int and 0 <= row[key] <= row["wall_ms"], "Invalid queue duration")
        row["outside_queue_ms"] = row["wall_ms"] - row["queued_ms"]


def type_graph_files():
    files = {}
    groups = []
    probe = quick_types.PROBE.with_suffix("")
    for group in range(16):
        folder = Path(f"src/group-{group:02d}")
        items = []
        for item in range(16):
            name = f"item-{item:02d}"
            files[folder / f"{name}.ts"] = (
                f'import {{ version }} from "../../{probe}";\n'
                f'export const item{item} = {{ id: {group * 16 + item}, version }} as const;\n'
            ).encode()
            items.append(f'export * from "./{name}";\n')
        files[folder / "index.ts"] = "".join(items).encode()
        groups.append(f'export * as group{group} from "./{folder.name}";\n')
    files[Path("src/catalog.ts")] = "".join(groups).encode()
    return files


def repository(project, env, linked, generated=()):
    def git(*args):
        invoke(["git", "-c", "user.name=Benchmark", "-c", "user.email=bench@example.invalid",
                "-c", "core.hooksPath=/dev/null", *args], project, dict(env, GIT_CONFIG_NOSYSTEM="1"), timeout=30)

    git("init", "--quiet", "--template=")
    git("add", "--", *quick_app.fixture.SOURCES, *generated)
    git("commit", "--quiet", "--no-gpg-sign", "-m", "Fixture")
    if linked:
        start = time.perf_counter_ns()
        other = project.parent / "lint"
        git("worktree", "add", "--quiet", "--detach", other, "HEAD")
        (other / "cache").mkdir()
        quick_app.clone(project / "node_modules", other / "node_modules")
        return (time.perf_counter_ns() - start) / 1e6


def check_compilation(project, state, generated=None):
    if state:
        path, = (state / "incremental").glob("*.tsbuildinfo")
    else:
        path = project / "tsconfig.tsbuildinfo"
    data = json.loads(quick_app.fixture.regular(path))
    compiled = dict(zip(data["fileNames"], data["fileInfos"]))
    for name in (quick_types.PROBE, *(generated or {})):
        source = quick_app.fixture.regular(project / name)
        if name != quick_types.PROBE:
            require(source == generated[name], f"Changed generated input: {name}")
        info = compiled.get(f"./{name}")
        require(info is not None, f"Missing compiled input: {name}")
        version = info["version"] if isinstance(info, dict) else info
        require(version == hashlib.sha256(source).hexdigest(), f"Stale compiled input: {name}")


def trace_timings(events, compiler_ms):
    require(isinstance(events, list) and events and isinstance(events[0], dict)
            and events[0].get("name") == "process_name" and events[0].get("ph") == "M"
            and isinstance(events[0].get("args"), dict) and events[0]["args"].get("name") == "tsc",
            "Missing TypeScript trace metadata")
    start = events[0].get("ts")
    limit = GATE_TIMEOUT * 1_000_000
    require(type(start) in (float, int) and 0 < start <= limit, "Invalid trace start")
    last = start
    names = {"createProgram": "program_ms", "createSourceFile": "parse_ms",
             "bindSourceFile": "bind_ms", "checkSourceFile": "check_ms"}
    spans = dict.fromkeys(names.values(), 0)
    active = {}
    for event in events:
        require(isinstance(event, dict) and isinstance(event.get("name"), str)
                and event.get("ph") in ("M", "B", "E", "I", "X"), "Malformed TypeScript trace event")
        ts, duration = event.get("ts"), event.get("dur", 0)
        require(type(ts) in (float, int) and type(duration) in (float, int)
                and start <= ts <= limit and 0 <= duration <= limit - ts, "Invalid trace timestamp")
        last = max(last, ts + duration)
        key = names.get(event.get("name"))
        if key is None:
            continue
        if event["ph"] == "B":
            require(key not in active and (key != "program_ms" or not spans[key]), "Duplicate trace span")
            active[key] = ts
        else:
            require(event["ph"] == "E" and key in active and ts >= active[key], "Invalid trace span")
            spans[key] += (ts - active.pop(key)) / 1000
    require(not active and spans["program_ms"] > 0, "Missing or incomplete TypeScript program trace")
    result = dict(startup_ms=start / 1000, **spans, observed_ms=last / 1000)
    if compiler_ms is not None:
        require(compiler_ms >= result["observed_ms"], "Trace exceeds the compiler clock")
        result["residual_ms"] = compiler_ms - result["observed_ms"]
    return result


def collect_trace(directory, created, compiler_ms):
    error = "Expected fresh TypeScript trace files"
    require(directory.resolve(strict=True) == directory, error)
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(os.path.samestat(created, os.fstat(parent))
                and set(os.listdir(parent)) == {"trace.json", "types.json"}, error)
        info = os.stat("trace.json", dir_fd=parent, follow_symlinks=False)
        types = os.stat("types.json", dir_fd=parent, follow_symlinks=False)
        require(all(stat.S_ISREG(f.st_mode) and f.st_nlink == 1 and f.st_size > 0 for f in (info, types)), error)
        require(info.st_size <= MAX_TRACE_BYTES, "TypeScript trace too large")
        fd = os.open("trace.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            require(os.path.samestat(info, os.fstat(fd)), error)
            data = file.read(info.st_size + 1)
            require(len(data) == info.st_size, error)
        result = trace_timings(json.loads(data), compiler_ms)
        os.unlink("trace.json", dir_fd=parent)
        os.unlink("types.json", dir_fd=parent)
    finally:
        os.close(parent)
    directory.rmdir()
    return result


def trial(runner, checkout, npm, phase, index, cached_references=False, inline=False, type_graph=False,
          compiler_trace=False):
    binary, node, project, root = checkout
    name = runner if runner in ("node", "npm") else "nativebuild"
    env = quick_app.focused_env(node, root, name, f"{phase}-{index}")
    state = None
    cache = None
    if name == "nativebuild":
        state = Path(env["NATIVEBUILD_HOME"])
        env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
    elif cached_references:
        cache = root / "node-compile-cache"
        if phase == "cold":
            require(not cache.exists() and not cache.is_symlink(), "Expected an empty checkout for reference caching")
        else:
            quick_app.fixture.node_cache_files(cache)
        env["NODE_COMPILE_CACHE"] = str(cache)
    setup = None
    files = type_graph_files() if type_graph else {}
    if compiler_trace:
        trace = root / "ts-trace"
        trace.mkdir(mode=0o700)
        trace_dir = trace.lstat()
        config = project / "tsconfig.json"
        settings = json.loads(quick_app.fixture.regular(config))
        if phase == "cold":
            settings["compilerOptions"]["generateTrace"] = str(trace)
            config.write_text(json.dumps(settings))
        require(settings["compilerOptions"].get("generateTrace") == str(trace), "Changed compiler trace path")
    if phase == "cold":
        quick_app.check_launchers(project, quick_app.fixture.TOOLS)
        quick_tests.generated_files(project, files)
        setup = repository(project, env, runner == "linked", files)
        if state:
            state.mkdir(mode=0o700)
            (state / "config.json").write_text(json.dumps(dict(scheduler=POLICY)))
    if phase == "edited":
        value = f'"{index:03d}"'
        quick_types.edit(project / quick_types.PROBE, value)
        if runner == "linked":
            start = time.perf_counter_ns()
            quick_types.edit(root / "lint" / quick_types.PROBE, value)
            setup = (time.perf_counter_ns() - start) / 1e6
    command = [sys.executable, "-B", "-c", "from measure_preflight import gate; gate()",
               runner, binary, node, npm, root, phase, str(index)]
    if inline and runner == "workflow":
        command.append("--inline")
    result = quick_app.measure(command, ROOT / "tests", env, timeout=GATE_TIMEOUT, interval=0.01)
    require(result["returncode"] == 0, f"{runner} preflight failed. {result['stderr'][-1200:]}")
    row = json.loads(result["stdout"])
    check_compilation(project, state, files)
    if compiler_trace:
        stage = row["stages"]["workflow" if runner == "workflow" else "typecheck"]
        row["compiler_trace"] = collect_trace(trace, trace_dir, None if runner == "npm" else stage["compiler_ms"])
        if runner == "npm":
            require(row["compiler_trace"]["observed_ms"] <= stage["wall_ms"], "Trace exceeds the npm typecheck clock")
    if type_graph:
        row["type_graph_modules"] = len(files)
    if cached_references:
        row["cached_references"] = True
    if cache:
        row["node_compile_cache_files"] = quick_app.fixture.node_cache_files(cache)
    return dict(runner=runner, phase=phase, round=index, setup_ms=setup, wall_ms=result["wall_ms"], **row,
                with_setup_ms=row["gate_ms"] + (setup or 0),
                samples=result["samples"], missed_samples=result["missed_samples"])


def trials(binary, source, npm, rounds, edits, runners=RUNNERS, cached_references=False, inline=False,
           type_graph=False, compiler_trace=False):
    options = (cached_references, inline, type_graph, compiler_trace)
    if edits is None:
        for index, order in enumerate(schedule(rounds, runners), 1):
            for runner in order:
                with quick_app.checkout(binary, source) as checkout:
                    yield trial(runner, checkout, npm, "cold", index, *options)
        return
    with ExitStack() as stack:
        copies = {r: stack.enter_context(quick_app.checkout(binary, source)) for r in runners}
        for phase, order in (("cold", runners), ("warm", reversed(runners))):
            for runner in order:
                yield trial(runner, copies[runner], npm, phase, 1, *options)
        for index, order in enumerate(schedule(edits, runners), 1):
            for runner in order:
                yield trial(runner, copies[runner], npm, "edited", index, *options)


def schedule(rounds, runners=RUNNERS):
    for index in range(rounds):
        position = index % len(runners)
        order = runners[position:] + runners[:position]
        yield order[::-1] if index // len(runners) % 2 else order


def report(rows, stream, runners=RUNNERS):
    def triple(stats, scale=1):
        if stats["low"] is None:
            return "unavailable"
        return "/".join(f"{stats[k] / scale:.1f}" for k in ("low", "median", "peak"))

    print("Medians in ms. CPU and RSS show sampled low/median/peak across the command trees.", file=stream)
    if rows[0].get("type_graph_modules"):
        print(f"Checked {rows[0]['type_graph_modules']} generated TypeScript modules per run.", file=stream)
    if rows[0].get("cached_references"):
        print("Node and npm each use a private NODE_COMPILE_CACHE per checkout for all commands.", file=stream)
    if "compiler_trace" in rows[0]:
        print("Diagnostic only. TypeScript trace medians in ms. Parse overlaps program creation.", file=stream)
        for name in runners:
            traces = [r["compiler_trace"] for r in rows if r["runner"] == name]
            values = " ".join(f"{key}={median(t[key] for t in traces):.2f}" for key in traces[0])
            print(f"{name}: {values}", file=stream)
    print("Runner       Checks  + setup  Blocked*   Outer   CPU %              RSS MiB              Missed", file=stream)
    for name in runners:
        group = [row for row in rows if row["runner"] == name]
        usage = quick_app.usage([sample for row in group for sample in row["samples"]])
        waits = [max(stage["queued_ms"] for stage in row["stages"].values()) for row in group
                 if name not in ("node", "npm")]
        blocked = f"{median(waits):.1f}" if waits else "n/a"
        checks, setup, outer = (median(row[k] for row in group) for k in ("gate_ms", "with_setup_ms", "wall_ms"))
        print(f"{name:11} {checks:7.1f} {setup:8.1f} {blocked:>9} {outer:7.1f}   "
              f"{triple(usage['cpu_pct']):18} {triple(usage['rss_bytes'], 2**20):20} "
              f"{sum(row['missed_samples'] for row in group):6}", file=stream)
    note = "* Longest blocked request per round."
    if "workflow" in runners:
        print(note, file=stream)
        runs = [row["stages"]["workflow"] for row in rows if row["runner"] == "workflow"]
        if runs[0].get("inline"):
            review = median(r["inline_review_ms"] for r in runs)
            print(f"Workflow includes {review:.1f} ms through inline approval.", file=stream)
        timings = " / ".join(f"{median(r['durations_ms'][task] for r in runs):.1f}" for task in TASKS)
        print(f"Overlapping workflow stages (lint / typecheck / test) {timings} ms.", file=stream)
        for runner, stage in (("workflow", "workflow"), ("node", "typecheck")):
            runs = [row["stages"][stage] for row in rows if row["runner"] == runner]
            timings = " / ".join(f"{median(r[key] for r in runs):.1f}" for key in TYPE_TIMINGS)
            print(f"Typegen / compiler for {runner} {timings} ms.", file=stream)
    else:
        print(note + " Only linked adds worktree setup or edit time.", file=stream)


def report_pairs(rows, edits, stream):
    rounds = range(1, edits + 1)
    expected = {(i, name) for i in rounds for name in THREE_WAY_RUNNERS}
    times = {(r["round"], r["runner"]): r["gate_ms"] for r in rows}
    if len(rows) != len(expected) or times.keys() != expected:
        return
    for name in ("node", "npm"):
        differences = [times[i, "workflow"] - times[i, name] for i in rounds]
        percentages = [100 * delta / times[i, name] for i, delta in zip(rounds, differences)]
        wins = sum(delta < 0 for delta in differences)
        print(f"Workflow minus {name}, {wins}/{edits} wins, paired medians "
              f"{median(differences):+.1f} ms and {median(percentages):+.1f}%", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--rounds", type=int, default=10, help="Fresh checkouts per runner (default 10)")
    mode.add_argument("--edits", type=int, help="Keep each checkout for cold, warm and N edited runs")
    parser.add_argument("--workflow", action="store_true", help="Replace linked lint with one approved preflight")
    parser.add_argument("--three-way", action="store_true", help="With --workflow, compare only Node, npm and preflight")
    parser.add_argument("--compiler-trace", action="store_true",
                        help="With --three-way, diagnose TypeScript startup and compilation on disposable copies")
    parser.add_argument("--inline", action="store_true", help="With --workflow, inspect and approve in one process")
    parser.add_argument("--type-graph", action="store_true",
                        help="With --workflow, compile 273 connected TypeScript modules on every route")
    parser.add_argument("--cached-references", action="store_true",
                        help="With --workflow, give Node and npm a persistent compile cache per checkout")
    parser.add_argument("--jsonl", action="store_true", help="Write raw rows to stdout and the summary to stderr")
    args = parser.parse_args()
    require(1 <= args.rounds <= 100, "Use 1 to 100 rounds")
    require(args.edits is None or 1 <= args.edits <= 100, "Use 1 to 100 edits")
    require(not args.cached_references or args.workflow, "--cached-references requires --workflow")
    require(not args.inline or args.workflow, "--inline requires --workflow")
    require(not args.type_graph or args.workflow, "--type-graph requires --workflow")
    require(not args.three_way or args.workflow, "--three-way requires --workflow")
    require(not args.compiler_trace or args.three_way, "--compiler-trace requires --three-way")
    binary = quick_app.executable(args.binary)
    npm = quick_app.npm_cli()
    with redirect_stdout(io.StringIO()):
        source = quick_app.fixture.prepare(offline=True)
    groups = {}
    runners = WORKFLOW_RUNNERS if args.workflow else RUNNERS
    if args.three_way:
        runners = THREE_WAY_RUNNERS
    for row in trials(binary, source, npm, args.rounds, args.edits, runners, args.cached_references, args.inline,
                      args.type_graph, args.compiler_trace):
        if args.jsonl:
            print(json.dumps(row), flush=True)
        groups.setdefault(row["phase"], []).append(row)
    quick_app.fixture.validate(source)
    stream = sys.stderr if args.jsonl else sys.stdout
    for phase, rows in groups.items():
        print(f"{phase} ({len(rows) // len(runners)} per runner)", file=stream)
        report(rows, stream, runners)
        if phase == "edited" and args.three_way and not args.compiler_trace:
            report_pairs(rows, args.edits, stream)


if __name__ == "__main__":
    main()
