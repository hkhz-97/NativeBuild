"""Verify ownership and cleanup without starting a database."""
from contextlib import ExitStack
import os
from pathlib import Path
import signal
import unittest
from unittest.mock import patch

import handoff_cluster as driver


class ClusterTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(driver, "_tool", side_effect=lambda name: Path("/bin") / name))
        stack.enter_context(patch.object(driver, "_version", return_value="18.7"))
        self.init = stack.enter_context(patch.object(driver.sp, "run"))
        self.launch = stack.enter_context(patch.object(driver.sp, "Popen"))
        self.ready = stack.enter_context(patch.object(driver, "ready"))
        self.server = self.launch.return_value
        self.server.pid = 42
        self.server.poll.return_value = None
        self.server.wait.return_value = 0

    def assert_clean(self):
        self.server.send_signal.assert_called_once_with(signal.SIGINT)
        self.server.wait.assert_called_once()
        self.assertFalse(self.launch.call_args.kwargs["cwd"].exists())

    def test_ambient_settings_rejected_before_init(self):
        for key in ("DATABASE_URL", "MIGRATION_DATABASE_URL", "PGHOST", "PGOPTIONS", "NATIVEBUILD_PGDATA"):
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}):
                with self.assertRaisesRegex(RuntimeError, "ambient"), driver.cluster():
                    self.fail("Entered a cluster with inherited database settings")
        self.init.assert_not_called()
        self.launch.assert_not_called()

    def test_startup_failure_stops_owned_process(self):
        self.ready.side_effect = RuntimeError("readiness failed")
        with self.assertRaisesRegex(RuntimeError, "readiness failed"), driver.cluster():
            self.fail("Entered an unready cluster")
        self.assert_clean()

    def test_worker_failure_preserves_exception_and_checks_teardown(self):
        with self.assertRaisesRegex(ValueError, "worker failed"):
            with driver.cluster() as (env, timings):
                self.assertEqual(env["NATIVEBUILD_PGPID"], "42")
                self.assertEqual(Path(env["PGHOST"]), self.launch.call_args.kwargs["cwd"])
                self.assertFalse(timings["teardown_verified"])
                raise ValueError("worker failed")
        self.assert_clean()
        self.assertTrue(timings["teardown_verified"])

    def test_already_exited_process_is_never_signalled(self):
        self.server.poll.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "before shutdown"):
            with driver.cluster() as (_, timings):
                pass
        self.server.send_signal.assert_not_called()
        self.assertFalse(timings["teardown_verified"])
        self.assertFalse(self.launch.call_args.kwargs["cwd"].exists())
