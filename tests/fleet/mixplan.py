"""Place the independent jobs in a mixed fixture batch."""
from heapq import heapreplace
from itertools import product
from statistics import median

from job import KINDS, kind
import planner

# Rounded per-job priors from the first mixed pilot, shared by every Mac.
BASE_MS = dict(build=350, suite=130, sqlite=80)


def initial_costs(n):
    return [BASE_MS.copy() for _ in range(n)]


def _valid_batch(count, capacity):
    return (type(count) is int and count in (3, 6, 9, 12)
            and type(capacity) is int and capacity in (3, 6) and count % capacity == 0)


def _place(slots, hosts, costs, limits, active, order):
    # Each worker takes the next job in dispatch order as soon as a slot frees.
    # Charge the round trip once per host, before the first wave.
    lanes = {i: [hosts[i]["rtt_ms"]] * slots[i] for i in active}
    slowdown = {i: max(1, slots[i] / limits[i][1]) for i in active}
    assignments = [[], [], []]
    builds = [0, 0, 0]
    for job in order:
        name = KINDS[job]
        finish, _, _, i = min(
            (lanes[h][0] + costs[h][name] * slowdown[h],
             builds[h] if name == "build" else 0, len(assignments[h]), h)
            for h in active)
        assignments[i].append(job)
        if name == "build":
            builds[i] += 1
        heapreplace(lanes[i], finish)
    return max(max(times) for times in lanes.values()), assignments, sum(n * n for n in builds)


def choose(hosts, costs, count, capacity):
    """Try legal host widths, placing the longest jobs first at each width."""
    if (len(hosts) not in (1, 3) or len(hosts) != len(costs) or not _valid_batch(count, capacity)
            or any(not isinstance(row, dict) or row.keys() != BASE_MS.keys()
                   or not all(planner._value(x, 60000) and x for x in row.values())
                   for row in costs)):
        raise ValueError("Invalid placement inputs")
    # Any active slot can start a build. Reserve two logical cores and 512 MiB
    # per slot with the same memory headroom as the uniform CPU fixture.
    limits = [planner._budget(host, "cpu") for host in hosts]
    widths = [[s for s in planner.SLOTS if s <= memory] for memory, _ in limits]
    widths.extend([[0]] * (3 - len(hosts)))
    orders = {}
    best = local = None
    for slots in product(*widths):
        if not 1 <= sum(slots) <= capacity:
            continue
        # A peer's cost history must not change the local-only baseline.
        active = tuple(i for i, width in enumerate(slots) if width)
        if active not in orders:
            totals = {name: sum(costs[i][name] for i in active) for name in BASE_MS}
            orders[active] = sorted(range(count), key=lambda j: -totals[KINDS[j]])
        finish, assignments, build_skew = _place(slots, hosts, costs, limits, active, orders[active])
        jobs = list(map(len, assignments))
        if any(width > size for width, size in zip(slots, jobs)):
            continue
        if jobs[0] == count:
            local = finish if local is None else min(local, finish)
        # Keep a tied local run local. Otherwise spread the longest jobs on ties.
        key = (finish, jobs[0] != count, build_skew, max(jobs), -jobs[0], sum(slots), slots)
        if best is None or key < best:
            best = key
            plan = dict(jobs=jobs, slots=list(slots), assignments=assignments, predicted_ms=finish)
    if best is None:
        raise ValueError("Insufficient memory for even one fixture slot")
    return dict(plan, local_ms=local)


def learn(hosts, costs, plan, replies):
    """Update each observed host and kind once, using validated job timings."""
    for i, reply in enumerate(replies):
        if reply is None:
            continue
        _, cpu = planner._budget(hosts[i], "cpu")
        slowdown = max(1, plan["slots"][i] / cpu)
        samples = {}
        for row in reply["jobs"]:
            samples.setdefault(kind(row["job"]), []).append(row["wall_ms"])
        for name, times in samples.items():
            base = BASE_MS[name]
            unit = min(base * 2, max(base / 2, median(times) / slowdown))
            costs[i][name] = (costs[i][name] + unit) / 2


def admission(host, count, capacity, rounds, cached, *, confirm=None):
    """Bound a session forecast and confirm load-dependent decisions before SSH."""
    if (host is None or type(rounds) is not int or rounds < 1
            or not _valid_batch(count, capacity)):
        raise ValueError("Invalid admission inputs")
    # Median cached setup, warmup and cleanup across the three mixed trials.
    # Uncached remains an estimate from the uniform pilot plus compiler transfer.
    overhead = 4100 if cached else 8500
    lanes = [0] * capacity
    for cost in sorted((BASE_MS[k] for k in KINDS[:count]), reverse=True):
        heapreplace(lanes, lanes[0] + cost)
    ideal = max(lanes)

    def estimate(state):
        memory, cpu = planner._budget(state, "cpu")
        if not memory:
            return None, None
        # Admission runs before transport. A saved worker RTT is irrelevant here.
        local = choose([dict(state, rtt_ms=0)], initial_costs(1), count, capacity)
        raw = rounds * max(0, local["predicted_ms"] - ideal)
        # Mixed pilots saved about half an ideal batch per warm round. Allow
        # up to a full batch only when at most one third of the slots fit.
        cap = ideal if min(memory, cpu) <= capacity / 3 else ideal / 2
        return raw, min(raw, rounds * cap)

    raw, saving = estimate(host)
    observations = [saving]
    if saving is not None and saving > overhead:
        # Would an idle CPU with room for all requested slots also pay for SSH?
        idle = dict(host, idle_cores=host["logical_cores"], load_1m=0,
                    available_bytes=(planner.RESERVE_MIB + capacity * planner.COST["cpu"][2]) * 2**20)
        unloaded = estimate(idle)[1]
        if unloaded <= overhead:
            if confirm is None:
                # Without corroboration, use only the unloaded forecast.
                saving = unloaded
            else:
                observations.extend(estimate(confirm())[1] for _ in range(2))
                # Require a majority and a still-busy latest sample. The newest
                # memory check always wins when even one local slot cannot fit.
                saving = observations[-1]
                if saving is not None:
                    votes = [s if s is not None else rounds * ideal for s in observations]
                    saving = min(saving, median(votes))
    return dict(connect=saving is None or saving > overhead, overhead_ms=overhead,
                potential_saving_ms=saving, ideal_batch_ms=ideal, raw_saving_ms=raw,
                estimates_ms=observations,
                reason="memory" if saving is None else "savings" if saving > overhead else "overhead")


def reconsider(gate, previous_ms, current_ms, remaining):
    """Use completed local work to decide if the remaining batches can repay setup."""
    ideal = gate["ideal_batch_ms"]
    # Allow for staging and communication beyond the ideal CPU-only schedule.
    # Count the faster of two real batches, with a ceiling even for two stalls.
    target = ideal * 1.25
    gain = min(2 * ideal, min(previous_ms, current_ms) - target)
    if remaining * gain > gate["overhead_ms"]:
        return dict(local_ms=[previous_ms, current_ms], target_ms=target,
                    remaining_rounds=remaining, potential_saving_ms=remaining * gain)
    return None
