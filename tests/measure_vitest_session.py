"""Measure Vitest host reuse on the disposable quick app. Never run a user checkout."""
import argparse
from itertools import permutations
import json
import os
from pathlib import Path
import stat
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import quick_app as app
import quick_tests as tests
from prepare_quick_app import regular, require

if sys.platform == "darwin":
    from measure_scheduler import distribution
    from measure_workflow import paired_summary
    from process_usage import measure, usage
    from session_process import Session

RUNTIME = Path("node_modules/.nativebuild-session.mjs")
LEAF = Path("src/empty.mjs")
EDIT = Path("src/edit.txt")
INTERVAL = 0.01
SUITE_FILES = tuple(tests.EXPANDED_SUITES)
# Each test file must get its own global object, also on the next request.
GUARD = b'if (globalThis.__nbSeen) throw Error("Shared test state"); globalThis.__nbSeen = true;\n'


def template():
    return {Path(k): v for k, v in app.fixture.template().items()}


def cases(edits, *, prices=False, suite_files=12):
    require(type(suite_files) is int and suite_files in SUITE_FILES, "Expected 12, 24 or 48 test files")
    require(not prices or suite_files == 12, "--prices requires the 12-file suite")
    batches = suite_files - len(tests.BASE_TESTS)
    files = {**template(), **tests.expanded_files(module_graph=prices, price_modules=prices, batches=batches)}
    files[LEAF] = b"export default 0;\n"
    files[Path("src/probe.mjs")] = (
        b'import empty from "./empty.mjs";\nimport { subtotal as sum } from "./cart.mjs";\n'
        b'export function subtotal(items) { return items.length ? sum(items) : empty; }\n'
    )
    for path in files:
        if path.suffixes == [".test", ".mjs"]:
            files[path] = GUARD + files[path]
    original = files[tests.PROBE].replace(b"../src/cart.mjs", b"../src/probe.mjs")
    for phase, contents, expected in tests.scenarios(original, expanded=True, repeat_success=edits,
                                                    suite_files=suite_files):
        if phase == "failed":
            failed = expected
        # A stale transformed test would pass a simple comment-only edit.
        marker = phase.rjust(10, "0").encode() if phase.startswith("repeat") else b"initial"
        check = (b'import { readFileSync } from "node:fs";\n'
                 b'if (readFileSync("src/edit.txt", "utf8") !== "' + marker +
                 b'") throw Error("Stale test module");\n')
        current = {**files, tests.PROBE: check + contents, EDIT: marker}
        yield phase, current, expected
        if phase == "fixed":
            yield "dependency-failed", {**current, LEAF: b"export default 1;\n"}, failed
            yield "dependency-fixed", current, expected


def order_cases(cases):
    """After each passing edit, fail and repair the cart test both directly and through a shared import."""
    cart, shipping = tests.BASE_TESTS
    index = 0
    for phase, files, expected in cases:
        yield phase, files, expected
        if phase == "dependency-failed":
            broken_leaf, failed = files[LEAF], expected
        if not phase.startswith("repeat"):
            continue
        index += 1
        direct = files[cart].replace(b"expect(subtotal([])).toBe(0)", b"expect(subtotal([])).toBe(1)")
        yield f"direct-{index}", {**files, cart: direct}, failed
        yield f"direct-again-{index}", {**files, cart: direct.replace(b"// Edit", b"// Fail")}, failed
        yield f"direct-fixed-{index}", files, expected

        # Shipping expects the new value. The unchanged cart test still expects zero.
        guarded = (files[shipping] + b'import empty from "../src/empty.mjs";\n'
                   b'if (empty !== 1) throw Error("Stale shared import");\n' + f"// Edit {index:02}\n".encode())
        shared = {**files, LEAF: broken_leaf, shipping: guarded}
        yield f"shared-{index}", shared, failed
        yield f"shared-again-{index}", {**shared, shipping: guarded.replace(b"// Edit", b"// Fail")}, failed
        yield f"shared-fixed-{index}", files, expected


