"""Compare failed type checks and repaired production builds on disposable quick apps."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
from statistics import median
import sys
import time

import measure_in_place as in_place
from measure_app import build, require_cold_typecheck, require_cold_vitest, verification_tools
from measure_pilot import digest
from measure_preflight import ROOT, quick_app as app, quick_types, require
from measure_speed import order
from next_build_trace import parse_build_trace
from next_typescript_probe import install_typescript_probe
from standalone_probe import clone, probe_export
from verify_session import VerifySession
import verify_compiler_probe
import verify_suite
import verify_type_graph
import verify_worker_probe
from verify_type_failure import run_failure


RUNNERS = ("node", "npm", "nativebuild")
SESSION = ("node", "npm", "session")
SESSION_ONLY = ("session",)
PAIRED = ("nativebuild", "session")
RELEASES = ("previous", "session")
BODY = Path(".next/server/app", app.ROUTE + ".body")
TIMEOUT = 120
WORKERS = 2


def schedules(rounds, fresh, runners=RUNNERS, *, reverse_order=False):
    """One sequence per set of disposable checkouts."""
    require(not reverse_order or (fresh and len(runners) > 1),
            "Use --reverse-order with --fresh and comparison runners")
    paired = runners in (PAIRED, RELEASES)
    if runners == SESSION_ONLY:
        require(0 < rounds <= 999, "Use 1 to 999 rounds")
    elif paired:
        require(0 < rounds <= 999 and rounds % 2 == 0, "Use a positive even pair count below 1000")
    else:
        require(0 < rounds <= 999 and rounds % 6 == 0, "Use a positive multiple of six below 1000")
    groups = []
    for index in range(1, rounds + 1):
        # Reverse the runner schedule without moving the edit assigned to each round.
        position = rounds + 1 - index if reverse_order else index
        if paired:
            sequence = runners if position % 2 else runners[::-1]
        else:
            sequence = order(runners, position)
        if fresh or index == 1:
            control = index if fresh else 0
            initial = sequence if fresh else runners
            groups.append([("cold", control, initial), ("warm", control, initial[::-1])])
        groups[-1].extend([("error", index, sequence), ("repair", index, sequence)])
    return groups


def private_info(state):
    path, = (state / "incremental").glob("*.tsbuildinfo")
    return path


def check_probe(project, path, prefix, generated=None):
    info = json.loads(app.fixture.regular(path))
    name = prefix + str(quick_types.PROBE)
    require(info["fileNames"].count(name) == 1, "Missing or duplicate TypeScript probe")
    item = info["fileInfos"][info["fileNames"].index(name)]
    version = item["version"] if isinstance(item, dict) else item
    require(version == digest(project / quick_types.PROBE), "Stale TypeScript probe")
    if generated is not None:
        verify_type_graph.check(project, path, prefix, generated)


def snapshot(project, state, export):
    """Type generation can change .next/types on failure. The last build must survive."""
    files = [project / ".next/BUILD_ID"]
    roots = [project / ".next/standalone"]
    if state:
        files.append(private_info(state))
        roots.append(export)
    for base in roots:
        files.extend(base / path for path in ("server.js", ".next/BUILD_ID", BODY))

    def fingerprint(path):
        st = path.lstat()
        return st.st_ino, st.st_mtime_ns, hashlib.sha256(app.fixture.regular(path)).digest()

    builds = set() if not state else {(p.name, p.lstat().st_ino) for p in (state / "builds").iterdir()}
    return builds, [fingerprint(path) for path in files]


def verify(binary, node, npm, project, env, name, plan, seen, phase, index, state, root, session=None, *,
           generated=None, threads=False, workers=WORKERS, suite_files=2, native_imports=False):
    if state:
        if session:
            row, artifact = session.request(phase, plan)
            export = state / artifact
        else:
            command = [binary, "run", ".", in_place.VERIFY, "--approve", plan["approval"], "--workers", str(workers)]
            row, out, err = in_place.invoke(command, project, dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1"),
                                             timeout=TIMEOUT)
            export = in_place.published(row, out, err, state, plan["source_hash"], phase != "cold", seen, workers)
            require(not row["phases_ms"]["wait"], "Unexpected scheduler wait")
        require(build(export, True) == build(project, False), "Publication differs from the in-place build")
        check_probe(project, private_info(state), "../../", generated)
        row["unsampled"] = []
    else:
        output = root / f"{name}-{phase}-{index}.json"
        row = in_place.reference_verify(node, npm, project, env, workers, output, direct=name == "node",
                                        timeout=TIMEOUT, threads=threads, native_imports=native_imports)
        export = project / ".next/standalone"
    verify_suite.check(row["tests"], suite_files)
    expected = hashlib.sha256(f"{index:03d}".encode()).hexdigest()
    require(digest(export / BODY) == expected, "The standalone route contains a stale edit")
    probe_export(export, app.ROUTE, expected, root, env["PATH"])
    row.update(http_verified=True, response_sha256=expected)
    return row, export


def uses_native_imports(runner, native_imports, prime_vitest):
    # A priming comparison keeps both loaders identical. Otherwise --previous
    # is the Vite control for the existing native-import comparison.
    return native_imports and (runner != "previous" or prime_vitest)


def trials(binary, source, sequence, idle=0, previous=None, trace_ids=None, *, next_typescript=False,
           share_typescript=False, share_previous=False, type_graph=False, threads=False,
           previous_threads=False, workers=WORKERS, previous_workers=None, suite_files=2, native_imports=False,
           vitest_timings=False, compiler_timings=False, stage_timings=False, prime_vitest=False, prime_previous=False):
    with app.checkout(binary, source) as (binary, node, first, root), ExitStack() as stack:
        names = sequence[0][2]
        require(("previous" in names) == (previous is not None), "Expected a matching previous binary and schedule")
        if compiler_timings:
            require(names == SESSION_ONLY and share_typescript and not (vitest_timings or next_typescript),
                    "Expected one shared compiler session without other probes")
            compiler_marker = verify_compiler_probe.install(first)
        if next_typescript:
            require(names == SESSION_ONLY and trace_ids is not None, "TypeScript probe requires one traced session")
            install_typescript_probe(first, root)
        if vitest_timings:
            require(names == SESSION_ONLY and threads and not next_typescript, "Expected one isolated thread session")
            marker_path = verify_worker_probe.install(first, root)
        binaries = {name: previous if name == "previous" else binary for name in names}
        limits = {name: previous_workers if name == "previous" and previous_workers is not None else workers
                  for name in names}
        if "node" in names:
            projects, npm = app.focused_projects(first, root, True, ("next", "tsc", "vitest", "eslint"))
            if "session" in names:
                projects["session"] = projects.pop("nativebuild")
        elif names == SESSION_ONLY:
            projects, npm = {"session": first}, app.npm_cli()
        else:
            reference = "previous" if previous is not None else "nativebuild"
            projects, npm = {reference: first, "session": root / "session"}, app.npm_cli()
            clone(first, projects["session"])
        tools = [*dict.fromkeys(binaries.values()), node, npm]
        hashes = [digest(tool) for tool in tools]
        graphs = {name: verify_type_graph.install(project) for name, project in projects.items()} if type_graph else {}
        envs = {}
        for name, project in projects.items():
            verify_suite.install(project, suite_files)
            require_cold_typecheck(project)
            require_cold_vitest(project)
            require(verification_tools(project) == dict(node=node, npm=npm), "Unexpected verification tools")
            env = envs[name] = app.focused_env(node, root, name, "verify")
            if name in RELEASES:
                if vitest_timings or stage_timings:
                    env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
                env["NATIVEBUILD_HOME"] = str(root / f"{name}-state")
            elif name != "nativebuild":
                env.update(NODE_COMPILE_CACHE=str(project / app.fixture.NODE_CACHE),
                           NATIVEBUILD_HOME=str(root / f"{name}-state"))

        hosts = {}
        for name in names:
            if name in RELEASES:
                host = VerifySession(binaries[name], projects[name], envs[name], limits[name], TIMEOUT,
                                     threads=threads if name == "session" else previous_threads,
                                     native_imports=uses_native_imports(name, native_imports, prime_vitest),
                                     prime_vitest=prime_vitest if name == "session" else prime_previous,
                                     suite_files=suite_files,
                                     share_typescript=share_typescript if name == "session" else share_previous)
                hosts[name] = stack.enter_context(host)
        exports, sources, seen = {}, set(), set()
        build_ids = {name: set() for name in names}
        for phase, index, runners in sequence:
            rows, outputs = [], []
            error = phase == "error"
            version = index if phase in ("error", "repair") else 0
            value = str(10000 + index) if error else f'"{version:03d}"'
            for name in runners:
                exe, project, env = binaries[name], projects[name], envs[name]
                session = hosts.get(name)
                state = Path(env["NATIVEBUILD_HOME"]) if session or name == "nativebuild" else None
                if phase != "warm":
                    quick_types.edit(project / quick_types.PROBE, value)
                require((project / ".next/cache").is_dir() == (phase != "cold"), "Unexpected build cache state")
                plan, inspection = in_place.inspect(exe, project, env, in_place.VERIFY, timeout=TIMEOUT)
                if error:
                    if vitest_timings:
                        require(not marker_path.exists(), "Stale Vitest worker output")
                    before = snapshot(project, state, exports[name])
                    if session:
                        row, _ = session.request(phase, plan)
                    else:
                        row = run_failure(exe, node, npm, project, env, limits[name], name, plan, seen, TIMEOUT)
                    require(before == snapshot(project, state, exports[name]), "Failure changed the last good build")
                    if vitest_timings:
                        require(not marker_path.exists(), "Vitest ran after a failing type check")
                else:
                    row, exports[name] = verify(exe, node, npm, project, env, name, plan, seen, phase, version,
                                                state, root, session, generated=graphs.get(name), threads=threads,
                                                workers=limits[name], suite_files=suite_files,
                                                native_imports=uses_native_imports(name, native_imports, prime_vitest))
                    marker = app.fixture.regular(project / ".next/BUILD_ID")
                    require(marker.strip() and marker not in build_ids[name]
                            and marker == app.fixture.regular(exports[name] / ".next/BUILD_ID"),
                            "Missing, repeated or mismatched build ID")
                    build_ids[name].add(marker)
                    if compiler_timings and phase == "cold":
                        row["typescript_program_ms"] = verify_compiler_probe.read(
                            compiler_marker, row["stages_ms"]["typecheck"])
                    if trace_ids is not None:
                        raw = app.fixture.regular(project / ".next/trace-build")
                        parts = {} if next_typescript else None
                        row["next_build_ms"] = parse_build_trace(raw, row["stages_ms"]["build"], trace_ids,
                                                                 typescript=parts)
                        if parts is not None:
                            row["next_typescript_ms"] = parts
                    outputs.append(build(project, False))
                    if vitest_timings:
                        worker = verify_worker_probe.read(marker_path, workers, suite_files, native_imports)
                        command_ms = row["vitest_timings_ms"]["vitest"]
                        require(worker["total"] <= command_ms, "Worker timings exceed the Vitest command")
                        row["worker_timings_ms"] = worker
                check_probe(project, project / (".next/cache/.tsbuildinfo" if state else "tsconfig.tsbuildinfo"),
                            "../../" if state else "./", graphs.get(name))
                row["cache_files"] = app.fixture.node_cache_files(project / app.fixture.NODE_CACHE)
                require(in_place.inspect(exe, project, env, in_place.VERIFY, timeout=TIMEOUT)[0] == plan,
                        "Verification changed the reviewed inputs")
                row.update(phase=phase, round=index, runner=name, source_hash=plan["source_hash"],
                           workers=limits[name], suite_files=suite_files)
                if not state:
                    row["inspect_ms"] = 0
                elif not session:
                    row["inspect_ms"] = inspection["wall_ms"]
                    if not inspection["samples"]:
                        row["unsampled"].append("inspect")
                    row["samples"] = inspection["samples"] + [
                        dict(s, elapsed_ms=s["elapsed_ms"] + row["inspect_ms"]) for s in row["samples"]]
                    row["missed_samples"] += inspection["missed_samples"]
                    row["wall_ms"] += row["inspect_ms"]
                    if error:
                        row["first_error_ms"] += row["inspect_ms"]
                require(row["samples"], "Missing process-tree samples")
                rows.append(row)
            source_hash = rows[0]["source_hash"]
            require(all(r["source_hash"] == source_hash for r in rows), "Different reviewed sources")
            require((source_hash in sources) == (phase == "warm"), "Unexpected repeated or changed source")
            sources.add(source_hash)
            if error:
                require(len({r["diagnostic"] for r in rows}) == 1, "Different TypeScript diagnostics")
            else:
                require(all(output == outputs[0] for output in outputs), "Different routes or public assets")
            yield from rows
        if hosts:
            control = sequence[0][1]
            if idle:
                with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                    windows = {name: pool.submit(host.idle, idle) for name, host in hosts.items()}
                    for name, future in windows.items():
                        observation = future.result()
                        require(observation["samples"], "Missing idle samples")
                        yield dict(phase="idle", round=control, runner=name, unsampled=[], **observation)
            stack.close()
            for name, host in hosts.items():
                yield dict(phase="exit", round=control, runner=name,
                           unsampled=[] if host.teardown["samples"] else ["exit"], **host.teardown)
        require([digest(tool) for tool in tools] == hashes, "Tool changed during comparison")


def report(rows, stream, runners=RUNNERS):
    """Match commands within each round before adding the failure and repair times."""
    groups = {}
    totals = dict.fromkeys(runners, 0)
    for row in rows:
        if row["phase"] == "idle":
            continue
        totals[row["runner"]] += row["wall_ms"]
        if row["phase"] == "exit":
            continue
        key = row["runner"], row["round"]
        group = groups.setdefault(row["phase"], {})
        require(key not in group, "Repeated runner and round")
        group[key] = row["wall_ms"]
        if row["phase"] == "error":
            groups.setdefault("diagnostic", {})[key] = row["first_error_ms"]
    errors, repairs = groups["error"], groups["repair"]
    require(errors.keys() == repairs.keys(), "Unmatched failure and repair")
    groups["cycle"] = {key: errors[key] + repairs[key] for key in errors}
    if "session" in runners:
        print("Active ms including shutdown, excluding idle time", file=stream)
        for name in runners:
            print(f"{name:13} {totals[name]:12.1f}", file=stream)
    labels = {"node": "Node", "npm": "npm", "nativebuild": "NativeBuild", "session": "Session", "previous": "Previous"}
    *references, candidate = runners
    header = f"{'Median ms':13}" + "".join(f" {labels[name]:>12}" for name in runners)
    if references:
        header += "   Wins vs " + " / ".join(labels[name] for name in references)
    print(header, file=stream)
    for phase in ("cold", "warm", "diagnostic", "error", "repair", "cycle"):
        values = groups[phase]
        indices = sorted({index for _, index in values})
        require(len(values) == len(indices) * len(runners), "Incomplete runner group")
        medians = [median(values[name, i] for i in indices) for name in runners]
        line = f"{phase:13}" + "".join(f" {ms:12.1f}" for ms in medians)
        if references:
            wins = [sum(values[candidate, i] < values[name, i] for i in indices) for name in references]
            line += "   " + "  ".join(f"{n}/{len(indices)}" for n in wins)
        print(line, file=stream)


def report_memory(peaks, stream):
    for name, rows in peaks.items():
        def summarize(values):
            present = [v for v in values if v is not None]
            value = f"{median(present) / 2**20:.1f}" if present else "unavailable"
            return f"{value} ({len(present)}/{len(rows)})"

        builds = [r["build_peak"] or {} for r in rows]
        compiler = summarize(r["compiler_peak"] for r in rows)
        total = summarize(b.get("rss_bytes") for b in builds)
        overlap = summarize(b.get("compiler_rss_bytes") for b in builds)
        print(f"{name} median repair peaks in MiB (observed/total): compiler {compiler}, "
              f"build window {total}, compiler at build peak {overlap}", file=stream)
        parts = [b.get("build_processes") or {} for b in builds]
        parent = summarize(b.get("next_rss_bytes") for b in parts)
        descendants = summarize(b.get("descendants_rss_bytes") for b in parts)
        largest = summarize(b.get("largest_descendant_rss_bytes") for b in parts)
        print(f"{name} median MiB at the same build peak (observed/total): Next parent {parent}, "
              f"descendants {descendants}, largest descendant {largest}", file=stream)


def report_failures(rows, runners, stream):
    for name in runners:
        if name not in RELEASES:
            continue
        errors = [r for r in rows if r["runner"] == name and r["phase"] == "error"]
        spans = [r["failed_typecheck_timings_ms"] for r in errors if r["failed_typecheck_timings_ms"]]
        if not spans and name == "previous":
            print("previous failed type check timings unavailable", file=stream)
            continue
        require(spans and len(spans) == len(errors), "Missing failed type check timings")
        lint = median(r["stages_ms"]["lint"] for r in errors)
        parts = ", ".join(f"{key} {median(s[key] for s in spans):.1f}"
                          for key in ("typegen", "dispatch_to_error", "tsc", "after_error"))
        print(f"{name} failed edits ({len(errors)}), median ms: lint {lint:.1f}, {parts}", file=stream)


def report_next_timings(rows, runners, stream, *, field="next_build_ms"):
    label = "Next.js timings" if field == "next_build_ms" else "Next.js TypeScript probe"
    print(f"{label} in ms (median per phase)", file=stream)
    for phase in ("cold", "warm", "repair"):
        for runner in runners:
            parts = [r[field] for r in rows if r["runner"] == runner and r["phase"] == phase]
            values = ", ".join(f"{key} {median(p[key] for p in parts):.1f}" for key in parts[0])
            print(f"{runner} {phase} ({len(parts)}): {values}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--rounds", type=int,
                        help="Pairs per runner (default 6), in groups of six or two with --one-shot or --previous. "
                             "Use 1 to 999 with --session-only (default 1)")
    parser.add_argument("--fresh", action="store_true", help="Repeat cold and warm builds on new copies for each pair")
    parser.add_argument("--reverse-order", action="store_true",
                        help="Reverse the runner schedules across fresh rounds while keeping the same edits")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--session", action="store_true", help="Use verify-session for the NativeBuild runner")
    mode.add_argument("--session-only", action="store_true", help="Profile verify-session without comparison runners")
    reference = parser.add_mutually_exclusive_group()
    reference.add_argument("--one-shot", action="store_true", help="Compare --session only with one-shot NativeBuild")
    reference.add_argument("--previous", type=Path, help="Compare two verify-session binaries on separate copies")
    parser.add_argument("--idle", type=int, default=0, help="Seconds to sample each session after its final request")
    parser.add_argument("--next-timings", action="store_true",
                        help="Read the fixture's Next.js phase timings after each successful build")
    parser.add_argument("--next-typescript", action="store_true",
                        help="Instrument Next.js in the disposable --session-only copy to time both tsc calls. "
                             "Includes --next-timings")
    parser.add_argument("--share-typescript", action="store_true",
                        help="Require the candidate verification session to share its compiler with Next.js")
    parser.add_argument("--share-previous", action="store_true",
                        help="Also require compiler sharing in the --previous session")
    parser.add_argument("--type-graph", action="store_true",
                        help="Include 273 TypeScript modules in the checked and served route")
    parser.add_argument("--threads", action="store_true",
                        help="Use isolated Vitest threads for the session, direct Node and npm. "
                             "A --previous session keeps forks unless --previous-threads is set")
    parser.add_argument("--previous-threads", action="store_true",
                        help="Also use isolated threads for the --previous session")
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=WORKERS,
                        help="Vitest workers per runner (default 2)")
    parser.add_argument("--previous-workers", type=int, choices=range(1, 5),
                        help="Override the worker count only for the --previous session")
    parser.add_argument("--expanded", action="store_true",
                        help="Run 246 tests across 12 files importing 282 generated JavaScript modules")
    parser.add_argument("--native-imports", action="store_true",
                        help="Use native imports with --threads for the candidate, direct Node and npm")
    parser.add_argument("--prime-vitest", action="store_true",
                        help="Prime Vitest on the candidate's cold verification. A --previous session also uses "
                             "native imports and skips priming unless --prime-previous is set")
    parser.add_argument("--prime-previous", action="store_true",
                        help="Also prime Vitest in the --previous session for a matched release comparison")
    parser.add_argument("--vitest-timings", action="store_true",
                        help="Trace worker lifetimes and time to build dispatch in a disposable --session-only copy")
    parser.add_argument("--compiler-timings", action="store_true",
                        help="Trace the initial TypeScript import and program in a disposable shared session")
    parser.add_argument("--stage-timings", action="store_true",
                        help="Enable built-in stage clocks for verification sessions without JavaScript probes")
    args = parser.parse_args()
    require(sys.platform == "darwin", "Use macOS for the quick app comparison")
    require(not args.prime_previous or (args.previous and args.prime_vitest),
            "Use --prime-previous with --previous and --prime-vitest")
    require(not args.prime_vitest or ((args.session or args.session_only) and args.share_typescript
            and args.threads and args.native_imports),
            "Use --prime-vitest with --session or --session-only and --share-typescript --threads --native-imports")
    require(not (args.prime_vitest and args.previous) or (args.previous_threads and args.share_previous),
            "Use --prime-vitest and --previous with --previous-threads --share-previous")
    require(not args.share_typescript or args.session or args.session_only,
            "Use --share-typescript with --session or --session-only")
    require(not (args.share_typescript and args.next_typescript),
            "Cannot combine --share-typescript with --next-typescript")
    require(not args.share_previous or (args.share_typescript and args.previous),
            "Use --share-previous with --share-typescript and --previous")
    require(not args.threads or ((args.session or args.session_only) and not args.one_shot),
            "Use --threads with --session or --session-only, without --one-shot")
    require(not args.previous_threads or (args.previous and args.threads),
            "Use --previous-threads with --previous and --threads")
    require(args.previous_workers is None or args.previous, "Use --previous-workers with --previous")
    require(not args.native_imports or args.threads, "Use --native-imports with --threads")
    require(not args.vitest_timings or (args.session_only and args.threads and not args.next_typescript),
            "Use --vitest-timings with --session-only --threads, without --next-typescript")
    require(not args.compiler_timings or (args.session_only and args.share_typescript and not args.vitest_timings),
            "Use --compiler-timings with --session-only --share-typescript, without --vitest-timings")
    require(not args.stage_timings or ((args.session or args.session_only)
            and not (args.vitest_timings or args.compiler_timings or args.next_typescript)),
            "Use --stage-timings with --session or --session-only and without JavaScript probes")
    require(not (args.previous and args.native_imports) or args.previous_threads,
            "Use --previous-threads to compare native imports with the same pool")
    require(not args.next_typescript or args.session_only, "Use --next-typescript only with --session-only")
    require(args.session or not (args.one_shot or args.previous), "Use --session with --one-shot or --previous")
    require(args.session or args.session_only or not args.idle, "Use --session or --session-only with --idle")
    require(0 <= args.idle < 120, "Use 0 to 119 idle seconds")
    runners = SESSION if args.session else RUNNERS
    if args.session_only:
        runners = SESSION_ONLY
    elif args.one_shot or args.previous:
        runners = RELEASES if args.previous else PAIRED
    if args.rounds is None:
        args.rounds = 1 if args.session_only else 6
    groups = schedules(args.rounds, args.fresh, runners, reverse_order=args.reverse_order)
    previous = app.executable(args.previous) if args.previous else None
    with redirect_stdout(io.StringIO()):
        source = app.fixture.prepare(offline=True)
    started = time.monotonic()
    timings = []
    peaks = {}
    trace_ids = set() if args.next_timings or args.next_typescript else None
    for sequence in groups:
        for row in trials(args.binary, source, sequence, args.idle, previous, trace_ids,
                          next_typescript=args.next_typescript, share_typescript=args.share_typescript,
                          share_previous=args.share_previous, type_graph=args.type_graph, threads=args.threads,
                          previous_threads=args.previous_threads, workers=args.workers,
                          previous_workers=args.previous_workers, suite_files=12 if args.expanded else 2,
                          native_imports=args.native_imports, vitest_timings=args.vitest_timings,
                          compiler_timings=args.compiler_timings, stage_timings=args.stage_timings,
                          prime_vitest=args.prime_vitest, prime_previous=args.prime_previous):
            if args.reverse_order:
                row["reverse_order"] = True
            if args.stage_timings:
                row["stage_timings"] = True
                if row["runner"] in RELEASES and row["phase"] in ("cold", "warm", "repair"):
                    require("vitest_timings_ms" in row, "Missing verification stage clocks")
            if args.compiler_timings:
                row["typescript_program_probe"] = True
            if args.vitest_timings:
                row["vitest_probe"] = True
            if args.threads and (row["runner"] != "previous" or args.previous_threads):
                row["threads_requested"] = True
                if row["phase"] in ("cold", "warm", "repair"):
                    require(row.get("pool") == "threads", "Missing threaded Vitest result")
                    native = uses_native_imports(row["runner"], args.native_imports, args.prime_vitest)
                    require(row.get("native_imports", False) is native, "Unexpected Vitest module runner")
            if args.type_graph:
                row["type_graph"] = True
            if ((args.share_typescript and row["runner"] == "session")
                    or (args.share_previous and row["runner"] == "previous")):
                row["share_typescript"] = True
            if args.next_typescript:
                row["next_typescript_probe"] = True
            if row["runner"] in RELEASES and row["phase"] == "repair":
                rss = (s["compiler_rss_bytes"] for s in row["samples"] if s["compiler_rss_bytes"] is not None)
                peaks.setdefault(row["runner"], []).append(
                    dict(compiler_peak=max(rss, default=None), build_peak=row["build_peak"]))
            timings.append({key: row.get(key) for key in
                            ("runner", "phase", "round", "wall_ms", "first_error_ms", "next_build_ms",
                             "next_typescript_ms", "stages_ms", "failed_typecheck_timings_ms")})
            print(json.dumps(dict(row, fresh=args.fresh)), flush=True)
    app.fixture.validate(source)
    failures = sum(row["phase"] == "error" for row in timings)
    builds = sum(row["phase"] in ("cold", "warm", "repair") for row in timings)
    require(failures == len(runners) * args.rounds and builds == failures + 2 * len(runners) * len(groups),
            "Incomplete comparison")
    for name in set(runners).intersection(RELEASES):
        for phase in ("exit", "idle"):
            expected = [group[0][1] for group in groups] if phase == "exit" or args.idle else []
            observed = [r["round"] for r in timings if r["runner"] == name and r["phase"] == phase]
            require(observed == expected, "Incomplete session observations")
    failure_label = "failure" if failures == 1 else "failures"
    print(f"Verified {failures} expected type {failure_label} and {builds} builds over HTTP "
          f"in {time.monotonic() - started:.2f} s including copies and cleanup, excluding fixture preparation",
          file=sys.stderr)
    report(timings, sys.stderr, runners)
    report_memory(peaks, sys.stderr)
    if args.stage_timings:
        report_failures(timings, runners, sys.stderr)
    if trace_ids is not None:
        report_next_timings(timings, runners, sys.stderr)
    if args.next_typescript:
        report_next_timings(timings, runners, sys.stderr, field="next_typescript_ms")


if __name__ == "__main__":
    main()
