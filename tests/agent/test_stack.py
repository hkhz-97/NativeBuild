"""NB-68 and NB-69. Stack changes and replacement recovery with a simulated runtime."""
import json
import shutil
import time
import unittest

from simulated import Simulated, data, wait
import check_stack_jobs as jobs
import check_stack_recovery as recovery
import check_stack_replace as replacement


def bound(**layouts):
    return [f"{name}={path}" for name, path in layouts.items()]


class Stack(Simulated):
    """A database, a dependent web service and an unselected debug profile."""

    def setUp(self):
        self.parent = replacement.ReplaceChecks()
        self.addCleanup(self.parent.doCleanups)
        self.parent.setUp()
        self.sim, self.network, self.stack = self.parent.sim, self.parent.network, self.parent.stack
        self.old = dict(project=str(self.sim.project), layouts=bound(db=self.stack.layout, web=self.stack.layout))
        self.new = dict(self.old, layouts=bound(db=self.stack.layout, web=self.parent.next_layout))
        self.attach(self.sim.home, [self.sim.project, self.sim.home / "layout", self.parent.next_layout], "stack")

    def ps(self):
        rows = data(self.client.call("container", action="ps", project=str(self.sim.project)))["services"]
        return {row["name"]: row for row in rows}

    def blocked(self, action, **args):
        reply = self.submit(action, **args)
        self.assertEqual((reply["status"], reply["done"]), ("blocked", True))
        self.assertNotIn("handle", reply)
        return {row["code"] for row in reply["blockers"]}

    def test_up_and_down(self):
        job = self.submit("up", workers=1, **self.old)
        plan = job["review"]["plan"]
        self.assertEqual((plan["execution_order"], plan["workers"]), (["db", "web"], 1))
        self.assertEqual(plan["every_service"]["manifest_digest"], self.sim.digest)
        self.assertEqual(plan["services"]["web"]["dependencies"], {"db": "service_started"})
        self.assertNotIn("approval", json.dumps(plan).replace("required_approvals", ""))
        self.assertFalse(self.sim.calls.exists())
        self.assertEqual(self.finish(job)["result"]["report"]["created"], ["db", "web"])
        before = self.network.resources()
        again = self.change("up", workers=1, **self.old)["report"]
        self.assertEqual((again["created"], sorted(again["reused"])), ([], ["db", "web"]))
        self.assertEqual(self.network.resources(), before)

        for action in ("start", "restart"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "belongs to a stack"):
                data(self.client.call("container", action=action, project=self.old["project"], name="web",
                                      request_key=action))
        # A dependent outside the selection keeps its database running.
        only = dict(self.old, services=["db"], layouts=bound(db=self.stack.layout))
        self.assertEqual(self.change("down", "failed", **only)["exit_code"], 1)
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.finish(self.submit("down", **self.old), False)["status"], "refused")
        job = self.submit("down", **self.old)
        self.assertEqual(job["review"]["plan"]["execution_order"], ["web", "db"])
        self.assertIn("keep named volumes and unselected services", job["review"]["effects"])
        self.assertEqual(self.finish(job)["result"]["report"]["removed"], ["web", "db"])
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_dependency_failure_rolls_back(self):
        self.sim.mode.write_text("fail-web")
        result = self.change("up", "failed", **self.old)
        self.assertEqual(result["report"]["errors"], {"web": "start_failed"})
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_changed_selection_is_stale(self):
        job = self.submit("up", **self.old)
        self.stack.services["web"]["networks"] = {"default": {"aliases": ["site"]}}
        self.stack.write()
        self.assertEqual(self.finish(job)["status"], "stale")
        self.assertFalse(self.sim.calls.exists())

    def test_blockers(self):
        self.assertIn("local_layout_required", self.blocked("up", project=self.old["project"]))
        self.assertIn("invalid_or_unused_binding", self.blocked("up", health=["other=80"], **self.old))
        self.assertIn("replacement_state_unavailable", self.blocked("up", replace="web", **self.old))
        self.assertIn("replace_requires_up", self.blocked("down", replace="web", **self.old))
        self.assertIn("unused_volume_format", self.blocked("up", formats=["data=files"], **self.old))
        self.assertTrue(self.blocked("up", files=["missing.yaml"], **self.old))
        self.assertTrue(self.blocked("up", services=["missing"], env_files=["compose.yaml"], profiles=["tools"], **self.old))
        for layouts in (["web"], ["web=layout"], bound(web=self.sim.home), bound(web=self.sim.home / "none")):
            with self.subTest(layouts=layouts):
                self.refused("up", "SERVICE=PATH", project=self.old["project"], layouts=layouts)
        self.refused("up", files=["../compose.yaml"], **self.old)
        for args in (dict(workers=0), dict(workers=9), dict(approve="0" * 64), dict(replace=["web"])):
            with self.subTest(args=args):
                self.invalid("up", **args, **self.old)
        self.assertEqual(self.submit("up", self.review_only(), **self.old)["status"], "review_only")
        self.assertFalse(self.sim.calls.exists())

    def test_options(self):
        """Every selection option reaches the reviewed plan of both operations."""
        self.sim.command("volume", "create", self.sim.project, "records", "--data-format", "sqlite3")
        services = self.stack.services
        services["db"]["volumes"] = ["records:/data"]
        services["web"]["image"] = "example/${NAME}@" + self.sim.digest
        text = json.dumps(dict(services=services, networks=dict(default=dict(internal=True)), volumes=dict(records={})))
        (self.sim.project / "compose.yaml").unlink()
        (self.sim.project / "stack.yaml").write_text(text)
        (self.sim.project / "stack.env").write_text("NAME=site\n")
        args = dict(project=self.old["project"], files=["stack.yaml"], env_files=["stack.env"], profiles=["tools"],
                    services=["web", "debug"], health=["web=8080"], formats=["records=sqlite3"],
                    layouts=bound(**{name: self.stack.layout for name in ("db", "web", "debug")}))
        for action in ("up", "down"):
            with self.subTest(action=action):
                job = self.submit(action, **args)
                plan = job["review"]["plan"]
                self.assertEqual((plan["files"], set(plan["services"])), (["stack.yaml"], {"db", "web", "debug"}))
                self.assertEqual(plan["services"]["web"]["health"]["port"], 8080)
                self.assertIn("records", json.dumps(plan["services"]["db"]))
                self.finish(job, False)
        del args["services"]
        self.assertEqual(self.finish(self.submit("up", **args), False)["status"], "refused")
        # Without its profile, debug is not selected and its layout is unused.
        for missing in ("profiles", "formats", "env_files", "files"):
            with self.subTest(missing=missing):
                self.assertTrue(self.blocked("up", **{key: value for key, value in args.items() if key != missing}))

    def test_replace(self):
        self.change("up", **self.old)
        before = self.ps()
        self.parent.select(True)
        self.assertIn("service_has_dependents", self.blocked("up", replace="db", **self.new))
        job = self.submit("up", replace="web", **self.new)
        review = job["review"]
        self.assertEqual((review["plan"]["replacement"]["service"], review["plan"]["execution_order"]), ("web", ["web"]))
        self.assertIn("lose its temporary data", review["effects"])
        self.assertEqual(self.finish(job)["result"]["report"]["replaced"], ["web"])
        after = self.ps()
        self.assertEqual(after["db"], before["db"])
        self.assertNotEqual(after["web"]["instance_id"], before["web"]["instance_id"])
        # The approved change is complete. It cannot be applied again.
        self.assertIn("unchanged_service", self.blocked("up", replace="web", **self.new))
        self.change("down", **self.new)

    def test_failed_replacement_restores_the_prior_guest(self):
        self.change("up", **self.old)
        before = self.ps()
        self.parent.select(True)
        (self.sim.home / "previous").write_text(before["web"]["instance_id"])
        self.sim.mode.write_text("fail-candidate")
        self.assertEqual(self.change("up", "failed", replace="web", **self.new)["report"]["restored"], ["web"])
        self.assertEqual(self.ps()["web"]["instance_id"], before["web"]["instance_id"])