def verify(project, files):
    """Allow only the fixture sources and the runner's private output directories."""
    outputs = {"node_modules", ".nativebuild", ".next", "cache"}
    contents = {}
    for path, data in files.items():
        require(path.name and not path.is_absolute() and ".." not in path.parts, "Expected a relative fixture path")
        folder = contents
        for part in path.parts[:-1]:
            folder = folder.setdefault(part, {})
            require(isinstance(folder, dict), "Conflicting fixture paths")
        require(path.name not in folder, "Conflicting fixture paths")
        folder[path.name] = data

    def check_file(name, data, parent):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(fd)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Expected an independent regular file")
            require(info.st_size == len(data) and os.read(fd, len(data) + 1) == data, "Unexpected fixture bytes")
        finally:
            os.close(fd)

    def check_directory(name, expected, parent=None):
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            original = os.fstat(fd)
            names = set(os.listdir(fd))
            if parent is None:
                for output in names & outputs:
                    info = os.stat(output, dir_fd=fd, follow_symlinks=False)
                    require(stat.S_ISDIR(info.st_mode), "Invalid output directory")
                    if output == "cache":
                        check_directory(output, {}, fd)
                names -= outputs
            require(names == expected.keys(), "Unexpected fixture contents")
            for entry, child in expected.items():
                if isinstance(child, dict):
                    check_directory(entry, child, fd)
                else:
                    check_file(entry, child, fd)
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            require(os.path.samestat(original, current) and original.st_ctime_ns == current.st_ctime_ns,
                    "Replaced fixture directory")
        finally:
            os.close(fd)

    try:
        require(project.resolve(strict=True) == project, "Expected a fixture directory without links")
        check_directory(project, contents)
    except OSError as error:
        raise ValueError(f"Invalid fixture entry: {error.filename}") from error


