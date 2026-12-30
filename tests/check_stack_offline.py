"""Reconcile local Compose stacks across CLI processes with a disposable runtime."""
import inspect
import json
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time
import unittest

import check_network_offline as network
import check_volume_offline as storage
from check_compose_offline import PRIVATE, snapshot
from image_reference import CLI


def track_service():
    """Run in the simulator, recording the service name before each guest change."""
    import json
    import os
    from pathlib import Path
    import sys

    home = Path(os.environ["HOME"])
    op = sys.argv[1]
    if op not in ("start", "stop", "delete", "exec"):
        return
    guest_id = sys.argv[6] if op == "exec" else sys.argv[-1]
    guest = json.loads((home / "inventory.json").read_text())["guests"][guest_id]
    link, = guest["configuration"]["networks"]
    service = link["options"]["aliases"][0].split(".", 1)[0]
    with (home / "changes").open("a") as log:
        print(op, service, file=log)
    if op == "start" and (home / "mode").read_text() == "fail-" + service:
        sys.exit(1)
    if op == "stop" and (home / "mode").read_text() == "pause-stop-" + service:
        import time
        (home / "stopping").touch()
        time.sleep(.4)


def synchronized_command():
    """Run inside the fake CLI. Never hold the inventory lock at the barrier."""
    import fcntl
    import json
    import os
    from pathlib import Path
    import sys
    import time

    home = Path(os.environ["HOME"])

    def arrive(name):
        (home / ("entered-" + name)).touch()
        if (home / ("hold-" + name)).exists():
            deadline = time.monotonic() + 40
            while not (home / ("release-" + name)).exists():
                assert time.monotonic() < deadline
                time.sleep(.01)

    with (home / "inventory.lock").open("a") as lock:
        if sys.argv[1] == "start" and (home / "barriers").exists():
            fcntl.flock(lock, fcntl.LOCK_SH)
            guest = json.loads((home / "inventory.json").read_text())["guests"][sys.argv[-1]]
            link, = guest["configuration"]["networks"]
            name = link["options"]["aliases"][0].split(".", 1)[0]
            fcntl.flock(lock, fcntl.LOCK_UN)
            arrive(name)
        if sys.argv[1] == "ls" and (home / "hold-inventory").exists():
            arrive("inventory")
        if sys.argv[1:3] == ["image", "load"] and (home / "hold-load").exists():
            (home / f"loading-{os.getpid()}").touch()
            arrive("load")
        # Read the latest state after the barrier and serialize the simulator's
        # JSON updates. The real controller and its scheduler are never mocked.
        fcntl.flock(lock, fcntl.LOCK_EX)
        track_service()
        fake_container()


