"""Measure the serial verification prefix ending at the quick app's type error."""
import json

import measure_in_place as in_place
from measure_preflight import quick_types, require


DIAGNOSTIC = f"{quick_types.PROBE}(1,14): error TS2322: Type 'number' is not assignable to type 'string'."


def failed_event(stdout, source, seen):
    start, end = map(json.loads, stdout.splitlines())
    run, checks, details = end["run_id"], end["checks"], end["details"]
    require(type(run) is int and run > 0 and run not in seen and start["run_id"] == run
            and all(e["task"] == in_place.VERIFY and e["source_hash"] == source for e in (start, end))
            and start["status"] == "running" and end["status"] == "failed"
            and end["exit_code"] == 2 and end.get("artifact") is None,
            "Expected a new failed verification of the approved edit without publication")
    require(details["application"] is True and details["in_place"] is True
            and details["workspace_cache_present"] is True and details["typecheck_cache_restored"] is True
            and "reused_from_run_id" not in details and details.get("queued_ms", 0) == 0
            and details.get("wait_reason") is None, "Expected warm verification without reuse or queue wait")
    stages = details["durations_ms"]
    require(checks["lint"] == "passed" and checks["typecheck"] == "failed"
            and checks["test"] == checks["build"] == "pending" and "tests" not in details
            and details["stage"] == "typecheck" and details["completed"] == {"lint": True}
            and stages.keys() == {"lint", "typecheck"} and all(type(t) is int and t >= 0 for t in stages.values()),
            "Expected only lint, type generation and a failing compiler")
    seen.add(run)
    return end


def failed_stages(result, plan, seen):
    trace = in_place.trace(result["stderr"])
    require(trace["wait_ns"] == 0, "Unexpected scheduler wait")
    require(result["returncode"] == 2 and trace["children"] == 3, "Expected three verification processes")
    return failed_event(result["stdout"], plan["source_hash"], seen)["details"]["durations_ms"]


def run_failure(binary, node, npm, project, env, workers, name, plan, seen, timeout):
    """Sum command times like reference_verify. The caller adds inspection to both clocks."""
    native = name == "nativebuild"
    commands = []
    row = dict(wall_ms=0, first_error_ms=None, samples=[], missed_samples=0, unsampled=[], stages_ms={})
    marker = (DIAGNOSTIC + "\n").encode()
    tail = b""

    def observe(stream, chunk, elapsed_ms):
        nonlocal tail
        if stream == ("stderr" if native else "stdout") and row["first_error_ms"] is None:
            data = tail + chunk
            if marker in data:
                row["first_error_ms"] = row["wall_ms"] + elapsed_ms
            tail = data[1 - len(marker):]

    def execute(stage, argv, settings=env):
        failing = stage in ("typecheck", in_place.VERIFY)
        result = in_place.measure(argv, project, settings, timeout=timeout, interval=in_place.INTERVAL_MS / 1000,
                                  observe=observe if failing else None)
        require(result["returncode"] == (2 if failing else 0), f"Unexpected {stage} exit")
        commands.append(result)
        if not result["samples"]:
            row["unsampled"].append(stage)
        row["samples"].extend(dict(s, elapsed_ms=row["wall_ms"] + s["elapsed_ms"]) for s in result["samples"])
        row["missed_samples"] += result["missed_samples"]
        row["wall_ms"] += result["wall_ms"]
        if not native:
            key = "typecheck" if stage == "typegen" else stage
            row["stages_ms"][key] = row["stages_ms"].get(key, 0) + result["wall_ms"]

    if native:
        execute(in_place.VERIFY, [binary, "run", ".", in_place.VERIFY, "--approve", plan["approval"],
                                  "--workers", str(workers)], dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1"))
    elif name == "npm":
        for stage in ("lint", "typecheck"):
            execute(stage, [node, npm, "run", stage])
    else:
        require(name == "node", "Unknown verification runner")
        direct, heap = in_place.direct_commands(project)
        execute("lint", [node, *direct["lint"]])
        execute("typegen", [node, *direct["typegen"]])
        for path in (project / "next-env.d.ts", project / ".next/types/routes.d.ts"):
            require(not path.is_symlink() and path.is_file() and path.stat().st_size, "Missing generated Next types")
        compiler_env = dict(env, NODE_OPTIONS="--max-old-space-size=4096") if heap else env
        execute("typecheck", [node, *direct["typecheck"]], compiler_env)

    code, lines = quick_types.outcome(commands, "error")
    require(lines == (DIAGNOSTIC,) and row["first_error_ms"] is not None
            and 0 < row["first_error_ms"] <= row["wall_ms"], "Expected the complete type diagnostic before exit")
    if native:
        row["stages_ms"] = failed_stages(commands[0], plan, seen)
    row.update(returncode=code, diagnostic=lines[0])
    return row
