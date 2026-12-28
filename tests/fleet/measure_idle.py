"""Compare idle worker processes with identical imports and a fixed warmup."""
import argparse
from contextlib import nullcontext
import json
from pathlib import Path
import subprocess
import sys
import time


SCRIPT = Path(__file__).resolve()
WARMUP = 1
INTERVAL = 0.010
MODES = ("baseline", "monitored")


def worker(mode, seconds):
    # Keep both processes identical except for the active monitor thread.
    import capacity
    from monitor import Monitor
    from process_usage import _ticks

    completed = 0

    def collect():
        nonlocal completed
        state = capacity.snapshot()
        completed += 1
        return state

    with (Monitor(collect) if mode == "monitored" else nullcontext()) as monitor:
        time.sleep(WARMUP)
        before = completed
        start = _ticks()
        cpu = time.process_time_ns()
        time.sleep(seconds)
        cpu_ns = time.process_time_ns() - cpu
        end = _ticks()
        readings = completed - before
        if mode == "monitored" and (not readings or monitor.read() is None):
            raise ValueError("Monitor did not produce fresh readings")
    return dict(start=start, end=end, cpu_ns=cpu_ns, readings=readings)


def summarize(result, tick_ms):
    from process_usage import usage

    if result["returncode"]:
        raise ValueError("Idle worker failed")
    window = json.loads(result["stdout"])
    start, end = window["start"], window["end"]
    # Each CPU sample spans the previous valid timestamp through the current
    # one. Exclude both edges if any part fell outside the idle interval.
    samples = result["samples"]
    idle = [b for a, b in zip(samples, samples[1:])
            if start <= a["mach_ticks"] < b["mach_ticks"] <= end]
    if not idle or any(row["processes"] != 1 for row in idle):
        raise ValueError("Expected complete intervals from one idle process")
    wall_ms = (end - start) * tick_ms
    return dict(wall_ms=wall_ms, avg_cpu_pct=100 * window["cpu_ns"] / 1e6 / wall_ms,
                readings=window["readings"], sample_count=len(idle),
                missed_samples=result["missed_samples"], **usage(idle))


def run(seconds, reverse):
    from mach_clock import milliseconds_per_tick
    from process_usage import measure

    order = MODES[::-1] if reverse else MODES
    report = dict(interval_ms=INTERVAL * 1000, warmup_ms=WARMUP * 1000,
                  seconds=seconds, order=order)
    for mode in order:
        argv = [sys.executable, "-I", "-B", str(SCRIPT), "--worker", mode, "--seconds", str(seconds)]
        result = measure(argv, SCRIPT.parent, {"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                         interval=INTERVAL, timeout=seconds + WARMUP + 20,
                         include_ticks=True, stdin=subprocess.DEVNULL)
        report[mode] = summarize(result, milliseconds_per_tick())
    return report


def main():
    sys.path[:0] = [str(SCRIPT.parent), str(SCRIPT.parents[1])]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=int, default=5, help="Idle seconds per process (1 to 300)")
    parser.add_argument("--reverse", action="store_true", help="Run the monitored process first")
    parser.add_argument("--worker", choices=MODES, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "darwin" or not 1 <= args.seconds <= 300:
        parser.error("Use macOS and choose 1 to 300 idle seconds")
    try:
        report = worker(args.worker, args.seconds) if args.worker else run(args.seconds, args.reverse)
        print(json.dumps(report, allow_nan=False))
    except (ValueError, OSError, subprocess.SubprocessError):
        parser.exit(1, "Idle comparison failed. Verify the worker and resource sampler.\n")


if __name__ == "__main__":
    main()
