#!/usr/bin/env python3
"""Pace mixed macOS batches across clean and upgraded static and adaptive homes.

Each sample covers two Node builds and a SQLite verification. Initial inspection,
legacy seeding, validation and pacing are outside the mixed workload clock.
"""
import argparse
from contextlib import closing
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from measure_adaptive import POLICY, STRATEGIES, admissions, host, summarize
import measure_mixed as mixed
from measure_mixed import require
from measure_scheduler import distribution


SLOTS = POLICY["max_heavy"]
HOUR = 3600
PACE = 30


def timeline(home, version, batches, seed=()):
    path = (home / "timeline.sqlite3").as_uri()
    with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
        require(db.execute("PRAGMA user_version").fetchone() == (version,), "Wrong timeline schema")
        counts = db.execute("SELECT status, count(*) FROM runs GROUP BY status").fetchall()
        require(counts == [("passed", 3 * batches)], "Incomplete or duplicate history")
        original = db.execute("SELECT * FROM runs ORDER BY run_id LIMIT 3").fetchall()
        require(not seed or original == seed, "Upgrade changed the legacy history")
        if version == 3:
            require(not db.execute("SELECT 1 FROM scheduler_tasks LIMIT 1").fetchone(),
                    "Scheduler still has requests")
        return original


def prepare(binary, legacy, work, inputs, strategies):
    plans = {}
    for strategy in strategies:
        for state in ("clean", "upgraded"):
            name = f"{state}_{strategy}"
            home = work / name
            seed = ()
            if state == "upgraded":
                previous = mixed.prepare(legacy, home, None, inputs)
                mixed.run(legacy, home, None, inputs, previous)
                seed = timeline(home, 2, 1)
                # The same checkout and current approval must work in both homes.
                plan = (*clean[:2], previous[2])
            else:
                clean = plan = mixed.prepare(binary, home, SLOTS, inputs)
            policy = dict(POLICY, strategy=strategy)
            (home / "config.json").write_text(json.dumps({"scheduler": policy}))
            plans[name] = (strategy, plan, seed)
    require(len({json.dumps(plan[:2]) for _, plan, _ in plans.values()}) == 1,
            "Approvals or inputs differ")
    return plans


def baseline(binary, work, plans):
    for strategy, (_, _, env), _ in plans.values():
        status = json.loads(subprocess.check_output(
            [binary, "scheduler", "status", work / "left", "--json"], env=env,
            stderr=subprocess.PIPE, timeout=10))
        require(status["enabled"] and status["strategy"] == strategy and not status["paused"]
                and status["queued"] == 0 and not status["legacy_lock_busy"]
                and all(s["used"] == 0 for s in status["slots"].values())
                and all(b["reserved"] == 0 for b in status["budgets"].values()),
                "Unexpected policy or outstanding reservations")
    # Look for detached helpers with the disposable path in argv. mixed.worker
    # separately checks the actual Node PIDs, including workers with relative argv.
    commands = subprocess.check_output(["/bin/ps", "-axww", "-o", "command="], timeout=10)
    return dict(host(), idle_homes=len(plans),
                matching_processes=sum(os.fsencode(work) in line for line in commands.splitlines()))


def batch(binary, home, inputs, prepared, index):
    strategy, (commands, identities, env), seed = prepared
    offset = index % len(inputs)
    projects, commands, identities = (items[offset:] + items[:offset] for items in (inputs, commands, identities))
    before = host()
    row = mixed.run(binary, home, SLOTS, projects, (commands, identities, env))
    after = host()
    previous = index + bool(seed)
    timeline(home, 3, previous + 1, seed)
    events = admissions(binary, env, inputs, strategy, previous)
    for (project, _, _), event in zip(inputs, events):
        require(type(event["queue_ms"]) is int and event["queue_ms"] >= 0, "Invalid wait")
        event["project"] = project.name
    row.update(before=before, after=after, admissions=events, first_project=projects[0][0].name)
    return row