def install(project, previous, files):
    verify(project, previous)
    prepared = set()
    for path, data in files.items():
        old = previous.get(path)
        if old == data:
            continue
        target = project / path
        if old is None:
            require(not path.is_absolute() and ".." not in path.parts, "Expected a relative fixture path")
            if target.parent not in prepared:
                require(target.parent.resolve() == target.parent, "Expected a fixture directory without links")
                target.parent.mkdir(parents=True, exist_ok=True)
                prepared.add(target.parent)
            with target.open("xb") as file:
                file.write(data)
        else:
            info = target.stat()
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as file:
                file.write(data)
            if len(old) == len(data):
                os.utime(file.name, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(file.name, target)
            if len(old) == len(data):
                require(target.stat().st_mtime_ns == info.st_mtime_ns, "Changed edit timestamp")
    verify(project, files)


def request(host, project, index, expected, *, changed=None):
    report = project / ".nativebuild" / f"session-{index}.json"
    require(not os.path.lexists(report), "Unexpected previous Vitest report")
    started = time.time_ns() // 10**6
    payload = dict(id=index, report=str(report))
    if changed is not None:
        payload["changed"] = changed
    row = host.request(payload)
    failed = bool(expected["failed"])
    reply = row.pop("reply")
    require(reply.get("failed") is failed and reply["id"] == index, "Unexpected Vitest result")
    results = tests.vitest(report, started, project, success=not failed)
    tests.check_vitest_results(expected, results)
    report.unlink()
    return row


def native(binary, project, env, phase, expected, seen, plan):
    argv = [binary, "test", ".", "--in-place", "--compile-cache", "--threads", "--workers", "2", "--approve"]
    stale = None
    if phase == "dependency-failed":
        # Matching file length and mtime must not make an earlier grant reusable.
        stale = measure([*argv, plan["approval"]], project, env, timeout=30, interval=INTERVAL)
        require(stale.pop("returncode") != 0 and not stale.pop("stdout").strip()
                and "Approval does not match" in stale.pop("stderr"), "Expected stale approval refusal")

    def approve(line):
        task = json.loads(line)["tasks"][tests.THREADS_TASK]
        require(task["in_place"] and task["node_compile_cache"] and task["pool"] == "threads"
                and task["application"] and not task["database"] and not task["install"],
                "Unexpected NativeBuild test plan")
        require(plan.get("source_hash") != task["source_hash"], "Missing source change")
        plan.update(task)
        return (task["approval"] + "\n").encode()

    cmd = measure([*argv, "-"], project, env, timeout=60, interval=INTERVAL, reply=approve)
    results = tests.checked_event(cmd, tests.THREADS_TASK, plan["source_hash"], seen)
    tests.check_vitest_results(expected, results)
    require(cmd["returncode"] == expected["failed"], "Incorrect CLI outcome")
    if phase != "dependency-failed":
        tests.check_preview(cmd, expected["failed"])
    return {k: cmd[k] for k in ("wall_ms", "samples", "missed_samples")}, stale


def run(binary, edits, idle, reverse=False):
    started = time.monotonic()
    fixture = app.fixture.prepare(offline=True)
    runners = ("fresh", "session", "nativebuild")
    # Every block of six edits sees each order once.
    orders = list(permutations(runners))
    if reverse:
        orders.reverse()
    rows, seen, plan = [], set(), {}
    with app.checkout(binary, fixture) as (binary, node, cli, root):
        projects = {"nativebuild": cli}
        hosts = {}
        for name in runners[:2]:
            project = projects[name] = root / name
            app.clone(cli, project)
            (project / ".nativebuild").mkdir()
            with (project / RUNTIME).open("xb") as file:
                file.write(regular(Path(__file__).with_name("vitest_session.mjs")))
            env = app.focused_env(node, root, name, "host")
            env["NODE_COMPILE_CACHE"] = str(project / tests.NODE_CACHE)
            hosts[name] = ([node, project / RUNTIME], project, env)

        previous = template()
        with Session(*hosts["session"], interval=INTERVAL) as warm:
            for index, (phase, files, expected) in enumerate(cases(edits), 1):
                order = orders[(index - 1) % len(orders)]
                current = dict(phase=phase, tests=expected, runners={})
                for name in order:
                    project = projects[name]
                    install(project, previous, files)
                    if name == "nativebuild":
                        env = app.focused_env(node, root, name, phase)
                        row, stale = native(binary, project, env, phase, expected, seen, plan)
                        if stale is not None:
                            current["stale_refusal"] = stale
                    elif name == "fresh":
                        with Session(*hosts[name], interval=INTERVAL) as fresh:
                            row = request(fresh, project, 1, expected)
                        row["teardown"] = fresh.teardown
                    else:
                        row = request(warm, project, index, expected)
                    verify(project, files)
                    current["runners"][name] = row
                if phase == "dependency-fixed" and idle:
                    current["idle"] = warm.idle(idle)
                rows.append(current)
                previous = files
            if idle:
                rows[-1]["idle"] = warm.idle(idle)
        require(len(seen) == len(rows) == edits + 5, "Incomplete session comparison")
    app.fixture.validate(fixture)
    return dict(rows=rows, teardown=warm.teardown, elapsed_ms=(time.monotonic() - started) * 1000)


def idle_summary(window):
    return dict(wall_ms=window["wall_ms"], usage=usage(window["samples"]),
                samples=len(window["samples"]), missed=window["missed_samples"])


def summarize(result):
    rows = result["rows"]
    repeats = [r["runners"] for r in rows if r["phase"].startswith("repeat")]
    names = ("fresh", "session", "nativebuild")
    # Requests end at the matching reply. Include shutdown only in active totals.
    totals, edits = {}, {}
    for name in names:
        active = [r["runners"][name] for r in rows]
        windows = [r[name] for r in repeats]
        total = sum(r["wall_ms"] for r in active)
        if name == "fresh":
            total += sum(r["teardown"]["wall_ms"] for r in active)
        if name == "session":
            total += result["teardown"]["wall_ms"]
        totals[name] = total
        samples = [s for r in windows for s in r["samples"]]
        edits[name] = dict(wall_ms=distribution([r["wall_ms"] for r in windows]), usage=usage(samples),
                           samples=len(samples), missed=sum(r["missed_samples"] for r in windows),
                           unsampled=sum(not r["samples"] for r in windows))
    pairs = [(r["fresh"]["wall_ms"], r["session"]["wall_ms"]) for r in repeats]
    idle = {r["phase"]: idle_summary(r["idle"]) for r in rows if "idle" in r}
    return dict(idle=idle, suite_requests=len(rows) * len(names), outcomes=sum(r["tests"]["total"] for r in rows) * len(names),
                mismatches=0, stale_refusals=sum("stale_refusal" in r for r in rows),
                active_ms=totals, passing_edits=edits, session_faster=sum(b < a for a, b in pairs),
                paired_ms=paired_summary([b - a for a, b in pairs]),
                paired_percent=statistics.median(100 * (b / a - 1) for a, b in pairs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--edits", type=int, choices=(6, 12, 18, 24), default=24)
    parser.add_argument("--idle", type=int, default=0, help="seconds to sample at rest both before and after the passing edits")
    parser.add_argument("--reverse", action="store_true", help="reverse the six runner orders")
    parser.add_argument("--output", type=Path, help="write raw observations to a new private JSON file")
    args = parser.parse_args()
    if sys.platform != "darwin" or not 0 <= args.idle <= 120:
        parser.error("Use macOS and an idle interval between 0 and 120 seconds")
    if args.output and os.path.lexists(args.output):
        parser.error("Choose a new output file")
    os.umask(0o077)
    result = run(args.binary, args.edits, args.idle, args.reverse)
    result.update(summary=summarize(result), reverse=args.reverse, interval_ms=1000 * INTERVAL)
    if args.output:
        with args.output.open("x") as output:
            json.dump(result, output)
    print(json.dumps(result["summary"], indent=2))


if __name__ == "__main__":
    main()
