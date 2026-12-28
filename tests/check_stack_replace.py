"""Replace a single Compose service with two real OCI layouts and the private Apple simulator."""
import json
import signal
import subprocess
import time
import unittest

import check_stack_offline
from image_reference import CLI, ROOT
from test_measure_images import write_layout


# Fail the first new guest only. Restoring the previous instance must be possible.
FAIL_ONCE = '''
        if mode == "fail-candidate" and name != (home / "previous").read_text():
            (home / "mode").write_text("normal")
            (home / "failed").write_text(name)
            sys.exit(1)
'''

# Only the candidate has an HTTP probe. Its first check succeeds during start,
# then every subsequent check fails before the incumbent can be discarded.
FAIL_RECHECK = '''
        if mode in ("fail-recheck", "interrupt-rollback"):
            passed = home / "passed-probe"
            if passed.exists():
                (home / "failed-probe").write_text(args[5])
                sys.exit(1)
            passed.write_text(args[5])
'''

# Hold only the rollback stop, so the test can signal its own controller.
PAUSE_ROLLBACK = '''
        failed = home / "failed-probe"
        if mode == "interrupt-rollback" and failed.exists() and name == failed.read_text():
            import time
            (home / "stopping-candidate").touch()
            deadline = time.monotonic() + 5
            while not (home / "resume-stop").exists():
                assert time.monotonic() < deadline
                time.sleep(.01)
'''


