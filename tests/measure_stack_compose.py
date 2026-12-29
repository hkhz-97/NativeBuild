#!/usr/bin/env python3
"""Compare a small stack on Apple Container with Docker Compose on the same Mac.

Both routes run the same two verified ARM64 images: PostgreSQL with a health endpoint, and
a web server. Add --previous to compare two NativeBuild releases instead. A step ends when the command has returned and both endpoints answer.
Requires a running Apple Container service and builder, and Docker Desktop.
"""
import argparse
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from check_container_run import invoke
from check_stack_live import pending_state
from docker_vm_usage import VMUsage
from measure_images import CLI
from measure_scheduler import distribution
from process_usage import measure, usage
import stack_images

STEPS = ("start", "start again", "replace web", "stop")
INTERVAL = 0.02


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def answers(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/health", headers={"Connection": "close"})
        return connection.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


class Route:
    def __init__(self, work, env, images):
        self.env, self.images = env, images
        self.ports = dict(db=free_port(), web=free_port())
        self.project = work
        self.samples = []

    def run(self, argv):
        row = measure([str(a) for a in argv], self.project, self.env, interval=INTERVAL, timeout=180)
        require(row["returncode"] == 0, f"{argv[0]} failed: {row['stderr'][-600:]}")
        self.samples += row["samples"]
        return row["stdout"]

    def step(self, name):
        started = time.monotonic()
        review = self.act(name)
        up = name != "stop"
        while not all(answers(p) == up for p in self.ports.values()):
            require(time.monotonic() - started < 120, f"{name} never settled")
            time.sleep(.01)
        return (time.monotonic() - started) * 1000, review


class Native(Route):
    def __init__(self, work, env, images, cli=CLI):
        super().__init__(work, env, images)
        self.cli = cli

    def write(self, web):
        services = {name: dict(image=f"example/{name}@{self.images[role][1]}", pull_policy="never",
                               ports=[f"127.0.0.1:{self.ports[name]}:8080"])
                    for name, role in (("db", "db"), ("web", web))}
        (self.project / "compose.yaml").write_text(json.dumps(
            dict(services=services, networks=dict(default=dict(internal=True)))))
        self.web = web

    def act(self, name):
        if name == "start":
            self.write("web")
        elif name == "replace web":
            self.write("edited")
        argv = [self.cli, "down" if name == "stop" else "up", self.project, "--workers", "2"]
        for service, role in (("db", "db"), ("web", self.web)):
            argv += ["--layout", f"{service}={self.images[role][0]}", "--health-port", f"{service}=8080"]
        if name == "replace web":
            argv += ["--replace", "web"]
        started = time.monotonic()
        plan = json.loads(self.run(argv))
        review = (time.monotonic() - started) * 1000
        require(plan["executable"], f"Blocked: {plan['blockers']}")
        result = json.loads(self.run([*argv, "--approve", plan["approval"]]))
        if name == "start again":
            require(not result["created"], "An unchanged start created a guest")
        return review


class Compose(Route):
    def __init__(self, work, env, images, docker, tags):
        super().__init__(work, env, images)
        self.docker, self.tags, self.name = docker, tags, f"nb-stack-{uuid.uuid4().hex[:12]}"

    def write(self, web):
        def service(name, role):
            return dict(image=self.tags[role], pull_policy="never", ports=[f"127.0.0.1:{self.ports[name]}:8080"],
                        read_only=True, tmpfs=["/tmp:mode=1777", "/data:uid=1000,gid=1000"], cap_drop=["ALL"],
                        cpus=2, mem_limit="2g", init=True)
        (self.project / "compose.yaml").write_text(json.dumps(
            dict(services=dict(db=service("db", "db"), web=service("web", web)))))

    def containers(self):
        return sorted(self.run([self.docker, "compose", "-p", self.name, "ps", "-q"]).split())

    def act(self, name):
        if name == "start":
            self.write("web")
        elif name == "replace web":
            self.write("edited")
        self.run([self.docker, "compose", "-p", self.name, *(["down"] if name == "stop" else ["up", "-d"])])
        return 0


def load(docker, env, work, images):
    tags = {}
    for role in ("db", "web", "edited"):
        layout, _ = images[role]
        archive = work / f"{role}.tar"
        with tarfile.open(archive, "w") as tar:
            for path in sorted(Path(layout).iterdir()):
                tar.add(path, arcname=path.name)
        out = subprocess.run([docker, "load", "-i", archive], env=env, check=True, capture_output=True, text=True).stdout
        # Docker keeps the private tag that the layout carries. Cleanup removes that tag.
        tags[role] = out.strip().split()[-1]
        require(tags[role].startswith("localhost/nativebuild:"), "Unexpected image name")
        archive.unlink()
    return tags


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-live", action="store_true", required=True)
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--previous", type=Path, help="Compare with this NativeBuild release instead of Docker Compose")
    args = parser.parse_args()
    if args.pairs < 2 or args.pairs % 2:
        parser.error("Use an even number of pairs to balance both orders")
    previous = args.previous and args.previous.resolve(strict=True)
    other = "previous" if previous else "compose"
    order = ("nativebuild", other)
    docker = shutil.which("docker")
    home = Path(tempfile.mkdtemp(prefix="nb-compose-")).resolve()
    state = home / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=dict(
        enabled=True, strategy="static", max_heavy=2, queue=dict(default_timeout_seconds=60)))))
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(state), TMPDIR=str(home))
    images, _ = stack_images.build(home, env, invoke)
    plain = {k: v for k, v in env.items() if k != "DOCKER_CONFIG"}
    tags, routes = {}, {}
    try:
        for name in order:
            (home / name).mkdir()
        routes["nativebuild"] = Native(home / "nativebuild", env, images)
        if previous:
            routes[other] = Native(home / other, env, images, previous)
        else:
            tags = load(docker, plain, home, images)
            routes[other] = Compose(home / other, plain, images, docker, tags)
        rows = {step: {r: [] for r in order} for step in STEPS}
        reviews, first, vm = {step: [] for step in STEPS}, {}, []
        for number in range(-1, args.pairs):
            for route in order if number % 2 == 0 else order[::-1]:
                if number < 0:
                    routes[route].samples = []
                for step in STEPS:
                    if route == "compose":
                        before = routes[route].containers() if step == "start again" else None
                        with VMUsage(INTERVAL) as host:
                            wall, review = routes[route].step(step)
                        require(before is None or before == routes[route].containers(), "Compose recreated a container")
                        vm += host.samples if number >= 0 else []
                    else:
                        wall, review = routes[route].step(step)
                    print(number, route, step, round(wall), round(review), file=sys.stderr, flush=True)
                    if number < 0:
                        first.setdefault(step, {})[route] = wall
                    else:
                        rows[step][route].append(wall)
                        if route == "nativebuild":
                            reviews[step].append(review)
                if number < 0:
                    routes[route].samples = []
        report = dict(pairs=args.pairs, first_ms=first, steps={
            step: dict({r: distribution(rows[step][r]) for r in order}, review_ms=distribution(reviews[step]),
                       saved_ms=distribution([b - a for a, b in zip(*(rows[step][r] for r in order))]),
                       nativebuild_first=sum(a < b for a, b in zip(*(rows[step][r] for r in order)))) for step in STEPS},
            commands={r: usage(routes[r].samples) for r in order}, docker_vm=usage(vm) if vm else None)
        print(json.dumps(report, indent=2))
    finally:
        for route in routes.values():
            if isinstance(route, Native) and pending_state(state) and (route.project / "compose.yaml").exists():
                try:
                    route.act("stop")
                except (SystemExit, Exception) as error:
                    print("Cleanup failed:", error, file=sys.stderr)
        if "compose" in routes:
            subprocess.run([docker, "compose", "-p", routes["compose"].name, "down", "-v"], cwd=home / "compose",
                           env=plain, capture_output=True)
        if tags:
            subprocess.run([docker, "image", "rm", *tags.values()], env=plain, capture_output=True)
        if pending_state(state):
            print("Retained private recovery directory", home, file=sys.stderr)
        else:
            shutil.rmtree(home)


if __name__ == "__main__":
    main()
