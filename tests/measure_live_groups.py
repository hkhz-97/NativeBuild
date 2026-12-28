"""Compare fixed and history-based file groups on disposable SQLite workers."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile

from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure, usage


FIXTURE = Path(__file__).with_name("live_groups.mjs").resolve()
INTERVAL = 0.01


def trial(node, workers, mode, history=None, rebalance=None):
    with tempfile.TemporaryDirectory() as work, tempfile.TemporaryFile() as data:
        if history:
            data.write(json.dumps(history, allow_nan=False).encode())
            data.seek(0)
        env = dict(PATH=os.environ["PATH"], HOME=work, TMPDIR=work)
        command = [node, str(FIXTURE), str(workers), mode]
        if rebalance:
            command.append(str(rebalance))
        result = measure(command, work, env, stdin=data, interval=INTERVAL, timeout=30)
        if result["returncode"] or os.listdir(work):
            raise ValueError(f"Worker run or teardown failed. {result['stderr'][-500:]}")
    row = json.loads(result["stdout"])
    lanes = row["lanes"]
    if (row["requested"] != mode or row["workers"] != workers
            or [lane["worker"] for lane in lanes] != list(range(workers))
            or lanes[0]["files"][:1] != ["scenario"]
            or row["plan"] != ("history" if history else "fixed")
            or row["serial"] != ["cleanup", "coverage"]
            or not 0 < row["slowest_ms"] <= row["parallel_ms"] <= row["total_ms"] <= result["wall_ms"]):
        raise ValueError("Unexpected worker plan, clock or cleanup")
    # Only the reuse experiment calibrates a restart on the scenario worker.
    reuse = len(lanes[0]["files"]) > 1
    if rebalance:
        reasons = ("faster", "no_gain") if history else ("no_history",)
        if reuse or row.get("rebalance", {}).get("reason") not in reasons:
            raise ValueError("Expected a CLI decision with a reserved scenario worker")
    restart = mode == "sample" or reuse
    elapsed = row["history"]["reset_ms"]
    if ((reuse and not history) or row["reset"] is not restart or (elapsed is not None) != restart
            or (restart and (type(elapsed) not in (int, float) or not 0 < elapsed <= row["slowest_ms"]))):
        raise ValueError("Unexpected scenario worker restart")
    samples = result["samples"]
    row.update(wall_ms=result["wall_ms"], idle_ms=sum(lane["idle_ms"] for lane in lanes),
               usage=usage(samples), sample_count=len(samples), missed_samples=result["missed_samples"])
    return row, samples


def compare(node, workers, pairs, rebalance=None):
    # Freeze one real observation. Neither plan gets to see the paired trials ahead of time.
    sample, _ = trial(node, workers, "fixed" if rebalance else "sample")
    cold, _ = trial(node, workers, "history", rebalance=rebalance)
    fixed_files = [lane["files"] for lane in sample["lanes"]]
    if [lane["files"] for lane in cold["lanes"]] != fixed_files:
        raise ValueError("Missing history changed the fixed split")
    rows = []
    samples = {"fixed": [], "history": []}
    for index in range(pairs):
        pair = {}
        order = ["fixed", "history"] if index % 2 == 0 else ["history", "fixed"]
        for mode in order:
            prior = sample["history"] if mode == "history" else None
            row, observed = trial(node, workers, mode, prior, rebalance if mode == "history" else None)
            if (row["groups"] != sample["groups"]
                    or (mode == "fixed" and [lane["files"] for lane in row["lanes"]] != fixed_files)):
                raise ValueError("Unexpected groups or fixed split")
            pair[mode] = row
            samples[mode].extend(observed)
        rows.append(dict(order=order, **pair))
    summary = {}
    for mode, observed in samples.items():
        timings = {key: distribution([row[mode][key] for row in rows])
                   for key in ("wall_ms", "slowest_ms", "parallel_ms", "idle_ms", "serial_ms", "total_ms")}
        summary[mode] = dict(**timings, usage=usage(observed), sample_count=len(observed),
                             missed_samples=sum(row[mode]["missed_samples"] for row in rows),
                             unsampled_commands=sum(not row[mode]["sample_count"] for row in rows))
    deltas = [row["history"]["wall_ms"] - row["fixed"]["wall_ms"] for row in rows]
    result = dict(workers=workers, calibration=sample, no_history=cold, pairs=rows, summary=summary,
                  history_reuses=sum(row["history"]["reset"] for row in rows),
                  history_minus_fixed_ms=distribution(deltas), history_wins=sum(d < 0 for d in deltas))
    if rebalance:
        result["route"] = "rebalance"
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=4, help="Alternating pairs per worker count")
    parser.add_argument("--rebalance", type=Path, metavar="PATH",
                        help="Use this trusted NativeBuild CLI to rebalance ordinary workers only")
    args = parser.parse_args()
    node = shutil.which("node")
    if sys.platform != "darwin" or not node:
        parser.error("Use macOS and Node with node:sqlite")
    if args.pairs < 2 or args.pairs % 2:
        parser.error("--pairs must be even and at least 2")
    if args.rebalance:
        args.rebalance = args.rebalance.resolve()
        if not args.rebalance.is_file() or not os.access(args.rebalance, os.X_OK):
            parser.error("--rebalance requires an executable NativeBuild binary")
    for workers in (2, 4):
        report = compare(node, workers, args.pairs, args.rebalance)
        print(json.dumps(dict(interval_ms=1000 * INTERVAL, **report)), flush=True)


if __name__ == "__main__":
    main()
