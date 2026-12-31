#!/usr/bin/env python3
"""Check service names in two live checkouts that both run a service called `db`.

Needs a running Apple builder. Uses private projects and state, and removes its guests.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile

import stack_images
from check_container_run import CLI, invoke

LOOKUPS = 100
PROBE = """
const { lookup } = require("node:dns/promises");
(async () => {
  const [name, count] = [process.argv[1], Number(process.argv[2])], seen = {}, dns = [], http = [];
  for (let i = 0; i < count; i++) {
    let start = performance.now();
    const { address } = await lookup(name, { family: 4 });
    dns.push(performance.now() - start);
    seen[address] = (seen[address] || 0) + 1;
    start = performance.now();
    const reply = await fetch(`http://${name}:8080/`, { signal: AbortSignal.timeout(2000) });
    await reply.text();
    http.push(performance.now() - start);
  }
  console.log(JSON.stringify({ seen, dns, http }));
})();
"""
REACH = ("const s=require('node:net').connect({host:process.argv[1],port:8080});"
         "s.setTimeout(3000,()=>{console.log('blocked');process.exit()});"
         "s.on('connect',()=>{console.log('open');process.exit()});"
         "s.on('error',()=>{console.log('blocked');process.exit()})")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def guest(instance, script, *args):
    return subprocess.run(["container", "exec", "--uid", "1000", "--gid", "1000", instance, "node", "-e", script,
                           *map(str, args)], capture_output=True, text=True, check=True, timeout=120).stdout


class Checkout:
    def __init__(self, home, name, image, env):
        self.path, self.env, self.approved = home / name, env, {}
        self.path.mkdir()
        self.image = f"{image[0]}@{image[1]}"

    def cli(self, *args):
        return invoke(["container", *map(str, args)], self.env)

    def start(self, name):
        flags = ["--network", "project", "--health-port", "8080"]
        plan = json.loads(self.cli("plan", self.image, "--runtime", "apple", "--project", self.path,
                                   "--service", name, *flags))
        self.approved[name] = plan["approval"]
        self.cli("start", self.path, name, "--image", self.image, *flags, "--approve", plan["approval"])

    def restart(self, name):
        self.cli("restart", self.path, name, "--approve", self.approved[name])

    def address(self, name):
        return json.loads(self.cli("resolve", self.path, name))["address"]

    def instance(self, name):
        return next(r["instance_id"] for r in json.loads(self.cli("ps", self.path)) if r["name"] == name)

    def probe(self, source, name, count):
        report = json.loads(guest(self.instance(source), PROBE, name, count))
        require(report["seen"] == {self.address(name): count}, f"{name} reached a wrong address")
        return report

    def remove(self):
        for name, approval in list(self.approved.items()):
            self.cli("stop", self.path, name)
            self.cli("rm", self.path, name, "--approve", approval)
            del self.approved[name]


def spread(values):
    values = sorted(values)
    return dict(low=values[0], median=statistics.median(values), p95=values[-(-95 * len(values) // 100) - 1],
                peak=values[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-live", action="store_true", required=True)
    parser.parse_args()
    home = Path(tempfile.mkdtemp(prefix="nb-names-")).resolve()
    state = home / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps({"scheduler": {"enabled": True, "strategy": "static",
                                                                  "max_heavy": 2}}))
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(state), TMPDIR=str(home))
    images, _ = stack_images.build(home, env, invoke)
    first, second = (Checkout(home, name, images["db"], env) for name in ("first", "second"))
    try:
        for checkout in (first, second):
            checkout.start("db")
            checkout.start("peer")
        require(first.address("db") != second.address("db"), "Both checkouts share an address")
        report = first.probe("peer", "db", LOOKUPS)
        second.probe("peer", "db", 5)
        first.probe("db", "peer", 5)
        for name in ("db", "peer"):
            reached = guest(first.instance("peer"), REACH, second.address(name)).strip()
            require(reached == "blocked", "A guest reached another checkout")
        before = first.address("db")
        first.restart("db")
        first.probe("peer", "db", 5)
        first.probe("db", "peer", 5)
        moved = first.address("db") != before
    finally:
        for checkout in (first, second):
            checkout.remove()
    shutil.rmtree(home)
    print(json.dumps(dict(status="ok", lookups=LOOKUPS, wrong=0, address_changed_on_restart=moved,
                          lookup_ms=spread(report["dns"]), http_ms=spread(report["http"])), indent=2))


if __name__ == "__main__":
    sys.exit(main())
