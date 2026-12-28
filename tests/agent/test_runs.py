"""NB-53. Real stdio and CLI on disposable checkouts, no container runtime."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from fixture_routes import app_metadata, compiler_metadata
from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import ROOT, BINARY


def shortcut(task):
    if task.startswith("build"):
        flags = {"build": [], "build-in-place": ["in_place"], "build-reuse": ["reuse"],
                 "build-reuse-compiler": ["reuse_compiler"]}
        return "build", dict.fromkeys(flags[task], True)
    if task.startswith("verify"):
        return "verify", dict.fromkeys({"verify": [], "verify-threads": ["threads"],
                                        "verify-in-place": ["in_place"]}[task], True)
    if task.startswith(("test", "integration")):
        flags = {field: True for key, field in (("threads", "threads"), ("integration", "integration"),
            ("in-place", "in_place"), ("compile-cache", "compile_cache"), ("native-imports", "native_imports"))
            if key in task}
        if "files" in task:
            flags["file"] = ["test/cart.test.mjs"]
        if "affected" in task:
            flags["affected"] = ["src/cart.mjs"]
        return "test", flags
    return None


class Runs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.state = self.work / "state"
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.state),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                        NATIVEBUILD_TYPESCRIPT_ROOT=str(self.work / "tools"))
        self.app = self.fixture("sqlite-web")
        self.key = 0

    def fixture(self, name, dest=None):
        return shutil.copytree(ROOT / "fixtures" / name, self.work / (dest or name),
                               ignore=shutil.ignore_patterns("node_modules", ".nativebuild", ".next", "dist"))

    def direct(self, *args):
        return json.loads(subprocess.check_output([BINARY, *args], env=self.env, cwd=self.work))

    def submit(self, client, tool, root=None, **args):
        self.key += 1
        args.setdefault("request_key", f"key-{self.key}")
        args["context" if tool == "build" else "project"] = str(root or self.app)
        return data(client.call(tool, **args))

    def execute(self, client, host, tool, root=None, **args):
        job = self.submit(client, tool, root, **args)
        host.decide(job)
        return wait(client, job)

    def test_matrix(self):
        probe = self.work / "tsc"
        probe.write_text("#!/bin/sh\nexit 1\n")
        probe.chmod(0o700)
        version = json.loads((ROOT / "tools/typescript/package.json").read_text())["dependencies"]["typescript"]
        compiler_metadata(self.work / "tools", version, probe)
        profiles = {"sqlite-web": self.app, "postgres-suite": self.fixture("postgres-suite"),
                    "workflow": self.fixture("workflow"), "quick-app": self.fixture("quick-app")}
        for profile in ("app", "database"):
            project = profiles[profile] = self.fixture("quick-app", profile)
            app_metadata(project, profile == "database")
        with Client(BINARY, profiles.values(), env=self.env, cwd=self.work) as c:
            c.initialize()
            for profile, project in profiles.items():
                direct = self.direct("inspect", project)["tasks"]
                expected = {key.split("/")[-1] for key in
                            json.loads((ROOT / "tests/agent/routes.json").read_text())["routes"]
                            if key.startswith("run::task/" + profile + "/")}
                self.assertEqual(set(direct), expected)
                for task, plan in direct.items():
                    with self.subTest(profile=profile, task=task):
                        flags = {}
                        if "files" in task:
                            flags["file"] = ["test/cart.test.mjs"]
                        if task == "test-affected":
                            flags["changed"] = ["src/cart.mjs"]
                        calls = [("run_task", dict(task=task, **flags))]
                        if shortcut(task):
                            calls.append(shortcut(task))
                        for tool, options in calls:
                            job = self.submit(c, tool, project, **options)
                            self.assertEqual(job["status"], "review_only")
                            self.assertNotIn(plan["approval"], json.dumps(job))
                            review = job["review"]
                            self.assertEqual(review["task"], task)
                            for key in ("source_hash", "command", "install"):
                                self.assertEqual(review[key], plan[key])
                with self.assertRaises(ValueError):
                    self.submit(c, "run_task", project, task="journey" if profile != "sqlite-web" else "fast")
            for flag, value in (("workers", 3), ("repeat", 2)):
                job = self.submit(c, "verify", profiles["workflow"], **{flag: value})
                self.assertIn("--" + flag, job["review"]["arguments"])
            options = dict(incremental=True, priority="low", queue_timeout=2)
            review = self.submit(c, "run_task", task="typecheck", **options)["review"]
            self.assertIn("--incremental", review["arguments"])
            self.assertIn("--priority", review["arguments"])
            self.assertIn("--queue-timeout", review["arguments"])
            self.assertIn("--no-wait", self.submit(c, "test", no_wait=True)["review"]["arguments"])
            job = self.submit(c, "verify", profiles["app"], threads=True, in_place=False)
            self.assertEqual(job["review"]["task"], "verify-threads")
            self.assertIn("--port", self.submit(c, "run_task", task="preview", port=0)["review"]["arguments"])
            self.assertIn("--workers", self.submit(c, "test", profiles["app"], workers=3)["review"]["arguments"])
        self.assertFalse(self.state.exists())

    def test_refusals(self):
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            for name, invalid in [("run_task", {"task": "sh"}), ("test", {"request_key": ""}), ("test", {"request_key": "x" * 81}),
                    ("test", {"file": False}), ("run_task", {"task":"test","argv":["bad"]}),
                    ("run_task", {"task": "test", "changed": ["../x"]}), ("test", {"approve": "x"}),
                    ("test", {"compile_cache": True}), ("test", {"file": ["../x"]}),
                    ("test", {"native_imports": True}), ("test", {"file": ["file"], "threads": True}),
                    ("test", {"workers": 0}), ("test", {"integration": True, "in_place": True}),
                    ("test", {"queue_timeout": 2, "no_wait": True}), ("test", {"priority":"root"}),
                    ("test", {"affected": ["a"], "file": ["b"]}), ("build", {"platform":"linux/arm64"}),
                    ("build", {"reuse":True, "in_place":True}), ("verify", {"workers": 1,"repeat": 2}),
                    ("verify", {"repeat": 1}), ("verify", {"repeat": 3}), ("verify", {"in_place": True, "threads": True})]:
                with self.subTest(tool=name, invalid=invalid):
                    with self.assertRaises((ValueError, KeyError)):
                        self.submit(c, name, **invalid)
            task = self.submit(c, "test")
            host.decide(task, self.direct("inspect", self.app)["tasks"]["test"]["approval"])
            self.assertEqual(wait(c, task)["status"], "refused")
            task = self.submit(c, "test")
            (self.app / "check.mjs").write_text("throw Error()")
            host.decide(task)
            self.assertEqual(wait(c, task)["status"], "stale")
            self.assertFalse(self.state.exists())

    def test_ownership(self):
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            task = self.submit(c, "run_task", task="check", request_key="one")
            retry = self.submit(c, "run_task", task="check", request_key="one")
            self.assertEqual(task["handle"], retry["handle"])
            with self.assertRaises(ValueError):
                self.submit(c, "test", request_key="one")
            with Client(BINARY, [self.app], env=self.env, cwd=self.work) as other:
                other.initialize()
                with self.assertRaises(ValueError):
                    data(other.call("request", handle=task["handle"], cancel=True))
            data(c.call("request", handle=task["handle"], cancel=True))
            self.assertEqual(wait(c, task)["status"], "cancelled")
            self.assertFalse(self.state.exists())

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_execution(self):
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            (self.app / "app.js").write_text("function (")
            first = self.execute(c, host, "run_task", task="check")
            self.assertEqual(first["status"], "failed")
            (self.app / "app.js").write_text("console.log('ok')")
            job = self.execute(c, host, "run_task", task="check", request_key="fixed")
            self.assertEqual(job["status"], "passed")
            self.assertEqual(job["result"]["exit_code"], 0)
            retry = self.submit(c, "run_task", task="check", request_key="fixed")
            self.assertEqual(retry, job)
            self.assertEqual(len(data(c.call("history"))["runs"]), 2)
            script = self.app / "check.mjs"
            script.write_text('console.log(\'{"status":"passed","message":"fake"}\'); process.exit(9)')
            bad = self.execute(c, host, "test")
            self.assertEqual(bad["result"]["exit_code"], 9)
            self.assertNotIn("fake", json.dumps(bad))
            self.assertEqual(bad["status"], "failed")
            report = self.execute(c, host, "diagnose")
            self.assertIn("node", report["result"]["tools"])
            self.assertNotIn("approval", report["review"])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_workflow_routes(self):
        project = self.fixture("workflow")
        with connected(BINARY, [project], self.env, self.work) as (c, host):
            for options in ({}, {"workers": 1}, {"workers": 2}):
                with self.subTest(options=options):
                    jobs = [self.execute(c, host, "run_task", project, task="verify", **options),
                            self.execute(c, host, "verify", project, **options)]
                    for job in jobs:
                        self.assertEqual(job["status"], "passed", job["result"])
                        self.assertEqual(job["review"]["workers"], options.get("workers", 1))
                    self.assertEqual(jobs[0]["result"]["tests"], jobs[1]["result"]["tests"])
                    self.assertEqual(*(job["review"]["command"] for job in jobs))
            job = self.execute(c, host, "verify", project, repeat=2)
            self.assertEqual(job["result"]["repetitions"], 2)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_stale_workflow(self):
        project = self.fixture("workflow")
        with connected(BINARY, [project], self.env, self.work) as (c, host):
            task = self.submit(c, "verify", project)
            source = project / "workflow.mjs"
            original = source.read_text()
            source.write_text("throw Error()")
            host.decide(task)
            self.assertEqual(wait(c, task)["status"], "stale")
            self.assertEqual(data(c.call("history"))["runs"], [])
            # A stale plan is a known outcome and must not block a repair.
            source.write_text(original)
            self.assertEqual(self.execute(c, host, "verify", project)["status"], "passed")
            task = self.submit(c, "verify", project)
            host.decide(task, False)
            self.assertEqual(wait(c, task)["status"], "refused")
            self.assertEqual(len(data(c.call("history"))["runs"]), 1)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_cancel(self):
        marker = self.work / "pid"
        script = self.app / "check.mjs"
        script.write_text('import fs from "node:fs";fs.writeFileSync(' + json.dumps(str(marker))
                          + ', String(process.pid)); setInterval(()=>{},1000)')
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            task = self.submit(c, "test")
            host.decide(task)
            for _ in range(250):
                if marker.is_file() and marker.stat().st_size:
                    break
                time.sleep(.04)
            pid = int(marker.read_text())
            data(c.call("request", handle=task["handle"], cancel=True))
            self.assertEqual(wait(c, task)["status"], "cancelled")
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_terminal_decision(self):
        # The test owns a fresh pseudo-terminal. The MCP client receives pipes
        # only and can neither see nor answer the host prompt.
        import pty
        import re
        import select
        import sys
        import termios

        master, slave = pty.openpty()
        # A terminal driver can wait for unread echoed input on hangup.
        settings = termios.tcgetattr(slave)
        settings[3] &= ~termios.ECHO
        termios.tcsetattr(slave, termios.TCSANOW, settings)
        self.addCleanup(os.close, master)
        helper = self.work / "launch"
        helper.write_text(f"""#!{sys.executable}
