"""Check the direct local application path without tools, caches, SSH or builds."""
from contextlib import ExitStack
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app_local as local
from test_app_result import example


class LocalSessionTests(unittest.TestCase):
    def test_isolated_worker_uses_fixed_script_and_checked_results(self):
        session = local.LocalAppSession()
        reply = [{"ready": local.app_bundle.MODULES_SHA256}, [example()] * 3, {"clean": True}]
        with patch.object(local.subprocess, "Popen") as launch, \
                patch.object(local.measure, "command", side_effect=AssertionError), \
                patch.object(session, "exchange", side_effect=reply) as exchange:
            launch.return_value.wait.return_value = 0
            with self.assertRaises(ValueError):
                session.verify(b"one\n")
            session.start()
            with self.assertRaises(ValueError):
                session.start()
            with self.assertRaises(ValueError):
                session.verify(b"dependencies\n")
            self.assertEqual(len(session.verify(b"three\n")), 3)
            session.close()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0], [
            "/usr/bin/python3", "-I", "-B", "-u", str(Path(local.__file__).resolve())])
        self.assertEqual(launch.call_args.kwargs["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        self.assertEqual([req.args[0] for req in exchange.call_args_list],
                         [b"prepare\n", b"three\n", b"quit\n"])

    def test_invalid_startup_cannot_authorize_jobs(self):
        session = local.LocalAppSession()
        with patch.object(local.subprocess, "Popen") as launch, \
                patch.object(session, "exchange", return_value={"ready": "wrong"}) as exchange:
            launch.return_value.wait.return_value = 0
            with self.assertRaises(ValueError):
                session.start()
            with self.assertRaises(ValueError):
                session.verify(b"one\n")
            session.close()
            exchange.assert_called_once()
            launch.return_value.stdin.close.assert_called_once()


class LocalWorkerTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.dict(os.environ, {"UNRELATED": "outside"}))
        stack.enter_context(patch.object(local.platform, "system", return_value="Darwin"))
        stack.enter_context(patch.object(local.platform, "machine", return_value="arm64"))
        stack.enter_context(patch.object(local.signal, "alarm"))
        stack.enter_context(patch.object(os, "umask"))
        stack.enter_context(patch.object(tempfile, "tempdir", None))
        self.tools = {"node": Path("/prepared/bin/node"), "nativebuild": Path("/release/nativebuild")}
        stack.enter_context(patch.object(local.measure, "tool_paths", return_value=self.tools))
        self.node = stack.enter_context(patch.object(local.measure, "verify"))
        self.fixture = stack.enter_context(patch.object(local.app_bundle, "fixture"))
        self.fixture.slot.return_value = Path("/prepared")
        self.fixture.modules_digest.return_value = local.app_bundle.MODULES_SHA256
        self.sources = stack.enter_context(patch.object(local.app_bundle, "reviewed_sources"))
        self.run = stack.enter_context(patch.object(local.app_worker, "run_batches"))
        self.sent = []

    def test_verified_installation_and_disposable_home(self):
        def run(root, stream, send, source, *, binary):
            self.assertEqual(self.sent, [{"ready": local.app_bundle.MODULES_SHA256}])
            self.assertEqual(stream.read(), b"three\nquit\n")
            self.assertEqual(source, Path("/prepared/app"))
            self.assertEqual(binary, self.tools["nativebuild"])
            self.assertTrue(root.is_dir())
            self.assertEqual(root.resolve(strict=True), root)
            self.assertEqual(str(root), tempfile.tempdir)
            self.assertEqual(os.environ["HOME"], str(root))
            self.assertEqual(os.environ["TMPDIR"], str(root))
            self.assertEqual(os.environ["PATH"], "/prepared/bin:/usr/bin:/bin")
            self.assertNotIn("UNRELATED", os.environ)
            (root / "scratch").touch()

        self.run.side_effect = run
        local.serve(io.BytesIO(b"prepare\nthree\nquit\n"), self.sent.append)
        self.run.assert_called_once()
        self.assertFalse(self.run.call_args.args[0].exists())
        self.node.assert_called_once_with(self.tools["node"])
        self.fixture.slot.assert_called_once_with(self.sources.return_value)
        self.fixture.validate.assert_called_once_with(Path("/prepared/app"))
        self.fixture.modules_digest.assert_called_once_with(Path("/prepared/app/node_modules"), content=True)
        self.assertEqual(self.sent[-1], {"clean": True})

    def test_bad_request_or_unreviewed_content_never_starts_a_job(self):
        for header in (b"", b"three\n", b"prepare /path\n"):
            with self.assertRaises(ValueError):
                local.serve(io.BytesIO(header), self.sent.append)
        self.node.assert_not_called()
        self.fixture.modules_digest.return_value = "wrong"
        with self.assertRaisesRegex(ValueError, "Unreviewed"):
            local.serve(io.BytesIO(b"prepare\n"), self.sent.append)
        self.run.assert_not_called()
        self.assertFalse(self.sent)

    def test_failed_batches_remove_the_private_root(self):
        self.run.side_effect = ValueError("invalid result")
        with self.assertRaisesRegex(ValueError, "invalid result"):
            local.serve(io.BytesIO(b"prepare\n"), self.sent.append)
        self.assertFalse(self.run.call_args.args[0].exists())
        self.assertEqual(self.sent, [{"ready": local.app_bundle.MODULES_SHA256}])
