#!/usr/bin/env python3
"""Compare static and adaptive scheduling on the same macOS mixed workload.

One batch runs two Node builds and one SQLite verification. The clock, worker
checks and 10 ms foreground samples match measure_mixed.py. Host readings,
history checks and the optional competing CPU process are outside that tree.
"""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

import measure_mixed as mixed
from measure_scheduler import distribution


STRATEGIES = ("static", "adaptive")
POLICY = {
    "enabled": True, "max_concurrent": 4, "max_heavy": 2, "max_full_checks": 1,
    "cpu": {"target_utilization_percent": 90},
    "memory": {"max_usage_percent": 95, "reserve_mib": 512},
    "queue": {"default_timeout_seconds": 20},
}

# The pipe closes even if the driver dies. Bound the total load to three minutes.
BUSY = """
import select, sys, time
start = time.monotonic()
cpu = time.process_time()
print('ready', flush=True)
while not select.select([sys.stdin], [], [], 0)[0]:
    end = time.monotonic() + 0.02
    if end > start + 180:
        sys.exit(1)
    while time.monotonic() < end:
        pass
print(100 * (time.process_time() - cpu) / (time.monotonic() - start))
"""


@contextmanager
def competition(report):
    if not report["competing_cpu"]:
        yield
        return
    with subprocess.Popen([sys.executable, "-I", "-S", "-c", BUSY],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as load:
        try:
            mixed.require(load.stdout.readline().strip() == "ready", "CPU load failed to start")
            yield
        finally:
            try:
                output, _ = load.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                load.kill()
                raise
        mixed.require(load.returncode == 0, "Competing CPU load expired")
        report["competing_cpu_pct"] = float(output)


def host():
    # Darwin pressure flag followed by sys/sysctl.h's xsw_usage, without padding between them.
    raw = subprocess.check_output(["/usr/sbin/sysctl", "-b", "kern.memorystatus_vm_pressure_level",
                                   "vm.swapusage"], timeout=5)
    level, _, _, used, _, _ = struct.unpack("=IQQQII", raw)
    return dict(pressure={1: "normal", 2: "warning", 4: "critical"}.get(level, "unknown"),
                swap_bytes=used)


def admissions(binary, env, inputs, strategy, pair):
    events = []
    for project, task, _ in inputs:
        latest = json.loads(subprocess.check_output([binary, "history", project], env=env,
                                                     stderr=subprocess.PIPE, timeout=10))[0]
        mixed.require(latest["task"] == task and latest["status"] == "passed"
                      and latest["run_id"] > pair * len(inputs), "Missing completed run")
        details = latest["details"]
        item = dict(task=task, queue_ms=details["queue_ms"])
        mixed.require(("adaptive" in details) == (strategy == "adaptive"), "Unexpected strategy")
        if strategy == "adaptive":
            decision = details["adaptive"]
            item.update(millicores=decision["millicores"], memory_mib=decision["memory_mib"],
                        wait_reason=decision["wait_reason"])
        events.append(item)
    return events


def summarize(rows):
    summary = mixed.summarize(rows)
    admissions = [event for row in rows for event in row["admissions"]]
    readings = [row[key] for row in rows for key in ("before", "after")]
    summary.update(queue_ms=distribution(a["queue_ms"] for a in admissions),
                   pressure=Counter(r["pressure"] for r in readings),
                   swap_bytes=distribution(r["swap_bytes"] for r in readings))
    if "wait_reason" in admissions[0]:
        summary["last_wait_reasons"] = Counter(a["wait_reason"] for a in admissions if a["wait_reason"])
    return summary


def compare(binary, work, report):
    report["node"] = subprocess.check_output(["node", "-p", "process.versions.node"],
                                             env={"PATH": os.environ["PATH"]}, timeout=15).decode().strip()
    inputs = mixed.projects(work, report["node"])
    plans = {}
    for name in STRATEGIES:
        home = work / name
        plans[name] = mixed.prepare(binary, home, POLICY["max_heavy"], inputs)
        (home / "config.json").write_text(json.dumps({"scheduler": dict(POLICY, strategy=name)}))
    mixed.require(plans["static"][:2] == plans["adaptive"][:2], "Commands or input identities differ")

    report.update(warmup={}, runs={name: [] for name in STRATEGIES})
    with competition(report):
        for pair in range(report["pairs"] + 1):
            for name in STRATEGIES if pair % 2 else reversed(STRATEGIES):
                report["current"] = dict(variant=name, pair=pair)
                before = host()
                row = mixed.run(binary, work / name, POLICY["max_heavy"], inputs, plans[name])
                row.update(before=before, after=host(),
                           admissions=admissions(binary, plans[name][2], inputs, name, pair))
                if pair:
                    report["runs"][name].append(row)
                else:
                    report["warmup"][name] = row
    del report["current"]
    summary = {name: summarize(rows) for name, rows in report["runs"].items()}
    old, new = (summary[name]["wall_ms"]["median"] for name in STRATEGIES)
    report.update(summary=summary, median_change_percent=100 * (new / old - 1),
                  verdict="measured" if report["pairs"] >= 20 else "smoke")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--competing-cpu", action="store_true", help="Run one busy CPU process")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private report file")
    binary = args.binary.resolve(strict=True)
    report = dict(schema_version=1, interval_ms=1000 * mixed.INTERVAL, pairs=args.pairs,
                  policy=POLICY, sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                  competing_cpu=args.competing_cpu, verdict="invalid")
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(binary, Path(work).resolve(), report)
    except mixed.InvalidTrial as exc:
        report["failure"] = str(exc)
    except (ValueError, KeyError, TypeError, IndexError, OSError, struct.error,
            subprocess.SubprocessError) as exc:
        # Keep raw output, private paths and approval digests out of reports.
        report["failure"] = type(exc).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("warmup", "runs")}, indent=2))
    return int(report["verdict"] == "invalid")


if __name__ == "__main__":
    sys.exit(main())