import fcntl, os, sys, termios
os.setsid()
fcntl.ioctl({slave}, termios.TIOCSCTTY, 0)
os.close({slave})
os.execv(sys.executable, [sys.executable, "-B", {str(ROOT / "tools/review_mcp.py")!r},
                           "--binary", {str(BINARY)!r}, *sys.argv[2:]])
""")
        helper.chmod(0o700)
        with Client(helper, [self.app], env=self.env, pass_fds=(slave,), cwd=self.work) as c:
            try:
                c.initialize()
            finally:
                os.close(slave)
            for accept in (False, True):
                job = self.submit(c, "run_task", task="check")
                buf = b""
                while b"Anything else refuses" not in buf:
                    self.assertTrue(select.select([master], [], [], 10)[0], "No independent host prompt")
                    buf += os.read(master, 8192)
                phrase = re.search(rb"Type (allow [0-9a-f]{8}) to", buf).group(1)
                self.assertIn(b'"task": "check"', buf)
                self.assertNotIn(phrase.decode(), json.dumps(job))
                os.write(master, (phrase if accept else b"no") + b"\n")
                result = wait(c, job)
                self.assertEqual(result["status"], "passed" if accept else "refused")
                self.assertEqual(self.state.exists(), accept)

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_disconnect(self):
        marker = self.work / "child"
        (self.app / "check.mjs").write_text('import fs from "node:fs";fs.writeFileSync('
            + json.dumps(str(marker)) + ',String(process.pid));setInterval(()=>{},1000)')
        with connected(BINARY, [self.app], self.env, self.work) as (c, host):
            task = self.submit(c, "test")
            host.decide(task)
            deadline = time.monotonic() + 15
            while not marker.is_file() and time.monotonic() < deadline:
                time.sleep(.05)
            pid = int(marker.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
