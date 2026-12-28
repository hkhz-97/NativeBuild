"""NB-54. Session reviews on inert public metadata. Live runs are in sessions.py."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest

from fixture_routes import app_metadata
from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import ROOT, BINARY

CART = "test/cart.test.mjs"
FLAGS = ("isolated", "file", "share_typescript", "threads", "native_imports", "prime_vitest")


def modes():
    """Every session mode in the register, with the tool input that selects it."""
    routes = json.loads((ROOT / "tests/agent/routes.json").read_text())["routes"]
    for key, row in routes.items():
        command, _, mode = key.partition("::mode/")
        if mode:
            flags = {flag: [CART] if flag == "file" else True for flag in row["shape"]["flags"]}
            yield mode, dict(action=command.removesuffix("-session"), **flags)


def children(process):
    rows = subprocess.check_output(["ps", "-Ao", "pid=,ppid=,stat="], text=True).splitlines()
    return [int(pid) for pid, parent, state in map(str.split, rows)
            if int(parent) == process.pid and not state.startswith("Z")]


@unittest.skipUnless(shutil.which("node"), "requires Node")
class Sessions(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.state = self.work / "state"
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.state),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        self.app = self.fixture("app")
        self.key = 0

    def fixture(self, name):
        project = shutil.copytree(ROOT / "fixtures/quick-app", self.work / name,
                                  ignore=shutil.ignore_patterns("node_modules", ".nativebuild", ".next", "dist"))
        app_metadata(project, False)
        modules = project / "node_modules"
        for path in ("vitest/dist/node.js", "typescript/lib/typescript.js", "vite/dist/node/index.js"):
            (modules / path).parent.mkdir(parents=True, exist_ok=True)
            (modules / path).touch()
        package = modules / "vitest/package.json"
        package.write_text(json.dumps(dict(json.loads(package.read_text()),
                                           exports={"./node": {"default": "./dist/node.js"}})))
        version = json.loads((project / "package-lock.json").read_text())["packages"]["node_modules/vite"]["version"]
        (modules / "vite/package.json").write_text(json.dumps(dict(name="vite", version=version)))
        return project

    def submit(self, client, project=None, **args):
        self.key += 1
        args.setdefault("request_key", f"key-{self.key}")
        return data(client.call("session", project=str(project or self.app), **args))

    def test_modes(self):
        choices = list(modes())
        self.assertEqual(len(choices), 11)
        commands = set()
        with Client(BINARY, [self.app], env=self.env, cwd=self.work) as c:
            c.initialize()
            tasks = json.loads(subprocess.check_output([BINARY, "inspect", self.app], env=self.env))["tasks"]
            for mode, options in choices:
                with self.subTest(mode=mode, action=options["action"]):
                    job = self.submit(c, **options)
                    review = job["review"]
                    self.assertEqual(job["status"], "review_only")
                    self.assertEqual(review["source_hash"], tasks[review["task"]]["source_hash"])
                    self.assertEqual({f for f in FLAGS if "--" + f.replace("_", "-") in review["arguments"]},
                                     options.keys() - {"action"})
                    isolated = mode.startswith("isolated")
                    self.assertEqual("live checkout" in review["writes"], not isolated)
                    self.assertEqual(review["session"], dict(reused=False, retains_process=not isolated))
                    # The challenge stays with the server.
                    hashes = set(re.findall(r"\b[0-9a-f]{64}\b", json.dumps(job)))
                    self.assertEqual(hashes, {review["source_hash"], review["catalog"]})
                    commands.add((review["task"], review["command"]))
            self.assertEqual(children(c.proc), [])
        self.assertEqual(len(commands), 11)
        self.assertFalse(self.state.exists())

    def test_options(self):
        with Client(BINARY, [self.app], env=self.env, cwd=self.work) as c:
            c.initialize()
            review = self.submit(c, action="test", workers=3, idle_seconds=9, priority="low",
                                 queue_timeout=2)["review"]
            self.assertEqual(review["workers"], 3)
            for flag, value in (("--workers", "3"), ("--idle-seconds", "9"), ("--priority", "low"),
                                ("--queue-timeout", "2")):
                self.assertEqual(review["arguments"][review["arguments"].index(flag) + 1], value)
            self.assertIn("--no-wait", self.submit(c, action="preflight", no_wait=True)["review"]["arguments"])
            for invalid in (dict(), dict(action="build"), dict(action="test", threads=True),
                            dict(action="test", file=[CART]), dict(action="test", isolated=True, file=["../x"]),
                            dict(action="test", isolated=True, file=[CART, CART]),
                            dict(action="preflight", isolated=True), dict(action="verify", isolated=True),
                            dict(action="verify", native_imports=True), dict(action="test", workers=5),
                            dict(action="verify", threads=True, native_imports=True, prime_vitest=True),
                            dict(action="test", idle_seconds=301), dict(action="test", idle_seconds=0),
                            dict(action="test", approve="0" * 64),
                            dict(action="test", no_wait=True, queue_timeout=1)):
                with self.subTest(invalid=invalid), self.assertRaises((ValueError, KeyError)):
                    self.submit(c, **invalid)
            (self.app / "package.json").write_text("{}")
            with self.assertRaises(ValueError):
                self.submit(c, action="test")
            self.assertEqual(children(c.proc), [])
        self.assertFalse(self.state.exists())

    def test_ownership(self):
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            first = self.submit(c, action="test", request_key="one")
            self.assertEqual(self.submit(c, action="test", request_key="one")["handle"], first["handle"])
            with self.assertRaisesRegex(ValueError, "already used"):
                self.submit(c, action="preflight", request_key="one")
            # The same mode has one owner even if other options differ.
            for options in ({}, {"workers": 1}):
                with self.assertRaisesRegex(ValueError, "active request"):
                    self.submit(c, action="test", **options)
            owned = children(c.proc)
            self.assertEqual(len(owned), 1)
            # A one-shot approval cannot start a session request.
            one_shot = json.loads(subprocess.check_output([BINARY, "inspect", self.app], env=self.env))
            host.decide(first, one_shot["tasks"][first["review"]["task"]]["approval"])
            self.assertEqual(wait(c, first)["status"], "refused")
            second = self.submit(c, action="test")
            self.assertEqual(children(c.proc), owned)
            host.decide(second, False)
            self.assertEqual(wait(c, second)["status"], "refused")
            changed = self.submit(c, action="test", workers=1)
            self.assertEqual(len(children(c.proc)), 1)
            self.assertNotEqual(children(c.proc), owned)
            host.decide(changed, False)
            wait(c, changed)
            data(c.call("request", handle=changed["handle"], cancel=True))
            self.assertEqual(children(c.proc), [])
        self.assertFalse(self.state.exists())

    def test_invalidation(self):
        source = self.app / "src/cart.mjs"
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            # The CLI must reject bytes that changed after the host's review.
            job = self.submit(c, action="test", isolated=True)
            source.write_text("throw Error()")
            host.decide(job)
            self.assertEqual(wait(c, job)["status"], "stale")
            self.assertEqual(data(c.call("history"))["runs"], [])
            # A lost child cannot become a pass or block the next review.
            job = self.submit(c, action="test")
            for pid in children(c.proc):
                subprocess.run(["kill", "-9", str(pid)], check=True)
            host.decide(job)
            self.assertEqual(wait(c, job)["status"], "stale")
            job = self.submit(c, action="test")
            host.decide(job, False)
            wait(c, job)
            idle = children(c.proc)
            # An installation change invalidates the retained session.
            package = self.app / "node_modules/vitest/dist/node.js"
            package.write_text("changed")
            job = self.submit(c, action="test")
            self.assertNotEqual(children(c.proc), idle)
            self.assertEqual(len(children(c.proc)), 1)
            host.decide(job, False)
            wait(c, job)

    def test_limits(self):
        projects = [self.app, *(self.fixture(f"app-{n}") for n in range(4))]
        with connected(BINARY, projects, self.env, self.work) as (c, host):
            jobs = []
            for project in projects[:4]:
                job = self.submit(c, project, action="test", idle_seconds=2)
                host.decide(job, False)
                jobs.append(wait(c, job))
            self.assertEqual(len(children(c.proc)), 4)
            with self.assertRaisesRegex(ValueError, "Four sessions"):
                self.submit(c, projects[4], action="test")
            data(c.call("request", handle=jobs[0]["handle"], cancel=True))
            job = self.submit(c, projects[4], action="test", idle_seconds=2)
            host.decide(job, False)
            wait(c, job)
            deadline = time.monotonic() + 8
            while children(c.proc) and time.monotonic() < deadline:
                time.sleep(.1)
            self.assertEqual(children(c.proc), [], "Idle sessions must expire")


if __name__ == "__main__":
    unittest.main()
