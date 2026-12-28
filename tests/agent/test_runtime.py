"""NB-64. One-shot guests and service lifecycle against a simulated runtime."""
import json
import os
from pathlib import Path
import shutil
import time
import unittest

from simulated import Simulated, data, wait
import check_runtime_offline as oneshot
import check_service_offline as service


class OneShot(Simulated):
    def setUp(self):
        self.sim = oneshot.RuntimeChecks()
        self.addCleanup(self.sim.doCleanups)
        self.sim.setUp()
        self.image = dict(image=self.sim.flags[0], runtime="apple")
        self.attach(self.sim.home, [self.sim.home / "layout"])
        self.case("success")

    def case(self, name):
        (self.sim.home / "case").write_text(name)

    def events(self):
        calls = self.sim.home / "calls"
        return calls.read_text().splitlines() if calls.exists() else []

    def clean(self):
        self.assertFalse((self.sim.home / "image").exists() or (self.sim.home / "instance").exists())

    def test_run(self):
        plan = self.read("plan", platform="linux/arm64", **self.image)["plan"]
        self.assertEqual((plan["temporary_container"], plan["isolation"]["network"]), (True, "none"))
        self.assertNotIn("approval", plan)
        job = self.submit("run", platform="linux/arm64", **self.image)
        self.assertEqual(job["review"]["plan"], plan)
        self.assertIn("start a Linux VM", job["review"]["effects"])
        self.assertEqual(self.events(), [])
        result = self.finish(job)["result"]
        self.assertEqual((result["status"], result["exit_code"], result["untrusted_output"]["text"]),
                         ("passed", 0, "guest output"))
        self.clean()
        self.case("exit")
        self.assertEqual(self.change("run", "failed", **self.image)["exit_code"], 23)
        self.clean()

    def test_cancel_removes_the_guest(self):
        self.case("cancel")
        job = self.submit("run", **self.image)
        self.host.decide(job)
        deadline = time.monotonic() + 10
        while not (self.sim.home / "started").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        data(self.client.call("request", handle=job["handle"], cancel=True))
        job = wait(self.client, job)
        self.assertEqual((job["status"], job["result"]["exit_code"]), ("cancelled", 130))
        self.assertIn("can have taken effect", job["result"]["message"])
        self.clean()

    def test_nothing_runs_without_a_current_approval(self):
        self.assertEqual(self.submit("run", self.review_only(), **self.image)["status"], "review_only")
        self.assertEqual(self.finish(self.submit("run", **self.image), False)["status"], "refused")
        job = self.submit("run", **self.image)
        self.sim.cli.write_text(self.sim.cli.read_text() + "\n# changed\n")
        self.assertEqual(self.finish(job)["status"], "stale")
        self.assertEqual(self.events(), [])

    def test_queue(self):
        state = self.sim.home / "state"
        state.mkdir(mode=0o700)
        policy = dict(enabled=True, strategy="static")
        (state / "config.json").write_text(json.dumps(dict(scheduler=policy)))
        job = self.submit("run", priority="low", queue_timeout=5, **self.image)
        self.assertEqual(job["review"]["arguments"][-2:], ["--priority=low", "--queue-timeout=5"])
        self.assertEqual(self.finish(job)["status"], "passed", job)
        self.case("cancel")
        job = self.submit("run", **self.image)
        self.host.decide(job)
        deadline = time.monotonic() + 10
        while not (self.sim.home / "started").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.assertEqual(self.change("run", "busy", no_wait=True, **self.image)["exit_code"], 75)
        data(self.client.call("request", handle=job["handle"], cancel=True))
        self.assertEqual(wait(self.client, job)["status"], "cancelled")
        self.clean()

    def test_inputs(self):
        layout, digest = self.image["image"].split("@")
        for image in ("layout@" + digest, layout, layout + "@sha256:0", str(self.sim.home) + "@" + digest,
                      layout + "/../layout@" + digest, layout + "@sha256:" + "0" * 64):
            with self.subTest(image=image):
                self.refused("run", image=image, runtime="apple")
        self.refused("run", platform="linux/amd64", **self.image)
        for args in (dict(runtime="docker"), dict(approve="0" * 64), dict(service="web"),
                     dict(no_wait=True, queue_timeout=1)):
            with self.subTest(args=args):
                self.invalid("run", **{**self.image, **args})
        for args in (dict(service="web"), dict(project=str(self.sim.home)), dict(health_port=80), dict(alias=["a"])):
            with self.subTest(args=args), self.assertRaises(KeyError):
                self.read("plan", **self.image, **args)