def summary(rows):
    result = summarize(rows)
    width = max(1, (len(rows) - 1) // 4)
    span = rows[-1]["end_s"] - rows[0]["start_s"]
    result.update(span_s=span, paced_jobs_per_minute=180 * len(rows) / span,
                  active_jobs_per_minute=180000 * len(rows) / sum(row["wall_ms"] for row in rows),
                  first=mixed.summarize(rows[:1]), warm=mixed.summarize(rows[1:]),
                  early=mixed.summarize(rows[1:1 + width]), late=mixed.summarize(rows[-width:]))
    result["project_queue_ms"] = {
        event["project"]: distribution(row["admissions"][i]["queue_ms"] for row in rows)
        for i, event in enumerate(rows[0]["admissions"])
    }
    return result


def checkpoint(output, report):
    # Preserve the last complete private JSON snapshot even on interruption.
    with tempfile.NamedTemporaryFile("w", dir=output.parent, delete=False) as tmp:
        try:
            json.dump(report, tmp, allow_nan=False)
            tmp.write("\n")
            tmp.close()
            os.replace(tmp.name, output)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def compare(args, work, report):
    node = subprocess.check_output(["node", "-p", "process.versions.node"],
                                   env={"PATH": os.environ["PATH"]}, timeout=15, text=True).strip()
    inputs = mixed.projects(work, node)
    plans = prepare(args.binary, args.legacy, work, inputs, [args.strategy] if args.strategy else STRATEGIES)
    runs = {name: [] for name in plans}
    report.update(node=node, before=baseline(args.binary, work, plans), runs=runs, completed_rounds=0)
    require(report["before"]["matching_processes"] == 0, "Legacy process remained")
    rounds = math.ceil(args.seconds / args.interval) + 1
    started = time.monotonic()
    for index in range(rounds):
        deadline = min(index * args.interval, args.seconds)
        delay = started + deadline - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if args.seconds >= HOUR:
            require(time.monotonic() - started - deadline < args.interval, "Missed pacing interval")
        for name in (plans if index % 2 == 0 else reversed(plans)):
            report["current"] = dict(round=index, variant=name)
            rows = runs[name]
            if index == rounds - 1:
                # Alternation can put the last batch earlier in the round than the first.
                time.sleep(max(0, started + rows[0]["start_s"] + args.seconds - time.monotonic()))
            begin = time.monotonic() - started
            row = batch(args.binary, work / name, inputs, plans[name], index)
            row.update(start_s=begin, end_s=time.monotonic() - started)
            rows.append(row)
        del report["current"]
        report["completed_rounds"] = index + 1
        checkpoint(args.output, report)
    report.update(elapsed_s=time.monotonic() - started, after=baseline(args.binary, work, plans))
    require(report["after"]["matching_processes"] == 0, "Workload processes remained")
    report["summary"] = {name: summary(rows) for name, rows in runs.items()}
    for name, item in report["summary"].items():
        item.update(legacy_rows_preserved=len(plans[name][2]), schema=3)
        require(item["span_s"] >= args.seconds and item["wall_ms"]["count"] == rounds,
                "Incomplete paced workload")
    report["swap_change_bytes"] = report["after"]["swap_bytes"] - report["before"]["swap_bytes"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--legacy", type=Path, required=True, help="Trusted pre-queue NB-22 binary")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=HOUR)
    parser.add_argument("--interval", type=float, default=PACE)
    parser.add_argument("--strategy", choices=STRATEGIES, help="Diagnose one strategy independently")
    args = parser.parse_args()
    if sys.platform != "darwin" or not all(math.isfinite(x) and x > 0 for x in (args.seconds, args.interval)):
        parser.error("Use macOS and positive finite durations")
    args.binary, args.legacy = (path.resolve(strict=True) for path in (args.binary, args.legacy))
    hashes = {k: hashlib.sha256(getattr(args, k).read_bytes()).hexdigest() for k in ("binary", "legacy")}
    if hashes["binary"] == hashes["legacy"]:
        parser.error("Supply distinct current and legacy releases")
    report = dict(schema_version=1, verdict="incomplete", seconds=args.seconds, interval_s=args.interval,
                  sample_interval_ms=1000 * mixed.INTERVAL, policy=POLICY, sha256=hashes,
                  strategy=args.strategy)
    try:
        with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            json.dump(report, file)
    except FileExistsError:
        parser.error("Use a new private report path")
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(args, Path(work).resolve(), report)
        report["verdict"] = "measured" if args.seconds >= HOUR and args.interval <= PACE else "smoke"
        if args.strategy and report["verdict"] == "measured":
            report["verdict"] = "partial"
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        report.update(verdict="invalid", failure=str(exc) if isinstance(exc, mixed.InvalidTrial)
                      else type(exc).__name__)
    checkpoint(args.output, report)
    print(json.dumps({k: v for k, v in report.items() if k != "runs"}, indent=2))
    return int(report["verdict"] == "invalid")


if __name__ == "__main__":
    sys.exit(main())
