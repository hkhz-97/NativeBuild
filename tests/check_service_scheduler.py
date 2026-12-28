"""Check service admission across release CLI processes with only the offline runtime."""
import json
import shutil
import subprocess
import time
import unittest

import check_service_offline as sim
import measure_scheduler


class ServiceSchedulerChecks(unittest.TestCase):
    def fixture(self, shared_state=None):
        service = sim.ServiceChecks()
        self.addCleanup(service.doCleanups)
        service.setUp()
        if shared_state is not None:
            # Share the machine scheduler. Each fake runtime has its own inventory.
            service.state = shared_state
            service.env["NATIVEBUILD_HOME"] = str(shared_state)
        return service

    def setUp(self):
        self.service = self.fixture()
        self.service.state.mkdir(mode=0o700)
        self.configure()

    def configure(self, strategy="static", **settings):
        policy = dict(enabled=True, strategy=strategy, max_concurrent=1, max_heavy=1,
                      queue=dict(policy="fair", default_timeout_seconds=5), **settings)
        (self.service.state / "config.json").write_text(json.dumps(dict(scheduler=policy)))

    def report(self, *args):
        result = subprocess.run([sim.CLI, *args, "--json"], env=self.service.env, text=True,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def scheduler(self):
        return self.report("scheduler", "status", self.service.project)

    def assert_reservations(self, count):
        queue = self.report("queue")
        self.assertEqual(queue["requests"], [])
        services = queue.get("services", [])
        self.assertEqual(len(services), count)
        for item in services:
            self.assertEqual((item["millicores"], item["memory_mib"]), (2000, 2048))
            self.assertEqual(item["phase"], "retained")
            for key in ("checkout", "service"):
                self.assertRegex(item[key], r"^[a-f0-9]{64}$")
            self.assertNotIn("name", item)
            self.assertNotIn("web", json.dumps(item))
            self.assertNotIn("/", json.dumps(item))
        status = self.scheduler()
        self.assertEqual(status.get("services"), queue.get("services"))
        if not count:
            self.assertNotIn("services", queue)
        self.assertEqual(status["queued"], 0)
        self.assertFalse(status["legacy_lock_busy"])
        for slot in ("concurrent", "heavy"):
            self.assertEqual(status["slots"][slot], dict(limit=1, used=0, available=1))
        budgets = status["budgets"]
        self.assertEqual(budgets["cpu_millicores"]["reserved"], count * 2000)
        self.assertEqual(budgets["memory_mib"]["reserved"], count * 2048)

    def rejected(self, service, code, reason):
        result = subprocess.run([sim.CLI, "container", *service.start, "--no-wait"],
                                env=service.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(reason, result.stderr)
        self.assert_no_start(service)

    def assert_no_start(self, service):
        self.assertEqual(json.loads(service.command("ps", service.project)), [])
        if service.calls.exists():
            self.assertFalse({"image load", "create", "start"}.intersection(service.events()))

    def test_running_service_releases_slot_and_reuses_one_reservation(self):
        service = self.service
        service.prepare()
        service.command(*service.start)
        self.assert_reservations(1)
        service.command(*service.start, "--no-wait")
        self.assert_reservations(1)
        service.command("restart", *service.target, *service.approve)
        self.assert_reservations(1)
        self.assertEqual(service.events().count("start"), 2)
        service.command("stop", *service.target)
        self.assert_reservations(0)
        service.command(*service.start, "--no-wait")
        self.assert_reservations(1)

    def test_independent_services_share_one_startup_slot_and_sum_budgets(self):
        first = self.service
        second = self.fixture(first.state)
        for service in (first, second):
            service.prepare()
            service.command(*service.start, "--no-wait")
        self.assert_reservations(2)
        first.command("stop", *first.target)
        self.assert_reservations(1)
        second.status("healthy")
        second.command("stop", *second.target)
        self.assert_reservations(0)

    def test_native_build_shares_slot_but_waits_for_matching_named_claim(self):
        service = self.service
        # Keep the private tool path. Only Node runs outside the simulator.
        node = shutil.which("node")
        self.assertIsNotNone(node, "The disposable build requires Node on PATH")
        service.cli.with_name("node").symlink_to(node)
        expected = measure_scheduler.fixture(service.project, full=False)

        def build(resource, code):
            policy = dict(tasks=dict(build=dict(exclusive=[resource])))
            (service.project / "nativebuild.json").write_text(json.dumps(policy))
            review = subprocess.run([sim.CLI, "inspect", service.project], env=service.env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(review.returncode, 0, review.stderr)
            token = measure_scheduler.approval(review.stdout)
            result = subprocess.run([sim.CLI, "run", service.project, "build", "--approve", token,
                                     "--no-wait"], env=service.env, capture_output=True,
                                    text=True, timeout=15)
            self.assertEqual(result.returncode, code, result.stderr)
            if code == 75:
                self.assertIn("resource_conflict", result.stderr)
                self.assertNotIn("fixture.start", result.stderr)
                self.assertEqual(result.stdout, "")
            else:
                measure_scheduler.check_build(result.stdout, service.state, expected)
                end = json.loads(result.stdout.splitlines()[-1])
                self.assertGreater(end["details"]["request_id"], 0)

        service.prepare("--reserve", "named:fixture-data")
        service.command(*service.start)
        instance = service.status("healthy")
        build("unrelated", 0)
        self.assert_reservations(1)
        build("fixture-data", 75)
        self.assertEqual(service.status("healthy"), instance)
        self.assert_reservations(1)
        service.command("stop", *service.target)
        build("fixture-data", 0)
        self.assert_reservations(0)

    def test_single_slot_verification_and_cancel_leave_guest_running(self):
        service = self.service
        service.cli.with_name("node").symlink_to(shutil.which("node"))
        ignore = shutil.ignore_patterns("node_modules", ".nativebuild", "dist")
        source = sim.ROOT / "fixtures/sqlite-web"
        shutil.copytree(source, service.project, dirs_exist_ok=True, ignore=ignore)
        other = shutil.copytree(source, service.home / "other", ignore=ignore)
        service.prepare("--reserve", "database")
        service.command(*service.start)
        instance = service.status("healthy")

        def verify(project):
            report = subprocess.check_output([sim.CLI, "inspect", project], env=service.env, timeout=10)
            approval = json.loads(report)["tasks"]["verify"]["approval"]
            return [sim.CLI, "verify", project, "--approve", approval]

        # The blocked parent must not start a child or take the full slot.
        with subprocess.Popen(verify(service.project), env=service.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as job:
            try:
                deadline = time.monotonic() + 5
                while not (queue := self.report("queue"))["requests"]:
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                waiting, = queue["requests"]
                self.assertEqual(waiting["reason"], "resource_conflict")
                self.assertTrue(waiting["full"])
                reason = self.report("queue", "explain", str(waiting["request_id"]))
                self.assertEqual(reason["blocking_request_ids"], [])
                self.assertEqual(reason["blocking_services"], queue["services"])
                self.report("queue", "cancel", str(waiting["request_id"]))
                output, err = job.communicate(timeout=5)
                self.assertEqual(job.returncode, 130, err)
                self.assertEqual(output, "")
            finally:
                if job.poll() is None:
                    job.kill()

        # Database ownership is checkout-local. All stages in the other
        # checkout must fit under a single parent grant.
        result = subprocess.run([*verify(other), "--no-wait"], env=service.env,
                                capture_output=True, timeout=20, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        start, end = map(json.loads, result.stdout.splitlines())
        self.assertEqual(end["details"]["workflow_id"], start["run_id"])
        self.assertEqual(end["checks"]["full"], "passed")
        self.assertEqual(end["checks"]["database"], "passed")
        self.assertEqual(service.status("healthy"), instance)
        self.assert_reservations(1)
        service.command("stop", *service.target)
        self.assert_reservations(0)

    def test_only_verified_stopped_state_releases_resources(self):
        service = self.service
        service.prepare("--health-port", "8080")
        service.command(*service.start)
        service.mode.write_text("unhealthy")
        service.status("unhealthy")
        self.assert_reservations(1)
        # Simulate an external shutdown before the next inspection.
        (service.home / "running").unlink()
        for mode in ("unavailable", "foreign"):
            with self.subTest(mode=mode):
                service.mode.write_text(mode)
                service.status("unknown")
                self.assert_reservations(1)
        service.mode.write_text("normal")
        service.status("stopped")
        self.assert_reservations(0)

    def test_confirmed_removal_releases_missing_instance(self):
        service = self.service
        service.prepare()
        service.command(*service.start)
        self.assert_reservations(1)
        (service.home / "running").unlink()
        (service.home / "instance").unlink()
        service.command("rm", *service.target, *service.approve)
        self.assertFalse((service.home / "image").exists())
        self.assert_reservations(0)

    def test_controller_death_preserves_live_service_through_queue_recovery(self):
        service = self.service
        service.interrupt("pause", "starting")
        # A surviving runtime client can briefly keep its startup lease. Every
        # queue snapshot must retain the guest, even before the first ps.
        deadline = time.monotonic() + 5
        while True:
            queue = self.report("queue")
            guest, = queue["services"]
            self.assertEqual(guest["phase"], "retained")
            if not queue["requests"]:
                break
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        self.assert_reservations(1)
        service.status("healthy")
        service.command(*service.start, "--no-wait")
        self.assertEqual(service.events().count("start"), 1)
        self.assert_reservations(1)
        service.command("stop", *service.target)
        self.assert_reservations(0)

    def test_port_conflicts_across_checkouts_until_stop(self):
        first = self.service
        second = self.fixture(first.state)
        for service in (first, second):
            service.prepare("--reserve", "port:38123")
        first.command(*first.start)
        first.command("restart", *first.target, *first.approve)
        self.rejected(second, 75, "resource_conflict")
        self.assert_reservations(1)
        first.command("stop", *first.target)
        self.assert_reservations(0)
        second.command(*second.start, "--no-wait")
        self.assert_reservations(1)
        second.command("stop", *second.target)
        self.assert_reservations(0)

    def test_volume_names_are_separate_per_checkout(self):
        first = self.service
        second = self.fixture(first.state)
        for service in (first, second):
            service.prepare("--reserve", "volume:assets")
            service.command(*service.start, "--no-wait")
        self.assert_reservations(2)
        for service in (first, second):
            service.command("stop", *service.target)
        self.assert_reservations(0)

    def test_reservations_require_review_and_valid_resource_names(self):
        service = self.service
        service.prepare("--reserve", "volume:assets")
        for value in ("port:0", "port:65536", "volume:../outside", "database:other", "named:"):
            service.command("plan", service.image, "--runtime", "apple", "--project",
                            service.project, "--service", "web", "--reserve", value, code=1)
        service.command(*service.start, "--reserve", "volume:assets", code=1)
        service.command(*service.start, "--reserve", "port:38123", code=1)
        self.assert_no_start(service)
        self.assert_reservations(0)
        service.command(*service.start)
        reservation, = self.report("queue")["services"]
        self.assertEqual(reservation["exclusive_count"], 1)
        self.assertNotIn("assets", json.dumps(reservation))
        service.command("stop", *service.target)
        self.assert_reservations(0)

    def test_paused_start_can_be_reprioritized_and_cancelled(self):
        service = self.service
        service.prepare()
        self.assertTrue(self.report("queue", "pause")["paused"])
        self.rejected(service, 75, "paused")
        self.assert_reservations(0)
        command = [sim.CLI, "container", *service.start, "--priority", "low", "--queue-timeout", "15"]
        with subprocess.Popen(command, env=service.env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as job:
            try:
                deadline = time.monotonic() + 8
                while not (queue := self.report("queue"))["requests"]:
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.02)
                self.assertNotIn("services", queue)
                request, = queue["requests"]
                self.assertEqual((request["status"], request["priority"], request["reason"]),
                                 ("queued", "low", "paused"))
                self.assertTrue(request["heavy"])
                request_id = str(request["request_id"])
                self.report("queue", "priority", request_id, "normal")
                self.assertEqual(self.report("queue")["requests"][0]["priority"], "normal")
                self.assertEqual(self.report("queue", "cancel", request_id)["status"], "cancelled")
                _, error = job.communicate(timeout=5)
                self.assertEqual(job.returncode, 130, error)
            finally:
                if job.poll() is None:
                    job.kill()
        self.assertFalse(self.report("queue", "resume")["paused"])
        self.assert_no_start(service)
        self.assert_reservations(0)

    def test_impossible_adaptive_budget_fails_before_import(self):
        self.configure("adaptive", memory=dict(max_usage_percent=100))
        physical = self.scheduler()["budgets"]["memory_mib"]["limit"]
        # Leave exactly enough for the guest alone, without the startup task.
        self.configure("adaptive", memory=dict(reserve_mib=max(0, physical - 2048)))
        self.assertLessEqual(self.scheduler()["budgets"]["memory_mib"]["limit"], 2048)
        self.service.prepare()
        self.rejected(self.service, 1, "can never fit")
        self.assert_reservations(0)


if __name__ == "__main__":
    unittest.main()
