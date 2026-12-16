"""NB-28. Cross-check a trusted release CLI on a generated macOS workload."""
import argparse
import ctypes
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile

if sys.platform == "darwin":
    from process_usage import measure


def milliseconds_per_tick():
    timebase = (ctypes.c_uint32 * 2)()
    if ctypes.CDLL(None).mach_timebase_info(ctypes.byref(timebase)) or not all(timebase):
        raise OSError("Mach timebase unavailable")
    return timebase[0] / timebase[1] / 1e6

PREFIX = "nativebuild.resources.v1 "
INTERVAL = 100
# Independent Python hashlib digests of 2 GiB of 'A' and 'B', respectively.
DIGESTS = {
    "parent": "450c395e946007107ddb7c4bcbcb68737f91a7212c6f6581df3c299b748d7bf2",
    "child": "c32f8d046ed010d772c1ce580ce09c7b5a64b262c8aca62a161f2f8eca61b166",
}
WORK = """import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { writeSync } from 'node:fs';
const role = process.argv[2] || 'parent';
if (role === 'parent') {
  const child = spawn(process.execPath, ['work.mjs', 'child'], {stdio: 'inherit'});
  child.on('exit', code => { if (code !== 0) process.exitCode = 1; });
}
const data = Buffer.alloc(32 * 1024 * 1024, role === 'parent' ? 65 : 66);
const hash = createHash('sha256');
for (let i = 0; i < 64; i++) hash.update(data);
writeSync(2, 'done ' + role + ' ' + process.pid + ' ' + hash.digest('hex') + '\\n');
"""


def stats(values):
    data = list(values)
    return dict(count=len(data), low=min(data, default=None), peak=max(data, default=None),
                median=statistics.median(data) if data else None)


def check_work(stdout, lines):
    first, last = map(json.loads, stdout.splitlines())
    if (first["status"] != "running" or last["status"] != "passed"
            or last["task"] != "test" or first["run_id"] != last["run_id"]):
        raise ValueError("Invalid run events")
    markers = [line.split() for line in lines if line.startswith("done ")]
    if len(markers) != 2 or {role: digest for _, role, _, digest in markers} != DIGESTS:
        raise ValueError("Wrong work or output")
    pids = {int(pid) for _, _, pid, _ in markers}
    if len(pids) != 2 or min(pids) < 1:
        raise ValueError("Invalid fixture processes")
    for pid in pids:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            continue
        raise ValueError("Fixture process still present")
    return last["run_id"]


def windows(samples, wall_ms):
    """Match by 100 ms endpoint, allowing jitter up to half a sampling interval."""
    slots = {}
    for sample in samples:
        stamp = sample["elapsed_ms"]
        index = round(stamp / INTERVAL)
        if index != len(slots) + 1 or stamp > wall_ms:
            raise ValueError("Missing or repeated sampling window")
        for key in ("cpu_pct", "rss_bytes", "processes"):
            value = sample[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"Missing or invalid {key}")
        if (type(sample["processes"]) is not int or sample["processes"] < 1
                or type(sample["rss_bytes"]) is not int or not sample["rss_bytes"]
                or type(sample["mach_ticks"]) is not int or sample["mach_ticks"] <= 0):
            raise ValueError("Invalid process count, resident bytes or Mach clock")
        slots[index] = sample
    if not slots or wall_ms - len(slots) * INTERVAL > 1.5 * INTERVAL:
        raise ValueError("No live samples or trailing gap")
    if max(s["processes"] for s in samples) != 3:
        raise ValueError("Expected CLI, Node parent and child in the process tree")
    if not any(s["cpu_pct"] for s in samples):
        raise ValueError("No CPU work recorded for the hashing fixture")
    return slots


def align(reference, report, wall_ms):
    if (report["interval_ms"] != INTERVAL or report["dropped"] != 0 or report["missed"] != 0):
        raise ValueError("Wrong sampling period or missing intervals")
    native = windows(report["samples"], wall_ms)
    if any(v["stale"] is not False for v in native.values()):
        raise ValueError("Stale resource samples")
    previous_swap = None
    for v in native.values():
        host, swap, delta = v["host_cpu_pct"], v["swap_bytes"], v["swap_delta_bytes"]
        if (type(v["children"]) is not int or not 0 <= v["children"] < v["processes"]
                or v["pressure"] not in (None, "normal", "warning", "critical")
                or host is not None and (type(host) not in (int, float) or not 0 <= host <= 100)
                or swap is not None and (type(swap) is not int or swap < 0)
                or delta is not None and type(delta) is not int):
            raise ValueError("Invalid native worker, pressure, CPU or swap reading")
        if None not in (swap, previous_swap, delta) and swap - previous_swap != delta:
            raise ValueError("Inconsistent swap delta")
        previous_swap = swap
    if not any(v["children"] == 1 and v["processes"] == 3 for v in native.values()):
        raise ValueError("No sample observed the direct worker and its child")
    if abs(len(reference) - len(native)) > 1:
        raise ValueError("Unexpected gap between samplers")
    # The independent timer starts before spawn. One trailing interval may
    # exist on only one side when the process exits close to a deadline.
    tick_ms = milliseconds_per_tick()
    differences = []
    for i in sorted(reference.keys() & native.keys()):
        a, b = reference[i], native[i]
        skew = abs(a["mach_ticks"] - b["mach_ticks"]) * tick_ms
        if skew > INTERVAL / 2:
            raise ValueError("Sampling windows are not aligned")
        differences.append(dict(endpoint_skew_ms=skew, cpu_points=abs(a["cpu_pct"] - b["cpu_pct"]),
                                rss_bytes=abs(a["rss_bytes"] - b["rss_bytes"]),
                                processes=abs(a["processes"] - b["processes"])))
    return differences


