"""Publish only aggregate data from completed, matched comparisons."""
from datetime import date
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
from statistics import median
import tempfile


LOG = Path(__file__).resolve().parents[1] / "docs" / "benchmarks.md"
MARKER = "<!-- workflow history -->"
APPLICATION_MARKER = "<!-- application history -->"
TRUSTED_MARKER = "<!-- trusted history -->"
TYPECHECK_CLOCKS = ("typegen", "tsc", "validate", "restore", "publish", "handoff")
VITEST_CLOCKS = ("vitest", "recheck", "report")
ROUTES = {"node": "Direct Node", "tuned": "Direct Node, 2 workers",
          "baseline": "Previous CLI, 2 workers", "candidate": "NativeBuild, 2 workers"}


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Missing or invalid benchmark value")
    return value


def resources(sample, key, scale=1):
    low, middle, high = (number(sample[key][k]) / scale for k in ("low", "median", "peak"))
    if sample["count"] < 1 or not 0 <= low <= middle <= high:
        raise ValueError("Invalid resource samples")
    return f"{low:.1f} / {middle:.1f} / {high:.1f}"


def entry(report, build, day):
    runs = report["runs"]
    if (build not in ("homebrew", "standalone") or type(runs) is not int or runs < 20
            or report["schema_version"] != 1 or "failure" in report
            or not report["candidate_inline"] or not report["matched_baseline"]
            or report["target"] != "tuned" or report["verdict"] != report["against"]["tuned"]
            or report["workers_by_route"] != dict(node=None, tuned=2, baseline=2, candidate=2)
            or not re.fullmatch(r"v\d+\.\d+\.\d+", report["node"])):
        raise ValueError("Expected a complete matched two-worker comparison")
    prior, current = (report["sha256"][r] for r in ("baseline", "candidate"))
    if not all(re.fullmatch("[a-f0-9]{64}", s) for s in (prior, current)):
        raise ValueError("Invalid release fingerprint")
    lines = [
        f"### {day.isoformat()} · {build.capitalize()} Node {report['node']} · {runs} pairs",
        "",
        f"Release binaries `{prior[:12]}` → `{current[:12]}` · 8 fresh, {runs} warm and {runs} edited checks per route.",
        "",
        "| Route | Fresh | Warm | Warm p95 | Edited | CPU % low / median / peak | RSS MiB low / median / peak |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for key, name in ROUTES.items():
        fresh, warm, edit = (report["summary"][m][key]["wall_ms"] for m in ("fresh", "warm", "edited"))
        if [v["count"] for v in (fresh, warm, edit)] != [8, runs, runs]:
            raise ValueError("Incomplete timing samples")
        sample = report["resources"][key]
        lines.append(f"| {name} | {number(fresh['median']):.1f} | {number(warm['median']):.1f} | "
                     f"{number(warm['p95']):.1f} | {number(edit['median']):.1f} | "
                     f"{resources(sample, 'cpu_pct')} | {resources(sample, 'rss_bytes', 1024**2)} |")
    lines.extend(["", "| Reference | Warm difference, ms | Edited difference, ms | NativeBuild |",
                  "| --- | ---: | ---: | --- |"])
    for key in ("tuned", "node", "baseline"):
        outcome = report["against"][key]
        if outcome not in ("faster", "slower", "inconclusive"):
            raise ValueError("Invalid comparison outcome")
        changes = []
        for mode in ("warm", "edited"):
            stats = report["comparisons"][mode][key]["wall_delta_ms"]
            low, high = map(number, stats["median_ci95"])
            if stats["count"] != runs or low > high:
                raise ValueError("Invalid paired timing samples")
            changes.append(f"{number(stats['median']):+.2f} ({low:+.2f} to {high:+.2f})")
        lines.append(f"| {ROUTES[key]} | {changes[0]} | {changes[1]} | {outcome} |")
    elevated = any(report[k][0] != "1" for k in ("host_before", "host_after"))
    lines.extend(["", "Elevated memory pressure was observed at a measurement boundary." if elevated else
                  "Memory pressure was normal at both measurement boundaries."])
    return "\n".join(lines)


def record(report, build, path=LOG):
    append(report, entry(report, build, date.today()), MARKER, path)


def p95_ms(stats):
    return "—" if stats["p95"] is None else f"{number(stats['p95']):,.1f}"


def record_application(report, build, path=LOG):
    from measure_scheduler import distribution
    from measure_speed import order
    from process_usage import usage

    compiler = report["task"] == "build-reuse-compiler"
    misses = report["task"] == "build-reuse"
    sources = set()
    rounds, rows = report["rounds"], report["runs"]
    prior, current = (report["sha256"][r] for r in ("baseline", "nativebuild"))
    if (build not in ("homebrew", "standalone") or report["task"] != "build" and not (compiler or misses) or "failure" in report
            or report["edit_route"] is not True or report["edit_asset"] is not False
            or not valid_rounds(rounds) or len(rows) != rounds * 3 or report["interval_ms"] != 100
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", report["node"])
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", report["next"])
            or prior == current or not all(re.fullmatch("[a-f0-9]{64}", s) for s in (prior, current))):
        raise ValueError("Expected a complete matched Next.js build comparison")

    runners = {"npm": "npm", "baseline": "previous CLI", "nativebuild": "NativeBuild"}
    by_runner = {name: [] for name in runners}
    for i in range(rounds):
        group = rows[3 * i:3 * i + 3]
        if [r["runner"] for r in group] != order(["npm", "nativebuild", "baseline"], i):
            raise ValueError("Missing or out-of-order build")
        result = group[0]["result"]
        if number(result["routes"]) < 1 or number(result["public"]) < 0:
            raise ValueError("Invalid build output counts")
        expected = hashlib.sha256(f"NativeBuild route {i:08d}".encode()).hexdigest()
        if misses or compiler:
            source = group[0].get("source_hash", "")
            output = group[0].get("output_sha256", "")
            if (not re.fullmatch("[a-f0-9]{64}", source) or not re.fullmatch("[a-f0-9]{64}", output)
                    or source in sources or any(r.get("source_hash") != source or r.get("output_sha256") != output
                                                or r.get("http_verified") is not True for r in group)):
                raise ValueError("Expected distinct edits with verified output and live HTTP responses")
            sources.add(source)
        for row in group:
            name = row["runner"]
            if (row["pair"] != i + 1 or row["returncode"] != 0 or row["reused"] is not False
                    or row["response_sha256"] != expected or row["result"] != result
                    or not row["samples"] or number(row["wall_ms"]) <= 0 or number(row["inspect_ms"]) < 0
                    or number(row["total_ms"]) != row["wall_ms"] + row["inspect_ms"]
                    or (name != "npm" and row["cache_restored"] is not (i > 0))):
                raise ValueError("Expected fresh builds of the current edit with matching cache state")
            if (compiler or misses) and name != "npm":
                if compiler and "lookup_ms" in row:
                    raise ValueError("Unexpected artifact cache lookup")
                if (misses and number(row.get("lookup_ms")) < 0) or ("swc_restored" in row and (
                        type(row["swc_restored"]) is not bool or not i and row["swc_restored"])):
                    raise ValueError("Invalid cache lookup or compiler evidence")
            by_runner[name].append(row)

    lines = [
        f"### {date.today()} · {build.capitalize()} Node {report['node']} · Next.js {report['next']} · {rounds} rounds",
        "",
        f"- Previous CLI SHA-256 `{prior}`",
        f"- NativeBuild SHA-256 `{current}`",
        "",
        "Each round built a changed TypeScript route. Both CLIs restored the Next.js build cache after the first build. "
        "Times are medians in ms. Totals include CLI inspection and cleanup. Process-tree samples include inspection "
        "when it lasts a full 100 ms interval. npm has no phase trace."
        + (" All runners used a sandbox profile." if report["sandboxed"] else ""),
        "",
        "| Round and runner | Total | Prepare | Execute | Publish | Cleanup | CPU % low / median / peak | RSS MiB low / median / peak | Total p95 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, selection in (("First", slice(1)), (f"{rounds - 1} edits", slice(1, None))):
        for name, title in runners.items():
            subset = by_runner[name][selection]
            samples = [s for r in subset for s in r["inspect_samples"] + r["samples"]]
            if any(number(s[k]) < 0 for s in samples for k in ("cpu_pct", "rss_bytes")):
                raise ValueError("Invalid process-tree sample")
            stats = dict(count=len(samples), **usage(samples))
            total = distribution(r["total_ms"] for r in subset)
            times = [f"{total['median']:,.1f}"]
            for phase in ("prepare", "execute", "publish", "cleanup"):
                values = [number(r["phases_ms"][phase]) for r in subset if name != "npm"]
                if values and min(values) < 0:
                    raise ValueError("Invalid build phase timing")
                times.append(f"{median(values):,.1f}" if values else "—")
            lines.append(f"| {label} · {title} | {' | '.join(times)} | {resources(stats, 'cpu_pct')} | "
                         f"{resources(stats, 'rss_bytes', 1024**2)} | {p95_ms(total)} |")
    if compiler or misses:
        mode = ("The candidate ran `build --reuse-compiler`. The previous CLI ran a regular isolated build."
                if compiler else "Every `build --reuse` request missed the artifact cache.")
        lines.extend(["", mode + " All three exports passed a loopback HTTP check after each build."])
        for key in ("baseline", "nativebuild"):
            series = by_runner[key]
            if any("swc_restored" in row for row in series):
                count = sum(r.get("swc_restored", False) for r in series[1:])
                lines.append(f"The {runners[key]} runner restored the private SWC package on {count}/{rounds - 1} edits.")
    changes = []
    for reference in ("baseline", "npm"):
        delta = median(b["total_ms"] - a["total_ms"] for a, b in
                       zip(by_runner[reference][1:], by_runner["nativebuild"][1:]))
        changes.append(f"{delta:+,.1f} ms against {runners[reference]}")
    lines.extend(["", "Paired median change in edited total time for NativeBuild was " + " and ".join(changes) + "."])
    append(report, "\n".join(lines), APPLICATION_MARKER, path)


def valid_rounds(rounds):
    return type(rounds) is int and rounds >= 7 and (rounds - 1) % 6 == 0


def valid_order_seed(seed):
    return type(seed) is int and seed >= 0


def validate_typecheck_timings(rows, verify):
    present = {}
    for row in rows:
        runner = row["runner"]
        timed = "typecheck_timings_ms" in row
        if present.setdefault(runner, timed) != timed:
            raise ValueError("Incomplete typecheck timings for a trusted runner")
        if not timed:
            continue
        timings = row["typecheck_timings_ms"]
        native = runner == "nativebuild"
        keys = TYPECHECK_CLOCKS if native else TYPECHECK_CLOCKS[:2]
        if (not verify or runner not in ("nativebuild", "node") or not isinstance(timings, dict)
                or timings.keys() != set(keys) or any(number(value) < 0 for value in timings.values())):
            raise ValueError("Invalid trusted typecheck timings")
        # NativeBuild truncates stage times to milliseconds and also checks source approval.
        stages = row["stages_ms"]
        elapsed = sum(timings[key] for key in keys if key != "handoff")
        if (elapsed > stages["typecheck"] + 1 or not native and elapsed < stages["typecheck"] - 1
                or native and timings["handoff"] > stages["build"] + 1):
            raise ValueError("Typecheck timings disagree with verification stages")


def validate_vitest_timings(rows, verify):
    if not any("vitest_timings_ms" in row for row in rows):
        return
    for row in rows:
        native = row["runner"] == "nativebuild"
        if not verify or ("vitest_timings_ms" in row) != native:
            raise ValueError("Expected Vitest timings only on every NativeBuild verification")
        if native:
            timings = row["vitest_timings_ms"]
            if (not isinstance(timings, dict) or timings.keys() != set(VITEST_CLOCKS)
                    or any(number(value) < 0 for value in timings.values())
                    or math.fsum(timings.values()) >= row["stages_ms"]["test"] + 1):
                raise ValueError("Invalid trusted Vitest timings")


def trusted_summary(report, build):
    """Rebuild the public aggregates from the validated private rounds."""
    from measure_in_place import RUNNERS, TASK, VERIFY, VERIFY_STAGES, round_schedule, summarize
    from measure_scheduler import PHASES

    def fingerprint(value):
        return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value)

    def counts(*values):
        return all(type(n) is int and n >= 0 for n in values)

    rounds, rows = report["rounds"], report["runs"]
    verify, workers = report["task"] == VERIFY, report["workers"]
    valid_workers = counts(workers) and workers in range(1, 5) if verify else workers is None
    runners = RUNNERS + ("node",)
    if (build not in ("homebrew", "standalone") or report["task"] not in (TASK, VERIFY)
            or "failure" in report or not valid_rounds(rounds) or len(rows) != rounds * len(runners)
            or report.get("include_node") is not True or report.get("probe_http") is not True
            or type(report["warm"]) is not bool or type(report["npm_compile_cache"]) is not bool
            or not valid_workers or report["interval_ms"] != 100
            or not all(fingerprint(report["sha256"][r]) for r in runners)
            or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", report["node"])
            or not all(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", report[k]) for k in ("npm", "next"))):
        raise ValueError("Expected a complete three-way trusted comparison with HTTP checks")
    phase_keys = {key.removesuffix("_ns") for key in PHASES}
    sources = set()
    seed = report.get("order_seed")
    if "order_seed" in report and (not valid_order_seed(seed) or report["warm"]):
        raise ValueError("Invalid trusted order seed")
    for i, (edit, sequence) in enumerate(round_schedule(runners, rounds, report["warm"], seed)):
        group = rows[3 * i:3 * i + 3]
        source, output, result = (group[0][key] for key in ("source_hash", "output_sha256", "result"))
        if ([r["runner"] for r in group] != list(sequence) or not fingerprint(source)
                or not fingerprint(output) or (source in sources) != (report["warm"] and i > 0)
                or not counts(result["routes"], result["public"]) or not result["routes"]
                or ("tests" in result) != verify):
            raise ValueError("Invalid runner order, source or build evidence")
        sources.add(source)
        if verify:
            tests = result["tests"]
            if (not fingerprint(tests["identity_sha256"]) or not tests["passed"] or tests["failed"]
                    or not counts(*(tests[k] for k in ("total", "passed", "failed", "skipped", "todo", "files")))
                    or not tests["files"] or tests["total"] != tests["passed"] + tests["skipped"] + tests["todo"]):
                raise ValueError("Invalid verification result")
        expected = hashlib.sha256(f"NativeBuild route {edit:08d}".encode()).hexdigest()
        for row in group:
            native = row["runner"] == "nativebuild"
            if seed is None and "edit" in row:
                raise ValueError("Unexpected edit index without a trusted order seed")
            if seed is not None and (type(row.get("edit")) is not int or row["edit"] != edit):
                raise ValueError("Invalid trusted edit index")
            if (type(row["pair"]) is not int or row["pair"] != i + 1 or row["returncode"] != 0
                    or row.get("http_verified") is not True or row["response_sha256"] != expected
                    or row["source_hash"] != source
                    or row["output_sha256"] != output or row["result"] != result
                    or row["workers"] != workers
                    or row.get("compile_cache_requested") is not (native or report["npm_compile_cache"])
                    or row.get("isolated_cache") is not True or row.get("workspace_cache_present") is not (i > 0)
                    or native and (row.get("reused") is not False or row["children"] != (5 if verify else 1)
                                   or verify and row.get("typecheck_cache_restored") is not (i > 0))):
                raise ValueError("Mismatched outputs, tests or cache state in trusted comparison")
            if verify and any(number(row["stages_ms"][key]) < 0 for key in VERIFY_STAGES):
                raise ValueError("Invalid verification stage timing")
            inspection, wall = number(row["inspect_ms"]), number(row["wall_ms"])
            if native:
                phases = row.get("phases_ms")
                if (not isinstance(phases, dict) or phases.keys() != phase_keys
                        or any(number(value) < 0 for value in phases.values())
                        or math.fsum(phases.values()) > wall + 1e-6):
                    raise ValueError("Invalid trusted phase timings")
            elif "phases_ms" in row:
                raise ValueError("Unexpected scheduler timings for a reference runner")
            if (wall <= 0 or inspection < 0 or (inspection > 0) != native
                    or number(row["total_ms"]) != inspection + wall or not row["samples"]
                    or not counts(row["missed_samples"], row["inspect_missed_samples"])
                    or not native and (row["inspect_samples"] or row["inspect_missed_samples"])
                    or any(number(s[k]) < 0 for s in row["samples"] + row["inspect_samples"]
                           for k in ("cpu_pct", "rss_bytes"))):
                raise ValueError("Incomplete trusted timing or resource samples")
    validate_typecheck_timings(rows, verify)
    validate_vitest_timings(rows, verify)
    measured = dict(warm=report["warm"], runs=rows)
    summarize(measured, runners)
    if any(measured[key] != report.get(key) for key in ("summary", "comparisons", "node_comparisons")):
        raise ValueError("Trusted comparison summary does not match the measured rounds")
    return measured


def typecheck_table(rows, runners, period):
    if not any("typecheck_timings_ms" in row for row in rows):
        return []
    repeats = len(rows) // len(runners) - 1
    lines = ["", "Median times in ms. npm reports only the combined typecheck. Child clocks exclude approval. "
             "NativeBuild counts handoff in the build stage. A dash means no separate measurement.",
             "", "| Round and runner | Typecheck | Typegen | tsc | Validate | Restore | Publish | Build handoff |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, subset in (("First", rows[:3]), (f"{repeats} {period}", rows[3:])):
        for runner, title in runners.items():
            group = [r for r in subset if r["runner"] == runner]
            total = median(r["stages_ms"]["typecheck"] for r in group)
            clocks = [r.get("typecheck_timings_ms", {}) for r in group]
            values = [f"{median(c[key] for c in clocks):,.3f}" if key in clocks[0] else "—"
                      for key in TYPECHECK_CLOCKS]
            lines.append(f"| {label} · {title} | {total:,.3f} | " + " | ".join(values) + " |")
    return lines


def vitest_table(rows, runners, period):
    if not any("vitest_timings_ms" in row for row in rows):
        return []
    repeats = len(rows) // len(runners) - 1
    lines = ["", "Median test timings in ms. NativeBuild measures the supervised Vitest process, "
             "checkout recheck and report read. Direct Node measures only the Vitest process. "
             "npm measures the full script. Other is the remaining stage time per run, floored at zero "
             "because NativeBuild truncates stage times to whole milliseconds.",
             "", "| Round and runner | Test stage | Vitest | Recheck | Report | Other |",
             "| --- | ---: | ---: | ---: | ---: | ---: |"]
    for label, subset in (("First", rows[:3]), (f"{repeats} {period}", rows[3:])):
        for runner, title in runners.items():
            group = [r for r in subset if r["runner"] == runner]
            total = median(r["stages_ms"]["test"] for r in group)
            values = [total if runner == "node" else None, None, None, None]
            if runner == "nativebuild":
                values = [median(r["vitest_timings_ms"][k] for r in group) for k in VITEST_CLOCKS]
                values.append(median(max(0, r["stages_ms"]["test"] - math.fsum(r["vitest_timings_ms"].values()))
                                     for r in group))
            cells = [f"{v:,.3f}" if v is not None else "—" for v in values]
            lines.append(f"| {label} · {title} | {total:,.3f} | " + " | ".join(cells) + " |")
    return lines


def record_trusted(report, build, path=LOG):
    try:
        measured = trusted_summary(report, build)
    except (KeyError, TypeError, IndexError) as error:
        raise ValueError("Incomplete trusted comparison evidence") from error
    workers = report["workers"]
    task = f"verification with {workers} Vitest worker{'s' if workers != 1 else ''}" if workers else "build"
    cache = "all runners" if report["npm_compile_cache"] else "NativeBuild only"
    period = "warm" if report["warm"] else "edited"
    schedule = ""
    if "order_seed" in report:
        schedule = (f" After the first round, seed {report['order_seed']} independently shuffled the edits "
                    "and each block of six runner orders.")
    lines = [
        f"### {date.today()} · Trusted {task} · {build.capitalize()} Node {report['node']} · "
        f"npm {report['npm']} · Next.js {report['next']}",
        "",
        f"NativeBuild `{report['sha256']['nativebuild'][:12]}` includes inspection and publication. "
        f"Separate checkouts requested the Node compile cache for {cache}. "
        f"All exports passed the untimed HTTP check. Process trees were sampled every 100 ms.{schedule}",
        "",
        "| Round and runner | Median total ms | CPU % low / median / peak | RSS MiB low / median / peak "
        "| Samples / missed | Unsampled commands | Total p95 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    runners = {"npm": "npm", "node": "Direct Node", "nativebuild": "NativeBuild"}
    repeats = report["rounds"] - 1
    for label, key in (("First", "first"), (f"{repeats} {period}", period)):
        for runner, title in runners.items():
            stats = measured["summary"][key][runner]
            usage = stats["usage_total"]
            lines.append(f"| {label} · {title} | {stats['total_ms']['median']:,.1f} | {resources(usage, 'cpu_pct')} | "
                         f"{resources(usage, 'rss_bytes', 1024**2)} | {usage['count']} / {usage['missed_samples']} | "
                         f"{stats['unsampled_commands']} | {p95_ms(stats['total_ms'])} |")
    lines.extend(["", "Selected NativeBuild timings in ms. Each column has its own median.",
                  "", "| NativeBuild round | Inspect | Prepare | Execute | Publish export | Cleanup |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"])
    for label, key in (("First", "first"), (f"{repeats} {period}", period)):
        stats = measured["summary"][key]["nativebuild"]
        values = [stats["inspect_ms"]["median"]]
        values.extend(stats["phases_ms"][k]["median"] for k in ("prepare", "execute", "publish", "cleanup"))
        lines.append(f"| {label} | " + " | ".join(f"{time:,.2f}" for time in values) + " |")
    rows = measured["runs"][3:]
    positions = [rows[i::3] for i in range(3)]
    by_order = ["", f"NativeBuild wins and paired median differences in total time on {period} rounds, grouped by "
                "whether it ran before or after the reference. "
                "Negative values favor NativeBuild. Ties count as rounds but never as wins.",
                "", "| Reference | Wins before | Before (ms) | Wins after | After (ms) |",
                "| --- | ---: | ---: | ---: | ---: |"]
    lines.extend(["", f"Median total ms by run position over {repeats} {period} rounds ({repeats // 3} per position). "
                  "Pairs compare runners in the same round.",
                  "", "| Runner | Ran first | Ran second | Ran third | NativeBuild faster | Tied |",
                  "| --- | ---: | ---: | ---: | ---: | ---: |"])
    for runner, title in runners.items():
        times = [median(r["total_ms"] for r in group if r["runner"] == runner) for group in positions]
        counts = "— | —"
        if runner != "nativebuild":
            before, after = [], []
            for group in zip(*positions):
                names = [row["runner"] for row in group]
                native, ref = names.index("nativebuild"), names.index(runner)
                changes = before if native < ref else after
                changes.append(group[native]["total_ms"] - group[ref]["total_ms"])
            deltas = before + after
            counts = f"{sum(d < 0 for d in deltas)}/{repeats} | {deltas.count(0)}/{repeats}"
            cells = [f"{sum(d < 0 for d in values)}/{len(values)} | {median(values):+,.1f}"
                     for values in (before, after)]
            by_order.append(f"| {title} | " + " | ".join(cells) + " |")
        lines.append(f"| {title} | " + " | ".join(f"{time:,.1f}" for time in times) + f" | {counts} |")
    lines.extend(by_order)
    if workers:
        lines.extend(typecheck_table(measured["runs"], runners, period))
        lines.extend(vitest_table(measured["runs"], runners, period))
        outcomes = [r["result"]["tests"] for r in report["runs"]]
        if all(row == outcomes[0] for row in outcomes):
            result = outcomes[0]
            lines.extend(["", f"All rounds matched {result['files']} test files and {result['total']} assertions "
                          f"with {result['passed']} passed, {result['skipped']} skipped and {result['todo']} todo."])
        else:
            lines.extend(["", "Test identities or outcomes varied between rounds. Each round matched across runners."])
    deltas = []
    for key, title in (("comparisons", "npm"), ("node_comparisons", "direct Node")):
        change = measured[key]["total_delta_ms"]
        delta = f"{number(change['median']):+,.1f} ms against {title}"
        if "median_ci95" in change:
            low, high = map(number, change["median_ci95"])
            delta += f" (95% CI {low:+,.1f} to {high:+,.1f} ms)"
        deltas.append(delta)
    lines.extend(["", f"NativeBuild’s paired median change on {period} rounds was " + " and ".join(deltas) + "."])
    append(report, "\n".join(lines), TRUSTED_MARKER, path)


def append(report, block, marker, path):
    # Never copy paths, command arguments, workflow data or raw host readings into the public log.
    digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
    tag = f"<!-- report {digest} -->"
    # Serialize writers across the rename without leaving a lock file in the repo.
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        old = path.read_text(encoding="utf-8")
        if old.count(marker) != 1:
            raise ValueError("Expected one benchmark history marker")
        if tag in old:
            return
        updated = old.replace(marker, f"{marker}\n\n{tag}\n{block}")
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            try:
                tmp.write(updated.encode())
                tmp.flush()
                os.fchmod(tmp.fileno(), path.stat().st_mode & 0o777)
                os.replace(tmp.name, path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
    finally:
        os.close(directory)
