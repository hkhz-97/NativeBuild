"""Execute a reviewed selection using fresh, isolated NativeBuild test-files tasks."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

import project_evidence
import project_selection

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

WORKERS = 2
INTERVAL_MS = 20


def invoke(node, argv, project, scratch, *, stage_timings=False):
    from process_usage import measure, usage

    scratch.mkdir(mode=0o700)
    env = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=str(scratch), TMPDIR=str(scratch),
               NATIVEBUILD_HOME=str(scratch / "state"), NEXT_TELEMETRY_DISABLED="1",
               npm_config_offline="true", CI="1")
    if stage_timings:
        env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
    result = measure(argv, project, env, interval=INTERVAL_MS / 1000, stdin=subprocess.DEVNULL)
    if result["returncode"] != 0:
        raise ValueError("An isolated NativeBuild command failed")
    metrics = dict(wall_ms=result["wall_ms"], sample_count=len(result["samples"]),
                   missed_samples=result["missed_samples"], usage=usage(result["samples"]))
    if stage_timings:
        from measure_scheduler import PHASES, trace

        clocks = trace(result["stderr"])
        if clocks["children"] != 1 or not 0 < clocks["total_ns"] <= round(result["wall_ms"] * 1e6):
            raise ValueError("Expected one timed Vitest launch inside the command window")
        metrics["scheduler_ms"] = {key.removesuffix("_ns"): clocks[key] / 1e6 for key in PHASES}
    return result["stdout"], metrics


def inspect_project(binary, node, project, root):
    output, metrics = invoke(node, [binary, "inspect", project], project, root / "inspection")
    task = json.loads(output)["tasks"]["test-files"]
    if (task.get("application") is not True or task.get("install") is not False
            or task.get("database") is not False or task.get("cache_only") is not False
            or task.get("in_place", False) is not False
            or any(not re.fullmatch("[a-f0-9]{64}", task.get(k, "")) for k in ("approval", "source_hash"))):
        raise ValueError("Expected an isolated application test-files plan")
    return task, metrics


def run_shard(binary, node, project, root, task, files, index, workers, stage_timings):
    args = [binary, "test", project, "--approve", task["approval"], "--workers", str(workers)]
    for name in files:
        args.extend(("--file", name))
    output, metrics = invoke(node, args, project, root / f"group-{index}", stage_timings=stage_timings)
    proof = project_evidence.validate_event(output, task["source_hash"], len(files), workers)
    if stage_timings:
        details = json.loads(output.splitlines()[1])["details"]
        phases = metrics["scheduler_ms"]
        durations = details.get("durations_ms")
        if type(durations) is not dict or durations.keys() != {"test"}:
            raise ValueError("Expected only the test stage")
        stages = dict(snapshot_and_plan=details.get("prepare_ms"), modules=details.get("modules_ms"),
                      test=durations["test"])
        if (any(type(v) is not int or v < 0 for v in stages.values())
                or stages["snapshot_and_plan"] + stages["modules"] > phases["prepare"]
                or stages["test"] > phases["execute"]):
            raise ValueError("Invalid nested task timings")
        metrics["stages_ms"] = stages
    return dict(index=index, proof=proof, metrics=metrics)


def execute(binary, node, project, root, task, groups, indexes, workers=WORKERS, *, stage_timings=False):
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(indexes)) as pool:
        futures = [pool.submit(run_shard, binary, node, project, root, task, groups[i], i, workers, stage_timings)
                   for i in indexes]
        results = [f.result() for f in futures]
    return dict(test_ms=1000 * (time.monotonic() - started), groups=results)


def local(binary, node, project, approval, files, shards, workers=WORKERS, *, stage_timings=False):
    """Private projects have no fleet or automatic approval path."""
    if type(workers) is not int or not 1 <= workers <= 4:
        raise ValueError("Expected 1 to 4 workers per group")
    groups = project_selection.select(project, files, shards)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        task, inspection = inspect_project(binary, node, project, root)
        if approval != task["approval"]:
            raise ValueError("The reviewed test-files approval does not match this checkout")
        return dict(inspection=inspection,
                    **execute(binary, node, project, root, task, groups, range(shards), workers,
                              stage_timings=stage_timings))
