"""NB-55. Watch disposable public fixtures through a real stdio client."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import ROOT, BINARY
from test_sessions import children


@unittest.skipUnless(shutil.which("node"), "requires Node")
class Watch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.state = self.work / "state"
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.state),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        self.first, self.second = (self.fixture("sqlite-web", name) for name in ("first", "second"))
        self.key = 0

    def fixture(self, source, name):
        return shutil.copytree(ROOT / "fixtures" / source, self.work / name,
                               ignore=shutil.ignore_patterns("node_modules", ".nativebuild", ".next", "dist"))

    def submit(self, client, **args):
        self.key += 1
        args.setdefault("request_key", f"key-{self.key}")
        return data(client.call("watch", **{"project": str(self.first), "task": "check", **args}))

    def until(self, client, job, ready, timeout=20):
        """Poll as an agent does. Each reply waits for a finished run."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            job = data(client.call("request", handle=job["handle"], wait_ms=1000))
            if job["done"] or ("watch" in job and ready(job["watch"])):
                return job
        self.fail(f"No matching watch update: {job.get('watch')}")

    def settled(self, status, *indexes):
        return lambda rows: all(rows[i]["status"] == status and rows[i]["current"] for i in indexes)

    def test_options(self):
        with Client(BINARY, [self.first, self.second], env=self.env, cwd=self.work) as c:
            c.initialize()
            job = self.submit(c, task="typecheck", incremental=True, priority="low", queue_timeout=2,
                              also=[str(self.second), "check"])
            review = job["review"]
            self.assertEqual(job["status"], "review_only")
            self.assertTrue(review["continuing"] and review["also"]["continuing"])
            self.assertEqual((review["task"], review["also"]["task"]), ("typecheck", "check"))
            self.assertEqual(review["also"]["project"], str(self.second))
            self.assertIn("--incremental", review["arguments"])
            self.assertNotIn("--incremental", review["also"]["arguments"])
            for arguments in (review["arguments"], review["also"]["arguments"]):
                self.assertEqual(arguments[arguments.index("--priority") + 1], "low")
                self.assertEqual(arguments[arguments.index("--queue-timeout") + 1], "2")
            self.assertIn("--no-wait", self.submit(c, no_wait=True)["review"]["arguments"])
            for invalid in (dict(task="verify"), dict(task="build"), dict(task="missing"), dict(incremental=True),
                            dict(also=[str(self.first), "check"]), dict(also=[str(self.second), "build"]),
                            dict(also=[str(self.work), "check"]), dict(also=[str(self.second)]),
                            dict(also=[str(self.second), "check"], no_wait=True),
                            dict(no_wait=True, queue_timeout=2), dict(approve="0" * 64)):
                with self.subTest(invalid=invalid), self.assertRaises((ValueError, KeyError)):
                    self.submit(c, **invalid)
            self.assertEqual(children(c.proc), [])
        self.assertFalse(self.state.exists())

    def test_edits(self):
        source = self.first / "app.js"
        good = source.read_text()
        with connected(BINARY, [self.first, self.second], self.env, self.work) as (c, host):
            # Refusing the second project must not start the first.
            job = self.submit(c, also=[str(self.second), "check"])
            host.decide(dict(job, review={k: v for k, v in job["review"].items() if k != "also"}))
            host.decide(dict(job, review=job["review"]["also"]), False)
            self.assertEqual(wait(c, job)["status"], "refused")
            self.assertFalse(self.state.exists())

            job = self.submit(c, also=[str(self.second), "check"])
            host.decide(dict(job, review={k: v for k, v in job["review"].items() if k != "also"}))
            host.decide(dict(job, review=job["review"]["also"]))
            job = self.until(c, job, self.settled("passed", 0, 1))
            for options in ({}, {"project": str(self.second)}):
                with self.assertRaisesRegex(ValueError, "Already watching"):
                    self.submit(c, **options)
            original = job["watch"][0]["latest"]["source_hash"]
            for number in range(5):
                source.write_text(good + f"// {number}\n")
                time.sleep(.03)
            source.write_text(good + "function (")
            job = self.until(c, job, self.settled("failed", 0))
            self.assertEqual(job["watch"][0]["latest"]["exit_code"], 1)
            self.assertEqual(job["watch"][1]["generation"], 1, "An edit reached the other project")
            source.write_text(good)
            job = self.until(c, job, self.settled("passed", 0))
            self.assertEqual(job["watch"][0]["latest"]["source_hash"], original)
            self.assertLessEqual(job["watch"][0]["generation"], 8)

            # A changed task definition needs a new review for both projects.
            manifest = self.second / "package.json"
            text = manifest.read_text()
            manifest.write_text(text.replace("node --check app.js", "node --check check.mjs"))
            self.assertNotEqual(manifest.read_text(), text)
            ended = self.until(c, job, lambda rows: False)
            self.assertEqual(ended["status"], "ended")
            self.assertEqual(children(c.proc), [])

            job = self.submit(c)
            host.decide(job)
            job = self.until(c, job, self.settled("passed", 0))
            data(c.call("request", handle=job["handle"], cancel=True))
            self.assertEqual(wait(c, dict(job, done=False))["status"], "cancelled")
            self.assertEqual(children(c.proc), [])

    def test_disconnect(self):
        # Use the scheduler, so that a run in progress holds a reservation.
        self.state.mkdir(mode=0o700)
        config = self.state / "config.json"
        config.write_text(json.dumps({"scheduler": {"enabled": True, "max_concurrent": 1, "max_heavy": 1}}))
        config.chmod(0o600)
        with connected(BINARY, [self.first, self.second], self.env, self.work) as (c, host):
            job = self.submit(c, also=[str(self.second), "check"])
            host.decide(dict(job, review={k: v for k, v in job["review"].items() if k != "also"}))
            host.decide(dict(job, review=job["review"]["also"]))
            self.until(c, job, self.settled("passed", 0, 1))
            data(c.call("events", project=str(self.first), watch=True))
            owned = children(c.proc)
            self.assertEqual(len(owned), 2)
            for project in (self.first, self.second):
                with (project / "app.js").open("a") as source:
                    source.write("// Disconnect during this run\n")
            time.sleep(.25)
        rows = subprocess.check_output(["ps", "-Ao", "pid="], text=True).split()
        self.assertFalse(set(map(str, owned)) & set(rows))
        for project in (self.first, self.second):
            db = subprocess.check_output([BINARY, "history", project], env=self.env)
            self.assertNotIn("running", {row["status"] for row in json.loads(db)})
        queue = json.loads(subprocess.check_output([BINARY, "queue", "--json"], env=self.env))
        self.assertEqual(queue["requests"], [])

    def test_events(self):
        app = self.fixture("quick-app", "app")
        source = app / "src/cart.mjs"
        with Client(BINARY, [app], env=self.env, cwd=self.work) as c:
            c.initialize()
            first = data(c.call("events", watch=True))
            self.assertEqual((first["selection"], first["tests"], first["updated"]), ("none", [], True))
            self.assertFalse(data(c.call("events", watch=True))["updated"])
            original = source.read_text()
            for number in range(3):
                source.write_text(original + f"// {number}\n")
            deadline = time.monotonic() + 10
            expected = data(c.call("affected_tests", changed=["src/cart.mjs"]))
            event = first
            while event["source_hash"] != expected["source_hash"] and time.monotonic() < deadline:
                event = data(c.call("events", watch=True))
            self.assertEqual({key: event[key] for key in expected}, expected)
            self.assertEqual(event["tests"], ["test/cart.test.mjs", "test/shipping.test.mjs"])
            self.assertGreater(event["generation"], first["generation"])
            source.write_text(original)
            while event["source_hash"] != first["source_hash"] and time.monotonic() < deadline:
                event = data(c.call("events", watch=True))
            self.assertEqual(event["selection"], "none")
            self.assertEqual(len(children(c.proc)), 1)
            self.assertEqual(data(c.call("events")), dict(watching=False, stopped=True))
            self.assertEqual(data(c.call("events")), dict(watching=False, stopped=False))
            self.assertEqual(children(c.proc), [])
        self.assertFalse(self.state.exists())


if __name__ == "__main__":
    unittest.main()
