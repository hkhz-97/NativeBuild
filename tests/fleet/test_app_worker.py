"""Exercise the application protocol without connections, installed tools or builds."""
import hashlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

import app_bundle
import app_worker
import measure
import worker


def frame(payload):
    return (f"app {len(payload)}\n".encode() + payload
            + hashlib.sha256(payload).hexdigest().encode("ascii"))


class PayloadTests(unittest.TestCase):
    def test_exact_limit_rewinds_binary_payload_and_leaves_next_command(self):
        payload = bytes(range(256)) * 4096 + b"\x00\nlast"
        stream = io.BytesIO(frame(payload) + b"one\n")
        target = io.BytesIO()
        digest = app_worker.receive_payload(stream, target, stream.readline(), len(payload))
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(target.read(), payload)
        self.assertEqual(stream.read(), b"one\n")

    def test_invalid_length_and_oversize_fail_before_reading(self):
        for header in (b"", b"app 0\n", b"app 01\n", b"app -1\n", b"app +1\n",
                       b"app 1", b"app 1\r\n", b"app 1\none\n", b"app 1000000000\n",
                       b"app 6\n", b"one\n"):
            source, target = io.BytesIO(b"unread"), io.BytesIO()
            with self.subTest(header=header), self.assertRaises(ValueError):
                app_worker.receive_payload(source, target, header, 5)
            self.assertEqual(source.tell(), 0)
            self.assertEqual(target.getvalue(), b"")

    def test_truncated_body_or_trailer_and_changed_bytes(self):
        header = b"app 3\n"
        data = frame(b"abc")[len(header):]
        for size in range(len(data)):
            with self.subTest(size=size), self.assertRaises(ValueError):
                app_worker.receive_payload(io.BytesIO(data[:size]), io.BytesIO(), header, 3)
        for bad in (b"x" + data[1:], b"abc" + b"0" * 64, b"abc" + b"\xff" * 64):
            with self.assertRaises(ValueError):
                app_worker.receive_payload(io.BytesIO(bad), io.BytesIO(), header, 3)


class RequestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.bundle = Mock(MAX_COMPRESSED=8)
        self.bundle.restore.return_value = self.root / "source"
        self.app, self.result = Mock(), Mock()
        self.app.run.return_value = "raw"
        self.result.validate.return_value = "verified"
        self.sent = []

    def request(self, data):
        modules = dict(app_bundle=self.bundle, quick_app=self.app, app_result=self.result)
        with patch.dict(sys.modules, modules), patch.dict(os.environ), \
                patch.object(tempfile, "tempdir", None), patch.object(app_worker.signal, "alarm"):
            app_worker.requests(self.root, io.BytesIO(data), self.sent.append)

    def test_fixed_sizes_and_validated_results_only(self):
        self.request(frame(b"app") + b"one\nthree\nthree\none\nquit\none\n")
        self.bundle.restore.assert_called_once()
        self.assertEqual(self.sent[0]["payload"], hashlib.sha256(b"app").hexdigest())
        self.assertGreaterEqual(self.sent[0]["restore_ms"], 0)
        self.assertEqual(self.sent[1:], [["verified"] * n for n in (1, 3, 3, 1)])
        self.assertEqual(self.app.run.call_args_list,
                         [call(self.root / "nativebuild", self.root / "source")] * 8)
        self.assertEqual(self.result.validate.call_args_list, [call("raw")] * 8)

    def test_refuse_third_batch_of_either_size(self):
        for command, width in ((b"one\n", 1), (b"three\n", 3)):
            self.app.run.reset_mock()
            self.sent.clear()
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.request(frame(b"app") + command * 3)
            self.assertEqual(self.app.run.call_count, 2 * width)
            self.assertEqual(len(self.sent), 3)

    def test_unknown_commands_never_start_jobs(self):
        for command in (b"one", b"ONE\n", b"two\n", b"one 3\n", b"capacity\n", b"app 1\n",
                        b'{"workload":"tiny","jobs":[1],"slots":1}\n'):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.request(frame(b"app") + command)
            with self.assertRaises(ValueError):
                app_worker.batch(command, self.fail)
        self.app.run.assert_not_called()

    def test_no_restore_before_verified_transfer(self):
        self.request(b"quit\n")
        self.request(b"")
        for data in (b"one\n", frame(b"app")[:-1], frame(b"too large")):
            with self.assertRaises(ValueError):
                self.request(data)
        self.assertFalse(self.sent)
        self.bundle.restore.assert_not_called()
        self.app.run.assert_not_called()

    def test_validation_failure_aborts_batch_before_reply(self):
        self.result.validate.side_effect = ValueError("invalid result")
        with self.assertRaisesRegex(ValueError, "invalid result"):
            self.request(frame(b"app") + b"three\none\n")
        self.assertEqual(len(self.sent), 1)