def record(result, pair, enabled, tmp):
    row = dict(pair=pair, enabled=enabled, returncode=result["returncode"],
               wall_ms=result["wall_ms"], reference=result["samples"], errors=[])
    if row["returncode"]:
        row["errors"].append("Nonzero exit")
    if list(tmp.glob(".nativebuild-snapshot-*")):
        row["errors"].append("Leaked snapshot")
    lines = result["stderr"].splitlines()
    try:
        row["run_id"] = check_work(result["stdout"], lines)
        reports = [line[len(PREFIX):] for line in lines if line.startswith(PREFIX)]
        if len(reports) != int(enabled):
            raise ValueError("Unexpected number of native reports")
        if enabled:
            row["native"] = json.loads(reports[0])
        reference = windows(row["reference"], row["wall_ms"])
        if enabled:
            row["absolute_error"] = align(reference, row["native"], row["wall_ms"])
    except (ValueError, KeyError, TypeError, OSError) as exc:
        row["errors"].append(str(exc))
    return row


def summarize(rows, pairs):
    summary = {}
    for mode in ("off", "on"):
        group = [r for r in rows if r["enabled"] == (mode == "on")]
        summary[mode] = dict(wall_ms=stats(r["wall_ms"] for r in group),
                             errors=sum(bool(r["errors"]) for r in group))
        samples = [s for r in group for s in r["reference"]]
        summary[mode]["reference"] = {k: stats(s[k] for s in samples) for k in ("cpu_pct", "rss_bytes")}
    good = [r for r in rows if r["enabled"] and not r["errors"]]
    native = [s for r in good for s in r["native"]["samples"]]
    differences = [s for r in good for s in r["absolute_error"]]
    summary["native"] = {k: stats(s[k] for s in native) for k in ("cpu_pct", "rss_bytes")}
    summary["host_unavailable"] = {k: sum(s.get(k) is None for s in native)
                                   for k in ("host_cpu_pct", "pressure", "swap_bytes", "swap_delta_bytes")}
    summary["absolute_error"] = {k: stats(s[k] for s in differences)
                                 for k in ("cpu_points", "rss_bytes", "processes", "endpoint_skew_ms")}
    summary["unmatched_endpoints"] = sum(abs(len(r["reference"]) - len(r["native"]["samples"]))
                                         for r in good)
    delta, verdict = None, "invalid"
    if (len(rows) == 2 * pairs and not any(r["errors"] for r in rows)
            and not any(summary["host_unavailable"].values())):
        off = summary["off"]["wall_ms"]["median"]
        delta = (summary["on"]["wall_ms"]["median"] - off) * 100 / off
        verdict = "smoke" if pairs < 20 else ("over_budget" if delta > 1 else "within_budget")
    return dict(summary=summary, overhead_percent=delta, verdict=verdict)


def compare(binary, pairs, home):
    project, tmp = home / "fixture", home / "tmp"
    project.mkdir()
    tmp.mkdir()
    (project / "package.json").write_text('{"scripts":{"test":"node work.mjs"}}')
    (project / "work.mjs").write_text(WORK)
    env = dict(PATH=os.environ["PATH"], HOME=str(home), NATIVEBUILD_HOME=str(home / "state"),
               TMPDIR=str(tmp))
    rows, interruption = [], None
    try:
        plan = subprocess.check_output([binary, "inspect", project], env=env, timeout=15)
        token = json.loads(plan)["tasks"]["test"]["approval"]
        command = [binary, "run", project, "test", "--approve", token]
        for pair in range(1, pairs + 1):
            for enabled in ((False, True) if pair % 2 else (True, False)):
                settings = dict(env, NATIVEBUILD_MEASURE_RESOURCES="1") if enabled else env
                result = measure(command, project, settings, interval=INTERVAL / 1000,
                                 timeout=30, include_ticks=True)
                rows.append(record(result, pair, enabled, tmp))
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError) as exc:
        interruption = type(exc).__name__
    return dict(schema_version=1, sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                pairs=pairs, interval_ms=INTERVAL, interruption=interruption, runs=rows,
                **summarize(rows, pairs))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private output path")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args.binary.resolve(strict=True), args.pairs, Path(work).resolve())
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return int(report["verdict"] in ("over_budget", "invalid"))


if __name__ == "__main__":
    sys.exit(main())