class Lifecycle(Simulated):
    def setUp(self):
        self.sim = service.ServiceChecks()
        self.addCleanup(self.sim.doCleanups)
        self.sim.setUp()
        self.project = self.sim.project
        self.other = self.sim.home / "other"
        self.other.mkdir()
        self.target = dict(project=str(self.project), name="web")
        self.attach(self.sim.home, [self.project, self.sim.home / "layout", self.other])

    def services(self, project=None):
        return self.read("ps", project=str(project or self.project))["services"]

    def test_lifecycle(self):
        self.assertEqual(self.services(), [])
        job = self.submit("start", image=self.sim.image, health_port=8080, **self.target)
        review = job["review"]
        self.assertEqual((review["plan"]["service"], review["plan"]["health"]["port"], review["plan"]["persistent"]),
                         ("web", 8080, True))
        self.assertNotIn("approval", json.dumps(review["plan"]))
        self.assertFalse(self.sim.calls.exists())
        first = self.finish(job)["result"]["service"]
        self.assertEqual((first["state"], first["generation"]), ("healthy", 1))

        # A second start reconnects to the same guest, from the saved settings.
        again = self.change("start", **self.target)["service"]
        self.assertEqual((again["instance_id"], again["generation"]), (first["instance_id"], 1))
        self.change("start", image=self.sim.image, health_port=8080, **self.target)
        self.assertEqual(self.sim.events().count("create"), 1)
        self.refused("start", "other settings", image=self.sim.image, **self.target)

        # Another configured checkout does not see or control this service.
        self.assertEqual(self.services(self.other), [])
        self.refused("stop", "No such service", project=str(self.other), name="web")
        self.refused("rm", "Stop the service", **self.target)
        self.assertEqual(self.change("restart", **self.target)["service"]["generation"], 2)

        # A disconnect does not stop the service.
        self.client.proc.stdin.close()
        self.assertEqual(self.client.proc.wait(timeout=5), 0)
        client = self.review_only()
        rows = data(client.call("container", action="ps", project=str(self.project)))["services"]
        self.assertEqual([row["state"] for row in rows], ["healthy"])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_disconnect_ends_only_the_owned_test(self):
        """A native test ends with its client. The service and its reservation stay."""
        state = self.sim.home / "state"
        state.mkdir(mode=0o700)
        policy = dict(enabled=True, strategy="static", max_heavy=2)
        (state / "config.json").write_text(json.dumps(dict(scheduler=policy)))
        service = self.change("start", image=self.sim.image, **self.target)["service"]
        claims = data(self.client.call("queue"))["services"]
        self.assertEqual(len(claims), 1)
        app = self.sim.home / "app"
        shutil.copytree(Path(__file__).resolve().parents[2] / "fixtures/sqlite-web", app,
                        ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
        marker = self.sim.home / "child"
        (app / "check.mjs").write_text('import fs from "node:fs";fs.writeFileSync(' + json.dumps(str(marker))
                                       + ",String(process.pid));setInterval(()=>{},1000)")
        self.attach(self.sim.home, [self.project, self.sim.home / "layout", app])
        job = data(self.client.call("test", project=str(app), request_key="native"))
        self.host.decide(job)
        deadline = time.monotonic() + 15
        while not marker.is_file() or not marker.read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        self.client.proc.stdin.close()
        self.client.proc.wait(timeout=20)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)

        self.attach(self.sim.home, [self.project, self.sim.home / "layout"])
        row, = self.services()
        self.assertEqual((row["instance_id"], row["state"]), (service["instance_id"], "healthy"))
        queue = data(self.client.call("queue"))
        self.assertEqual((queue["services"], queue["requests"]), (claims, []))
        self.change("start", **self.target)
        self.assertEqual(self.sim.events().count("create"), 1)

    def test_stop_and_remove(self):
        self.change("start", image=self.sim.image, **self.target)
        stopped = self.change("stop", **self.target)["service"]
        self.assertEqual(stopped["state"], "stopped")
        self.assertGreaterEqual(stopped["shutdown_ms"], 0)
        self.assertEqual([row["state"] for row in self.services()], ["stopped"])
        job = self.submit("rm", **self.target)
        self.assertIn("keep its data volume", job["review"]["effects"])
        self.assertEqual(self.finish(job)["result"]["service"], {"name": "web", "state": "removed"})
        self.assertEqual(self.services(), [])
        for resource in ("image", "instance", "running"):
            self.assertFalse((self.sim.home / resource).exists())

    def test_stale_and_refused(self):
        self.change("start", image=self.sim.image, **self.target)
        job = self.submit("stop", **self.target)
        self.assertEqual(self.finish(job, False)["status"], "refused")
        job = self.submit("stop", **self.target)
        # The CLI outside this connection makes the reviewed generation old.
        self.sim.command("stop", *self.sim.target)
        self.assertEqual(self.finish(job)["status"], "stale")
        self.assertEqual(self.submit("rm", self.review_only(), **self.target)["status"], "review_only")
        self.assertEqual([row["state"] for row in self.services()], ["stopped"])

    def test_foreign_or_changed_guest(self):
        self.change("start", image=self.sim.image, **self.target)
        for mode in ("foreign", "changed", "unavailable"):
            with self.subTest(mode=mode):
                self.sim.mode.write_text(mode)
                self.assertEqual([row["state"] for row in self.services()], ["unknown"])
                self.refused("restart", "Cannot verify", **self.target)
                self.refused("start", "Cannot verify", **self.target)
                result = self.change("stop", "failed", **self.target)
                self.assertIn("No confirmed change", result["message"])
        self.assertTrue((self.sim.home / "running").exists())
        self.sim.mode.write_text("normal")
        self.assertEqual([row["state"] for row in self.services()], ["healthy"])

    def test_failed_start_recovers(self):
        self.sim.mode.write_text("lost-create-response")
        result = self.change("start", "failed", image=self.sim.image, **self.target)
        self.assertIn("Inspect ps", result["message"])
        self.sim.mode.write_text("normal")
        self.refused("start", "Cannot verify", **self.target) if self.services()[0]["state"] == "unknown" else None
        self.assertEqual(self.change("start", image=self.sim.image, **self.target)["service"]["state"], "healthy")
        self.assertEqual(self.sim.events().count("create"), 1)

    def test_queue_and_reservations(self):
        self.sim.state.mkdir(mode=0o700)
        (self.sim.state / "config.json").write_text(json.dumps(dict(scheduler=dict(
            enabled=True, strategy="static", queue=dict(default_timeout_seconds=4)))))
        args = dict(image=self.sim.image, reserve=["port:18080", "named:cache"], no_wait=True)
        job = self.submit("start", **args, **self.target)
        self.assertEqual(len(job["review"]["plan"]["reserved_resource_keys"]), 2)
        self.finish(job)
        blocked = dict(args, project=str(self.other), name="copy")
        self.assertEqual(self.change("start", "busy", **blocked)["exit_code"], 75)
        self.change("restart", queue_timeout=4, priority="low", **self.target)
        self.change("restart", no_wait=True, **self.target)
        self.change("start", priority="low", queue_timeout=4, **self.target)
        self.change("stop", **self.target)
        self.refused("start", reserve=["port:0"], image=self.sim.image, project=str(self.other), name="copy")

    def test_names(self):
        for name in ("--approve", "../web", "-h", "a b", "web@x"):
            with self.subTest(name=name):
                self.refused("start", project=str(self.project), name=name, image=self.sim.image)
        self.refused("start", "Supply its image", **self.target)
        for args in (dict(health_port=0), dict(alias=["a"]), dict(reserve=["database"]), dict(volume="data")):
            with self.subTest(args=args):
                self.invalid("start", **args, **self.target)


if __name__ == "__main__":
    unittest.main()
