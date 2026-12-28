#!/usr/bin/env python3
"""Time a short Node check through NativeBuild, a new container and a running container.

Every route runs the same command on the same Node release after the same edit. The
NativeBuild time includes the review and a private copy. The image must be present.
"""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
import uuid

from docker_vm_usage import VMUsage
from measure_scheduler import distribution
from process_usage import measure, usage

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"
SOURCE = ROOT / "fixtures/sqlite-web"
ROUTES = ("nativebuild", "docker run", "docker exec")
INTERVAL = 0.01


def require(condition, message):
    if not condition:
        raise SystemExit(message)


class Bench:
    def __init__(self, work, docker, image, node, agents):
        self.docker, self.image, self.node = docker, image, node
        self.env = dict(HOME=str(work), TMPDIR=str(work), NATIVEBUILD_HOME=str(work / "state"),
                        DOCKER_HOST=os.environ.get("DOCKER_HOST", f"unix://{Path.home()}/.docker/run/docker.sock"),
                        PATH=f"{Path(node).parent}:/usr/bin:/bin")
        self.work = work
        self.projects = [Path(shutil.copytree(SOURCE, work / f"agent-{n}")) for n in range(agents)]
        self.names = []

    def call(self, *argv):
        return subprocess.run([str(a) for a in argv], env=self.env, check=True, capture_output=True, text=True).stdout

    def open(self):
        for project in self.projects:
            name = f"nb-check-{uuid.uuid4().hex}"
            self.names.append(name)
            self.call(self.docker, "run", "-d", "--rm", "--init", "--name", name, *self.mount(project),
                      self.image, "sleep", "3600")

    def close(self):
        if self.names:
            subprocess.run([self.docker, "rm", "-f", *self.names], env=self.env, capture_output=True)

    @staticmethod
    def mount(project):
        return ["--network", "none", "-v", f"{project}:/app:ro", "-w", "/app"]

    def together(self, commands, samples):
        """Run one command per agent at the same time and return the output of each."""
        outputs = [self.work / f"out-{n}" for n in range(len(commands))]
        script = "".join(f"{shlex.join(str(a) for a in argv)} > {shlex.quote(str(out))} & p{n}=$!\n"
                         for n, (argv, out) in enumerate(zip(commands, outputs)))
        script += "code=0\n" + "".join(f"wait $p{n} || code=1\n" for n in range(len(commands))) + "exit $code\n"
        row = measure(["/bin/sh", "-c", script], self.work, self.env, interval=INTERVAL)
        require(row["returncode"] == 0, "A check failed: " + row["stderr"][-400:])
        samples.extend(row["samples"])
        return row["wall_ms"], [out.read_text() for out in outputs]

    def check(self, route, count, samples):
        projects = self.projects[:count]
        if route == "nativebuild":
            review, plans = self.together([[CLI, "inspect", p] for p in projects], samples)
            approvals = [json.loads(plan)["tasks"]["test"]["approval"] for plan in plans]
            wall, events = self.together([[CLI, "run", p, "test", "--approve", a]
                                          for p, a in zip(projects, approvals)], samples)
            require(all(json.loads(e.splitlines()[-1])["status"] == "passed" for e in events), "A task did not pass")
            return review + wall
        if route == "docker run":
            commands = [[self.docker, "run", "--rm", *self.mount(p), self.image, "node", "check.mjs"] for p in projects]
        else:
            commands = [[self.docker, "exec", name, "node", "check.mjs"] for name in self.names[:count]]
        return self.together(commands, samples)[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--edits", type=int, default=24)
    parser.add_argument("--agents", type=int, default=4)
    args = parser.parse_args()
    if args.edits < 3 or args.edits % 3:
        parser.error("Use a multiple of three edits so each route takes every position equally")
    docker, node = shutil.which("docker"), shutil.which("node")
    require(docker and node, "Expected docker and node on the path")
    image = re.match(r"FROM (\S+)", (SOURCE / "Dockerfile").read_text())[1]
    with tempfile.TemporaryDirectory(prefix="nb-checks-", dir=Path.home() / ".cache") as tmp:
        bench = Bench(Path(tmp).resolve(), docker, image, node, args.agents)
        try:
            versions = {bench.call(node, "--version").strip(),
                        bench.call(docker, "run", "--rm", "--network", "none", image, "node", "--version").strip()}
            require(len(versions) == 1, "Both routes need the same Node release")
            bench.open()
            report = dict(node=versions.pop(), machine=platform.machine(), edits=args.edits, scenarios={})
            original = (SOURCE / "app.js").read_text()
            for count in (1, args.agents):
                rows, samples, vm = ({route: [] for route in ROUTES} for _ in range(3))
                for number in range(-1, args.edits):
                    for project in bench.projects:
                        (project / "app.js").write_text(f"{original}// {count}.{number}\n")
                    shift = number % 3
                    for route in ROUTES[shift:] + ROUTES[:shift]:
                        seen = []
                        with VMUsage(INTERVAL) as host:
                            wall = bench.check(route, count, seen)
                        if number >= 0:
                            rows[route].append(wall)
                            samples[route].extend(seen)
                            vm[route].extend(host.samples)
                base = rows["nativebuild"]
                report["scenarios"][f"{count} at once"] = {
                    route: dict(wall_ms=distribution(rows[route]), commands=usage(samples[route]),
                                docker_vm=usage(vm[route]) if vm[route] else None,
                                **({} if route == "nativebuild" else dict(
                                    saved_ms=distribution([b - a for a, b in zip(base, rows[route])]),
                                    nativebuild_first=sum(a < b for a, b in zip(base, rows[route])))))
                    for route in ROUTES}
            print(json.dumps(report, indent=2))
        finally:
            bench.close()


if __name__ == "__main__":
    main()
