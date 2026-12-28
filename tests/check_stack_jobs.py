"""One-shot stack dependencies with a private Apple CLI simulator and disposable state."""
import json
import signal
import subprocess
import time
import unittest

import check_network_offline as network
from image_reference import CLI


# The attached client returns the guest exit code. The underlying guest stays
# stopped in the inventory on either outcome, so inspection alone cannot prove
# a successful migration.
JOB = '''
    elif args == ["start", "--attach", name]:
        assert guests[name]["status"]["state"] == "stopped"
        aliases = guests[name]["configuration"]["networks"][0]["options"]["aliases"]
        assert any(alias.startswith("migrate.") for alias in aliases)
        print("private-job-output", flush=True)
        print("private-job-diagnostic", file=sys.stderr, flush=True)
        with (home / "jobs").open("a") as log:
            print(name, file=log)
        if mode == "slow-shutdown":
            (home / "stopping").touch()
        if mode == "pause-job":
            import time
            time.sleep(20)
        sys.exit(17 if mode == "failed-job" else 0)
    elif op == "start" and mode == "fail-web":
        sys.exit(12)
'''


class StackJobs(unittest.TestCase):
    def setUp(self):
        self.network = network.NetworkChecks()
        self.addCleanup(self.network.doCleanups)
        self.network.setUp()
        self.sim = self.network.sim
        source = self.sim.cli.read_text()
        branch = '    elif op == "start":'
        self.assertEqual(source.count(branch), 1)
        delayed = '''    elif op == "inspect" and (home / "stopping").exists():
        (home / "stopping").unlink()
        guest = guests[name]
        net = guest["configuration"]["networks"][0]["network"]
        gateway = networks[net]["status"]["ipv4Gateway"]
        link = dict(network=net, hostname=name, ipv4Address=gateway.rsplit(".", 1)[0] + ".2/24",
                    ipv4Gateway=gateway)
        guest["status"] = dict(state="running", startedDate=now, networks=[link])
        emit([guest])
'''
        self.sim.cli.write_text(source.replace(branch, JOB + branch).replace(
            '    elif op == "inspect":', delayed + '    elif op == "inspect":'))
        self.jobs = self.sim.home / "jobs"
        layout, digest = self.sim.image.rsplit("@", 1)
        image = {"image": "example/web@" + digest, "pull_policy": "never"}
        services = {
            "migrate": {**image, "restart": "no"},
            "web": {**image, "depends_on": {"migrate": {"condition": "service_completed_successfully"}}},
        }
        (self.sim.project / "compose.yaml").write_text(json.dumps({
            "networks": {"default": {"internal": True}}, "services": services,
        }))
        self.options = [self.sim.project, "--layout", f"migrate={layout}", "--layout", f"web={layout}"]

    def report(self, code, stdout, stderr, expected):
        self.assertNotIn("private-job-", stdout + stderr)
        self.assertEqual(code, expected, stderr)
        return json.loads(stdout)

    def invoke(self, args, expected=0):
        proc = subprocess.run(args, env=self.sim.env, text=True, capture_output=True, timeout=30)
        return self.report(proc.returncode, proc.stdout, proc.stderr, expected)

    def approved(self, action):
        args = [CLI, action, *self.options, "--job", "migrate"]
        review = self.invoke(args)
        self.assertTrue(review["executable"], review)
        return [*args, "--approve", review["approval"]]

    def assert_empty(self):
        self.assertEqual(self.network.resources(), self.network.empty)
        self.assertEqual(json.loads(self.sim.command("ps", self.sim.project)), [])

    def test_completion_requires_explicit_job(self):
        blocked = self.invoke([CLI, "up", *self.options], expected=1)
        self.assertFalse(blocked["executable"])
        self.assertIsNone(blocked["approval"])
        self.assertFalse(self.sim.calls.exists())

    def test_success_is_reused_across_controllers_until_down(self):
        self.sim.mode.write_text("slow-shutdown")
        up = self.approved("up")
        self.assertEqual(self.invoke(up)["status"], "ok")
        self.assertFalse((self.sim.home / "stopping").exists())
        rows = json.loads(self.sim.command("ps", self.sim.project))
        self.assertEqual({row["name"]: row["state"] for row in rows},
                         {"migrate": "stopped", "web": "healthy"})
        job = next(row["instance_id"] for row in rows if row["name"] == "migrate")
        before = self.network.resources()
        standalone = self.network.plan("migrate")
        self.sim.command("rm", *standalone.target, *standalone.approve, code=1)
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.invoke(up)["status"], "ok")
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.jobs.read_text().splitlines(), [job])
        self.assertEqual(self.sim.events().count("start"), 2)
        self.assertEqual(self.invoke(self.approved("down"))["status"], "ok")
        self.assert_empty()

    def test_replacement_preserves_the_completed_migration(self):
        self.invoke(self.approved("up"))
        job, = self.jobs.read_text().splitlines()
        before = self.network.resources()["guests"][job]
        options = [*self.options, "--job", "migrate", "--health-port", "web=8080"]
        args = [CLI, "up", *options, "--replace", "web"]
        result = self.invoke([*args, "--approve", self.invoke(args)["approval"]])
        self.assertEqual(result["replaced"], ["web"])
        self.assertEqual(self.network.resources()["guests"][job], before)
        self.assertEqual(self.jobs.read_text().splitlines(), [job])
        down = [CLI, "down", *options]
        self.invoke([*down, "--approve", self.invoke(down)["approval"]])
        self.assert_empty()

    def test_nonzero_exit_rolls_back_without_starting_web(self):
        self.sim.mode.write_text("failed-job")
        up = self.approved("up")
        self.assertEqual(self.invoke(up, expected=1)["status"], "failed")
        self.assertEqual(self.invoke(up, expected=1)["status"], "failed")
        self.assertEqual(len(self.jobs.read_text().splitlines()), 1)
        self.assertEqual(self.sim.events().count("start"), 1)
        self.assert_empty()

    def test_down_must_clear_the_record_before_replaying_a_rolled_back_job(self):
        self.sim.mode.write_text("fail-web")
        up = self.approved("up")
        self.invoke(up, expected=1)
        self.assert_empty()
        self.sim.mode.write_text("normal")
        self.assertEqual(self.invoke(up, expected=1)["error"], "job_outcome_requires_review")
        self.assertEqual(len(self.jobs.read_text().splitlines()), 1)
        self.invoke(self.approved("down"))
        self.invoke(up)
        self.assertEqual(len(self.jobs.read_text().splitlines()), 2)
        self.invoke(self.approved("down"))
        self.assert_empty()

    def test_cancelled_job_rolls_back_and_preserves_a_preexisting_peer(self):
        peer = self.network.plan("peer")
        self.sim.command(*peer.start)
        before = self.network.resources()
        self.sim.mode.write_text("pause-job")
        with subprocess.Popen(self.approved("up"), env=self.sim.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 15
                while not self.jobs.exists():
                    self.assertIsNone(proc.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                proc.send_signal(signal.SIGINT)
                stdout, stderr = proc.communicate(timeout=15)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        self.assertEqual(self.report(proc.returncode, stdout, stderr, 130)["status"], "cancelled")
        self.sim.mode.write_text("normal")
        self.assertEqual(self.invoke(self.approved("up"), expected=1)["status"], "failed")
        self.assertEqual(self.network.resources(), before)
        self.assertEqual(self.sim.events().count("start"), 2)
        self.network.remove(peer)
        self.assert_empty()


if __name__ == "__main__":
    unittest.main()