class Jobs(Simulated):
    def setUp(self):
        self.parent = jobs.StackJobs()
        self.addCleanup(self.parent.doCleanups)
        self.parent.setUp()
        self.sim = self.parent.sim
        layout = self.sim.home / "layout"
        self.args = dict(project=str(self.sim.project), layouts=bound(migrate=layout, web=layout), jobs=["migrate"])
        self.attach(self.sim.home, [self.sim.project, layout], "stack")

    def count(self):
        return len(self.parent.jobs.read_text().splitlines())

    def test_unknown_job_outcome_blocks_a_rerun(self):
        self.sim.mode.write_text("fail-web")
        job = self.submit("up", **self.args)
        self.assertIn("run each job once, a rollback cannot undo its changes to data", job["review"]["effects"])
        result = self.finish(job)
        self.assertEqual(result["status"], "failed")
        self.assertNotIn("private-job", json.dumps(result))
        self.parent.assert_empty()
        self.sim.mode.write_text("normal")
        result = self.change("up", "failed", **self.args)
        self.assertEqual(result["report"]["error"], "job_outcome_requires_review")
        self.assertIn("effect is unknown", result["message"])
        self.assertEqual(self.count(), 1)
        job = self.submit("down", **self.args)
        self.assertIn("clear these job records, so a later start can run the jobs again", job["review"]["effects"])
        self.assertEqual(self.finish(job)["status"], "passed")
        self.change("up", **self.args)
        self.change("up", **self.args)
        self.assertEqual(self.count(), 2)

    def test_cancel(self):
        self.sim.mode.write_text("pause-job")
        job = self.submit("up", **self.args)
        self.host.decide(job)
        deadline = time.monotonic() + 15
        while not self.parent.jobs.exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        data(self.client.call("request", handle=job["handle"], cancel=True))
        job = wait(self.client, job)
        self.assertEqual((job["status"], job["result"]["report"]["status"]), ("cancelled", "cancelled"))
        self.parent.assert_empty()


