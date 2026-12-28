"""NB-56. Two real clients share one slot in a private state directory."""
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import BINARY

GATE = """
import fs from 'node:fs';
const gate = %s;
fs.writeFileSync(gate + '/started', String(process.pid));
const deadline = Date.now() + 30000;
while (!fs.existsSync(gate + '/release')) {
  if (Date.now() > deadline) throw Error('Fixture gate timed out');
  await new Promise(resolve => setTimeout(resolve, 10));
}
fs.mkdirSync('dist');
fs.writeFileSync('dist/index.html', 'done');
"""


@unittest.skipUnless(shutil.which("node"), "requires Node")
class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.state = self.work / "state"
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.state),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        self.first, self.second = (self.project(name) for name in ("first", "second"))
        self.key = 0

    def project(self, name):
        path = self.work / name
        path.mkdir()
        (self.work / (name + "-gate")).mkdir()
        (path / "package.json").write_text('{"scripts":{"build":"node build.mjs"}}')
        (path / "build.mjs").write_text(GATE % json.dumps(str(self.work / (name + "-gate"))))
        return path

    def schedule(self, **policy):
        self.state.mkdir(mode=0o700)
        config = self.state / "config.json"
        config.write_text(json.dumps(dict(scheduler=dict(
            dict(enabled=True, max_concurrent=1, max_heavy=1, max_priority="high"), **policy))))
        config.chmod(0o600)

    @contextmanager
    def pair(self):
        """Each client owns one checkout and has its own reviewer."""
        with connected(BINARY, [self.first], self.env, self.work) as one, \
                connected(BINARY, [self.second], self.env, self.work) as two:
            try:
                yield one, two
            finally:
                for name in ("first", "second"):
                    self.release(name)

    def release(self, name):
        (self.work / (name + "-gate") / "release").touch()

    def keyed(self, client, tool, **args):
        self.key += 1
        return data(client.call(tool, request_key=f"key-{self.key}", **args))

    def build(self, side, project, **options):
        client, host = side
        job = self.keyed(client, "build", context=str(project), **options)
        host.decide(job)
        return job

    def change(self, side, tool="queue_control", allow=True, **args):
        client, host = side
        job = self.keyed(client, tool, **args)
        host.decide(job, allow)
        return job, wait(client, job)

    def until(self, client, ready):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            view = data(client.call("queue"))
            if ready(view["requests"]):
                return view["requests"]
            time.sleep(.02)
        self.fail(f"No matching queue state: {view}")

    def contend(self, one, two):
        """The first build holds the slot and the second one waits."""
        active = self.build(one, self.first)
        self.until(one[0], lambda rows: [r["status"] for r in rows] == ["running"])
        waiting = self.build(two, self.second)
        rows = self.until(one[0], lambda rows: len(rows) == 2 and rows[1]["reason"] is not None)
        return active, waiting, rows

    def test_views(self):
        with Client(BINARY, [self.first], env=self.env, cwd=self.work) as c:
            c.initialize()
            self.assertEqual(data(c.call("queue")), dict(paused=False, requests=[]))
            view = data(c.call("queue", watch=True))
            self.assertEqual((view["requests"], view["updated"]), ([], True))
            self.assertFalse(data(c.call("queue", watch=True))["updated"])
            self.assertFalse(self.state.exists())
            for request in (dict(watch=1), dict(json=True), dict(project=str(self.first))):
                self.assertEqual(c.call("queue", **request)["error"]["code"], -32602)
        with Client(BINARY, [], env=self.env, cwd=self.work) as c:
            c.initialize()
            with self.assertRaises(ValueError):
                data(c.call("queue"))

    def test_controls(self):
        self.schedule(queue=dict(policy="fair", aging_interval_seconds=60))
        with self.pair() as (one, two):
            active, waiting, rows = self.contend(one, two)
            holder, waiter = rows
            # A client learns about contention without the other checkout's path.
            self.assertEqual((holder["project"], waiter["project"]), (str(self.first), "other"))
            self.assertEqual((holder["task"], waiter["status"], waiter["run_id"]), ("build", "queued", None))
            self.assertNotIn(str(self.second), json.dumps(rows))
            why = data(one[0].call("queue_control", action="explain", request_id=waiter["request_id"]))
            self.assertIn(why["reason"], ("global_limit", "heavy_limit"))
            self.assertEqual(why["blocking_request_ids"], [holder["request_id"]])

            watched = data(one[0].call("queue", watch=True))
            self.assertEqual(len(watched["requests"]), 2)
            _, refused = self.change(one, action="priority", request_id=waiter["request_id"],
                                     priority="high", allow=False)
            self.assertEqual(refused["status"], "refused")
            self.assertEqual(data(one[0].call("queue"))["requests"][1]["priority"], "normal")
            job, changed = self.change(one, action="priority", request_id=waiter["request_id"], priority="high")
            self.assertEqual(job["review"]["scope"], "another checkout")
            self.assertEqual((changed["status"], changed["result"]["priority"]), ("applied", "high"))
            deadline = time.monotonic() + 5
            while watched["requests"][1]["priority"] != "high" and time.monotonic() < deadline:
                watched = data(one[0].call("queue", watch=True))
            self.assertEqual(watched["requests"][1]["priority"], "high")

            # Only a waiting request can be cancelled, and the active one finishes.
            with self.assertRaisesRegex(ValueError, "already active"):
                self.keyed(one[0], "queue_control", action="cancel", request_id=holder["request_id"])
            _, cancelled = self.change(one, action="cancel", request_id=waiter["request_id"])
            self.assertEqual(cancelled["result"]["status"], "cancelled")
            self.assertEqual(wait(two[0], waiting)["status"], "cancelled")
            self.assertFalse((self.work / "second-gate/started").exists())
            self.release("first")
            self.assertEqual(wait(one[0], active)["status"], "passed")
            with self.assertRaisesRegex(ValueError, "not found"):
                data(one[0].call("queue_control", action="explain", request_id=waiter["request_id"]))

    def test_priority_ceiling(self):
        self.schedule(max_priority="normal")
        with self.pair() as (one, two):
            active, waiting, rows = self.contend(one, two)
            _, refused = self.change(one, action="priority", request_id=rows[1]["request_id"], priority="high")
            self.assertNotEqual(refused["status"], "applied")
            self.assertEqual(data(one[0].call("queue"))["requests"][1]["priority"], "normal")
            for name in ("first", "second"):
                self.release(name)
            self.assertEqual(wait(one[0], active)["status"], "passed")
            self.assertEqual(wait(two[0], waiting)["status"], "passed")

    def test_owned_cancellation_and_no_wait(self):
        self.schedule()
        with self.pair() as (one, two):
            active, waiting, _ = self.contend(one, two)
            blocked = self.build(two, self.second, no_wait=True)
            blocked = wait(two[0], blocked)
            self.assertEqual((blocked["status"], blocked["result"]["exit_code"]), ("busy", 75))
            late = wait(two[0], self.build(two, self.second, queue_timeout=1))
            self.assertEqual((late["status"], late["result"]["exit_code"]), ("not_started", 1))
            self.assertEqual(len(data(one[0].call("queue"))["requests"]), 2)
            data(two[0].call("request", handle=waiting["handle"], cancel=True))
            self.assertEqual(wait(two[0], waiting)["status"], "cancelled")
            self.until(one[0], lambda rows: len(rows) == 1)
            self.release("first")
            self.assertEqual(wait(one[0], active)["status"], "passed")

    def test_started_during_review(self):
        self.schedule()
        with self.pair() as (one, two):
            active, waiting, rows = self.contend(one, two)
            client, host = one
            job = self.keyed(client, "queue_control", action="cancel", request_id=rows[1]["request_id"])
            self.release("first")
            self.until(client, lambda rows: len(rows) == 1 and rows[0]["status"] == "running")
            host.decide(job)
            self.assertEqual(wait(client, job)["status"], "stale")
            self.release("second")
            self.assertEqual(wait(two[0], waiting)["status"], "passed")
            self.assertEqual(wait(client, active)["status"], "passed")

    def test_pause_survives_restart(self):
        self.schedule()
        with self.pair() as (one, _):
            job, paused = self.change(one, action="pause")
            self.assertEqual(job["review"]["scope"], "every project that shares this queue")
            self.assertEqual(paused["result"]["paused"], True)
            with self.assertRaisesRegex(ValueError, "already"):
                self.keyed(one[0], "queue_control", action="pause")
        for name in ("first", "second"):
            (self.work / (name + "-gate") / "release").unlink()
        with self.pair() as (one, two):
            self.assertTrue(data(one[0].call("queue"))["paused"])
            # Four waiting runs still leave room to resume.
            jobs = [self.build(one, self.first) for _ in range(4)]
            self.until(one[0], lambda rows: [r["reason"] for r in rows] == ["paused"] * 4)
            with self.assertRaisesRegex(ValueError, "Four requests"):
                self.build(one, self.first)
            self.release("first")
            _, resumed = self.change(one, action="resume")
            self.assertEqual(resumed["result"]["paused"], False)
            for job in jobs:
                self.assertEqual(wait(one[0], job)["status"], "passed")

    def test_stop(self):
        # Without a scheduler, only configured checkouts have visible runs.
        with self.pair() as (one, two):
            active = self.build(one, self.first)
            deadline = time.monotonic() + 15
            while not (self.work / "first-gate/started").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            run = data(one[0].call("history"))["runs"][0]
            self.assertEqual(run["status"], "running")
            with self.assertRaisesRegex(ValueError, "not found"):
                self.keyed(two[0], "stop", run_id=run["run_id"])
            job, stopped = self.change(one, "stop", run_id=run["run_id"])
            self.assertEqual(job["review"]["target"]["project"], str(self.first))
            self.assertEqual(stopped["result"]["stop_requested"], True)
            self.assertEqual(wait(one[0], active)["status"], "cancelled")
            pid = (self.work / "first-gate/started").read_text()
            self.assertNotEqual(subprocess.run(["ps", "-p", pid], capture_output=True).returncode, 0)
            with self.assertRaisesRegex(ValueError, "not found"):
                self.keyed(one[0], "stop", run_id=run["run_id"])

    def test_scheduler(self):
        self.schedule()
        with Client(BINARY, [self.first], env=self.env, cwd=self.work) as c:
            c.initialize()
            status = data(c.call("scheduler", action="status"))
            self.assertEqual((status["enabled"], status["slots"]["heavy"]["limit"]), (True, 1))
            self.assertTrue(data(c.call("scheduler", action="doctor", project=str(self.first)))["ok"])
            preview = data(c.call("scheduler", action="config", task="test", workers=2, priority="low"))
            self.assertEqual((preview["task"]["name"], preview["task"]["priority"]), ("test", "low"))
            self.assertEqual(preview["sources"]["scheduler.max_heavy"], "machine")
            self.assertNotIn(str(self.state), json.dumps(preview))
            (self.first / "nativebuild.json").write_text("{")
            self.assertFalse(data(c.call("scheduler", action="doctor"))["ok"])
            for request in (dict(), dict(action="pause"), dict(action="status", workers=2),
                            dict(action="config", workers=5), dict(action="status", project=str(self.second))):
                with self.subTest(request=request), self.assertRaises((ValueError, KeyError)):
                    data(c.call("scheduler", **request))

    def test_rebalance(self):
        """NB-63. The documented split, then every way to keep it."""
        document = {
            "version": 1,
            "plan": {"scenario": "scenario", "lanes": [["orders", "invoices", "returns"], ["credits"]],
                     "serial": ["cleanup"], "together": [["orders", "invoices"]]},
            "history": {"success": True, "scenario": "scenario", "scenario_ms": 10, "serial": ["cleanup"],
                        "lanes": [{"overhead_ms": 1, "files": [["orders", 30], ["invoices", 30], ["returns", 30]]},
                                  {"overhead_ms": 1, "files": [["credits", 10]]}]}}

        def changed(path, value):
            copy = json.loads(json.dumps(document))
            target = copy
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return copy

        with Client(BINARY, [self.first], env=self.env, cwd=self.work) as c:
            c.initialize()

            def ask(value):
                direct = subprocess.run([BINARY, "scheduler", "rebalance"], input=json.dumps(value).encode(),
                                        env=self.env, capture_output=True)
                reply = c.call("scheduler", action="rebalance", document=value)
                self.assertEqual(bool(direct.returncode), bool(reply["result"].get("isError")))
                if direct.returncode:
                    return None
                result, expected = data(reply), json.loads(direct.stdout)
                self.assertEqual({key: result[key] for key in ("plan", "reason", "before_ms", "after_ms")},
                                 {key: expected[key] for key in ("plan", "reason", "before_ms", "after_ms")})
                self.assertTrue(result["advisory"])
                before = [value["plan"]["scenario"], *value["plan"]["serial"], *sum(value["plan"]["lanes"], [])]
                after = [result["plan"]["scenario"], *result["plan"]["serial"], *sum(result["plan"]["lanes"], [])]
                self.assertEqual(sorted(before), sorted(after), "Each file must stay planned exactly once")
                return result

            faster = ask(document)
            self.assertEqual(faster["plan"]["lanes"], [["orders", "invoices"], ["returns", "credits"]])
            self.assertEqual((faster["changed"], faster["before_ms"], faster["after_ms"]), (True, 91, 61))
            missing = {key: document[key] for key in ("version", "plan")}
            for value, reason in ((missing, "no_history"), (changed(["history", "success"], False), "failed_history"),
                                  (changed(["history", "scenario"], "other"), "history_mismatch")):
                kept = ask(value)
                self.assertEqual((kept["reason"], kept["changed"], kept["estimated"]), (reason, False, False))
            for value in (changed(["version"], 2), changed(["plan", "lanes"], [["orders", "orders"]]),
                          changed(["plan", "extra"], 1), changed(["plan", "lanes"], [["../outside"]]), {}):
                self.assertIsNone(ask(value))
            for value in ("text", [], None):
                self.assertEqual(c.call("scheduler", action="rebalance", document=value)["error"]["code"], -32602)
            # A plan can exceed an ordinary request. Nothing else can.
            padded = changed(["plan", "lanes"], [["f" * 70000], ["credits"]])
            padded = {key: padded[key] for key in ("version", "plan")}
            padded["plan"]["together"] = []
            self.assertIn("too large", c.call("scheduler", action="rebalance",
                                              document=padded)["result"]["content"][0]["text"])
            c.send(dict(jsonrpc="2.0", id=99, method="ping", params=dict(extra="x" * 70000)))
            self.assertEqual(c.receive()["error"]["code"], -32600)
            padded["plan"]["lanes"][0][0] = "f" * (1024 * 1024)
            self.assertTrue(c.call("scheduler", action="rebalance", document=padded)["result"]["isError"])
            self.assertEqual(data(c.call("queue"))["requests"], [])
        self.assertFalse(self.state.exists())

    def test_no_authority(self):
        self.schedule()
        with Client(BINARY, [self.first], env=self.env, cwd=self.work) as c:
            c.initialize()
            job = self.keyed(c, "queue_control", action="pause")
            self.assertEqual(job["status"], "review_only")
            self.assertFalse(data(c.call("queue"))["paused"])
            for request in (dict(action="pause"), dict(action="cancel", request_id=0, request_key="a"),
                            dict(action="cancel", request_id=1), dict(action="pause", request_key="a", approve="x"),
                            dict(action="explain", request_id=1, request_key="a"),
                            dict(action="priority", request_id=1, priority="urgent", request_key="a")):
                with self.subTest(request=request):
                    self.assertEqual(c.call("queue_control", **request)["error"]["code"], -32602)


if __name__ == "__main__":
    unittest.main()
