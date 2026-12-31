"""Replay service commands across release CLI processes with a private fake runtime."""
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from image_reference import CLI, ROOT
from test_measure_images import write_layout


# No shell, VM, real runtime or guest commands. Keep the simulated runtime's
# inventory outside the CLI state directory so a new controller can observe it.
SIMULATOR = r'''
import json, os, re, sys, tarfile, time
from datetime import datetime, timezone
from pathlib import Path

home = Path(os.environ["HOME"])
args = sys.argv[1:]
op = " ".join(args[:2]) if args[0] == "image" else args[0]
mode = (home / "mode").read_text()
image = home / "image"
instance = home / "instance"
running = home / "running"

def pause(marker):
    (home / marker).touch()
    deadline = time.monotonic() + 8
    while not (home / "resume").exists() and time.monotonic() < deadline:
        time.sleep(.01)

with (home / "calls").open("a") as log:
    print(op, file=log)
if op == "--version":
    print("container CLI version 1.7.1 (simulated)")
elif op == "image load":
    assert not image.exists()
    with tarfile.open(args[args.index("--input") + 1]) as archive:
        root, = json.load(archive.extractfile("index.json"))["manifests"]
        tag = root["annotations"]["org.opencontainers.image.ref.name"]
        assert re.fullmatch("localhost/nativebuild:[0-9a-f]{32}", tag)
        index = json.load(archive.extractfile("blobs/sha256/" + root["digest"][7:]))
        variant, = index["manifests"]
        assert variant["digest"] == (home / "expected").read_text()
        if mode == "late-load":
            pause("loading")
        image.write_text(json.dumps(dict(configuration=dict(name=tag, descriptor=root), variants=[variant])))
    if mode == "lost-load-response":
        sys.exit(1)
elif op == "image list":
    print(json.dumps([json.loads(image.read_text())] if image.exists() else []))
elif op in ("image inspect", "image delete"):
    item = json.loads(image.read_text())
    assert args[-1] == item["configuration"]["name"]
    if op == "image inspect":
        if mode == "foreign-tag":
            item["configuration"]["descriptor"]["digest"] = "sha256:" + "0" * 64
        print(json.dumps([item]))
    elif mode == "delete-failed":
        sys.exit(1)
    else:
        image.unlink()
elif op == "create":
    assert not instance.exists()
    item = json.loads(image.read_text())["configuration"]
    assert args[-1] == item["name"]
    name = args[args.index("--name") + 1]
    labels = dict(args[i+1].split("=", 1) for i, x in enumerate(args) if x == "--label")
    assert re.fullmatch("nb-[0-9a-f]{32}", name)
    assert re.fullmatch("[0-9a-f]{32}", labels["org.nativebuild.owner"])
    config = dict(id=name, labels=labels, image=dict(reference=item["name"], descriptor=item["descriptor"]),
                  platform=dict(os="linux", architecture="arm64"), runtimeHandler="container-runtime-linux",
                  rosetta=False, virtualization=False, resources=dict(cpus=2, memoryInBytes=2**31),
                  initProcess=dict(user=dict(id=dict(uid=1000, gid=1000)), terminal=False, supplementalGroups=[]),
                  readOnly=True, capDrop=["ALL"], capAdd=[], ssh=False, networks=[], publishedPorts=[],
                  publishedSockets=[], mounts=[dict(destination=dest, type={"tmpfs": {}}, source="tmpfs",
                                                   options=["rw", "mode=1777"]) for dest in ("/tmp", "/data")])
    instance.write_text(json.dumps(config))
    if mode == "lost-create-response":
        sys.exit(1)
    print(name)
elif op == "ls" and not instance.exists():
    print("[]")
else:
    config = json.loads(instance.read_text())
    name = config["id"]
    assert op == "ls" or name in args
    if op in ("inspect", "ls"):
        if mode == "unavailable":
            sys.exit(1)
        if mode == "foreign":
            config["labels"]["org.nativebuild.owner"] = "foreign"
        if mode == "changed":
            config["image"]["descriptor"]["digest"] = "sha256:" + "0" * 64
        if mode == "stale":
            config["id"] = "different-instance"
        status = dict(state="stopped")
        if running.exists():
            status = dict(state="running", startedDate=running.read_text())
        item = dict(id=name, configuration=config, status=status)
        print(json.dumps([item, item] if op == "ls" and mode == "duplicate" else [item]))
    elif op == "start":
        assert args == ["start", name] and not running.exists()
        running.write_text(datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
        if mode == "pause":
            pause("starting")
        print(name)
    elif op == "stop":
        assert args[-1] == name and running.exists()
        if mode == "slow":
            time.sleep(.2)
        running.unlink()
    elif op == "delete":
        assert args == ["delete", name] and not running.exists()
        instance.unlink()
    elif op == "logs":
        assert args[1] == "-n" and 0 < int(args[2]) and args[-1] == name
        print("ready")
        print("TEST_TOKEN=simulated-private-value")
    elif op == "stats":
        assert args == ["stats", "--no-stream", "--format", "json", name] and running.exists()
        print(json.dumps([dict(id="another" if mode == "other-stats" else name, memoryUsageBytes=5000, cpuUsageUsec=70)]))
    elif op == "exec":
        if args[5:7] == ["--interactive", name]:
            assert args[1:5] == ["--uid", "1000", "--gid", "1000"]
            assert running.exists() and args[7:] == ["probe", "approved"]
            assert sys.stdin.readline().strip() == "check input"
            pause("interactive")
            print("received input")
            sys.exit(0)
        assert args[1:6] == ["--uid", "1000", "--gid", "1000", name] and running.exists()
        if args[6:8] == ["node", "-e"]:
            assert "8080" in " ".join(args[8:])
            if mode == "crash":
                running.unlink()
            slow = mode == "slow" and time.time() - running.stat().st_mtime < 10
            sys.exit(int(slow or mode in ("unhealthy", "crash")))
        assert args[6:] == ["probe", "approved"]
        if mode == "delayed-exec":
            pause("connecting")
            (home / "disconnected").touch()
        print("probe result")
        sys.exit(23)
    else:
        sys.exit(2)
'''


