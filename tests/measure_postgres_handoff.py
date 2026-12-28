"""Measure private PostgreSQL database replacement on four workers, offline on macOS."""
import argparse
from itertools import combinations, permutations
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile

from handoff_cluster import cluster
from measure_postgres import FIXTURE, ROOT
from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure, usage

SCRIPT = Path(__file__).resolve()
RUNNER = SCRIPT.with_name("postgres_handoff.mjs")
MODES = ("fixed", "rebalance", "reuse")
INTERVAL = 0.01


def run_trial(mode):
    # The outer sampler must see the postmaster while the trial is in progress.
    def interrupt(*_):
        raise InterruptedError("Interrupted PostgreSQL trial")

    signal.signal(signal.SIGTERM, interrupt)
    with cluster() as (env, timings):
        print(env["NATIVEBUILD_PGPID"], flush=True)
        result = subprocess.check_output(["node", RUNNER, mode], env=env, timeout=60)
        row = json.loads(result)
    print(json.dumps({**row, **timings}))


def validate(row, mode, lanes):
    times = row["calibration"]
    actual = row["lanes"]
    reset = mode == "calibration" or bool(actual[0])
    if (row["teardown_verified"] is not True or times["success"] is not True or len(actual) != 4
            or len(row["idle_ms"]) != 4 or min(row["idle_ms"]) != 0
            or (mode != "calibration" and lanes != actual)
            or (mode not in ("reuse", "retire") and actual[0])
            or (mode == "retire" and not actual[0])
            or row.get("retired", False) is not (mode == "retire")
            or row["coverage"] != 11 or sorted(times["files"]) != sorted(sum(actual, []))
            or len(times["files"]) != 11 or (times["reset_ms"] is not None) != reset):
        raise ValueError("Incomplete PostgreSQL trial or changed assignment")
    stages = ("init_ms", "start_ms", "migration_ms", "copy_ms", "parallel_ms", "serial_ms", "stop_ms", "cleanup_ms")
    if (not all(0 < row[key] <= row["wall_ms"] for key in stages)
            or sum(row[key] for key in stages) > row["wall_ms"]
            or not all(0 < t <= row["parallel_ms"] for t in times["files"].values())
            or not 0 < times["scenario_ms"] <= row["parallel_ms"]
            or reset and not 0 < times["reset_ms"] <= row["parallel_ms"] - times["scenario_ms"]):
        raise ValueError("Unexpected PostgreSQL stage timing")
    for i, (lane, idle) in enumerate(zip(actual, row["idle_ms"])):
        occupied = sum(times["files"][name] for name in lane)
        if i == 0:
            occupied += times["scenario_ms"] + (times["reset_ms"] or 0)
        if not 0 <= idle <= row["parallel_ms"] - occupied + 1e-6:
            raise ValueError("Inconsistent worker timing")


def timed(argv, work, payload, server=None):
    line = bytearray()

    def observe(stream, chunk, _):
        if server is not None and stream == "stdout" and server.pid is None:
            line.extend(chunk)
            if b"\n" in line:
                server.pid = int(line.partition(b"\n")[0])

    with tempfile.TemporaryFile() as data:
        data.write(json.dumps(payload, allow_nan=False).encode())
        data.seek(0)
        result = measure(argv, work, dict(PATH=os.environ["PATH"], HOME=str(work), TMPDIR=str(work)),
                         owner_grace=15 if server else 0,
                         stdin=data, interval=INTERVAL, timeout=120, observe=observe if server else None,
                         observe_tree=server.observe_tree if server else None)
    if result["returncode"]:
        raise RuntimeError("Handoff trial failed: " + result["stderr"][-800:])
    output = result["stdout"].splitlines()
    if server is not None and (len(output) != 2 or int(output[0]) != server.pid):
        raise ValueError("Missing server identity")
    row = json.loads(output[-1])
    samples = result["samples"]
    row.update(wall_ms=result["wall_ms"], usage=usage(samples), sample_count=len(samples),
               missed_samples=result["missed_samples"])
    if server is not None:
        row.update(server_usage=usage(server.samples), server_samples=len(server.samples),
                   server_missed=server.missed_samples)
    return row, samples


