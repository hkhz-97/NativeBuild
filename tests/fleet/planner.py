"""Choose a placement for a batch of independent, identical fixture jobs."""
from functools import lru_cache
import itertools
import math


# Estimates for the two reviewed fixtures, not machine-specific limits.
# Wall time per job before contention, logical cores, per-slot memory in MiB.
COST = {"tiny": (100, 1, 192), "cpu": (300, 2, 512)}
RESERVE_MIB = 512
SLOTS = (0, 1, 2, 3, 6)


def _value(x, maximum):
    return type(x) in (float, int) and 0 <= x <= maximum


def reading(sample, round_trip_ms):
    fields = {"logical_cores", "idle_cores", "available_bytes", "load_1m", "sample_ms"}
    if not isinstance(sample, dict) or set(sample) != fields:
        raise ValueError("Invalid host capacity")
    cores, available = sample["logical_cores"], sample["available_bytes"]
    if (type(cores) is not int or not 1 <= cores <= 4096
            or type(available) is not int or not 0 <= available <= 2**60
            or not _value(sample["idle_cores"], cores)
            or not _value(sample["load_1m"], 10**6)
            or not _value(round_trip_ms, 30000)
            or not _value(sample["sample_ms"], round_trip_ms + 1)):
        raise ValueError("Invalid capacity measurement")
    return dict(sample, rtt_ms=max(0, round_trip_ms - sample["sample_ms"]))


def _budget(host, case):
    if host is None:
        # A late reading is not capacity. Never assign work on a stale sample.
        return 0, 1
    _, cores, memory = COST[case]
    slots = max(0, (host["available_bytes"] // 2**20 - RESERVE_MIB) // memory)
    logical = host["logical_cores"]
    # A busy minute limits optimism about an unusually idle short sample.
    ceiling = logical / max(1, host["load_1m"] / logical)
    return slots, max(1, min(host["idle_cores"], ceiling)) / cores


@lru_cache(maxsize=8)
def _candidates(count, capacity):
    options = []
    for slots in itertools.product(SLOTS, repeat=3):
        if not 1 <= sum(slots) <= capacity:
            continue
        choices = [range(s, count + 1) if s else (0,) for s in slots]
        for jobs in itertools.product(*choices):
            if sum(jobs) == count:
                options.append((slots, jobs))
    return options


def choose(hosts, costs, count, capacity, case):
    """Minimize the predicted last reply, accounting for simultaneous waves."""
    if (len(hosts) not in (1, 3) or len(hosts) != len(costs) or case not in COST
            or type(count) is not int or count not in (3, 6, 9, 12)
            or type(capacity) is not int or capacity not in (3, 6) or count % capacity
            or not all(_value(x, 60000) and x for x in costs)):
        raise ValueError("Invalid placement inputs")
    limits = [_budget(h, case) for h in hosts]
    # Precompute the cost of each concurrency level once per host.
    waves = [{s: cost * max(1, s / cpu) for s in SLOTS if 0 < s <= mem}
             for cost, (mem, cpu) in zip(costs, limits)]
    waves.extend({} for _ in range(3 - len(waves)))
    best = None
    local = None
    for slots, jobs in _candidates(count, capacity):
        if any(s and s not in wave for s, wave in zip(slots, waves)):
            continue
        finish = max(hosts[i]["rtt_ms"] + math.ceil(jobs[i] / s) * waves[i][s]
                     for i, s in enumerate(slots) if s)
        if jobs[0] == count:
            local = finish if local is None else min(local, finish)
        # Prefer fewer remote jobs on a tie, then the least concurrency.
        key = (finish, -jobs[0], sum(slots), slots, jobs)
        if best is None or key < best:
            best = key
    if best is None:
        raise ValueError("Insufficient memory for even one fixture slot")
    finish, _, _, slots, jobs = best
    return dict(jobs=list(jobs), slots=list(slots), predicted_ms=finish, local_ms=local)


def learn(hosts, costs, plan, replies, case):
    """Learn only from this route. Do not let one delayed reply dominate."""
    base = COST[case][0]
    for i, reply in enumerate(replies):
        if reply is None:
            continue
        slots = plan["slots"][i]
        _, cpu = _budget(hosts[i], case)
        elapsed = reply["elapsed_ms"] - hosts[i]["rtt_ms"]
        unit = elapsed / math.ceil(plan["jobs"][i] / slots) / max(1, slots / cpu)
        costs[i] = (costs[i] + min(base * 2, max(base / 2, unit))) / 2


def admission(host, count, capacity, case, rounds, cached):
    """Before SSH, compare predicted local time to an optimistic parallel run."""
    if (case not in COST or host is None or type(rounds) is not int or rounds < 1
            or type(count) is not int or count not in (3, 6, 9, 12)
            or type(capacity) is not int or capacity not in (3, 6) or count % capacity):
        raise ValueError("Invalid admission inputs")
    base = COST[case][0]
    local = choose([host], [base], count, capacity, case) if _budget(host, case)[0] else None
    # Prior setup, first use and cleanup from the cached and full-bundle pilots.
    overhead = 3200 if cached else 8000
    ideal = base * (count // capacity)
    saving = None if local is None else rounds * max(0, local["predicted_ms"] - ideal)
    return dict(connect=saving is None or saving > overhead, overhead_ms=overhead,
                potential_saving_ms=saving)
