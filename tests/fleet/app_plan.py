"""Estimate whether two cached peers can repay startup for the bundled Next.js jobs."""
import planner
from worker import TOOLS


# Rounded priors from the three-Mac restore trials. One batch always contains
# three independent jobs. The split still runs one of them on the controller.
LOCAL_MS = 14000
SPLIT_MS = 11000
OVERHEAD_MS = 5500
RESTORE_AND_CLEANUP_MS = 4000
CORES_PER_JOB = 2
# The largest sampled process tree in the split trials used 859.38 MiB.
# Round up to 128 MiB units. The host reserve is separate from each job.
MIB_PER_JOB = 896


def _checked(state):
    """Revalidate a normalized planner reading without charging its RTT per job."""
    if not isinstance(state, dict):
        raise ValueError("Invalid application capacity")
    raw = state.copy()
    rtt = raw.pop("rtt_ms", None)
    sample = raw.get("sample_ms")
    if not planner._value(rtt, 30000) or not planner._value(sample, 30000):
        raise ValueError("Invalid application observation time")
    return planner.reading(raw, rtt + sample)


def _memory_cores(state):
    available = max(0, state["available_bytes"] / 2**20 - planner.RESERVE_MIB)
    return available * CORES_PER_JOB / MIB_PER_JOB


def _cores(state):
    logical = state["logical_cores"]
    ceiling = logical / max(1, state["load_1m"] / logical)
    return min(state["idle_cores"], ceiling, _memory_cores(state))


def _estimate(state, rounds):
    cores = max(1, _cores(state))
    # Cap slowdown at 2x, including the controller's single job in the split.
    local = rounds * LOCAL_MS * min(2, max(1, 3 * CORES_PER_JOB / cores))
    split = rounds * SPLIT_MS * min(2, max(1, CORES_PER_JOB / cores))
    return dict(local_ms=local, split_ms=split, saving_ms=local - split)


def initial(rounds, cached, sample):
    """Decide whether to open any connections before learning about the peers."""
    if type(rounds) is not int or rounds not in (1, 2) or type(cached) is not bool:
        raise ValueError("Invalid application admission inputs")
    if not cached:
        return dict(connect=False, reason="cache-disabled", readings=[],
                    local_ms=None, split_ms=None, saving_ms=None, overhead_ms=None)
    readings = [_checked(sample())]
    estimate = _estimate(readings[0], rounds)
    if (rounds * (LOCAL_MS - SPLIT_MS) <= OVERHEAD_MS < estimate["saving_ms"]
            and _memory_cores(readings[0]) >= CORES_PER_JOB):
        # A load-dependent reversal needs a majority and a still-busy latest
        # reading. Keep both time estimates from the same observation.
        readings.extend(_checked(sample()) for _ in range(2))
        estimates = [_estimate(state, rounds) for state in readings]
        middle = sorted(estimates, key=lambda row: row["saving_ms"])[1]
        estimate = min(middle, estimates[-1], key=lambda row: row["saving_ms"])

    if _memory_cores(readings[-1]) < CORES_PER_JOB:
        reason = "controller-capacity"
    else:
        reason = "savings" if estimate["saving_ms"] > OVERHEAD_MS else "overhead"
    return dict(connect=reason == "savings", reason=reason, readings=readings,
                overhead_ms=OVERHEAD_MS, **estimate)


def peers(gate, inventories, startup_ms, *, local_ready_ms=0):
    """Check both inventories and revise the one-time overhead before staging."""
    if (not isinstance(inventories, list) or len(inventories) != 2
            or not planner._value(startup_ms, 600000)
            or not planner._value(local_ready_ms, startup_ms)):
        raise ValueError("Invalid application probe")
    cores = []
    for row in inventories:
        if (not isinstance(row, dict) or set(row) != {"missing", "reading"}
                or not isinstance(row["missing"], list)
                or row["missing"] != [tool for tool in TOOLS if tool in row["missing"]]):
            raise ValueError("Invalid application runtime inventory")
        cores.append(_cores(_checked(row["reading"])))

    # Both placements prepare the controller. Only the time in excess of
    # that common work is an additional cost of contacting peers.
    extra = startup_ms - local_ready_ms
    overhead = max(OVERHEAD_MS, extra + RESTORE_AND_CLEANUP_MS)
    if any(row["missing"] for row in inventories):
        reason = "runtime-miss"
    elif min(cores) < CORES_PER_JOB:
        reason = "peer-capacity"
    elif gate["reason"] in ("cache-disabled", "controller-capacity"):
        reason = gate["reason"]
    else:
        reason = "savings" if gate["saving_ms"] > overhead else "overhead"
    return dict(connect=reason == "savings", reason=reason, overhead_ms=overhead,
                startup_ms=startup_ms, extra_startup_ms=extra, effective_cores=cores)
