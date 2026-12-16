#!/usr/bin/env python3
"""Check admission order using competing NativeBuild processes and offline Node builds."""
import argparse
from contextlib import contextmanager
import json
import os
import signal
from pathlib import Path
import subprocess
import tempfile
import time

from measure_scheduler import approval, check_build


# Each invocation of the same project has its own CLI parent and release gate.
BUILD = """
import fs from 'node:fs';
const path = root + '/' + process.ppid;
fs.writeFileSync(path + '.started', '', {flag: 'wx'});
const deadline = Date.now() + 30000;
while (!fs.existsSync(path + '.release')) {
  if (Date.now() > deadline) throw Error('Fixture gate timed out');
  await new Promise(resolve => setTimeout(resolve, 10));
}
fs.mkdirSync('dist');
fs.writeFileSync('dist/index.html', String(process.ppid));
"""


class Queue:
    def __init__(self, binary, root, policy, slots, aging):
        self.binary = binary
        self.root = root
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        (root / "tmp").mkdir()
        settings = dict(enabled=True, max_heavy=slots, max_priority="high",
                        queue=dict(policy=policy, aging_interval_seconds=aging))
        (self.state / "config.json").write_text(json.dumps(dict(scheduler=settings)))
        self.env = dict(PATH=os.environ["PATH"], HOME=str(root), TMPDIR=str(root / "tmp"),
                        NATIVEBUILD_HOME=str(self.state))
        self.jobs = {}
        self.ids = {}
        self.running = set()

    def requests(self):
        data = subprocess.check_output([self.binary, "queue", "--json"], env=self.env, timeout=5)
        return {r["request_id"]: r for r in json.loads(data)["requests"]}

    def wait(self, name, ready):
        deadline = time.monotonic() + 10
        while True:
            for label, job in self.jobs.items():
                if job.poll() is not None:
                    raise RuntimeError(f"{label} exited unexpectedly: {job.stderr.read().decode()}")
                if label not in self.running and (self.root / f"{job.pid}.started").exists():
                    raise RuntimeError(f"{label} started out of order while waiting for {name}")
            if ready():
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Waiting for {name}: {self.requests()}")
            time.sleep(.01)

    def submit(self, name, priority="normal", resources=(), *, queued=True):
        # A-1 and A-2 deliberately use the same project and identical inputs.
        project = self.root / name.split("-")[0]
        if not project.exists():
            project.mkdir()
            (project / "package.json").write_text('{"scripts":{"build":"node build.mjs"}}')
            task = dict(priority=priority, exclusive=resources)
            (project / "nativebuild.json").write_text(json.dumps(dict(tasks=dict(build=task))))
            (project / "build.mjs").write_text(f"const root = {json.dumps(str(self.root))};\n" + BUILD)
        plan = subprocess.check_output([self.binary, "inspect", project], env=self.env, timeout=5)
        job = subprocess.Popen([self.binary, "build", project, "--approve", approval(plan)],
                               env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.jobs[name] = job
        if not queued:
            self.running.add(name)

        def registered():
            rows = self.requests()
            new = rows.keys() - set(self.ids.values())
            if not new:
                return False
            if len(new) != 1:
                raise RuntimeError(f"Unexpected concurrent submissions: {rows}")
            request = new.pop()
            row = rows[request]
            if queued and (row["status"] != "queued" or row["run_id"] is not None):
                raise RuntimeError(f"{name} bypassed its blocker: {row}")
            self.ids[name] = request
            return True

        self.wait(name, registered)
        if not queued:
            self.started(name)

    def started(self, name):
        self.running.add(name)
        marker = self.root / f"{self.jobs[name].pid}.started"
        self.wait(name, marker.exists)
        rows = self.requests()
        for label, request in self.ids.items():
            status = "running" if label in self.running else "queued"
            if rows[request]["status"] != status:
                raise RuntimeError(f"Expected {label} {status}, got {rows[request]}")

    def cancel(self, name):
        request = self.ids.pop(name)
        data = subprocess.check_output([self.binary, "queue", "cancel", str(request)],
                                       env=self.env, timeout=5)
        job = self.jobs[name]
        out, err = job.communicate(timeout=10)
        if json.loads(data)["request_id"] != request or job.returncode != 130 or out:
            raise RuntimeError(f"Failed to cancel {name}: {err.decode()}")
        del self.jobs[name]

    def finish(self, name):
        if name not in self.running:
            self.started(name)
        job = self.jobs[name]
        (self.root / f"{job.pid}.release").touch()
        out, err = job.communicate(timeout=10)
        if job.returncode:
            raise RuntimeError(f"{name} failed: {err.decode()}")
        check_build(out, self.state, str(job.pid))
        request = self.ids.pop(name)
        if any(json.loads(line)["details"]["request_id"] != request for line in out.splitlines()):
            raise RuntimeError(f"{name} changed request ID")
        self.running.remove(name)
        del self.jobs[name]


@contextmanager
def trial(binary, policy="fair", slots=2, aging=60):
    with tempfile.TemporaryDirectory() as work:
        queue = Queue(binary, Path(work).resolve(), policy, slots, aging)
        try:
            yield queue
            if queue.jobs or queue.requests() or any((queue.root / "tmp").iterdir()):
                raise RuntimeError("Jobs, reservations or temporary copies remained")
        finally:
            for job in queue.jobs.values():
                if job.poll() is None:
                    job.terminate()
            for job in queue.jobs.values():
                try:
                    job.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.communicate(timeout=5)


def verify(binary):
    for policy, order in [("fifo", ("A-1", "A-2", "B")), ("fair", ("A-1", "B", "A-2"))]:
        with trial(binary, policy, slots=1) as q:
            q.submit("gate", queued=False)
            for name in ("A-1", "A-2", "B"):
                q.submit(name)
            q.finish("gate")
            for name in order:
                q.finish(name)
        print(f"PASS {policy} order {' '.join(order)}", flush=True)

    with trial(binary) as q:
        q.submit("owner", resources=["db"], queued=False)
        q.submit("early", "low", ["db"])
        q.submit("urgent", "high", ["db"])
        q.submit("independent", queued=False)
        q.finish("owner")
        q.finish("urgent")
        q.finish("early")
        q.finish("independent")
    print("PASS priority respects conflicts and keeps the second slot useful", flush=True)

    with trial(binary, aging=1) as q:
        q.submit("owner", resources=["db"], queued=False)
        q.submit("older", "normal", ["db", "cache"])
        # One interval to reach high, then one at the ceiling for protection.
        time.sleep(2.1)
        q.submit("fresh", "high", ["cache"])
        q.submit("independent", queued=False)
        q.finish("owner")
        q.finish("older")
        q.finish("fresh")
        q.finish("independent")
    print("PASS an aged job reserves its conflicting resource and leaves other work eligible")

    with trial(binary, aging=1) as q:
        q.submit("owner", resources=["db"], queued=False)
        q.submit("protected", "high", ["db", "cache"])
        time.sleep(1.1)
        q.submit("fresh", "high", ["cache"])
        q.cancel("protected")
        q.finish("fresh")
        q.finish("owner")
    print("PASS cancellation releases the aged reservation while its blocker is still running")


def five_projects(binary):
    with trial(binary, slots=1) as q:
        q.submit("gate", queued=False)
        for project in "ABCDE":
            q.submit(project + "-1")
            q.submit(project + "-2")
        q.finish("gate")
        for wave in ("-1", "-2"):
            for project in "ABCDE":
                q.finish(project + wave)
    print("PASS five projects each run once per round across ten waiting clients")


def time_only_wakeup(binary):
    with trial(binary, slots=1, aging=1) as q:
        q.submit("gate", queued=False)
        q.submit("old")
        q.submit("urgent", "high")
        # Let both reach the wait loop. The urgent client misses the release
        # while suspended. No later database write can wake the older one.
        time.sleep(.07)
        urgent = q.jobs["urgent"]
        urgent.send_signal(signal.SIGSTOP)
        try:
            q.finish("gate")
            time.sleep(2.2)
        finally:
            urgent.send_signal(signal.SIGCONT)
        q.finish("old")
        q.finish("urgent")
    print("PASS aging changes the winner without another queue write", flush=True)


def staggered(binary):
    with trial(binary, slots=1) as q:
        q.submit("gate", queued=False)
        for name in ("A-1", "A-2", "B-1"):
            q.submit(name)
        q.finish("gate")
        q.finish("A-1")
        q.started("B-1")
        q.submit("B-2")
        for name in ("B-1", "A-2", "B-2"):
            q.finish(name)
    print("PASS a new arrival joins the back of the current round", flush=True)


def compatibility(binary, previous):
    # Both versions share schema 3, but only the newer one records priorities.
    for first, second in [(binary, previous), (previous, binary)]:
        with trial(first, slots=1) as q:
            q.submit("gate", queued=False)
            q.submit("early", "low")
            q.binary = second
            q.submit("urgent", "high")
            q.finish("gate")
            q.finish("early")
            q.finish("urgent")
    print("PASS both client orders with a pre-fairness schema 3 binary", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--previous", type=Path, help="Pre-fairness static release with queue schema 3")
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    verify(binary)
    staggered(binary)
    five_projects(binary)
    time_only_wakeup(binary)
    if args.previous:
        compatibility(binary, args.previous.resolve(strict=True))
