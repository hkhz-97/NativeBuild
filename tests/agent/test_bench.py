"""NB-58. Bounded benchmarks on a disposable copy of the SQLite fixture."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import BINARY, ROOT


@unittest.skipUnless(shutil.which("node"), "requires Node")
class Bench(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.work / "state"),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        self.project = shutil.copytree(ROOT / "fixtures/sqlite-web", self.work / "app",
                                       ignore=shutil.ignore_patterns("node_modules", ".nativebuild", "dist"))
        self.key = 0

    def schedule(self):
        state = self.work / "state"
        state.mkdir(mode=0o700)
        config = state / "config.json"
        config.write_text(json.dumps(dict(scheduler=dict(enabled=True, max_concurrent=1, max_heavy=1))))
        config.chmod(0o600)

    def submit(self, client, **args):
        self.key += 1
        args = {"project": str(self.project), "task": "check", "request_key": f"key-{self.key}", **args}
        return data(client.call("bench", **args))

    def run_batch(self, client, host, **args):
        job = self.submit(client, **args)
        host.decide(job)
        return job["review"], wait(client, job)

    def test_batches(self):
        self.schedule()
        with connected(BINARY, [self.project], self.env, self.work) as (c, host):
            review, job = self.run_batch(c, host, runs=20, priority="low", queue_timeout=9)
            self.assertEqual(review["repetitions"], 20)
            self.assertIn("--queue-timeout", review["arguments"])
            result = job["result"]
            self.assertEqual((job["status"], result["repetitions"]), ("passed", 20), job)
            plan = json.loads(subprocess.check_output([BINARY, "inspect", self.project], env=self.env))
            direct = json.loads(subprocess.check_output(
                [BINARY, "bench", self.project, "check", "--runs", "20",
                 "--approve", plan["tasks"]["check"]["approval"]], env=self.env))
            for clock in ("check", "total"):
                times = result["timings"][clock]
                self.assertEqual(times.keys(), direct[clock].keys())
                self.assertLessEqual(times["min_ms"], times["median_ms"])
                self.assertLessEqual(times["median_ms"], times["p95_ms"])
                self.assertLessEqual(times["p95_ms"], times["max_ms"])
            self.assertLess(result["timings"]["check"]["median_ms"], result["timings"]["total"]["median_ms"])
            review, job = self.run_batch(c, host, no_wait=True)
            self.assertEqual(review["repetitions"], 5)
            self.assertIsNone(job["result"]["timings"]["total"]["p95_ms"])

            source = self.project / "app.js"
            good = source.read_text()
            source.write_text(good + "function (")
            _, job = self.run_batch(c, host, runs=20)
            self.assertEqual((job["status"], job["result"]["exit_code"]), ("incomplete", 1))
            self.assertNotIn("timings", job["result"])

            # A failure is final, so the repaired source can run at once.
            source.write_text(good)
            job = self.submit(c, runs=1)
            source.write_text(good + "// Changed during review\n")
            host.decide(job)
            self.assertEqual(wait(c, job)["status"], "stale")
            job = self.submit(c, runs=100)
            host.decide(job)
            data(c.call("request", handle=job["handle"], wait_ms=300))
            data(c.call("request", handle=job["handle"], cancel=True))
            job = wait(c, job)
            self.assertEqual(job["status"], "cancelled")
            self.assertNotIn("timings", job["result"])

    def test_policy_refusal(self):
        with connected(BINARY, [self.project], self.env, self.work) as (c, host):
            _, job = self.run_batch(c, host, priority="low")
            self.assertEqual(job["status"], "incomplete")
            self.assertIn("refused", job["result"]["message"])

    def test_refusals(self):
        with Client(BINARY, [self.project], env=self.env, cwd=self.work) as c:
            c.initialize()
            self.assertEqual(self.submit(c)["status"], "review_only")
            for args in (dict(task="test"), dict(task="build"), dict(task="missing"), dict(runs=0), dict(runs=101),
                         dict(no_wait=True, queue_timeout=1), dict(approve="0" * 64)):
                with self.subTest(args=args), self.assertRaises((ValueError, KeyError)):
                    self.submit(c, **args)
        self.assertFalse((self.work / "state").exists())


if __name__ == "__main__":
    unittest.main()
