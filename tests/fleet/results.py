"""Validate disposable worker replies and summarize matched workflow rounds."""
import math
import sys
from statistics import median


TIMINGS = ("wall_ms", "inspect_ms", "run_ms", "queue_ms")
COUNTS = ("sample_count", "missed_samples", "unsampled_commands")
RESOURCES = ("cpu_pct", "rss_bytes")
FIELDS = {"job", *TIMINGS, *COUNTS, *RESOURCES}
ROUTES = ("serial", "parallel", "distributed")
PLACEMENTS = ("adaptive", "background")


def _number(value):
    # Leave room to average two readings for an even-sized median.
    return type(value) in (float, int) and 0 <= value <= sys.float_info.max / 2


def _count(value):
    return type(value) is int and value >= 0


def _valid_range(reading, observed):
    if reading is None:
        return not observed
    if not isinstance(reading, dict) or reading.keys() != {"low", "median", "peak"}:
        return False
    if not observed:
        return all(value is None for value in reading.values())
    return (all(map(_number, reading.values()))
            and reading["low"] <= reading["median"] <= reading["peak"])


def validate_reply(reply, jobs):
    """Require one complete measurement per assigned job, in any arrival order."""
    if (not isinstance(jobs, list) or not all(map(_count, jobs)) or len(set(jobs)) != len(jobs)
            or not isinstance(reply, list) or len(reply) != len(jobs)):
        raise ValueError("Invalid job inventory")
    pending = set(jobs)
    for row in reply:
        if (not isinstance(row, dict) or row.keys() != FIELDS
                or not _count(row["job"]) or row["job"] not in pending):
            raise ValueError("Unexpected job reply")
        pending.remove(row["job"])
        if (not all(_number(row[k]) for k in TIMINGS)
                or not all(_count(row[k]) for k in COUNTS)
                or not math.isclose(row["wall_ms"], row["inspect_ms"] + row["run_ms"])
                or row["queue_ms"] > row["run_ms"]
                or not (0 <= 2 - row["unsampled_commands"] <= row["sample_count"])
                or (row["unsampled_commands"] == 2) != (row["sample_count"] == 0)
                or not all(_valid_range(row[k], row["sample_count"] > 0) for k in RESOURCES)):
            raise ValueError("Invalid job measurements")
    return sorted(reply, key=lambda row: row["job"])


def _range(values):
    return dict(low=min(values), median=median(values), peak=max(values))


def job_stats(rows):
    """Summarize job trees individually. Peaks on concurrent jobs cannot be added."""
    stats = dict(jobs=len(rows))
    stats.update({key: _range([r[key] for r in rows]) for key in TIMINGS})
    stats.update({key: sum(r[key] for r in rows) for key in COUNTS})
    for key in RESOURCES:
        observed = [r[key] for r in rows if r["sample_count"]]
        stats[key] = dict(low=min((r["low"] for r in observed), default=None),
                          median=median(r["median"] for r in observed) if observed else None,
                          peak=max((r["peak"] for r in observed), default=None))
    return stats


def _host(records):
    stats = job_stats([job for host in records for job in host["jobs"]])
    return dict(stats, elapsed_ms=_range([host["elapsed_ms"] for host in records]))


def summarize(rounds):
    """Compare distribution with each local strategy within the same round."""
    if not rounds or any(set(trial) != set(ROUTES) for trial in rounds):
        raise ValueError("Incomplete rounds")
    routes = {}
    jobs = list(range(sum(len(host["jobs"]) for host in rounds[0]["serial"]["hosts"])))
    for route in ROUTES:
        batches = [trial[route] for trial in rounds]
        assignments = None
        for batch in batches:
            hosts = batch["hosts"]
            if (not hosts or not _number(batch["wall_ms"])
                    or any(not host["jobs"] or not _number(host["elapsed_ms"]) for host in hosts)):
                raise ValueError("Inconsistent host measurements")
            validate_reply([row for host in hosts for row in host["jobs"]], jobs)
            current = [{row["job"] for row in host["jobs"]} for host in hosts]
            if assignments is not None and current != assignments:
                raise ValueError("Host assignments changed")
            assignments = current
        by_host = zip(*(batch["hosts"] for batch in batches))
        routes[route] = dict(total_ms=sum(b["wall_ms"] for b in batches),
                             wall_ms=_range([b["wall_ms"] for b in batches]),
                             hosts=[_host(records) for records in by_host])
    comparisons = {}
    for route in ("serial", "parallel"):
        deltas = [trial["distributed"]["wall_ms"] - trial[route]["wall_ms"] for trial in rounds]
        comparisons[route] = dict(median_delta_ms=median(deltas),
                                  wins=sum(delta < 0 for delta in deltas), ties=deltas.count(0))
    return dict(rounds=len(rounds), routes=routes, comparisons=comparisons)