class ReplaceChecks(unittest.TestCase):
    def setUp(self):
        self.stack = check_stack_offline.StackChecks()
        self.addCleanup(self.stack.doCleanups)
        self.stack.setUp()
        self.sim = self.stack.sim
        self.network = self.stack.network
        source = self.sim.cli.read_text()
        for op, hook in (("start", FAIL_ONCE), ("stop", PAUSE_ROLLBACK), ("exec", FAIL_RECHECK)):
            branch = f'    elif op == "{op}":'
            self.assertEqual(source.count(branch), 1)
            source = source.replace(branch, branch + hook)
        self.sim.cli.write_text(source)
        self.next_layout = self.sim.home / "edited"
        self.next_digest = write_layout(self.next_layout, ROOT / "fixtures/sqlite-web",
                                        extra={"app/version": b"second"})
        self.assertNotEqual(self.next_digest, self.sim.digest)
        self.old = self.stack.args("up")
        self.next = self.stack.args("up", "--layout", f"web={self.next_layout}", names=("db",))
        self.replace = [*self.next, "--replace", "web"]

    def select(self, edited):
        digest = self.next_digest if edited else self.sim.digest
        self.stack.services["web"]["image"] = f"example/web@{digest}"
        self.stack.write()
        (self.sim.home / "expected").write_text(digest)

    def running(self):
        rows = json.loads(self.sim.command("ps", self.sim.project))
        self.assertCountEqual([row["name"] for row in rows], ["db", "web"])
        self.assertTrue(all(row["state"] == "healthy" for row in rows))
        return {row["name"]: row for row in rows}

    def claims(self, count=2):
        report = json.loads(self.stack.invoke(["queue", "--json"]))
        self.assertEqual(report["requests"], [])
        services = report.get("services", [])
        self.assertEqual(len(services), count)
        self.assertTrue(all(row["phase"] == "retained" for row in services))
        return services

    def teardown_stack(self, up):
        self.stack.apply(["down", *up[1:]])
        self.assertEqual(self.network.resources(), self.network.empty)
        self.claims(0)

    def test_only_a_changed_managed_leaf_with_the_same_bindings_is_eligible(self):
        self.select(True)
        self.stack.review(self.replace, blocked=True)
        self.assertFalse(self.sim.calls.exists())
        self.select(False)
        self.stack.apply(self.old)
        calls = self.sim.events()
        self.stack.review([*self.old, "--replace", "web"], blocked=True)
        # Excluding the consumer from selection cannot make its dependency a leaf.
        db = self.stack.args("up", "--replace", "db", "--health-port", "db=8080")
        self.stack.review(db, blocked=True)
        self.stack.review(self.stack.args("up", "--service", "db", "--replace", "db",
                                          "--health-port", "db=8080", names=("db",)), blocked=True)
        self.select(True)
        self.stack.review(["down", *self.replace[1:]], blocked=True)
        self.stack.review([*self.next, "--replace", "debug"], blocked=True)
        self.stack.review([*self.replace, "--health-port", "db=8080"], blocked=True)
        original = self.stack.services["web"]
        for field, value in (("ports", [f"127.0.0.1:{self.network.port}:8080"]),
                             ("networks", {"default": {"aliases": ["other"]}}),
                             ("depends_on", [])):
            with self.subTest(field=field):
                self.stack.services["web"] = {**original, field: value}
                self.stack.write()
                self.stack.review(self.replace, blocked=True)
        self.assertEqual(self.sim.events(), calls)
        self.stack.services["web"] = original
        self.select(False)
        self.teardown_stack(self.old)

    def test_review_binds_the_exact_incumbent_even_when_its_settings_are_reused(self):
        self.stack.apply(self.old)
        self.select(True)
        first = self.stack.review(self.replace)
        self.assertEqual(first["replacement"]["service"], "web")
        self.select(False)
        self.teardown_stack(self.old)
        self.stack.apply(self.old)
        before = self.network.resources()
        self.select(True)
        current = self.stack.review(self.replace)
        self.assertNotEqual(current["approval"], first["approval"])
        calls = self.sim.events()
        self.stack.invoke([*self.replace, "--approve", first["approval"]], code=1)
        self.assertEqual(self.sim.events(), calls)
        self.assertEqual(before, self.network.resources())
        self.select(False)
        self.teardown_stack(self.old)

    def test_replaces_only_the_leaf_and_reuses_the_result_on_normal_up(self):
        self.stack.apply(self.old)
        before = self.running()
        inventory = self.network.resources()
        claims = self.claims()
        self.select(True)
        plan = self.stack.review(self.replace)
        self.assertEqual(plan["replacement"]["service"], "web")
        self.assertEqual(plan, self.stack.review(self.replace))
        calls = self.sim.events()
        self.select(False)
        other = [*self.old, "--replace", "web", "--health-port", "web=8080"]
        self.assertNotEqual(self.stack.review(other)["approval"], plan["approval"])
        self.stack.invoke([*other, "--approve", plan["approval"]], code=1)
        self.assertEqual(self.sim.events(), calls)
        self.select(True)
        result = json.loads(self.stack.invoke([*self.replace, "--approve", plan["approval"]]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["replaced"], ["web"])
        self.assertEqual(self.claims(), claims)
        after = self.running()
        self.assertEqual(after["db"], before["db"])
        self.assertNotEqual(after["web"]["instance_id"], before["web"]["instance_id"])
        self.assertEqual(after["web"]["manifest_digest"], self.next_digest)
        updated = self.network.resources()
        self.assertEqual(updated["networks"], inventory["networks"])
        db = before["db"]["instance_id"]
        self.assertEqual(updated["guests"][db], inventory["guests"][db])
        self.assertEqual(set(updated["guests"]), {db, after["web"]["instance_id"]})
        self.assertEqual(len(updated["images"]), 2)
        old_guest = inventory["guests"][before["web"]["instance_id"]]
        self.assertNotIn(old_guest["configuration"]["image"]["reference"], updated["images"])
        self.assertCountEqual(self.stack.apply(self.next)["reused"], ["db", "web"])
        self.assertEqual(updated, self.network.resources())
        self.teardown_stack(self.next)

    def test_failed_candidate_restores_the_original_guest_and_its_port_claim(self):
        self.stack.services["web"]["ports"] = [f"127.0.0.1:{self.network.port}:8080"]
        self.stack.write()
        self.stack.apply(self.old)
        before = self.running()
        web = before["web"]["instance_id"]
        inventory = self.network.resources()
        claims = self.claims()
        self.assertEqual(sum(row["exclusive_count"] for row in claims), 1)
        self.select(True)
        (self.sim.home / "previous").write_text(web)
        self.sim.mode.write_text("fail-candidate")
        result = self.stack.apply(self.replace, code=1)
        self.assertEqual(result["restored"], ["web"])
        self.assertNotEqual((self.sim.home / "failed").read_text(), web)
        self.assert_restored(before, inventory, claims)

    def test_candidate_fails_the_probe_after_startup(self):
        self.fail_recheck(interrupt=False)

    def test_single_interrupt_during_candidate_stop_still_restores_the_incumbent(self):
        self.fail_recheck(interrupt=True)

    def fail_recheck(self, interrupt):
        self.stack.apply(self.old)
        before = self.running()
        inventory = self.network.resources()
        claims = self.claims()
        self.select(True)
        self.sim.mode.write_text("interrupt-rollback" if interrupt else "fail-recheck")
        args = [*self.replace, "--health-port", "web=8080"]
        if interrupt:
            result = self.interrupt_rollback(args)
            self.assertEqual(result["status"], "cancelled")
        else:
            result = self.stack.apply(args, code=1)
        candidate = (self.sim.home / "passed-probe").read_text()
        self.assertNotEqual(candidate, before["web"]["instance_id"])
        self.assertEqual((self.sim.home / "failed-probe").read_text(), candidate)
        self.assertEqual(result["restored"], ["web"])
        self.assert_restored(before, inventory, claims)

    def interrupt_rollback(self, args):
        command = [CLI, *args, "--approve", self.stack.review(args)["approval"]]
        with subprocess.Popen(command, env=self.sim.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 25
                while not (self.sim.home / "stopping-candidate").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                proc.send_signal(signal.SIGINT)
                (self.sim.home / "resume-stop").touch()
                stdout, stderr = proc.communicate(timeout=20)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertEqual(proc.returncode, 130, stderr + stdout)
        return json.loads(stdout)

    def assert_restored(self, before, inventory, claims):
        web = before["web"]["instance_id"]
        self.assertEqual(self.claims(), claims)
        after = self.running()
        self.assertEqual(after["db"], before["db"])
        self.assertEqual(after["web"]["instance_id"], web)
        self.assertEqual(after["web"]["manifest_digest"], self.sim.digest)
        restored = self.network.resources()
        # The previous guest's start time can change on restoration.
        self.assertEqual(restored["guests"][web]["status"]["state"], "running")
        restored["guests"][web].pop("status")
        inventory["guests"][web].pop("status")
        self.assertEqual(restored, inventory)
        self.select(False)
        self.assertCountEqual(self.stack.apply(self.old)["reused"], ["db", "web"])
        self.teardown_stack(self.old)


if __name__ == "__main__":
    unittest.main()
