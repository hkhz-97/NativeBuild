"""Replay the release CLI against a disposable Apple Container simulator. No VM required."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from image_reference import CLI, ROOT
from test_measure_images import write_layout


# The fake executable receives only the runtime's sanitized environment.
# Its state lives in the disposable HOME. It never invokes another program.
SIMULATOR = r'''
import hashlib, json, os, re, sys, tarfile, time
from pathlib import Path

home = Path(os.environ["HOME"])
case = (home / "case").read_text()
args = sys.argv[1:]
op = " ".join(args[:2]) if args[0] == "image" else args[0]
with (home / "calls").open("a") as log:
    print(op, file=log)
if op == "--version":
    print("container CLI version 1.7.1 (simulated)")
    sys.exit(0)
if op == "image load":
    assert args[2:] == ["--input", "image.tar"]
    with tarfile.open("image.tar") as archive:
        root, = json.load(archive.extractfile("index.json"))["manifests"]
        tag = root["annotations"]["org.opencontainers.image.ref.name"]
        assert re.fullmatch("localhost/nativebuild:[0-9a-f]{32}", tag)
        index = archive.extractfile("blobs/sha256/" + root["digest"][7:]).read()
        assert root["digest"] == "sha256:" + hashlib.sha256(index).hexdigest()
        variant, = json.loads(index)["manifests"]
        assert variant["digest"] == (home / "expected").read_text()
        (home / "image").write_text(json.dumps([tag, root["digest"], variant]))
    sys.exit(0)

tag, digest, variant = json.loads((home / "image").read_text())
started = home / "started"
if op == "image inspect":
    assert args[2:] == [tag]
    if case == "foreign-tag" and started.exists():
        digest = "sha256:" + "0" * 64
    print(json.dumps([dict(configuration=dict(name=tag, descriptor=dict(digest=digest)), variants=[variant])]))
elif op == "image delete":
    assert args[2:] == [tag]
    (home / "image").unlink()
elif op == "create":
    name, label = args[2], args[4]
    assert re.fullmatch("nb-[0-9a-f]{32}", name)
    assert re.fullmatch(r"org\.nativebuild\.owner=[0-9a-f]{32}", label)
    assert args[1:] == ["--name", name, "--label", label, "--platform", "linux/arm64",
                        "--uid", "1000", "--gid", "1000", "--cpus", "2", "--memory", "2048M",
                        "--network", "none", "--no-dns", "--cap-drop", "ALL", "--read-only",
                        "--tmpfs", "/tmp:rw,mode=1777", "--tmpfs", "/data:rw,mode=1777", tag]
    (home / "instance").write_text(json.dumps([name, label]))
else:
    name, label = json.loads((home / "instance").read_text())
    assert args[-1] == name
    if op == "inspect":
        key, owner = label.split("=")
        config = dict(id=name, labels={key: "foreign" if case == "foreign-instance" else owner},
                      image=dict(reference=tag, descriptor=dict(digest="wrong" if case == "wrong-image" else digest)),
                      platform=variant["platform"], runtimeHandler="container-runtime-linux",
                      rosetta=False, virtualization=False, resources=dict(cpus=2, memoryInBytes=2**31),
                      initProcess=dict(user=dict(id=dict(uid=1000, gid=1000)), terminal=False, supplementalGroups=[]),
                      readOnly=case != "writable", capDrop=["ALL"], capAdd=[], ssh=False,
                      networks=[], publishedPorts=[], publishedSockets=[],
                      mounts=[dict(destination=dest, type={"tmpfs": {}}, source="tmpfs", options=["rw", "mode=1777"])
                              for dest in ("/tmp", "/data")])
        running = started.exists() and case == "cancel"
        print(json.dumps([dict(id=name, configuration=config, status=dict(state="running" if running else "stopped"))]))
    elif op == "start":
        assert args[1:] == ["--attach", name]
        print("guest output", flush=True)
        started.touch()
        if case == "cancel":
            time.sleep(30)
        sys.exit(23 if case == "exit" else 0)
    elif op == "stop":
        assert args[1:] == ["--signal", "SIGTERM", "--time", "3", name]
        started.unlink()
    elif op == "delete":
        assert args[1:] == ["--force", name]
        (home / "instance").unlink()
    else:
        sys.exit(2)
'''


class RuntimeChecks(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name).resolve()
        tools = self.home / "tools"
        tools.mkdir()
        self.cli = tools / "container"
        self.cli.write_text(f"#!{sys.executable} -IS\n" + SIMULATOR)
        self.cli.chmod(0o700)
        self.env = dict(PATH=str(tools), HOME=str(self.home), NATIVEBUILD_HOME=str(self.home / "state"))
        layout = self.home / "layout"
        digest = write_layout(layout, ROOT / "fixtures/sqlite-web")
        (self.home / "expected").write_text(digest)
        self.flags = [f"{layout}@{digest}", "--runtime", "apple"]
        plan = json.loads(subprocess.check_output([CLI, "container", "plan", *self.flags], env=self.env, timeout=10))
        self.assertEqual(plan["runtime_identity"]["cli"]["path"], str(self.cli))
        self.assertEqual(plan["manifest_digest"], digest)
        self.assertFalse((self.home / "calls").exists())
        self.command = [CLI, "container", "run", *self.flags, "--approve", plan["approval"]]

    def replay(self, case, code, error=""):
        (self.home / "case").write_text(case)
        with subprocess.Popen(self.command, env=self.env, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as job:
            try:
                if case == "cancel":
                    deadline = time.monotonic() + 10
                    while not (self.home / "started").exists():
                        self.assertIsNone(job.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.01)
                    job.terminate()
                stdout, stderr = job.communicate(timeout=15)
            finally:
                if job.poll() is None:
                    job.kill()
        self.assertEqual(job.returncode, code, stderr)
        self.assertIn(error, stderr)
        calls = self.home / "calls"
        events = calls.read_text().splitlines() if calls.exists() else []
        self.assertEqual(stdout.strip(), "guest output" if "start" in events else "")
        self.assertEqual((self.home / "image").exists(), case == "foreign-tag")
        self.assertEqual((self.home / "instance").exists(), case == "foreign-instance")
        return events

    def test_success_and_exit_passthrough(self):
        for case, code in (("success", 0), ("exit", 23)):
            self.assertEqual(self.replay(case, code), [
                "--version", "image load", "image inspect", "create", "inspect", "start",
                "inspect", "delete", "image inspect", "image delete"])
            (self.home / "calls").unlink()

    def test_replaced_cli_invalidates_approval_before_any_runtime_operation(self):
        self.cli.write_text(self.cli.read_text() + "\n# changed\n")
        self.assertEqual(self.replay("changed", 1, "stale runtime approval"), [])

    def test_wrong_image_and_isolation_prevent_start(self):
        for case, error in (("wrong-image", "verified image"), ("writable", "root permissions")):
            events = self.replay(case, 1, error)
            self.assertIn("create", events)
            self.assertNotIn("start", events)
            (self.home / "calls").unlink()

    def test_foreign_instance_is_never_started_stopped_or_removed(self):
        events = self.replay("foreign-instance", 1, "ownership")
        self.assertFalse({"start", "stop", "delete"}.intersection(events))

    def test_reassigned_tag_survives_cleanup(self):
        events = self.replay("foreign-tag", 1, "cleanup")
        self.assertIn("start", events)
        self.assertNotIn("image delete", events)

    def test_cancel_stops_and_removes_only_the_owned_resources(self):
        events = self.replay("cancel", 130)
        self.assertEqual(events[-6:], ["inspect", "stop", "inspect", "delete", "image inspect", "image delete"])


if __name__ == "__main__":
    unittest.main()
