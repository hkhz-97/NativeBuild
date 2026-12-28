"""Verify Docker lifecycle and ownership using a synthetic command transcript."""
from contextlib import ExitStack
import json
import subprocess
import unittest
from unittest.mock import patch

import comparison_container as trial


DOCKER = ["/bin/docker", "--host", "unix:///example.sock"]
IMAGE = "sha256:" + "a" * 64
CID = "b" * 64
VOLUME = "c" * 64
EXEC = ["exec", "-i", CID]
REMOVE = ["rm", "-f", "-v", CID]


class ContainerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(trial.secrets, "token_hex", return_value="unique"))
        stack.enter_context(patch.object(trial.subprocess, "run", side_effect=self.run_command))
        self.probe = stack.enter_context(patch.object(trial, "PostgresUsage")).return_value
        self.commands = []
        self.probe.__enter__.side_effect = lambda: self.commands.append(["sampling"]) or self.probe
        self.probe.__exit__.side_effect = lambda *_: self.commands.append(["sampled"])
        self.info = dict(Id=CID, Image=IMAGE, Config=dict(Labels={trial._OWNER: "unique"}, User="postgres"),
                         HostConfig=dict(NetworkMode="none"),
                         Mounts=[dict(Type="volume", Name=VOLUME, Destination="/var/lib/postgresql", RW=True)])
        self.fail_operation = self.leftover = None

    def run_command(self, command, **options):
        self.assertEqual(command[:len(DOCKER)], DOCKER)
        self.assertEqual(options["env"], {})
        self.assertGreater(options["timeout"], 0)
        args = command[len(DOCKER):]
        self.commands.append(args)
        output = ""
        if args[0] == "create":
            if self.fail_operation == "create":
                raise subprocess.TimeoutExpired(command, 30)
            output = CID
        elif args[:2] == ["container", "inspect"]:
            self.assertEqual(args[2:], [CID])
            output = json.dumps([self.info])
        elif args[:2] == ["container", "ls"]:
            if args[-1] == f"label={trial._OWNER}=unique" or self.leftover == "container":
                output = CID
        elif args[:2] == ["volume", "ls"]:
            self.assertEqual(args[-1], "name=" + VOLUME)
            if self.leftover == "volume":
                output = VOLUME
        elif args[0] == "exec":
            self.assertEqual(args[:3], EXEC)
            if args[3] == self.fail_operation:
                return subprocess.CompletedProcess(command, 1, "", CID)
        return subprocess.CompletedProcess(command, 0, output, "")

    def test_isolated_start_restart_shutdown_and_cleanup(self):
        with trial.docker_cluster(DOCKER, IMAGE, {}) as (command, timings, restart, server):
            self.assertEqual(command, DOCKER + EXEC)
            self.assertIs(server, self.probe)
            self.assertFalse(timings["teardown_verified"])
            restart()
        first = self.commands[0]
        self.assertEqual(first, ["create", "--pull=never", "--network", "none", "--user", "postgres",
                                 "--init", "--entrypoint", "sleep", "--label",
                                 f"{trial._OWNER}=unique", IMAGE, "infinity"])
        controls = [a for a in self.commands if a[:4] == EXEC + ["pg_ctl"]]
        self.assertEqual([a[-1] for a in controls], ["start", "stop", "start", "stop"])
        self.assertEqual(controls[0], controls[2])
        self.assertIn("-h '' -p 5432 -k /tmp/nb", controls[0][-2])
        self.assertEqual(controls[1][-3:], ["-m", "fast", "stop"])
        self.assertEqual(sum(a[:4] == EXEC + ["sh"] for a in self.commands), 2)
        self.assertLess(self.commands.index(["sampling"]), self.commands.index(controls[0]))
        self.assertEqual(self.commands[-4:-2], [["sampled"], REMOVE])
        self.assertEqual(self.commands[-2][-1], "id=" + CID)
        self.assertEqual(self.commands[-1][-1], "name=" + VOLUME)
        self.assertTrue(timings["teardown_verified"])
        for phase in ("container", "init", "start", "stop", "cleanup"):
            self.assertIsInstance(timings[phase + "_ms"], float)

    def test_reject_unpinned_or_foreign_container(self):
        with self.assertRaises(ValueError), trial.docker_cluster(DOCKER, "postgres:18", {}):
            self.fail("Entered an unpinned container")
        self.assertFalse(self.commands)
        self.info["Config"]["Labels"] = {}
        with self.assertRaisesRegex(RuntimeError, "ownership"), trial.docker_cluster(DOCKER, IMAGE, {}):
            self.fail("Entered a foreign container")
        self.assertNotIn(REMOVE, self.commands)

    def test_refuse_unexpected_network_and_storage_before_start(self):
        for key, value in [("HostConfig", {"NetworkMode": "bridge"}), ("Mounts", [])]:
            with self.subTest(key=key), patch.dict(self.info, {key: value}):
                self.commands.clear()
                with self.assertRaisesRegex(RuntimeError, "isolation"), trial.docker_cluster(DOCKER, IMAGE, {}):
                    self.fail("Entered unexpected container")
                self.assertNotIn(["start", CID], self.commands)
                self.assertIn(REMOVE, self.commands)

    def test_cleanup_on_command_failure_and_create_timeout(self):
        for self.fail_operation in ("create", "initdb", "pg_ctl"):
            self.commands.clear()
            with self.subTest(operation=self.fail_operation), self.assertRaises(RuntimeError) as error, \
                    trial.docker_cluster(DOCKER, IMAGE, {}):
                self.fail("Unexpected success")
            self.assertNotIn(CID, str(error.exception))
            self.assertIn(REMOVE, self.commands)

    def test_cleanup_on_worker_error_and_detect_leaks(self):
        with self.assertRaisesRegex(ValueError, "worker"):
            with trial.docker_cluster(DOCKER, IMAGE, {}) as (_, timings, _, _):
                raise ValueError("worker failed")
        self.assertTrue(timings["teardown_verified"])
        for self.leftover in ("container", "volume"):
            with self.subTest(resource=self.leftover), self.assertRaisesRegex(RuntimeError, "survived"):
                with trial.docker_cluster(DOCKER, IMAGE, {}) as (_, timings, _, _):
                    pass
            self.assertFalse(timings["teardown_verified"])
