"""Measure static admission for one offline Node build with and without a simulated guest.

Use the current release CLI and an earlier trusted release for the same checkout.
All service commands use the private test double. No host runtime is contacted.
"""
import argparse
import itertools
import json
from pathlib import Path
import shutil
import subprocess
import sys

from check_service_offline import CLI, ServiceChecks
import measure_scheduler as measure


def compare(baseline, rounds):
    service = ServiceChecks()
    try:
        service.setUp()
        node = shutil.which("node")
        if not node:
            raise RuntimeError("Node is required for the synthetic build")
        service.cli.with_name("node").symlink_to(node)
        expected = measure.fixture(service.project, full=False)
        routes = {"previous": baseline, "current": CLI, "reserved": CLI}
        runs = {route: [] for route in routes}
        cases = {}
        for route, binary in routes.items():
            state = service.state if route == "reserved" else service.home / route
            state.mkdir(mode=0o700)
            config = dict(scheduler=dict(enabled=True, max_concurrent=1, max_heavy=1))
            (state / "config.json").write_text(json.dumps(config))
            env = dict(service.env, NATIVEBUILD_HOME=str(state), NATIVEBUILD_MEASURE_SCHEDULER="1")
            plan = subprocess.check_output([binary, "inspect", service.project], env=env,
                                           stderr=subprocess.DEVNULL, text=True, timeout=15)
            cmd = [binary, "run", service.project, "build", "--approve", measure.approval(plan), "--no-wait"]
            cases[route] = (cmd, env)

        service.prepare("--reserve", "named:fixture-data")
        service.command(*service.start)
        instance = service.status("healthy")
        calls = service.events()

        def run(route, turn, sample):
            cmd, env = cases[route]
            result = measure.invoke(cmd, service.project, env, sample)
            row = measure.record(result, "short", route, turn, env, expected)
            if row["errors"]:
                raise RuntimeError(f"Invalid build on {route} in round {turn}")
            start, end = map(json.loads, result["stdout"].splitlines())
            request = turn + 1 + int(route == "reserved")
            if [event["details"]["request_id"] for event in (start, end)] != [request, request]:
                raise RuntimeError("Missing or repeated scheduler request")
            if sample:
                row.update(samples=result["samples"], missed_samples=result["missed_samples"])
                runs[route].append(row)

        for route in routes:
            run(route, 0, False)
        orders = list(itertools.permutations(routes))
        for turn in range(1, rounds + 1):
            for route in orders[(turn - 1) % len(orders)]:
                run(route, turn, True)

        if service.events() != calls or service.status("healthy") != instance:
            raise RuntimeError("The scheduled builds changed or inspected the guest")
        for route, (cmd, env) in cases.items():
            after = json.loads(subprocess.check_output([cmd[0], "queue", "--json"], env=env,
                                                       stderr=subprocess.DEVNULL, timeout=10))
            if after["requests"] or len(after.get("services", [])) != int(route == "reserved"):
                raise RuntimeError("Incorrect final reservations")
        service.command("stop", *service.target)
        service.command("rm", *service.target, *service.approve)
        drained = json.loads(subprocess.check_output([CLI, "queue", "--json"], env=service.env, timeout=10))
        if drained["requests"] or drained.get("services"):
            raise RuntimeError("Service cleanup left claims")
        output = {}
        for route, rows in runs.items():
            result = measure.summarize(rows)
            result["missed_samples"] = sum(row["missed_samples"] for row in rows)
            result["unsampled_commands"] = sum(not row["samples"] for row in rows)
            output[route] = result
        return output
    finally:
        service.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=60)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.rounds < 6 or args.rounds % 6:
        parser.error("Use a positive multiple of six rounds on macOS")
    print(json.dumps(compare(args.baseline.resolve(strict=True), args.rounds), indent=2))
