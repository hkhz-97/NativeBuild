#!/usr/bin/env python3
"""Rehearse scheduler upgrades and policy rollback using trusted local CLI releases."""
import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile

from measure_scheduler import approval, fixture


EARLY_COLUMNS = {
    "request_id", "owner", "task", "project", "heavy", "full_check", "resources",
    "limits_json", "queued_at_ms", "admitted_at_ms", "status", "reason", "run_id",
}
CURRENT_COLUMNS = EARLY_COLUMNS | {
    "priority", "enqueued_tick", "turn", "policy_json", "millicores", "memory_mib",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Trial:
    def __init__(self, root, binary):
        self.binary = binary
        self.project = root / "app"
        self.state = root / "state"
        self.timeline = self.state / "timeline.sqlite3"
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root / "home"),
                    "TMPDIR": str(root / "tmp"), "NATIVEBUILD_HOME": str(self.state)}
        for key in ("HOME", "TMPDIR", "NATIVEBUILD_HOME"):
            Path(self.env[key]).mkdir(mode=0o700)
        fixture(self.project, False)
        self.events = []
        self.lock = None
        self.last_request = 0

    def run(self, *args, binary=None, code=0):
        result = subprocess.run([binary or self.binary, *args], cwd=self.project, env=self.env,
                                capture_output=True, text=True, timeout=40)
        require(result.returncode == code,
                f"{args[0]} returned {result.returncode}, expected {code}: {result.stderr}")
        return result

    def policy(self, **scheduler):
        (self.state / "config.json").write_text(json.dumps({"scheduler": scheduler}))

    def diagnostics(self, enabled, strategy="static", paused=False):
        status = json.loads(self.run("scheduler", "status", ".", "--json").stdout)
        require((status["enabled"], status["strategy"], status["paused"]) == (enabled, strategy, paused),
                "Unexpected scheduler policy or pause state")
        require(status["queued"] == 0 and not status["legacy_lock_busy"]
                and all(s["used"] == 0 for s in status["slots"].values())
                and all(b["reserved"] == 0 for b in status["budgets"].values()),
                "Scheduler still has reservations")
        doctor = json.loads(self.run("scheduler", "doctor", ".", "--json").stdout)
        require(doctor["ok"] and not doctor["issues"], "Scheduler doctor reported a problem")

    def schema(self, version, columns):
        with closing(sqlite3.connect(self.timeline.as_uri() + "?mode=ro", uri=True)) as db:
            require(db.execute("PRAGMA user_version").fetchone() == (version,), "Wrong timeline version")
            actual = {row[1] for row in db.execute("PRAGMA table_info(scheduler_tasks)")}
            require(actual == columns, f"Unexpected queue columns: {sorted(actual ^ columns)}")
            if actual:
                require(not db.execute("SELECT 1 FROM scheduler_tasks").fetchone(), "Undrained queue")
            pressure = db.execute("PRAGMA table_info(scheduler_pressure)").fetchall()
            require(bool(pressure) == (columns == CURRENT_COLUMNS), "Wrong pressure schema")
            require(db.execute("PRAGMA quick_check").fetchall() == [("ok",)], "Damaged timeline")
            return db.execute("SELECT * FROM scheduler_pressure").fetchall() if pressure else []

    def build(self, strategy=None, binary=None):
        # A different answer on every build exposes reused output and overwritten exports.
        n = len(self.events) + 1
        (self.project / "src/0.mjs").write_text(f"export default {n};\n")
        token = approval(self.run("inspect", ".", binary=binary).stdout)
        result = self.run("run", ".", "build", "--approve", token, binary=binary)
        start, end = map(json.loads, result.stdout.splitlines())
        require(start["status"] == "running" and start["run_id"] == end["run_id"] == n
                and end["status"] == "passed" and end["checks"]["build"] == "passed"
                and end["artifact"] == f"builds/{n}", "Unexpected build events")
        require(result.stderr.splitlines().count("fixture.start") == 1
                and result.stderr.splitlines().count("fixture.complete") == 1,
                "Expected one complete build")
        details = end["details"]
        if strategy is None:
            require("request_id" not in details, "Disabled scheduler reserved a request")
        else:
            require(details["request_id"] > self.last_request, "Lost scheduler request sequence")
            self.last_request = details["request_id"]
        require(("adaptive" in details) == (strategy == "adaptive"), "Unexpected adaptive admission")
        if strategy == "adaptive":
            decision = details["adaptive"]
            require(decision["millicores"] > 0 and decision["memory_mib"] > 0, "Empty resource demand")
        self.events.append(end)
        with (self.state / "heavy.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            identity = os.fstat(lock.fileno())
            if self.lock is None:
                self.lock = identity
            require(os.path.samestat(self.lock, identity), "The shared heavy lock was replaced")
        self.evidence(binary)

    def evidence(self, binary=None):
        history = json.loads(self.run("history", ".", binary=binary).stdout)
        require(len(history) == len(self.events), "Lost or unexpected build history")
        for event, saved in zip(self.events, reversed(history)):
            for key in ("project", "source_hash", "task", "run_id", "status", "exit_code",
                        "started_at_ms", "finished_at_ms", "elapsed_ms", "details", "checks", "artifact"):
                require(saved[key] == event[key], f"Build history changed at {key}")
            output = self.state / saved["artifact"] / "index.html"
            require(output.read_text() == f"<p>{saved['run_id']}</p>", "Published output changed")

    def rejected(self, code, reason):
        token = approval(self.run("inspect", ".").stdout)
        result = self.run("run", ".", "build", "--approve", token, "--no-wait", code=code)
        require(reason in result.stderr and "fixture.start" not in result.stderr and not result.stdout,
                "Unexpected rejection or build started")
        self.evidence()


def rehearse(trial, source, legacy, early_static):
    if source != "clean":
        trial.build(binary=legacy)
        trial.schema(2, set())
    if source == "early-static":
        trial.policy(enabled=True)
        trial.build("static", early_static)
        trial.schema(3, EARLY_COLUMNS)

    # Neither a preview nor a diagnostic may perform the upgrade.
    before = trial.timeline.read_bytes() if trial.timeline.exists() else None
    trial.diagnostics(source == "early-static")
    trial.policy(enabled=True, strategy="static")
    trial.diagnostics(True)
    approval(trial.run("inspect", ".").stdout)
    require((trial.timeline.read_bytes() if trial.timeline.exists() else None) == before,
            "Diagnostics created or changed the timeline")
    trial.build("static")
    require(not trial.schema(3, CURRENT_COLUMNS), "Static scheduling wrote an adaptive reading")
    trial.diagnostics(True)

    trial.policy(enabled=True, strategy="adaptive", queue={"default_timeout_seconds": 20})
    trial.build("adaptive")
    trial.diagnostics(True, "adaptive")
    readings = trial.schema(3, CURRENT_COLUMNS)
    require(len(readings) == 1, "Missing adaptive scheduler state")

    # A pause survives a client restart and a policy change. Drain before switching.
    trial.run("queue", "pause")
    trial.diagnostics(True, "adaptive", paused=True)
    trial.policy(enabled=False)
    trial.diagnostics(False, paused=True)
    trial.rejected(1, "scheduler.enabled = true")
    trial.build()
    trial.diagnostics(False, paused=True)
    require(trial.schema(3, CURRENT_COLUMNS) == readings, "Policy rollback changed adaptive state")

    trial.policy(enabled=True, strategy="static")
    trial.rejected(75, "paused")
    trial.run("queue", "resume")
    trial.build("static")
    trial.diagnostics(True)
    require(trial.schema(3, CURRENT_COLUMNS) == readings, "Static scheduling changed adaptive state")
    print(f"PASS {source} through static, adaptive, disabled and resumed static, "
          f"{len(trial.events)} preserved builds")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True, help="Current release")
    parser.add_argument("--legacy", type=Path, required=True, help="Pre-queue schema 2 release")
    parser.add_argument("--early-static", type=Path, required=True, help="Original schema 3 static release")
    args = parser.parse_args()
    binaries = [path.resolve(strict=True) for path in (args.binary, args.legacy, args.early_static)]
    if len({hashlib.sha256(path.read_bytes()).digest() for path in binaries}) != len(binaries):
        parser.error("Supply three distinct trusted releases")
    current, legacy, early_static = binaries
    for source in ("clean", "v2", "early-static"):
        with tempfile.TemporaryDirectory() as work:
            trial = Trial(Path(work).resolve(), current)
            rehearse(trial, source, legacy, early_static)


if __name__ == "__main__":
    main()