def _check_batch(batch, route, count, capacity):
    """Fixed routes pin each job to a host. Adaptive slots can move between rounds."""
    host_count = 1 if route == "parallel" else 3
    if not isinstance(batch, dict) or not _number(batch.get("wall_ms")):
        raise ValueError("Invalid batch measurement")
    hosts = batch.get("hosts")
    if not isinstance(hosts, list) or len(hosts) != host_count:
        raise ValueError("Unexpected host count")
    if route in PLACEMENTS:
        decision = batch.get("decision_ms")
        slots = batch.get("slots")
        if not _number(decision) or decision > batch["wall_ms"]:
            raise ValueError("Invalid scheduling time")
        if (not isinstance(slots, list) or len(slots) != host_count
                or any(not _count(s) or s not in (0, 1, 2, 3, 6) for s in slots)
                or sum(slots) > capacity):
            raise ValueError("Invalid slot allocation")
    else:
        slots = [capacity // host_count] * host_count
    assigned = []
    for i, (host, width) in enumerate(zip(hosts, slots)):
        if width == 0:
            if host is not None:
                raise ValueError("Unexpected result from idle host")
            continue
        if (not isinstance(host, dict) or not _number(host.get("elapsed_ms"))
                or not isinstance(host.get("jobs"), list) or len(host["jobs"]) < width):
            raise ValueError("Invalid active host")
        if route in PLACEMENTS:
            assigned.extend(host["jobs"])
        else:
            validate_reply(host["jobs"], list(range(i, count, host_count)))
    if route in PLACEMENTS:
        validate_reply(assigned, list(range(count)))


def summarize_adaptive(rounds, count, capacity, *, standalone=False, background=False):
    """Compare the selected placement's wall time with each control in the same round."""
    target = "background" if background else "adaptive"
    controls = ("parallel", "distributed", "adaptive") if background else ("parallel", "distributed")
    names = (target,) if standalone else (*controls, target)
    if (not _count(count) or count not in (3, 6, 9, 12) or not _count(capacity)
            or capacity not in (3, 6) or count % capacity):
        raise ValueError("Invalid batch limits")
    if not rounds or any(not isinstance(r, dict) or set(r) != set(names) for r in rounds):
        raise ValueError("Incomplete adaptive rounds")
    routes = {}
    for name in names:
        batches = [r[name] for r in rounds]
        for batch in batches:
            _check_batch(batch, name, count, capacity)
        hosts = []
        for records in zip(*(batch["hosts"] for batch in batches)):
            active = [record for record in records if record is not None]
            hosts.append(_host(active) if active else None)
        times = [batch["wall_ms"] for batch in batches]
        routes[name] = dict(total_ms=sum(times), wall_ms=_range(times), hosts=hosts)
        if name in PLACEMENTS:
            routes[name]["decision_ms"] = _range([batch["decision_ms"] for batch in batches])
    comparisons = {}
    for name in names[:-1]:
        deltas = [r[target]["wall_ms"] - r[name]["wall_ms"] for r in rounds]
        comparisons[name] = dict(median_delta_ms=median(deltas),
                                 wins=sum(d < 0 for d in deltas), ties=deltas.count(0))
    return dict(rounds=len(rounds), routes=routes, comparisons=comparisons)