class ServiceChecks(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name).resolve()
        tools = self.home / "tools"
        tools.mkdir()
        self.cli = tools / "container"
        self.cli.write_text(f"#!{sys.executable} -IS\n" + SIMULATOR)
        self.cli.chmod(0o700)
        self.state = self.home / "state"
        self.env = dict(PATH=str(tools), HOME=str(self.home), TMPDIR=str(self.home),
                        NATIVEBUILD_HOME=str(self.state))
        layout = self.home / "layout"
        self.digest = write_layout(layout, ROOT / "fixtures/sqlite-web")
        (self.home / "expected").write_text(self.digest)
        self.image = f"{layout}@{self.digest}"
        self.project = self.home / "project"
        self.project.mkdir()
        self.target = [self.project, "web"]
        self.mode = self.home / "mode"
        self.mode.write_text("normal")
        self.calls = self.home / "calls"

    def command(self, *args, code=0):
        result = subprocess.run([CLI, "container", *args], env=self.env, text=True,
                                capture_output=True, timeout=60)
        self.assertEqual(result.returncode, code, result.stderr)
        return result.stdout

    def prepare(self, *flags):
        plan = json.loads(self.command("plan", self.image, "--runtime", "apple",
                                       "--project", self.project, "--service", "web", *flags))
        self.assertEqual(plan["runtime_identity"]["cli"]["path"], str(self.cli))
        self.assertFalse(self.calls.exists())
        self.approve = ["--approve", plan["approval"]]
        self.start = ["start", *self.target, "--image", self.image, *flags, *self.approve]

    def status(self, state):
        item, = json.loads(self.command("ps", self.project))
        self.assertEqual(item["name"], "web")
        self.assertEqual(item["state"], state)
        self.assertEqual(item["manifest_digest"], self.digest)
        return item["instance_id"]

    def events(self):
        return self.calls.read_text().splitlines()

    def test_scoped_idempotent_lifecycle(self):
        self.prepare()
        self.command(*self.start)
        first = self.status("healthy")
        self.command(*self.start)
        self.assertEqual(self.status("healthy"), first)
        self.assertEqual(self.events().count("create"), 1)
        self.assertEqual(self.events().count("start"), 1)
        other = self.home / "other"
        other.mkdir()
        self.assertEqual(json.loads(self.command("ps", other)), [])
        self.command("restart", *self.target, *self.approve)
        self.status("healthy")
        stop = json.loads(self.command("stop", *self.target))
        repeated = json.loads(self.command("stop", *self.target))
        for key in ("acknowledged_ms", "shutdown_ms"):
            self.assertGreaterEqual(stop[key], 0)
            self.assertIsNone(repeated.get(key))
        self.status("stopped")
        self.command("rm", *self.target, *self.approve)
        self.assertEqual(json.loads(self.command("ps", self.project)), [])
        for resource in ("image", "instance", "running"):
            self.assertFalse((self.home / resource).exists())

    def test_service_approval_binds_scope_and_probe_before_import(self):
        self.prepare()
        self.command(*self.start, "--health-port", "8080", code=1)
        self.command("start", self.project, "other", "--image", self.image, *self.approve, code=1)
        self.assertNotIn("image load", self.events() if self.calls.exists() else [])

    def test_image_argument_cannot_bypass_a_changed_stored_health_port(self):
        self.prepare()
        self.command(*self.start)
        registry, = (self.state / "services").glob("*.json")
        data = json.loads(registry.read_bytes())
        self.assertIsNone(data["services"]["web"]["port"])
        data["services"]["web"]["port"] = 8080
        registry.write_text(json.dumps(data, separators=(",", ":")))
        self.command(*self.start, code=1)
        self.assertNotIn("exec", self.events())

    def interrupt(self, mode, marker):
        self.prepare()
        self.mode.write_text(mode)
        with subprocess.Popen([CLI, "container", *self.start], env=self.env, stdout=subprocess.DEVNULL) as job:
            try:
                deadline = time.monotonic() + 10
                while not (self.home / marker).exists():
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                job.kill()
                job.wait(timeout=5)
                if mode == "late-load":
                    # The Apple client can finish importing after the CLI dies.
                    # No other controller may observe an empty inventory yet.
                    self.assertFalse((self.home / "image").exists())
                    lock, = (self.state / "services").glob("*.lock")
                    with lock.open("r+") as check, self.assertRaises(BlockingIOError):
                        fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                (self.home / "resume").touch()
                if job.poll() is None:
                    job.kill()
        self.mode.write_text("normal")

    def test_controller_death_before_late_image_registration(self):
        self.interrupt("late-load", "loading")
        self.command("rm", *self.target, *self.approve)
        self.assertEqual(self.events().count("image delete"), 1)
        self.assertFalse((self.home / "image").exists())
        self.assertEqual(json.loads(self.command("ps", self.project)), [])

    def test_controller_death_after_runtime_accepts_start(self):
        self.interrupt("pause", "starting")
        self.status("healthy")
        self.command(*self.start)
        self.assertEqual(self.events().count("create"), 1)
        self.assertEqual(self.events().count("start"), 1)

    def retry_partial_start(self, mode):
        self.prepare()
        self.mode.write_text(mode)
        self.command(*self.start, code=1)
        self.assertTrue((self.home / "image").exists())
        self.assertNotIn("start", self.events())
        self.mode.write_text("normal")
        self.command(*self.start)
        self.status("healthy")
        for operation in ("image load", "create", "start"):
            self.assertEqual(self.events().count(operation), 1)

    def test_load_committed_before_client_failure(self):
        self.retry_partial_start("lost-load-response")

    def test_create_committed_before_client_failure(self):
        self.retry_partial_start("lost-create-response")

    def test_retry_removal_after_instance_was_already_deleted(self):
        self.prepare()
        self.command(*self.start)
        self.command("stop", *self.target)
        self.mode.write_text("delete-failed")
        self.command("rm", *self.target, *self.approve, code=1)
        self.assertFalse((self.home / "instance").exists())
        self.assertTrue((self.home / "image").exists())
        self.mode.write_text("normal")
        self.command("rm", *self.target, *self.approve)
        self.assertEqual(self.events().count("delete"), 1)
        self.assertFalse((self.home / "image").exists())
        self.assertEqual(json.loads(self.command("ps", self.project)), [])

    def test_foreign_or_unverifiable_instance_survives(self):
        self.prepare()
        self.command(*self.start)
        # A running service would already fail the stopped-only removal check.
        self.command("stop", *self.target)
        for case in ("foreign", "stale", "changed", "unavailable"):
            with self.subTest(case=case):
                self.mode.write_text(case)
                self.status("unknown")
                self.command("rm", *self.target, *self.approve, code=1)
                self.assertFalse({"delete", "image delete"}.intersection(self.events()))
                self.assertTrue((self.home / "instance").exists())
        self.mode.write_text("normal")
        self.status("stopped")

    def test_ambiguous_inventory_or_changed_tag_prevents_partial_removal(self):
        self.prepare()
        self.command(*self.start)
        self.command("stop", *self.target)
        for case in ("duplicate", "foreign-tag"):
            with self.subTest(case=case):
                self.mode.write_text(case)
                self.command("rm", *self.target, *self.approve, code=1)
                self.assertFalse({"delete", "image delete"}.intersection(self.events()))

    def test_concurrent_stop_sends_one_signal(self):
        self.prepare()
        self.command(*self.start)
        self.mode.write_text("slow")
        cmd = [CLI, "container", "stop", *self.target]
        with subprocess.Popen(cmd, env=self.env, stdout=subprocess.DEVNULL) as first:
            self.command("stop", *self.target)
            self.assertEqual(first.wait(timeout=10), 0)
        self.status("stopped")
        self.assertEqual(self.events().count("stop"), 1)

    def test_health_follows_observed_probe(self):
        self.prepare("--health-port", "8080")
        self.command(*self.start)
        self.status("healthy")
        self.mode.write_text("unhealthy")
        self.status("unhealthy")
        self.mode.write_text("normal")
        self.status("healthy")

    def test_start_waits_for_a_slow_service(self):
        self.prepare("--health-port", "8080")
        self.mode.write_text("slow")
        self.command(*self.start)
        self.status("healthy")

    def test_start_reports_a_crash_without_waiting(self):
        self.prepare("--health-port", "8080")
        self.mode.write_text("crash")
        self.command(*self.start, code=1)
        self.assertEqual(self.events().count("exec"), 1)
        self.status("stopped")

    def test_logs_redact_values_without_retaining_them(self):
        self.prepare()
        self.command(*self.start)
        self.command("logs", *self.target, "--tail", "201", code=2)
        self.assertNotIn("logs", self.events())
        logs = self.command("logs", *self.target)
        self.assertIn("ready", logs)
        self.assertIn("[REDACTED]", logs)
        self.assertNotIn("simulated-private-value", logs)
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"simulated-private-value", path.read_bytes())

    def test_exec_binds_command_and_returns_guest_status(self):
        self.prepare()
        self.command(*self.start)
        plan = json.loads(self.command("exec-plan", *self.target, "--", "probe", "approved"))
        args = ["exec", *self.target, "--approve", plan["approval"], "--", "probe"]
        self.command(*args, "changed", code=1)
        self.command("exec", *self.target, "--interactive", "--approve", plan["approval"],
                     "--", "probe", "approved", code=1)
        self.assertNotIn("exec", self.events())
        self.assertEqual(self.command(*args, "approved", code=23).strip(), "probe result")
        self.command("restart", *self.target, *self.approve)
        self.command(*args, "approved", code=1)
        self.assertEqual(self.events().count("exec"), 1)

    def test_usage(self):
        read = lambda: json.loads(self.command("usage", self.project))
        empty = dict(schema_version=1, services=[], memory_bytes=0, cpu_us=0)
        self.assertEqual(read(), empty)
        self.assertFalse(self.state.exists())
        self.prepare()
        self.command(*self.start)
        self.assertEqual(read(), dict(empty, memory_bytes=5000, cpu_us=70, services=[
            dict(name="web", measured=True, memory_bytes=5000, cpu_us=70)]))
        for mode in ("other-stats", "foreign", "unavailable"):
            with self.subTest(mode=mode):
                self.mode.write_text(mode)
                self.assertEqual(read(), dict(empty, services=[dict(name="web", measured=False)]))
        self.mode.write_text("success")
        self.command("stop", *self.target)
        self.assertEqual(read(), empty)

    def test_external_reboot_or_missing_timestamp_rejects_exec(self):
        self.prepare()
        self.command(*self.start)
        args = ["--", "probe", "approved"]
        review = json.loads(self.command("exec-plan", *self.target, *args))
        (self.home / "running").write_text("2025-01-01T00:00:00Z")
        self.command("exec", *self.target, "--approve", review["approval"], *args, code=1)
        (self.home / "running").write_text("")
        self.command("exec-plan", *self.target, *args, code=1)
        self.assertNotIn("exec", self.events())

    def test_interactive_input_does_not_block_stop(self):
        self.prepare()
        self.command(*self.start)
        args = ["--interactive", "--", "probe", "approved"]
        review = json.loads(self.command("exec-plan", *self.target, *args))
        command = [CLI, "container", "exec", *self.target, "--approve", review["approval"], *args]
        with subprocess.Popen(command, env=self.env, text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE) as job:
            try:
                job.stdin.write("check input\n")
                job.stdin.flush()
                deadline = time.monotonic() + 6
                while not (self.home / "interactive").exists():
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                self.command("restart", *self.target, *self.approve, code=1)
                self.assertNotIn("stop", self.events())
                self.command("stop", *self.target)
                self.command(*self.start, code=1)
                self.command("rm", *self.target, *self.approve, code=1)
                self.assertIsNone(job.poll())
            finally:
                (self.home / "resume").touch()
                output, _ = job.communicate(timeout=5)
        self.assertEqual(job.returncode, 0)
        self.assertEqual(output.strip(), "received input")
        self.command(*self.start)
        self.assertFalse(list((self.state / "services").glob("*.exec")))

    def test_delayed_exec_cannot_cross_restart_after_controller_death(self):
        self.prepare()
        self.command(*self.start)
        args = ["--", "probe", "approved"]
        review = json.loads(self.command("exec-plan", *self.target, *args))
        command = [CLI, "container", "exec", *self.target, "--approve", review["approval"], *args]
        self.mode.write_text("delayed-exec")
        with subprocess.Popen(command, env=self.env, stdout=subprocess.DEVNULL) as job:
            try:
                deadline = time.monotonic() + 6
                while not (self.home / "connecting").exists():
                    self.assertIsNone(job.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(.01)
                job.kill()
                job.wait(timeout=5)
                self.command("restart", *self.target, *self.approve, code=1)
                self.assertNotIn("stop", self.events())
            finally:
                (self.home / "resume").touch()
        deadline = time.monotonic() + 5
        while not (self.home / "disconnected").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.command("restart", *self.target, *self.approve)
        self.assertEqual(self.events().count("start"), 2)

    def test_start_through_checkout_alias_is_owned_by_canonical_project(self):
        self.prepare()
        alias = self.home / "current"
        alias.symlink_to(self.project)
        self.command("start", alias, *self.start[2:])
        alias.unlink()
        other = self.home / "other"
        other.mkdir()
        alias.symlink_to(other)
        self.assertEqual(json.loads(self.command("ps", alias)), [])
        self.command("start", alias, *self.start[2:], code=1)
        self.status("healthy")
        self.command("stop", *self.target)
        self.command("rm", *self.target, *self.approve)


if __name__ == "__main__":
    unittest.main()