class StackChecks(unittest.TestCase):
    def setUp(self):
        self.network = network.NetworkChecks()
        self.addCleanup(self.network.doCleanups)
        self.network.setUp()
        self.sim = self.network.sim
        self.sim.cli.write_text(f"#!{sys.executable} -IS\n" + inspect.getsource(track_service)
                                + inspect.getsource(network.fake_container)
                                + inspect.getsource(synchronized_command)
                                + "\nsynchronized_command()\n")
        self.changes = self.sim.home / "changes"
        self.layout, digest = self.sim.image.rsplit("@", 1)
        self.services = {name: {"image": f"example/{name}@{digest}", "pull_policy": "never"}
                         for name in ("db", "web", "debug")}
        self.services["web"]["depends_on"] = ["db"]
        self.services["debug"].update(profiles=["tools"], depends_on=["db"])
        self.write()

    def write(self, internal=True):
        (self.sim.project / "compose.yaml").write_text(json.dumps({
            "services": self.services, "networks": {"default": {"internal": internal}},
        }))

    def args(self, action, *options, names=("db", "web")):
        result = [action, self.sim.project, *options]
        for name in names:
            result.extend(["--layout", f"{name}={self.layout}"])
        return result

    def invoke(self, args, code=0):
        proc = subprocess.run([CLI, *args], env=self.sim.env, capture_output=True,
                              text=True, timeout=40)
        self.assertNotIn(PRIVATE, proc.stdout + proc.stderr)
        self.assertEqual(proc.returncode, code, proc.stderr + proc.stdout)
        return proc.stdout

    def review(self, args, blocked=False):
        before = snapshot(self.sim.home)
        plan = json.loads(self.invoke(args, code=int(blocked)))
        self.assertEqual(snapshot(self.sim.home), before)
        self.assertIs(plan["executable"], not blocked)
        if blocked:
            self.assertIsNone(plan["approval"])
            self.assertTrue(plan["blockers"])
        else:
            self.assertRegex(plan["approval"], r"^[0-9a-f]{64}$")
        return plan

    def apply(self, args, code=0):
        approval = self.review(args)["approval"]
        result = json.loads(self.invoke([*args, "--approve", approval], code=code))
        self.assertEqual(result["status"], "failed" if code else "ok")
        return result

    def test_review_checks_effective_graph_before_runtime_access(self):
        args = self.args("up")
        plan = self.review(args)
        self.assertEqual(plan["order"], ["db", "web"])
        self.assertEqual(self.review(args), plan)
        approval = ["--approve", plan["approval"]]
        self.invoke([*self.args("down"), *approval], code=1)
        self.invoke([*args, "--approve", "0" * 64], code=1)
        del self.services["web"]["depends_on"]
        self.write()
        self.assertNotEqual(plan["approval"], self.review(args)["approval"])
        self.invoke([*args, *approval], code=1)
        self.assertFalse(self.sim.calls.exists())
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_documented_example_requires_two_verified_layouts(self):
        source = Path(__file__).resolve().parents[1] / "fixtures" / "compose" / "local.yaml"
        (self.sim.project / "local.yaml").write_bytes(source.read_bytes())
        args = self.args("up", "-f", "local.yaml", "--health-port", "api=8080", names=("api", "web"))
        self.review(args, blocked=True)
        self.sim.env.update(NB_API_DIGEST=self.sim.digest, NB_WEB_DIGEST=self.sim.digest)
        plan = self.review(args)
        self.assertEqual(plan["execution_order"], ["api", "web"])
        self.assertEqual(self.review(["down", *args[1:]])["execution_order"], ["web", "api"])
        self.assertNotIn(str(self.sim.home), json.dumps(plan))
        self.assertFalse(self.sim.calls.exists())

    def test_registry_access_unverified_inputs_and_unsupported_settings_block_planning(self):
        original = self.services["web"]
        for field, value in (
            ("image", "example/web:latest"),
            ("pull_policy", "always"),
            ("healthcheck", {"test": ["CMD", "probe", PRIVATE]}),
            ("environment", {"SECRET": PRIVATE}),
            ("command", ["run", PRIVATE]),
            ("privileged", True),
            ("depends_on", {"db": {"condition": "service_healthy"}}),
        ):
            with self.subTest(field=field):
                self.services["web"] = {**original, field: value}
                self.write()
                self.review(self.args("up"), blocked=True)
        self.services["web"] = original
        self.write(internal=False)
        self.review(self.args("up"), blocked=True)
        self.write()
        self.review(self.args("up", names=("web",)), blocked=True)
        self.assertFalse(self.sim.calls.exists())

    def test_profiles_and_service_selection_limit_the_reviewed_graph(self):
        args = self.args("up", "--service", "debug", names=("db", "debug"))
        self.assertEqual(self.review(args)["order"], ["db", "debug"])
        all_services = self.args("up", "--profile", "tools", names=self.services)
        self.assertEqual(self.review(all_services)["order"], ["db", "debug", "web"])
        self.assertFalse(self.sim.calls.exists())
        self.assertCountEqual(self.apply(args)["created"], ["db", "debug"])
        self.assertEqual(self.changes.read_text().splitlines(), ["start db", "start debug"])
        self.apply(self.args("down", "--service", "db", names=("db",)), code=1)
        self.sim.command("stop", self.sim.project, "db", code=1)
        self.assertEqual(self.changes.read_text().splitlines(), ["start db", "start debug"])
        self.apply(["down", *args[1:]])
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_aggregate_budget_and_disabled_scheduler_block_before_startup(self):
        config = self.sim.state / "config.json"
        up = self.args("up")
        self.assertEqual(self.review(up)["scheduler"]["guest_vms"], 2)
        config.write_text(json.dumps({"scheduler": {"enabled": False}}))
        self.services["web"]["ports"] = ["127.0.0.1:18080:8080"]
        self.write()
        self.assertEqual(self.review(up, blocked=True)["blockers"][0]["code"], "scheduler_required")
        config.write_text(json.dumps({"scheduler": {"enabled": True, "strategy": "adaptive",
                                                   "memory": {"max_usage_percent": 100}}}))
        status = json.loads(self.invoke(["scheduler", "status", self.sim.project, "--json"]))
        limit = status["budgets"]["memory_mib"]["limit"]
        config.write_text(json.dumps({"scheduler": {"enabled": True, "strategy": "adaptive",
                                                   "memory": {"reserve_mib": max(0, limit-4096)}}}))
        self.assertIn(self.review(up, blocked=True)["blockers"][0]["code"], ("memory_budget", "cpu_budget"))
        self.assertFalse(self.sim.calls.exists())

    def test_rejects_mismatched_local_digest_before_startup(self):
        self.services["web"]["image"] = "example/web@sha256:" + "0"*64
        self.write()
        error, = self.review(self.args("up"), blocked=True)["blockers"]
        self.assertEqual((error["service"],error["code"]),("web","invalid_local_image"))
        self.assertFalse(self.sim.calls.exists())

    def test_damaged_layout_blocks_only_new_imports(self):
        up, down = self.args("up"), self.args("down")
        self.apply(up)
        before = self.network.resources()
        for blob in (Path(self.layout) / "blobs/sha256").iterdir():
            blob.write_bytes(b"damaged")
        self.assertCountEqual(self.apply(up)["reused"], ["db", "web"])
        self.assertEqual(self.network.resources(), before)
        self.assertCountEqual(self.apply(down)["removed"], ["db", "web"])
        self.assertEqual(self.network.resources(), self.network.empty)
        loads = self.sim.events().count("image load")
        blockers = self.review(up, blocked=True)["blockers"]
        self.assertEqual({b["code"] for b in blockers}, {"invalid_local_image"})
        self.assertEqual(self.sim.events().count("image load"), loads)

    def mount_records(self, service):
        insert = "        guests[guest] = dict(id=guest"
        script = self.sim.cli.read_text()
        self.assertEqual(script.count(insert), 1)
        mounts = textwrap.indent(storage.MOUNTS.split("    instance.write_text")[0], "        ")
        self.sim.cli.write_text(script.replace(insert, mounts + insert))
        created = json.loads(self.sim.command("volume", "create", self.sim.project,
                                               "records", "--data-format", "files"))
        data = self.sim.state / "volumes" / created["project"] / "records" / "data"
        marker = data / "retained"
        marker.write_text(PRIVATE)
        (self.sim.project / "assets").mkdir()
        self.services[service]["volumes"] = ["records:/data", "./assets:/source:ro"]
        self.write()
        with_volume = {"volumes": {"records": {}}}
        (self.sim.project / "compose.override.yaml").write_text(json.dumps(with_volume))
        return marker

    def test_replacement_blocks_a_leaf_with_writable_storage(self):
        marker = self.mount_records("web")
        up = self.args("up", "--volume-format", "records=files")
        self.apply(up)
        calls = self.sim.events()
        change = [*up, "--replace", "web", "--health-port", "web=8080"]
        blocked = self.review(change, blocked=True)
        self.assertEqual(blocked["blockers"][0]["code"], "writable_volume_replacement_blocked")
        self.assertEqual(self.sim.events(), calls)
        self.apply(["down", *up[1:]])
        self.assertEqual(marker.read_text(), PRIVATE)

    def test_persistent_data_survives_rollback_and_teardown(self):
        marker = self.mount_records("db")
        up = self.args("up", "--volume-format", "records=files")
        self.review(self.args("up"), blocked=True)
        self.sim.mode.write_text("fail-web")
        result = self.apply(up, code=1)
        self.assertEqual(result["removed"], ["web", "db"])
        self.assertEqual(marker.read_text(), PRIVATE)
        self.sim.mode.write_text("normal")
        self.apply(up)
        self.apply(["down", *up[1:]])
        self.assertEqual(marker.read_text(), PRIVATE)
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_shared_dependency_blocks_partial_profile_teardown_before_mutation(self):
        up = self.args("up", "--profile", "tools", names=self.services)
        self.apply(up)
        before = self.network.resources()
        self.assertEqual(self.apply(self.args("down"), code=1)["error"], "unselected_dependent")
        self.assertEqual(self.network.resources(), before)
        self.apply(["down", *up[1:]])
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_interrupted_teardown_finishes_current_guest_and_resumes(self):
        self.apply(self.args("up"))
        down = self.args("down")
        args = [CLI, *down, "--approve", self.review(down)["approval"]]
        self.sim.mode.write_text("pause-stop-web")
        with subprocess.Popen(args, env=self.sim.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 10
                while not (self.sim.home / "stopping").exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                proc.send_signal(signal.SIGINT)
                stdout, stderr = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertEqual(proc.returncode, 130, stderr)
        self.assertEqual(json.loads(stdout)["removed"], ["web"])
        self.assertEqual(self.apply(down)["removed"], ["db"])
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_healthy_dependency_repeat_up_and_reverse_down(self):
        self.services["web"]["depends_on"] = {"db": {"condition": "service_healthy"}}
        self.write()
        up = self.args("up", "--health-port", "db=8080", "--workers", "2")
        self.assertCountEqual(self.apply(up)["created"], ["db", "web"])
        events = self.changes.read_text().splitlines()
        self.assertLess(events.index("start db"), events.index("exec db"))
        self.assertLess(events.index("exec db"), events.index("start web"))
        before = self.network.resources()
        self.assertEqual(len(before["guests"]), 2)
        again = self.apply(up)
        self.assertEqual(again["created"], [])
        self.assertCountEqual(again["reused"], ["db", "web"])
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.sim.events().count("create"), 2)
        self.assertEqual(self.sim.events().count("start"), 2)
        down = ["down", *up[1:]]
        self.assertCountEqual(self.apply(down)["removed"], ["db", "web"])
        self.assertEqual(self.changes.read_text().splitlines()[-4:],
                         ["stop web", "delete web", "stop db", "delete db"])
        self.assertEqual(self.network.resources(), self.network.empty)
        self.assertEqual(self.apply(down)["removed"], [])
        self.assertEqual(self.sim.events().count("delete"), 2)

    def test_failed_second_start_removes_partial_guest_and_dependencies(self):
        self.sim.mode.write_text("fail-web")
        self.apply(self.args("up"), code=1)
        self.assertEqual(self.changes.read_text().splitlines(),
                         ["start db", "start web", "delete web", "stop db", "delete db"])
        self.assertEqual(self.network.resources(), self.network.empty)
        self.assertEqual(json.loads(self.network.command("ps", self.sim.project)), [])

    def test_failed_second_start_preserves_a_reused_dependency(self):
        db = self.args("up", "--service", "db", names=("db",))
        self.apply(db)
        before = self.network.resources()
        self.sim.mode.write_text("fail-web")
        self.apply(self.args("up"), code=1)
        self.assertEqual(self.changes.read_text().splitlines(), ["start db", "start web", "delete web"])
        self.assertEqual(self.network.resources(), before)
        self.apply(["down", *db[1:]])
        self.assertEqual(self.network.resources(), self.network.empty)

    def test_identical_standalone_service_is_never_adopted(self):
        db = self.network.plan("db")
        self.network.command(*db.start)
        before = self.network.resources()
        up = self.args("up", "--service", "db", names=("db",))
        self.invoke([*up, "--approve", self.review(up)["approval"]], code=1)
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.changes.read_text().splitlines(), ["start db"])
        self.network.remove(db)
        self.assertEqual(self.network.resources(), self.network.empty)


if __name__ == "__main__":
    unittest.main()
