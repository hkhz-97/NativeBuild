#!/usr/bin/env python3
"""Opt-in Apple service rehearsal with a disposable copy of the bundled web fixture.

Requires the release CLI and an approved Apple builder and runtime. This check can
download dependencies, populate caches and run two isolated guest VMs at once.
It never starts or stops the host service or builder.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from check_container_run import Failure, invoke
from image_fixture import inspect_fixture
from measure_images import CLI, ROOT, TARGET, Worker, reviewed_apple_home, reviewed_program


SERVICE = r"""
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";

const boot = randomUUID();
const server = createServer((request, response) => {
  if (request.url !== "/health") return response.writeHead(404).end();
  response.writeHead(200, { "content-type": "application/json" });
  response.end(JSON.stringify({ ok: true, status: "ready", boot }));
});
console.log("TEST_TOKEN=synthetic-redaction-marker");
const delay = setTimeout(() => {
  server.listen(8080, "127.0.0.1", () => console.log("fixture ready"));
}, 1500);
process.once("SIGTERM", () => {
  clearTimeout(delay);
  server.close(() => process.exit(0));
});
"""

PROBE = [
    "node", "-e",
    'fetch("http://127.0.0.1:8080/health", {redirect:"error", signal:AbortSignal.timeout(3000)})'
    '.then(r => r.json()).then(r => {if (!r.ok || r.status !== "ready") process.exit(7); console.log(r.boot)})',
]


def build(home, env):
    worker = Worker("apple", None, "warm")
    fixture = ROOT / "fixtures/sqlite-web"
    source, layout = home / "sqlite-web", home / "layout"
    original = worker.review(fixture, env)
    for name in original["context"]["files"]:
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise Failure("Unexpected web fixture path")
        dest = source / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fixture / name, dest)
    (source / "smoke.mjs").write_text(SERVICE)
    plan = worker.review(source, env)
    if (plan["worker_identity"] != original["worker_identity"]
            or plan["context"]["files"] != original["context"]["files"]):
        raise Failure("Fixture or worker changed before build")
    digest = invoke(["build", source, TARGET, layout, *worker.flags, "--approve", plan["approval"]], env)
    verified = json.loads(invoke(["verify-image", layout, TARGET], env))
    if digest != verified["manifest_digest"]:
        raise Failure("Service export and verification disagree")
    inspect_fixture(layout, source, digest)
    return source, f"{layout}@{digest}", plan["worker_identity"]


def interrupt_start(project, instance, approval, identity, env):
    # NativeBuild holds the project lock while starting. Observe the existing
    # instance through the approved Apple CLI without touching other services.
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", instance):
        raise Failure("Invalid service instance ID")
    args = [CLI, "container", "start", project, "web", "--approve", approval]
    with subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as job:
        deadline = time.monotonic() + 30
        try:
            while job.poll() is None and time.monotonic() < deadline:
                tool = reviewed_program(identity)
                home = reviewed_apple_home(env["HOME"], identity)
                raw = subprocess.check_output([tool, "inspect", instance], stderr=subprocess.DEVNULL,
                                              env=dict(HOME=home, PATH="/usr/bin:/bin:/usr/sbin:/sbin"), timeout=5)
                item, = json.loads(raw)
                if item["id"] == instance and item["status"]["state"] == "running":
                    job.kill()
                    if job.wait(timeout=5) == -signal.SIGKILL:
                        return
                    break
                time.sleep(.05)
            raise Failure("Missed the interval between guest start and readiness")
        finally:
            if job.poll() is None:
                job.terminate()
                try:
                    job.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.wait(timeout=5)


def check(home):
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(home / "state"), TMPDIR=str(home))
    project, image, identity = build(home, env)
    approvals = {}

    def command(action, *args):
        return invoke(["container", action, project, *args], env)

    def status(name):
        matches = [row for row in json.loads(command("ps")) if row["name"] == name]
        if len(matches) != 1:
            raise Failure("Expected one persistent service record")
        return matches[0]

    def start(name):
        plan = json.loads(invoke(["container", "plan", image, "--runtime", "apple", "--project", project,
                                  "--service", name, "--health-port", "8080"], env))
        if (plan["runtime"] != "apple" or plan["platform"] != TARGET
                or any(plan["runtime_identity"][k] != identity[k] for k in ("cli", "home"))
                or plan["manifest_digest"] != image.rsplit("@", 1)[1]
                or not re.fullmatch("[0-9a-f]{64}", plan["approval"] or "")):
            raise Failure("Unexpected service plan")
        approvals[name] = plan["approval"]
        command("start", name, "--image", image, "--health-port", "8080", "--approve", approvals[name])
        row = status(name)
        if row["state"] != "healthy":
            raise Failure("Service did not reach healthy state")
        return row["instance_id"]

    def probe(name):
        plan = json.loads(command("exec-plan", name, "--", *PROBE))
        if not re.fullmatch("[0-9a-f]{64}", plan["approval"] or ""):
            raise Failure("Missing execution approval")
        result = command("exec", name, "--approve", plan["approval"], "--", *PROBE)
        if not re.fullmatch("[a-f0-9-]{36}", result):
            raise Failure("Guest probe did not return its boot identity")
        return result

    def remove(name, *, recovering=False):
        try:
            command("stop", name)
        except Failure:
            if not recovering:
                raise
            # An interrupted import can leave just the private tag. The
            # approved rm still checks both inventories and rejects live VMs.
            if not any(row["name"] == name for row in json.loads(command("ps"))):
                del approvals[name]
                return
        command("rm", name, "--approve", approvals[name])
        del approvals[name]

    try:
        start("web")
        logs = command("logs", "web")
        if "fixture ready" not in logs or "[REDACTED]" not in logs or "synthetic-redaction-marker" in logs:
            raise Failure("Missing startup log or unsafe log output")
        initial = probe("web")
        command("restart", "web", "--approve", approvals["web"])
        if probe("web") == initial:
            raise Failure("Restart did not replace the guest process")
        print("PASS reconnect, redacted logs, approved exec and restart", flush=True)

        for _ in range(2):
            command("stop", "web")
            row = status("web")
            if row["state"] != "stopped":
                raise Failure("Repeated stop left a live service")
        instance = row["instance_id"]
        interrupt_start(project, instance, approvals["web"], identity, env)
        deadline = time.monotonic() + 12
        while True:
            row = status("web")
            if row["instance_id"] != instance:
                raise Failure("Recovery changed the service identity")
            if row["state"] == "healthy":
                break
            if time.monotonic() > deadline:
                raise Failure("Interrupted start did not recover")
            time.sleep(.2)
        probe("web")
        print("PASS repeated stop and interrupted start recovery", flush=True)

        # Keep the second VM alive only while removing the first service.
        other = start("bystander")
        boot = probe("bystander")
        remove("web")
        if status("bystander")["instance_id"] != other or probe("bystander") != boot:
            raise Failure("Removal disturbed another service")
        remove("bystander")
        if json.loads(command("ps")) != []:
            raise Failure("Unexpected residual service records")
        print("PASS independent service preserved and both services removed", flush=True)
    finally:
        for name in list(approvals):
            try:
                remove(name, recovering=True)
            except (Failure, OSError, subprocess.SubprocessError):
                continue
        if approvals:
            raise Failure("Could not confirm service cleanup. Private fixture state retained.")


def cycles(home, count):
    """Start and stop one service with a published port. Every cycle must leave the same resources."""
    state = home / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=dict(enabled=True, strategy="static"))))
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(state), TMPDIR=str(home))

    def resources():
        rows = json.loads(subprocess.check_output(["container", "list", "--all", "--format", "json"]))
        names = {(row["id"], row["status"]["state"]) for row in rows}
        for kind in ("image", "network"):
            names |= {(kind, name) for name in subprocess.check_output(
                ["container", kind, "list", "--quiet"], text=True).split()}
        return names

    def listening():
        with socket.socket() as client:
            client.settimeout(1)
            return client.connect_ex(("127.0.0.1", port)) == 0

    project, image, _ = build(home, env)
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    flags = ["--health-port", "8080", "--network", "project", "--publish", f"{port}:8080"]
    plan = json.loads(invoke(["container", "plan", image, "--runtime", "apple", "--project", project,
                              "--service", "web", *flags], env))
    approve = ["--approve", plan["approval"]]
    before, stopped, times = resources(), None, dict(start=[], stop=[], acknowledged=[], shutdown=[])

    def timed(action, *args):
        start = time.monotonic()
        result = json.loads(invoke(["container", action, project, "web", *args], env))
        times[action].append(time.monotonic() - start)
        if action == "stop":
            for name in ("acknowledged", "shutdown"):
                times[name].append(result[name + "_ms"] / 1000)

    try:
        timed("start", "--image", image, *flags, *approve)
        for number in range(count):
            if number:
                timed("start", *approve)
            if not listening():
                raise Failure("The published port is closed on a healthy service")
            timed("stop")
            now = resources() - before
            if listening() or now != (stopped or now):
                raise Failure(f"Cycle {number + 1} left a listener or other resources")
            stopped = now
            if (number + 1) % 25 == 0:
                print(f"{number + 1} cycles", flush=True)
    finally:
        invoke(["container", "stop", project, "web"], env)
        invoke(["container", "rm", project, "web", *approve], env)
    if resources() - before:
        raise Failure("Removal left a resource")
    for name, values in times.items():
        values.sort()
        print(f"{name}: {len(values)} samples, seconds low {values[0]:.2f}, median {values[len(values) // 2]:.2f}, "
              f"p95 {values[-(-len(values) * 95 // 100) - 1]:.2f}, peak {values[-1]:.2f}")
    print("PASS no leaked instance, image, network or port")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles", type=int, help="Start and stop one networked service this many times instead")
    parser.add_argument("--worker", choices=["apple"], required=True)
    args = parser.parse_args()
    home = Path(tempfile.mkdtemp(prefix="nb-service-")).resolve()
    try:
        cycles(home, args.cycles) if args.cycles else check(home)
        shutil.rmtree(home)
    except Failure as error:
        sys.exit(str(error))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Service rehearsal incomplete ({type(error).__name__})")


if __name__ == "__main__":
    main()
