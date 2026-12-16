"""Time real edits with two live watchers. Uses temporary copies and a warm npm install."""
import argparse
import json
import os
import queue
import shutil
import statistics
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from measure_phase_b import approved, line, report, running
from measure_sqlite import CLI, PROFILE


def measure(root, count):
    web = shutil.copytree(PROFILE, root / "web", ignore=shutil.ignore_patterns("node_modules", "dist"))
    suite = shutil.copytree(PROFILE.parent / "postgres-suite", root / "suite",
                            ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    env = dict(os.environ, NATIVEBUILD_HOME=str(root / "state"))
    # Give the save time to land while the production build is in flight.
    with (web / "build.mjs").open("a") as script:
        script.write("\nawait new Promise(resolve => setTimeout(resolve, 3000));\n")
    for project, task in [(suite, "full"), (web, "build")]:
        result = subprocess.run(approved(project, task), env=env, capture_output=True, timeout=180)
        assert not result.returncode, result.stderr

    leaf = suite / "leaf.mjs"
    original = leaf.read_text()
    app = web / "app.js"
    syntax = app.read_text()
    command = approved(web, "check", "watch") + ["--also", suite, "fast", approved(suite, "fast")[-1]]
    first, related, complete, checks = [], [], [], []
    direct = queue.Queue()
    diagnostics = []

    with running(command, env) as watch:
        def drain():
            for data in watch.stderr:
                if data.startswith(b"Vitest direct: 1 passed"):
                    direct.put(time.monotonic())
                diagnostics.append(data.decode())

        thread = threading.Thread(target=drain, daemon=True)
        thread.start()

        def event(task, status):
            row = json.loads(line(watch.stdout))
            assert row["task"] == task and row["status"] == status, (row, diagnostics[-10:])
            return row

        ready = [json.loads(line(watch.stdout)) for _ in range(4)]
        assert sorted((e["task"], e["status"]) for e in ready) == [
            ("check", "passed"), ("check", "running"), ("fast", "passed"), ("fast", "running")
        ], (ready, diagnostics[-10:])

        with running(approved(web, "build"), env) as build:
            assert json.loads(line(build.stdout))["status"] == "running"
            leaf.write_text(original.replace("Receipt", "Unexpected"))
            event("fast", "running")
            assert event("fast", "failed")["checks"]["full"] == "pending"
            assert build.poll() is None
            assert build.wait(timeout=10) == 0
            assert json.loads(line(build.stdout))["checks"]["build"] == "passed"

        # An unrelated save must keep the original failing test in the selection.
        total = suite / "total.mjs"
        total.write_text(total.read_text() + "\n// unrelated edit\n")
        event("fast", "running")
        assert "direct" in event("fast", "failed")["details"]

        # Supersede an active test process. Deleting a previously tracked path widens selection.
        extra = suite / "extra.mjs"
        extra.write_text("export const value = 2;")
        event("fast", "running")
        leaf.write_text(original)
        assert event("fast", "cancelled")["details"]["superseded"]
        event("fast", "running")
        assert event("fast", "passed")["checks"]["fast"] == "passed"
        extra.write_text("export const value = 3;")
        extra.unlink()
        event("fast", "running")
        assert event("fast", "passed")["details"]["broad"]["tests"] == 7
        while not direct.empty():
            direct.get_nowait()

        for i in range(count):
            start = time.monotonic()
            app.write_text(syntax + f"\n// save {i}\n")
            event("check", "running")
            event("check", "passed")
            checks.append((time.monotonic() - start) * 1000)
            start = time.monotonic()
            leaf.write_text(original + f"\n// save {i}\n")
            event("fast", "running")
            end = event("fast", "passed")
            complete.append((time.monotonic() - start) * 1000)
            first.append((direct.get(timeout=3) - start) * 1000)
            assert end["details"]["direct"]["tests"] == end["details"]["related"]["tests"] == 1
            related.append(end["details"]["related"]["elapsed_ms"])
        # A run-specific stop must not end the other project's watcher.
        leaf.write_text(original + "\n// stop only the suite\n")
        active = event("fast", "running")
        subprocess.check_output([CLI, "stop", str(active["run_id"])], env=env, timeout=5)
        event("fast", "cancelled")
        app.write_text(syntax)
        event("check", "running")
        event("check", "passed")
        watch.terminate()
        assert watch.wait(timeout=8) == 130
        thread.join(timeout=3)
    for name, times in (("web syntax", checks), ("direct result", first),
                        ("related phase", related), ("suite save to finish", complete)):
        report(name, times)
    assert 0 < statistics.median(first) <= 10000 and statistics.median(checks) <= 5000
    print("PASS: independent build, error, superseded check, recovery and rapid deletion")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()
    if args.runs < 1 or not __debug__:
        parser.error("Use positive --runs and leave Python assertions enabled")
    with tempfile.TemporaryDirectory() as tmp:
        measure(Path(tmp), args.runs)
