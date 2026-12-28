"""Recheck the NB-33 admission and adaptive performance budgets from private reports."""
import argparse
import json
import math
from pathlib import Path
import re
from statistics import median

from measure_adaptive import POLICY, STRATEGIES
from measure_scheduler import VARIANTS, paired_admission
from measure_workflow import paired_summary


class InvalidReport(ValueError):
    """A public reason for rejecting a private report."""


def require(condition, reason):
    if not condition:
        raise InvalidReport(reason)


def number(value, *, zero=False):
    require(type(value) in (int, float) and math.isfinite(value) and (value >= 0 if zero else value > 0),
            "Invalid measurement")
    return value


def change(before, after):
    require(len(before) == len(after) >= 20, "Expected at least twenty matched pairs")
    paired = paired_summary([100 * (y - x) / x for x, y in zip(before, after)])
    paired["change_of_medians"] = 100 * (median(after) - median(before)) / median(before)
    return paired


def admission(report):
    require(report["schema_version"] == 1 and report["static_scheduler"] is True
            and report["trace_baseline"] is True and report["interruption"] is None
            and report["verdict"] in ("within_budget", "over_budget"), "Expected a complete static comparison")
    counts = report["counts_per_variant"]
    minimum = dict(help=20, inspect=20, short=1000, full=20)
    require(isinstance(counts, dict) and counts.keys() == minimum.keys()
            and all(type(counts[k]) is int and counts[k] >= n for k, n in minimum.items()),
            "Insufficient startup or build samples")
    runs = {}
    for row in report["runs"]:
        scenario, variant, pair = key = row["scenario"], row["variant"], row["pair"]
        build = scenario in ("short", "full")
        require(scenario in counts and variant in VARIANTS and type(pair) is int and 1 <= pair <= counts[scenario]
                and key not in runs and row["errors"] == [] and row["returncode"] == 0
                and row["remaining_snapshots"] == 0 and row["starts"] == row["completions"] == int(build),
                "Missing, duplicate or failed work")
        if build:
            trace = row["trace"]
            require(trace["children"] == 1 and trace["wait_ns"] == 0, "Expected one uncontended build")
            number(trace["admission_ns"], zero=True)
        number(row["wall_ms"])
        runs[key] = row
    require(len(runs) == 2 * sum(counts.values()), "Missing observations")
    added, exceeded = {}, []
    for scenario, ns in paired_admission(report["runs"]).items():
        times = {key: value / 1e6 for key, value in ns.items() if key != "count"}
        added[scenario] = dict(times, count=ns["count"])
        for statistic, limit in (("median", 1), ("p95", 3)):
            if times[statistic] > limit:
                exceeded.append(f"{scenario}.{statistic}")
    full = change(*[[runs["full", name, i]["wall_ms"] for i in range(1, counts["full"] + 1)]
                    for name in VARIANTS])
    if max(full["median"], full["change_of_medians"]) > 1:
        exceeded.append("full.wall")
    verdict = "within_budget"
    if exceeded:
        verdict = "over_budget"
    elif full["median_ci95"][1] > 1:
        verdict = "inconclusive"
    return dict(verdict=verdict, exceeded=exceeded, added_ms=added, full_change_pct=full)


def adaptive(report):
    require(report["schema_version"] == 1 and report["verdict"] == "measured"
            and report["policy"] == POLICY and type(report["pairs"]) is int and report["pairs"] >= 20,
            "Expected a complete mixed comparison with the reference policy")
    times, peaks = [], []
    for strategy in STRATEGIES:
        rows = report["runs"][strategy]
        require(len(rows) == report["pairs"], "Incomplete mixed comparison")
        for row in rows:
            require(row["builds"] == 2 and row["verified"] == row["posts"] == row["routes"] == 1
                    and row["samples"], "Missing work or resource samples")
            events = row["admissions"]
            require([event["task"] for event in events] == ["build", "build", "verify"],
                    "Missing mixed-workload admissions")
            for event in events:
                number(event["queue_ms"], zero=True)
                for resource in ("millicores", "memory_mib"):
                    if strategy == "adaptive":
                        number(event.get(resource))
                    else:
                        require(resource not in event, "Unexpected adaptive reservation")
        times.append([number(r["wall_ms"]) for r in rows])
        peaks.append([max(number(s["rss_bytes"], zero=True) for s in r["samples"]) for r in rows])
    require(min(map(min, peaks)) > 0, "Missing process-tree memory")
    wall = change(*times)
    rss = change(*peaks)
    rss["change_of_peaks"] = 100 * (max(peaks[1]) - max(peaks[0])) / max(peaks[0])
    # A favorable point estimate alone cannot establish a repeatable gain.
    time_bound = max(wall["change_of_medians"], wall["median_ci95"][1])
    rss_bound = max(rss["change_of_peaks"], rss["median_ci95"][1])
    gain = None
    if time_bound <= -10:
        gain = "time"
    elif time_bound <= 1 and rss_bound <= -15:
        gain = "memory"
    return dict(gain=gain, wall_change_pct=wall, peak_rss_change_pct=rss)


def evaluate(static, mixed):
    digest = static["sha256"]["candidate"]
    require(isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
            and static["sha256"]["baseline"] == digest and (mixed is None or digest == mixed["sha256"]),
            "Use the same release with scheduling disabled, static and adaptive")
    return dict(admission=admission(static), adaptive=adaptive(mixed) if mixed is not None else None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scheduler", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--adaptive", type=Path)
    mode.add_argument("--admission-only", action="store_true", help="Evaluate only the isolated comparison")
    args = parser.parse_args()
    try:
        static = json.loads(args.scheduler.read_bytes())
        mixed = None
        if args.adaptive:
            mixed = json.loads(args.adaptive.read_bytes())
            require(isinstance(mixed, dict), "Expected a mixed report")
        result = evaluate(static, mixed)
    except InvalidReport as exc:
        parser.error(str(exc))
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as exc:
        parser.error(f"Cannot evaluate scheduler reports ({type(exc).__name__})")
    print(json.dumps(result, indent=2, allow_nan=False))
    return int(result["admission"]["verdict"] != "within_budget"
               or (not args.admission_only and not result["adaptive"]["gain"]))


if __name__ == "__main__":
    raise SystemExit(main())