class BootstrapTests(unittest.TestCase):
    def test_dependency_cache_is_exclusive_to_the_application_protocol(self):
        with self.assertRaises(ValueError):
            measure.command(None, dependency_cache=True)
        with self.assertRaises(ValueError):
            measure.package(io.BytesIO(), dependency_cache=True)
        for runtime in (False, True):
            boot = measure.command(None, runtime, application=True, dependency_cache=True)[-1]
            compile(boot, "<worker>", "exec")
            self.assertIn(f"FILES = {worker.TOOLS + app_worker.modules(True)!r}", boot)
            self.assertIn("DEPENDENCY_CACHE = True", boot)
            self.assertNotIn("DEPENDENCY_CACHE = True", measure.command(None, runtime, application=True)[-1])

    def test_cached_inventory_includes_only_reviewed_sources_and_fixed_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in app_worker.modules(True):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"on disk")
            sources = {n: b"reviewed" for n in app_bundle.fixture.SOURCES}
            sources["unrelated"] = b"ignored"
            with patch.object(measure, "tool_paths", return_value={n: root / n for n in worker.TOOLS}), \
                    patch.object(app_bundle, "reviewed_sources", return_value=sources):
                files = dict(measure.members(root, (), application=True, dependency_cache=True))
            fixed = app_worker.MODULES + ("tests/fleet/runtime_store.py", "tests/fleet/dependency_store.py")
            expected = {name: b"on disk" for name in fixed}
            expected.update({"fixtures/quick-app/" + n: b"reviewed" for n in app_bundle.fixture.SOURCES})
            self.assertEqual(files, expected)

    def test_bootstrap_limits_app_workers_to_their_own_inventory(self):
        files = worker.TOOLS + app_worker.MODULES
        self.assertEqual(len(files), len(set(files)))
        self.assertIn("tools/quick_app.py", files)
        self.assertNotIn("tests/fleet/job.py", files)
        self.assertFalse(any(name.startswith("fixtures/") for name in files))
        for cached in (False, True):
            app = measure.command(None, runtime_cache=cached, application=True)[-1]
            ordinary = measure.command(None, runtime_cache=cached)[-1]
            compile(app, "<app worker>", "exec")
            self.assertIn(f"FILES = {files!r}", app)
            self.assertTrue(app.endswith("application=True)"))
            self.assertNotIn("tools/quick_app.py", ordinary)
            self.assertTrue(ordinary.endswith("application=False)"))

    def test_members_exclude_unrelated_files_and_cached_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in (*worker.FILES, *app_worker.MODULES, "unrelated.txt"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(name.encode())
            tools = {name: root / name for name in worker.TOOLS}
            pins = {Path(n).name: hashlib.sha256(n.encode()).hexdigest()
                    for n in worker.FILES if n.startswith("fixtures/")}
            with patch.object(measure, "tool_paths", return_value=tools), \
                    patch.object(measure, "NODE_SHA256", hashlib.sha256(b"node").hexdigest()), \
                    patch.dict(measure.job.FILES, pins):
                for missing in (worker.TOOLS, ("node",), ()):
                    for application in (False, True):
                        inventory = app_worker.MODULES if application else worker.FILES
                        expected = [n for n in inventory if n not in worker.TOOLS]
                        actual = measure.members(root, missing, application=application)
                        self.assertCountEqual([n for n, _ in actual], [*missing, *expected])

    def test_no_mixed_or_adaptive_application_bootstrap(self):
        for options in (dict(mixed=True), dict(adaptive=True), dict(background=True),
                        dict(adaptive=True, background=True)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                measure.command(None, application=True, **options)

    def test_incompatible_package_rejected_before_streaming(self):
        output = io.BytesIO()
        with patch.object(measure, "members", side_effect=AssertionError), \
                patch.object(measure, "mixed_members", side_effect=AssertionError), \
                self.assertRaises(ValueError):
            measure.package(output, mixed=True, application=True)
        self.assertEqual(output.getvalue(), b"")
