"""Measure approved startup of two independent guests in the Apple CLI simulator."""
import argparse
import json
import subprocess
import sys

from check_stack_parallel import ParallelChecks
from image_reference import CLI
from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure, usage


INTERVAL = .01


def start(case, workers):
    stack = case.stack
    args = stack.args("up", "--workers", str(workers))
    review = stack.review(args)
    case.assertEqual(review["runtime_slots"], workers)
    command = [CLI, *args, "--approve", review["approval"]]
    row = measure(command, case.sim.project, case.sim.env, interval=INTERVAL,
                  timeout=60, stdin=subprocess.DEVNULL)
    case.assertEqual(row["returncode"], 0)
    result = json.loads(row["stdout"])
    case.assertEqual(result["status"], "ok")
    case.assertCountEqual(result["created"], ("db", "web"))
    case.assertEqual(result["reused"], [])

    inventory = case.network.resources()
    case.assertEqual(len(inventory["networks"]), 1)
    case.assertEqual(len(inventory["images"]), 2)
    guests = inventory["guests"].values()
    names = [guest["configuration"]["networks"][0]["options"]["aliases"][0].split(".")[0]
             for guest in guests]
    case.assertCountEqual(names, ("db", "web"))
    case.assertTrue(all(guest["status"]["state"] == "running" for guest in guests))
    queue = case.queue()
    case.assertEqual(queue["requests"], [])
    claims = queue["services"]
    case.assertEqual(len(claims), 2)
    case.assertEqual(len({claim["service"] for claim in claims}), 2)
    case.assertTrue(all(claim["phase"] == "retained" for claim in claims))

    down = stack.apply(["down", *args[1:]])
    case.assertCountEqual(down["removed"], ("db", "web"))
    case.assert_drained()
    return row


def summarize(rows):
    samples = [sample for row in rows for sample in row["samples"]]
    return dict(wall_ms=distribution([row["wall_ms"] for row in rows]), usage=usage(samples),
                sample_count=len(samples), missed_samples=sum(row["missed_samples"] for row in rows),
                unsampled_commands=sum(not row["samples"] for row in rows))


def run(pairs):
    case = ParallelChecks()
    rows = {1: [], 2: []}
    results = []
    try:
        # Only the test harness creates hold files. This simulator has no delays.
        case.setUp()
        case.assert_drained()
        for index in range(pairs):
            order = (1, 2) if index % 2 == 0 else (2, 1)
            wall = {}
            for workers in order:
                row = start(case, workers)
                rows[workers].append(row)
                wall[workers] = row["wall_ms"]
            results.append(dict(order=order, wall_ms=wall, two_minus_one_ms=wall[2] - wall[1]))
    finally:
        case.doCleanups()
    return dict(simulated=True, services=2, interval_ms=INTERVAL * 1000, pairs=results,
                workers={n: summarize(group) for n, group in rows.items()},
                two_minus_one_ms=distribution([p["two_minus_one_ms"] for p in results]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=4, help="Positive even number of alternating pairs")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Process-tree sampling requires macOS")
    if args.pairs < 2 or args.pairs % 2:
        parser.error("--pairs must be even and at least 2")
    print(json.dumps(run(args.pairs), indent=2))


if __name__ == "__main__":
    main()
