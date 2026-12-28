"""Recover an interrupted Compose replacement against the isolated Apple simulator."""
import fcntl
import inspect
import json
import shutil
import signal
import subprocess
import time
import unittest

import check_stack_offline as stack
from image_reference import CLI


def pause_after_change():
    """The simulator has saved the mutation but has not acknowledged it yet."""
    import os
    from pathlib import Path
    import sys
    import time

    home = Path(os.environ["HOME"])
    op = " ".join(sys.argv[1:3]) if sys.argv[1] == "image" else sys.argv[1]
    if (home / "mode").read_text() == "pause-after-" + op:
        (home / "paused").touch()
        deadline = time.monotonic() + 10
        while not (home / "resume").exists() and time.monotonic() < deadline:
            time.sleep(.01)


class RecoveryChecks(unittest.TestCase):
    def setUp(self):
        self.stack = stack.StackChecks()
        self.addCleanup(self.stack.doCleanups)
        self.stack.setUp()
        self.sim = self.stack.sim
        # The runtime executable is part of the approval, even for the first up.
        with self.sim.cli.open("a") as script:
            script.write(inspect.getsource(pause_after_change) + "\npause_after_change()\n")
        self.candidate = self.sim.home / "candidate"
        shutil.copytree(self.stack.layout, self.candidate)

    def interrupt(self, args, op):
        for marker in ("paused", "resume"):
            (self.sim.home / marker).unlink(missing_ok=True)
        self.sim.mode.write_text("pause-after-" + op)
        with subprocess.Popen([CLI, *args], env=self.sim.env, stdout=subprocess.DEVNULL) as job:
            try:
                deadline = time.monotonic() + 20
                while not (self.sim.home / "paused").exists():
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                job.kill()
                self.assertEqual(job.wait(timeout=5), -signal.SIGKILL)
            finally:
                if job.poll() is None:
                    job.kill()
                (self.sim.home / "resume").touch()
        # The surviving simulator holds the checkout lock on stdin until exit.
        lock, = (p for p in (self.sim.state / "services").glob("*.lock") if p.name.count(".") == 1)
        with lock.open("r+") as check:
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
        self.sim.mode.write_text("normal")
        self.assertEqual(self.sim.events()[-1], op)
        if op in ("start", "stop", "delete"):
            self.assertEqual(self.stack.changes.read_text().splitlines()[-1], op + " web")

    def check_recovery(self, op, stage, *, stopped=False, interrupt_restore=False):
        recovery = "retire" if stage == "retiring" else "restore"
        if stopped:
            # Give web an exclusive claim so we can identify db's reservation.
            self.stack.services["web"]["ports"] = [f"127.0.0.1:{self.stack.network.port}:8080"]
            self.stack.write()
        self.stack.apply(self.stack.args("up"))
        before = self.stack.network.resources()
        if stopped:
            claims = json.loads(self.stack.invoke(["queue", "--json"]))["services"]
            db_claim, = (row for row in claims if row["exclusive_count"] == 0)
            self.assertEqual(len(claims), 2)
        db, = (guest for guest, data in before["guests"].items()
               if data["configuration"]["networks"][0]["options"]["aliases"][0].startswith("db."))
        original, = before["guests"].keys() - {db}
        prior = before["guests"][original]["configuration"]
        old_tag = prior["image"]["reference"]
        layouts = ["--layout", f"db={self.stack.layout}", "--layout", f"web={self.candidate}"]
        replace = ["up", self.sim.project, "--replace", "web", *layouts]
        calls = self.sim.events()
        preview = self.stack.review(replace)
        self.assertTrue(preview["replacement"]["removes_stopped_guest_before_create"])
        self.assertEqual(preview["replacement"]["rollback"], "recreate_from_retained_image")
        approval = preview["approval"]
        self.assertEqual(self.sim.events(), calls)
        self.interrupt([*replace, "--approve", approval], op)
        pending = self.stack.network.resources()
        self.assertEqual(pending["networks"], before["networks"])
        self.assertEqual(pending["guests"][db], before["guests"][db])
        self.assertEqual(len(pending["images"]), 3 if recovery == "restore" else 2)
        self.assertEqual(old_tag in pending["images"], recovery == "restore")
        web = original
        if stage == "preparing":
            self.assertEqual(pending["guests"].keys(), before["guests"].keys())
            self.assertEqual(pending["guests"][original]["status"]["state"], "stopped")
        elif stage == "releasing":
            # The original has released its DNS names. Neither web guest exists.
            self.assertEqual(pending["guests"].keys(), {db})
        else:
            candidate, = pending["guests"].keys() - {db}
            self.assertNotEqual(candidate, original)
            self.assertEqual(pending["guests"][candidate]["status"]["state"], "running")
            if recovery == "retire":
                web = candidate
        if stopped:
            # Simulate the committed guest exiting while the controller is absent.
            pending["guests"][web]["status"] = {"state": "stopped"}
            self.stack.network.inventory.write_text(json.dumps(pending))

        self.sim.command("stop", self.sim.project, "web", code=1)
        self.assertEqual(self.stack.network.resources(), pending)
        # Recovery must work from the saved transaction with no replacement layout.
        hidden = self.candidate.rename(self.sim.home / "hidden")
        recover = ["compose", "recover", self.sim.project, "web"]
        calls = self.sim.events()
        wrong = json.loads(self.stack.invoke(["compose", "recover", self.sim.project, "db"], code=1))
        self.assertIsNone(wrong["approval"])
        plan = self.stack.review(recover)
        self.assertEqual(plan["stage"], stage)
        self.assertEqual(plan["recovery"], recovery)
        self.assertEqual(plan["may_recreate_prior"], stage in ("releasing", "testing"))
        if stage in ("releasing", "testing"):
            # A journal from before guest release was supported must never
            # grant permission to recreate a missing guest.
            registry, = (self.sim.state / "services").glob("*.json")
            saved = registry.read_bytes()
            legacy = json.loads(saved)
            # The registry accepts only the writer's exact JSON encoding.
            compact = dict(ensure_ascii=False, separators=(",", ":"))
            self.assertEqual(json.dumps(legacy, **compact).encode(), saved)
            self.assertTrue(legacy["replacement"].pop("recreate_prior"))
            registry.write_text(json.dumps(legacy, **compact))
            if stage == "releasing":
                blocked = json.loads(self.stack.invoke(recover, code=1))
                self.assertIsNone(blocked["approval"])
            else:
                limited = self.stack.review(recover)
                self.assertFalse(limited["may_recreate_prior"])
                self.assertNotEqual(limited["approval"], plan["approval"])
            registry.write_bytes(saved)
        self.assertNotEqual(plan["approval"], approval)
        self.stack.invoke([*recover, "--approve", approval], code=1)
        self.assertEqual(self.sim.events(), calls)
        self.assertEqual(self.stack.network.resources(), pending)
        command = [*recover, "--approve", plan["approval"]]
        if stage == "retiring" and not stopped:
            # A matching guest name with different ownership cannot be trusted.
            foreign = self.stack.network.resources()
            foreign["guests"][web]["configuration"]["labels"] = {}
            self.stack.network.inventory.write_text(json.dumps(foreign))
            blocked = json.loads(self.stack.invoke(command, code=1))
            self.assertEqual(blocked["error"], "replacement_recovery_required")
            self.assertEqual(self.stack.network.resources(), foreign)
            self.stack.network.inventory.write_text(json.dumps(pending))
            self.assertEqual(self.stack.review(recover)["approval"], plan["approval"])
        if interrupt_restore:
            # Lose two more controllers before their mutation acknowledgements.
            for change in ("delete", "create"):
                self.interrupt(command, change)
                partial = self.stack.network.resources()
                self.assertEqual(partial["guests"][db], before["guests"][db])
                self.assertEqual(partial["images"][old_tag], before["images"][old_tag])
                if change == "delete":
                    self.assertEqual(partial["guests"].keys(), {db})
                else:
                    self.assertEqual(partial["guests"].keys(), {db, original})
                    self.assertEqual(partial["guests"][original]["configuration"], prior)
                    self.assertEqual(partial["guests"][original]["status"]["state"], "stopped")
                plan = self.stack.review(recover)
                self.assertEqual(plan["recovery"], "restore")
                self.assertTrue(plan["may_recreate_prior"])
                command = [*recover, "--approve", plan["approval"]]
        result = json.loads(self.stack.invoke(command, code=int(stopped)))
        if stopped:
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["error"], "replacement_service_not_healthy")
            self.assertEqual(result["active"], "candidate")
            self.assertEqual(result["state"], "stopped")
        else:
            self.assertEqual(result["status"], "ok")
            self.assertEqual(result["restored" if recovery == "restore" else "replaced"], ["web"])

        # Read durable state before any service command can reconcile the guest.
        registry, = (self.sim.state / "services").glob("*.json")
        saved = json.loads(registry.read_text())
        self.assertNotIn("replacement", saved)
        self.assertEqual(saved["services"]["web"]["instance"], web)
        self.assertEqual(saved["services"]["web"]["state"], "stopped" if stopped else "healthy")
        if stopped:
            self.assertEqual(json.loads(self.stack.invoke(["queue", "--json"]))["services"], [db_claim])
        after = self.stack.network.resources()
        self.assertEqual(after["networks"], before["networks"])
        self.assertEqual(after["guests"].keys(), {db, web})
        self.assertEqual(after["guests"][db], before["guests"][db])
        self.assertEqual(after["guests"][web]["status"]["state"], "stopped" if stopped else "running")
        if recovery == "restore":
            self.assertEqual(after["guests"][web]["configuration"], prior)
            self.assertEqual(after["images"], before["images"])
        self.assertCountEqual(after["images"], [guest["configuration"]["image"]["reference"]
                                               for guest in after["guests"].values()])
        hidden.rename(self.candidate)
        down = self.stack.args("down") if recovery == "restore" else ["down", self.sim.project, *layouts]
        self.stack.apply(down)
        self.assertEqual(self.stack.network.resources(), self.stack.network.empty)

    def test_controller_death_after_original_stops_restarts_it_before_candidate_creation(self):
        self.check_recovery("stop", "preparing")

    def test_controller_death_after_original_deletion_recreates_it_from_retained_image(self):
        self.check_recovery("delete", "releasing")

    def test_controller_death_after_candidate_starts_restores_original(self):
        self.check_recovery("start", "testing")

    def test_restore_survives_candidate_deletion_and_original_recreation_interruptions(self):
        self.check_recovery("start", "testing", interrupt_restore=True)

    def test_controller_death_after_original_image_deleted_keeps_candidate(self):
        self.check_recovery("image delete", "retiring")

    def test_stopped_candidate_after_commit_releases_claim_without_rollback(self):
        self.check_recovery("image delete", "retiring", stopped=True)


if __name__ == "__main__":
    unittest.main()
