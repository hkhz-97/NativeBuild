"""Validate the public measurements returned by tools.quick_app.run on a trusted Mac."""
import math
import sys


STEPS = ("inspect", "verify", "inspect edit", "stale approval", "build")
STAGES = {"verify": {"lint", "typecheck", "test", "build"}, "build": {"build"}}
COMMON = {"wall_ms", "sample_count", "missed_samples", "usage"}
FIELDS = COMMON | {"measured_ms", "interval_ms", "unsampled_commands", "steps",
                   "tests", "http_checks", "stale_approval_rejected"}
RESOURCES = ("cpu_pct", "rss_bytes")


def _require(ok):
    if not ok:
        raise ValueError("Invalid application verification evidence")


def _number(value):
    # Keep sums finite. JSON booleans are never numbers in a measurement.
    return type(value) in (int, float) and 0 <= value <= sys.float_info.max / 10


def _count(value):
    return type(value) is int and 0 <= value < 2**64


def _measurements(row):
    _require(_number(row["wall_ms"]) and row["wall_ms"] > 0)
    count = row["sample_count"]
    _require(_count(count) and _count(row["missed_samples"]))
    usage = row["usage"]
    _require(type(usage) is dict and usage.keys() == set(RESOURCES))
    for key in RESOURCES:
        values = usage[key]
        _require(type(values) is dict and values.keys() == {"low", "median", "peak"})
        if not count:
            _require(all(x is None for x in values.values()))
            continue
        low, middle, high = values["low"], values["median"], values["peak"]
        _require(all(map(_number, values.values())) and low <= middle <= high)
        if key == "rss_bytes":
            _require(_count(low) and _count(high))
        if count == 1:
            _require(low == high)
        elif count == 2:
            _require(middle == (low + high) / 2)


def validate(record):
    """Reject partial, mismatched or extended reports before aggregating them."""
    _require(type(record) is dict and record.keys() == FIELDS)
    for field, expected in (("interval_ms", 100), ("tests", 6), ("http_checks", 2)):
        _require(_count(record[field]) and record[field] == expected)
    _require(record["stale_approval_rejected"] is True)
    _measurements(record)
    steps = record["steps"]
    _require(type(steps) is list and len(steps) == len(STEPS))
    for name, step in zip(STEPS, steps):
        fields = COMMON | {"step"}
        if name in STAGES:
            fields.update(("stages_ms", "cache_restored"))
        _require(type(step) is dict and step.keys() == fields and step["step"] == name)
        _measurements(step)
        attempts = step["sample_count"] + step["missed_samples"]
        # process_usage advances a floating-point deadline and skips late windows.
        # Allow 10 microseconds of rounding at the boundary, never a full extra tick.
        _require(attempts * record["interval_ms"] <= step["wall_ms"] + 0.01)
        if name in STAGES:
            # The first verification starts cold. The edit reuses its build cache.
            _require(step["cache_restored"] is (name == "build"))
            timings = step["stages_ms"]
            _require(type(timings) is dict and timings.keys() == STAGES[name])
            _require(all(map(_count, timings.values())) and sum(timings.values()) <= step["wall_ms"])

    measured = record["measured_ms"]
    _require(_number(measured) and measured <= record["wall_ms"]
             and math.isclose(measured, sum(s["wall_ms"] for s in steps), rel_tol=1e-12))
    for field in ("sample_count", "missed_samples"):
        _require(record[field] == sum(s[field] for s in steps))
    observed = [s for s in steps if s["sample_count"]]
    _require(_count(record["unsampled_commands"])
             and record["unsampled_commands"] == len(steps) - len(observed))
    if observed:
        for key in RESOURCES:
            overall = record["usage"][key]
            ranges = [s["usage"][key] for s in observed]
            # The combined median uses raw samples, not the median of step medians.
            medians = [r["median"] for r in ranges]
            _require(overall["low"] == min(r["low"] for r in ranges)
                     and overall["peak"] == max(r["peak"] for r in ranges)
                     and min(medians) <= overall["median"] <= max(medians))
    return record
