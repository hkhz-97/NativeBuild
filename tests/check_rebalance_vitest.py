"""Verify rebalance assignments with Vitest discovery on a trusted disposable checkout.

Vitest loads the project's configuration. Only list --filesOnly is invoked.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
LIMIT = 1024 * 1024


def require(condition):
    if not condition:
        raise ValueError("Invalid plan or Vitest selection")


def check_id(name):
    require(isinstance(name, str) and name.strip() == name and name.isprintable()
            and ":" not in name and "\\" not in name
            and all(part not in ("", ".", "..") and not part.startswith("-") for part in name.split("/")))


def inventory(plan):
    lanes, serial = plan["lanes"], plan["serial"]
    require(isinstance(lanes, list) and 1 <= len(lanes) <= 64 and any(lanes)
            and all(isinstance(lane, list) for lane in lanes) and isinstance(serial, list))
    selections = [[plan["scenario"]], *lanes, serial]
    positions = {}
    for i, selection in enumerate(selections):
        for j, file in enumerate(selection):
            check_id(file)
            require(file not in positions)
            positions[file] = (i, j)
    grouped = set()
    together = plan.get("together", [])
    require(isinstance(together, list))
    for group in together:
        require(isinstance(group, list) and len(group) >= 2)
        lane = positions[group[0]][0]
        require(1 <= lane <= len(lanes))
        previous = -1
        for file in group:
            i, j = positions[file]
            require(i == lane and j > previous and file not in grouped)
            grouped.add(file)
            previous = j
    return [selection for selection in selections if selection], set(positions)


def parallel_ms(lanes, history):
    costs = {name: ms for lane in history["lanes"] for name, ms in lane["files"]}
    elapsed = history["scenario_ms"]
    for files, lane in zip(lanes, history["lanes"]):
        if files:
            elapsed = max(elapsed, lane["overhead_ms"] + sum(costs[name] for name in files))
    return elapsed


def check_decision(plan, report, history):
    reason = report["reason"]
    before, after = report.get("before_ms"), report.get("after_ms")
    changed = report["plan"]["lanes"] != plan["lanes"]
    require(changed == (reason == "faster"))
    if history is None:
        require(reason == "no_history")
    elif history["success"] is False or history.get("passed") == 0:
        require(reason == "failed_history")
    else:
        require(history["success"] is True)
        recorded = [[file for file, _ in lane["files"]] for lane in history["lanes"]]
        if (history["scenario"] == plan["scenario"] and history["serial"] == plan["serial"]
                and recorded == plan["lanes"]):
            require(type(before) is int and type(after) is int and 0 < after <= before)
            require(before == parallel_ms(plan["lanes"], history)
                    and after == parallel_ms(report["plan"]["lanes"], history))
            require(reason == ("faster" if after < before else "no_gain"))
            return
        require(reason == "history_mismatch")
    require(before is None and after is None)


def validate_plan(request, report):
    """Return each nonempty selection in scenario, ordinary and serial order."""
    try:
        require(type(request["version"]) is int and type(report["version"]) is int
                and request["version"] == report["version"] == 1)
        plan, proposed = request["plan"], report["plan"]
        _, expected = inventory(plan)
        selections, actual = inventory(proposed)
        require(actual == expected and len(plan["lanes"]) == len(proposed["lanes"])
                and plan["scenario"] == proposed["scenario"] and plan["serial"] == proposed["serial"]
                and plan.get("together", []) == proposed.get("together", []))
        check_decision(plan, report, request.get("history"))
        return selections
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ValueError("Invalid rebalance decision") from None


def validate_listing(root: Path, project: str, expected: list, listing: list) -> None:
    """Reject missing, duplicate and extra Vitest matches, including substring matches."""
    require(root.is_absolute() and isinstance(listing, list) and expected and len(listing) == len(expected))
    for file in expected:
        check_id(file)
    remaining = set(expected)
    require(len(remaining) == len(expected))
    for item in listing:
        require(isinstance(item, dict) and item.get("projectName") == project
                and isinstance(item.get("file"), str))
        path = Path(item["file"])
        require(path.is_relative_to(root))
        name = path.relative_to(root).as_posix()
        require(name in remaining and str(root / name) == item["file"])
        require(path.is_file() and path.resolve(strict=True) == path)
        remaining.remove(name)


def check(root, project, binary, data):
    require(len(data) <= LIMIT and project and not project.startswith("-")
            and all(c.isalnum() or c in "._-@/" for c in project))
    request = json.loads(data)
    result = subprocess.run([binary, "scheduler", "rebalance"], input=data, capture_output=True,
                            timeout=10, check=True)
    report = json.loads(result.stdout)
    selections = validate_plan(request, report)
    files = [file for selection in selections for file in selection]
    command = ["node", root / "node_modules/vitest/vitest.mjs", "list", "--filesOnly",
               "--json", "--project", project]
    for selection in [None, *selections]:
        result = subprocess.run([*command, *(selection or [])], cwd=root, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=60, check=True)
        validate_listing(root, project, files if selection is None else selection, json.loads(result.stdout))
    plan = report["plan"]
    return dict(workers=1 + len(plan["lanes"]), files=len(files), scenario_files=1,
                lane_files=list(map(len, plan["lanes"])), serial_files=len(plan["serial"]),
                selections=len(selections), discovery_calls=len(selections) + 1,
                reason=report["reason"], before_ms=report.get("before_ms"), after_ms=report.get("after_ms"),
                tests_executed=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    args = parser.parse_args()
    try:
        summary = check(args.checkout.resolve(strict=True), args.project, args.binary.resolve(strict=True),
                        sys.stdin.buffer.read(LIMIT + 1))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        sys.exit("Unable to verify the rebalance plan and Vitest file selection")
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