class Recovery(Simulated):
    def setUp(self):
        self.parent = recovery.RecoveryChecks()
        self.addCleanup(self.parent.doCleanups)
        self.parent.setUp()
        self.sim, self.stack = self.parent.sim, self.parent.stack
        self.stack.apply(self.stack.args("up"))
        self.attach(self.sim.home, [self.sim.project], "compose")
        self.target = dict(project=str(self.sim.project), service="web")

    def interrupt(self, op):
        args = ["up", self.sim.project, "--replace", "web", "--layout", f"db={self.stack.layout}",
                "--layout", f"web={self.parent.candidate}"]
        self.parent.interrupt([*args, "--approve", self.stack.review(args)["approval"]], op)
        # Recovery uses saved identities. The new layout and Compose file can be gone.
        shutil.rmtree(self.parent.candidate)
        (self.sim.project / "compose.yaml").unlink()

    def guests(self):
        return self.stack.network.resources()["guests"]

    def test_restore(self):
        before = self.guests()
        self.refused("recover", "No verified replacement", **self.target)
        self.interrupt("start")
        # Normal changes stay blocked while the outcome is open.
        with self.assertRaisesRegex(ValueError, "recover an interrupted replacement"):
            data(self.client.call("container", action="stop", project=self.target["project"], name="web", request_key="s"))
        self.refused("recover", "No verified replacement", project=self.target["project"], service="db")
        job = self.submit("recover", **self.target)
        plan = job["review"]["plan"]
        self.assertEqual((plan["recovery"], plan["stage"]), ("restore", "testing"))
        self.assertNotIn("approval", plan)
        pending = self.guests()
        self.assertEqual(self.finish(job, False)["status"], "refused")
        self.assertEqual(self.guests(), pending)
        self.assertEqual(self.change("recover", **self.target)["report"]["restored"], ["web"])
        self.assertEqual(self.guests().keys(), before.keys())
        self.refused("recover", "No verified replacement", **self.target)

    def test_retire(self):
        before = self.guests()
        self.interrupt("image delete")
        job = self.submit("recover", **self.target)
        self.assertEqual((job["review"]["plan"]["recovery"], job["review"]["effects"]),
                         ("retire", ["remove the prior guest", "keep the replacement"]))
        self.assertEqual(self.finish(job)["result"]["report"]["replaced"], ["web"])
        self.assertEqual(len(self.guests()), 2)
        self.assertNotEqual(self.guests().keys(), before.keys())

    def test_reviewed_identity_changes(self):
        self.interrupt("start")
        job = self.submit("recover", **self.target)
        saved, = (self.sim.state / "services").glob("*.json")
        record = json.loads(saved.read_bytes())
        self.assertTrue(record["replacement"].pop("recreate_prior"))
        saved.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
        pending = self.guests()
        self.assertEqual(self.finish(job)["status"], "stale")
        self.assertEqual(self.guests(), pending)
        for args in (dict(self.target, service="--approve=x"), dict(project=str(self.sim.home), service="web")):
            with self.subTest(args=args):
                self.refused("recover", **args)


if __name__ == "__main__":
    unittest.main()
