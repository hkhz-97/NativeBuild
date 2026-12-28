#!/usr/bin/env python3
"""Exercise adaptive admission in isolated CLI processes without exhausting the host."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

from fair_queue import BUILD, trial
from measure_scheduler import approval


def configure(q, **settings):
    policy = dict(enabled=True, max_heavy=2, **settings)
    (q.state / "config.json").write_text(json.dumps({"scheduler": policy}))


def project(q, name, mib):
    root = q.root / name
    root.mkdir()
    (root / "package.json").write_text('{"scripts":{"build":"node build.mjs"}}')
    (root / "build.mjs").write_text(f"const root = {json.dumps(str(q.root))};\n" + BUILD)
    task = dict(estimated_memory_mib=mib)
    (root / "nativebuild.json").write_text(json.dumps(dict(tasks=dict(build=task))))
    return root


def history(q, root):
    return json.loads(subprocess.check_output([q.binary, "history", root], env=q.env, timeout=5))


def light_check(q):
    probe = q.root / "probe"
    probe.mkdir()
    (probe / "package.json").write_text('{"scripts":{"check":"node --check task.js"}}')
    (probe / "task.js").write_text("const ok = true;")
    (probe / "nativebuild.json").write_text('{"tasks":{"check":{"estimated_memory_mib":64}}}')
    plan = json.loads(subprocess.check_output([q.binary, "inspect", probe], env=q.env, timeout=5))
    return [q.binary, "run", probe, "check", "--approve", plan["tasks"]["check"]["approval"]]


def budget(binary, reason, mib, **settings):
    with trial(binary) as q:
        configure(q, strategy="adaptive", **settings)
        project(q, "first", mib)
        second = project(q, "second", mib)
        q.submit("first", queued=False)
        snapshots = set((q.root / "tmp").iterdir())
        q.submit("second")
        row = q.requests()[q.ids["second"]]
        if row["reason"] != reason or set((q.root / "tmp").iterdir()) != snapshots:
            raise RuntimeError(f"Expected {reason} before preparation, got {row}")
        q.finish("first")
        q.finish("second")
        [run] = history(q, second)
        decision = run["details"]["adaptive"]
        if decision["memory_mib"] != mib or decision["wait_reason"] != reason:
            raise RuntimeError(f"Unexpected admission record: {decision}")
    print(f"PASS {reason} delays an independent build until release with a spare heavy slot")


def cancel_and_drain(binary, physical_mib):
    with trial(binary) as q:
        root = project(q, "waiting", 64)
        configure(q, strategy="adaptive", memory=dict(reserve_mib=physical_mib - 100))
        q.submit("waiting")
        row = q.requests()[q.ids["waiting"]]
        if row["reason"] != "memory_reserve" or any((q.root / "tmp").iterdir()):
            raise RuntimeError(f"Expected memory_reserve before preparation, got {row}")
        plan = subprocess.check_output([binary, "inspect", root], env=q.env, timeout=5)
        for settings in ({}, dict(strategy="adaptive", memory=dict(reserve_mib=1))):
            configure(q, **settings)
            result = subprocess.run([binary, "build", root, "--approve", approval(plan)],
                                    env=q.env, capture_output=True, timeout=5)
            if result.returncode == 0 or result.stdout or b"Drain existing requests" not in result.stderr:
                raise RuntimeError(f"Expected policy mismatch: {result.stderr.decode()}")
        q.cancel("waiting")
        if history(q, root) or list((q.state / "builds").glob("*")) or list(q.root.glob("*.started")):
            raise RuntimeError("Cancellation or policy mismatch started work")
        q.submit("waiting", queued=False)
        q.finish("waiting")
        configure(q, strategy="adaptive", memory=dict(reserve_mib=physical_mib - 100),
                  queue=dict(default_timeout_seconds=1))
        denied = subprocess.run(light_check(q), env=q.env, capture_output=True, timeout=5)
        if (denied.returncode != 1 or denied.stdout or b"queue timeout (memory_reserve)" not in denied.stderr
                or history(q, q.root / "probe") or q.requests()):
            raise RuntimeError("The light check bypassed the reserve or left a run behind")
    print("PASS memory reserve, cancellation without preparation and policy changes after drain")


def cpu_recovery(binary):
    cores = os.sysconf("SC_NPROCESSORS_ONLN")
    if sys.platform != "darwin" or cores < 8:
        raise RuntimeError("The CPU recovery trial requires macOS and at least eight logical CPUs")
    import time
    from contextlib import ExitStack
    from measure_adaptive import competition

    with trial(binary) as q:
        configure(q, strategy="adaptive", cpu=dict(reserve_cores=cores - 4,
                                                    target_utilization_percent=100))
        command = light_check(q)
        for name in ("first", "second"):
            project(q, name, 64)
        q.submit("first", queued=False)
        with ExitStack() as stack:
            loads = [dict(competing_cpu=True) for _ in range(4)]
            for load in loads:
                stack.enter_context(competition(load))
            # The check requests keep the shared CPU history current while one build holds its slot.
            for _ in range(5):
                time.sleep(.13)
                subprocess.run(command, env=q.env, capture_output=True, check=True, timeout=3)
            q.submit("second")
            reason = q.requests()[q.ids["second"]]["reason"]
            if reason != "cpu_pressure":
                raise RuntimeError(f"Expected sustained CPU pressure, observed {reason}")
        if sum(load["competing_cpu_pct"] for load in loads) < 300:
            raise RuntimeError("The load generators received less than three cores")
        q.wait("recovery", lambda: q.requests()[q.ids["second"]]["reason"] == "recovery")
        q.started("second")
        q.finish("first")
        q.finish("second")
    print("PASS CPU pressure, recovery and admission before the first build releases its slot")


def verify(binary):
    physical = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGESIZE") // (1024 * 1024)
    cpu = dict(target_utilization_percent=1)
    budget(binary, "cpu_budget", 64, cpu=cpu)
    budget(binary, "memory_budget", physical // 200 + 1, memory=dict(max_usage_percent=1))
    with trial(binary) as q:
        configure(q, cpu=cpu)
        q.submit("one", queued=False)
        q.submit("two", queued=False)
        q.finish("one")
        q.finish("two")
        if "adaptive" in history(q, q.root / "one")[0]["details"]:
            raise RuntimeError("Default scheduler opted into adaptive admission")
    print("PASS default static scheduling keeps both heavy slots available")
    if sys.platform == "darwin":
        cancel_and_drain(binary, physical)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--cpu-recovery", action="store_true",
                        help="Also run four short-lived CPU competitors on an idle Mac")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    verify(binary)
    if args.cpu_recovery:
        cpu_recovery(binary)