def trial(work, mode, lanes=None):
    from handoff_usage import ServerUsage

    server = ServerUsage()
    row, samples = timed([sys.executable, "-B", SCRIPT, "--trial", mode], work, lanes, server)
    validate(row, mode, lanes)
    return row, samples, server.samples


def prepare(work):
    # Install only the locked fixture in a new directory. No project scripts or downloads.
    for name in ("package.json", "package-lock.json"):
        shutil.copyfile(FIXTURE / name, work / name)
    subprocess.run(["npm", "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                    "--no-update-notifier", "--include=dev"], cwd=work, stdout=subprocess.DEVNULL,
                   env=dict(PATH=os.environ["PATH"], HOME=str(work), npm_config_cache=str(Path.home() / ".npm")),
                   check=True, timeout=60)


def publish(**record):
    print(json.dumps(record, allow_nan=False), flush=True)


def compare(work, binary, cycles, previous=None):
    modes = MODES
    if previous:
        # Freeze the earlier split so different costs cannot change worker membership.
        with previous.open() as stream:
            sample, earlier = (json.loads(stream.readline(65536)) for _ in range(2))
        validate(sample, "calibration", None)
        if sample["mode"] != "calibration" or earlier["mode"] != "plan" or not earlier["reuse"][0]:
            raise ValueError("Expected a calibrated comparison with an actual handoff")
        modes = ("rebalance", "reuse", "retire")
    else:
        sample, _, _ = trial(work, "calibration")
        publish(mode="calibration", interval_ms=INTERVAL * 1000, **sample)
    plan, _ = timed(["node", RUNNER, "plan", binary], work, sample["calibration"])
    if sample["lanes"] != plan["fixed"]:
        raise ValueError("Calibration did not use the fixed plan")
    if previous:
        if any(earlier[key] != plan[key] for key in MODES):
            raise ValueError("Earlier split did not reproduce")
        plan["retire"] = plan["reuse"]
    publish(mode="plan", interval_ms=INTERVAL * 1000, **plan)
    rows = {mode: [] for mode in modes}
    tree = {mode: [] for mode in modes}
    server = {mode: [] for mode in modes}
    for _ in range(cycles):
        for order in permutations(modes):
            for mode in order:
                row, samples, database = trial(work, mode, plan[mode])
                if sample["postgres_version"] != row["postgres_version"]:
                    raise ValueError("PostgreSQL changed between trials")
                rows[mode].append(row)
                tree[mode].extend(samples)
                server[mode].extend(database)
                publish(mode=mode, round=len(rows[mode]), **row)
    summary = {}
    for mode, runs in rows.items():
        summary[mode] = dict(wall_ms=distribution([r["wall_ms"] for r in runs]),
                             parallel_ms=distribution([r["parallel_ms"] for r in runs]),
                             usage=usage(tree[mode]), server_usage=usage(server[mode]))
    for reference, mode in combinations(modes, 2):
        differences = [a["wall_ms"] - b["wall_ms"] for a, b in zip(rows[mode], rows[reference])]
        summary[mode + "_minus_" + reference] = dict(wall_ms=distribution(differences),
                                                     wins=sum(t < 0 for t in differences))
    publish(mode="summary", reused=bool(plan["reuse"][0]), **summary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--cycles", type=int, default=1, help="Sets of six balanced three-way comparisons")
    parser.add_argument("--compare-retirement", type=Path, metavar="JSONL",
                        help="Compare immediate drop and disabled old database using an earlier split")
    parser.add_argument("--trial", choices=("calibration", *MODES, "retire"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if any(k.startswith("PG") or k in ("DATABASE_URL", "NATIVEBUILD_PGDATA") for k in os.environ):
        parser.error("Unset ambient database settings")
    if args.trial:
        run_trial(args.trial)
        return
    if sys.platform != "darwin" or args.cycles < 1:
        parser.error("Use macOS and at least one cycle")
    for tool in ("postgres", "initdb", "npm", "node"):
        if not shutil.which(tool):
            parser.error(f"Missing {tool} on PATH")
    if not args.binary.is_file() or not os.access(args.binary, os.X_OK):
        parser.error("Build a trusted release CLI first")
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        prepare(work)
        compare(work, args.binary.resolve(), args.cycles, args.compare_retirement)


if __name__ == "__main__":
    main()
