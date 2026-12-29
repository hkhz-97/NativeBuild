"""Verify stack startup overlap with the release CLI and a private Apple simulator."""
from contextlib import contextmanager
import json
import signal
import subprocess
import time
import unittest

import check_stack_offline as stack
from image_reference import CLI


class ParallelChecks(unittest.TestCase):
    def setUp(self):
        self.stack = stack.StackChecks()
        self.addCleanup(self.stack.doCleanups)
        self.stack.setUp()
        self.sim = self.stack.sim
        self.network = self.stack.network
        del self.stack.services["web"]["depends_on"]
        del self.stack.services["debug"]
        self.stack.write()

    def queue(self):
        return json.loads(self.stack.invoke(["queue", "--json"]))

    def assert_drained(self):
        report = self.queue()
        self.assertEqual(report["requests"], [])
        self.assertEqual(report.get("services", []), [])
        self.assertEqual(self.network.resources(), self.network.empty)

    def wait_for(self, proc, condition):
        deadline = time.monotonic() + 30
        while not condition():
            if proc.poll() is not None:
                self.fail(f"Controller exited before barrier: {proc.communicate()}")
            self.assertLess(time.monotonic(), deadline, "Start barrier did not complete")
            time.sleep(.02)

    @contextmanager
    def controller(self, args, slots, *holds):
        (self.sim.home / "barriers").touch()
        for name in holds:
            (self.sim.home / ("hold-" + name)).touch()
        review = self.stack.review(args)
        self.assertEqual(review["runtime_slots"], slots)
        command = [CLI, *args, "--approve", review["approval"]]
        with subprocess.Popen(command, env=self.sim.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                yield proc
            finally:
                for name in holds:
                    (self.sim.home / ("release-" + name)).touch()
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()

    def launch(self, args, slots, fail=False, interrupt=False, disable=False):
        with self.controller(args, slots, "db", "web") as proc:
            # The first start cannot return before we see the second at the
            # same barrier. A parallel image check alone cannot pass this.
            self.wait_for(proc, lambda: (self.sim.home / "entered-db").exists())
            web = self.sim.home / "entered-web"
            if slots == 2:
                self.wait_for(proc, web.exists)
            else:
                self.assertFalse(web.exists())
            queue = self.queue()
            requests = queue["requests"]
            self.assertEqual(len(requests), slots, queue)
            self.assertTrue(all(r["heavy"] and r["task"] == "image"
                                and r["status"] in ("admitted", "running") for r in requests))
            self.assertEqual(len({r["request_id"] for r in requests}), slots)
            self.assertEqual(len({r["project"] for r in requests}), 1)
            guests = queue["services"]
            self.assertEqual(len({s["service"] for s in guests}), slots + int(fail))
            self.assertTrue(all(s["phase"] == "retained" for s in guests))
            if interrupt:
                proc.send_signal(signal.SIGINT)
            if disable:
                (self.sim.state / "config.json").write_text(json.dumps({"scheduler": {"enabled": False}}))
            if fail:
                # Keep db blocked while web fails. A third independent
                # service is ready but must never start after this failure.
                (self.sim.home / "release-web").touch()
                self.wait_for(proc, lambda: len(self.queue()["requests"]) == 1)
            (self.sim.home / "release-db").touch()
            (self.sim.home / "release-web").touch()
            stdout, stderr = proc.communicate(timeout=40)
        self.assertEqual(proc.returncode, 130 if interrupt else int(fail or disable), stderr + stdout)
        result = json.loads(stdout)
        self.assertEqual(result["status"], "cancelled" if interrupt else "failed" if fail or disable else "ok")
        return result

    def test_sibling_starts_overlap_before_their_consumer_runs(self):
        needs = {name: {"condition": "service_healthy"} for name in ("db", "web")}
        self.stack.services["api"] = dict(self.stack.services["web"], depends_on=needs)
        self.stack.write()
        up = self.stack.args("up", "--workers", "2", "--health-port", "db=8080",
                             "--health-port", "web=8080", names=self.stack.services)
        result = self.launch(up, 2)
        self.assertCountEqual(result["created"], self.stack.services)
        events = self.stack.changes.read_text().splitlines()
        for name in ("db", "web"):
            self.assertLess(events.index("exec " + name), events.index("start api"))
        self.assertEqual(self.sim.events().count("network create"), 1)
        self.assertEqual(len(self.network.resources()["guests"]), 3)
        self.assertCountEqual(self.stack.apply(up)["reused"], self.stack.services)
        self.assertEqual(self.sim.events().count("start"), 3)
        self.stack.apply(["down", *up[1:]])
        self.assert_drained()

    def test_serial_worker_and_machine_limits(self):
        parallel = self.stack.args("up", "--workers", "2")
        serial = self.stack.args("up", "--workers", "1")
        self.assertEqual(self.stack.review(serial)["runtime_slots"], 1)
        approval = self.stack.review(parallel)["approval"]
        self.stack.invoke([*serial, "--approve", approval], code=1)
        config = self.sim.state / "config.json"
        policy = json.loads(config.read_text())
        policy["scheduler"]["max_heavy"] = 1
        config.write_text(json.dumps(policy))
        self.stack.invoke([*parallel, "--approve", approval], code=1)
        self.assertFalse(self.sim.calls.exists())
        self.launch(parallel, 1)
        self.assertEqual(self.stack.changes.read_text().splitlines(), ["start db", "start web"])
        self.stack.apply(["down", *parallel[1:]])
        self.assert_drained()

    def test_interrupt_during_guest_inventory_blocks_creation(self):
        with self.controller(self.stack.args("up"), 2, "inventory") as proc:
            self.wait_for(proc, lambda: (self.sim.home / "entered-inventory").exists())
            proc.send_signal(signal.SIGINT)
            (self.sim.home / "release-inventory").touch()
            stdout, stderr = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 130, stderr + stdout)
        self.assertEqual(json.loads(stdout)["status"], "cancelled")
        self.assertNotIn("create", self.sim.events())
        self.assertNotIn("start", self.sim.events())
        self.assert_drained()

    def overlapping_imports(self, interrupt):
        with self.controller(self.stack.args("up"), 2, "load") as proc:
            self.wait_for(proc, lambda: len(list(self.sim.home.glob("loading-*"))) == 2)
            self.assertNotIn("create", self.sim.events())
            if interrupt:
                proc.send_signal(signal.SIGINT)
            (self.sim.home / "release-load").touch()
            stdout, stderr = proc.communicate(timeout=40)
        self.assertEqual(proc.returncode, 130 if interrupt else 0, stderr + stdout)
        self.assertEqual(self.sim.events().count("network create"), 1)
        return json.loads(stdout)

    def test_sibling_images_load_together_on_one_network(self):
        result = self.overlapping_imports(False)
        self.assertCountEqual(result["created"], ("db", "web"))
        self.assertEqual(len(self.network.resources()["guests"]), 2)
        self.stack.apply(self.stack.args("down"))
        self.assert_drained()

    def test_interrupt_during_both_image_loads_removes_them(self):
        result = self.overlapping_imports(True)
        self.assertEqual(result["status"], "cancelled")
        self.assertNotIn("rollback_errors", result)
        self.assertNotIn("create", self.sim.events())
        self.assert_drained()

    def test_interrupt_waits_for_both_started_guests_before_rollback(self):
        result = self.launch(self.stack.args("up"), 2, interrupt=True)
        self.assertCountEqual(result["removed"], ("web", "db"))
        self.assertNotIn("rollback_errors", result)
        self.assert_drained()

    def test_scheduler_disabled_between_waves_blocks_the_consumer(self):
        self.stack.services["api"] = dict(self.stack.services["web"], depends_on=["db", "web"])
        self.stack.write()
        result = self.launch(self.stack.args("up", names=self.stack.services), 2, disable=True)
        self.assertIn("api", result["errors"])
        self.assertFalse((self.sim.home / "entered-api").exists())
        self.assertCountEqual(result["removed"], ("web", "db"))
        self.assert_drained()

    def test_failed_start_cancels_a_sibling_queued_for_an_occupied_port(self):
        project = self.sim.home / "separate"
        project.mkdir()
        config = self.sim.state / "config.json"
        policy = json.loads(config.read_text())
        policy["scheduler"]["queue"]["default_timeout_seconds"] = 90
        config.write_text(json.dumps(policy))
        peer = self.network.plan("peer", "--publish", f"{self.network.port}:8080", project=project)
        self.sim.command(*peer.start)
        before = self.network.resources()
        claims = self.queue()["services"]
        self.stack.services["db"]["ports"] = [f"127.0.0.1:{self.network.port}:8080"]
        self.stack.write()
        self.sim.mode.write_text("fail-web")
        with self.controller(self.stack.args("up"), 2, "web") as proc:
            self.wait_for(proc, lambda: (self.sim.home / "entered-web").exists())
            self.wait_for(proc, lambda: any(r["status"] == "queued" for r in self.queue()["requests"]))
            (self.sim.home / "release-web").touch()
            stdout, stderr = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 1, stderr + stdout)
        self.assertEqual(json.loads(stdout)["removed"], ["web"])
        self.assertFalse((self.sim.home / "entered-db").exists())
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.queue()["requests"], [])
        self.assertEqual(self.queue()["services"], claims)
        self.network.remove(peer)
        self.assert_drained()

    def test_failed_sibling_stops_dispatch_and_rolls_back_only_new_guests(self):
        peer = self.network.plan("peer")
        self.sim.command(*peer.start)
        before = self.network.resources()
        claims = self.queue()["services"]
        self.stack.services["zulu"] = self.stack.services["web"].copy()
        self.stack.write()
        up = self.stack.args("up", "--workers", "2", names=self.stack.services)
        self.sim.mode.write_text("fail-web")
        result = self.launch(up, 2, fail=True)
        self.assertIn("web", result["errors"])
        self.assertNotIn("rollback_errors", result)
        self.assertEqual(result["removed"], ["web", "db"])
        self.assertFalse((self.sim.home / "entered-zulu").exists())
        self.assertEqual(self.network.resources(), before)
        queue = self.queue()
        self.assertEqual(queue["requests"], [])
        self.assertEqual(queue["services"], claims)
        self.network.remove(peer)
        self.assert_drained()


if __name__ == "__main__":
    unittest.main()
