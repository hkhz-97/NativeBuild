"""Exercise opt-in dependency handshakes without a real cache, SSH or builds."""
from contextlib import contextmanager
import hashlib
import io
import os
from pathlib import Path
import pwd
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import app_worker
from test_app_worker import frame


PROBE = b"dependencies\n"
ARCHIVE = b"reviewed archive"
EXPECTED = hashlib.sha256(ARCHIVE).hexdigest()
UPLOAD = frame(b"gzip")


class DependencyWorkerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.cache = self.root / "cache"
        self.store = Mock()
        self.store.cache_directory.return_value = self.cache
        self.store.snapshot.side_effect = self.snapshot
        self.hit = False
        self.bundle = Mock(DEPENDENCIES_SHA256=EXPECTED, MAX_COMPRESSED=4, MAX_EXPANDED=64)
        self.bundle.restore_dependencies.return_value = self.root / "source"
        self.app, self.result = Mock(), Mock()
        self.result.validate.return_value = "verified"
        self.sent = []

    @contextmanager
    def snapshot(self, cache, root, expected, maximum):
        self.assertEqual((cache, root, expected, maximum), (self.cache, self.root, EXPECTED, 64))
        with io.BytesIO(ARCHIVE if self.hit else b"") as payload:
            yield payload, self.hit

    def request(self, data, enabled=True, *, cache_only=False):
        modules = dict(app_bundle=self.bundle, dependency_store=self.store,
                       quick_app=self.app, app_result=self.result)
        with patch.dict(sys.modules, modules), patch.dict(os.environ), \
                patch.object(pwd, "getpwuid", return_value=Mock(pw_dir=str(self.root))), \
                patch.object(tempfile, "tempdir", None), patch.object(app_worker.signal, "alarm") as alarm:
            app_worker.requests(self.root, io.BytesIO(data), self.sent.append,
                                dependency_cache=enabled, cache_only=cache_only)
        return [entry.args[0] for entry in alarm.call_args_list]

    def test_waiting_for_other_probes_does_not_consume_upload_deadline(self):
        timeout = app_worker.TRANSFER_SECONDS
        alarms = self.request(PROBE + UPLOAD + b"one\nquit\n")
        self.assertIn(2 * timeout, alarms)
        self.assertEqual(alarms[alarms.index(2 * timeout) + 1], timeout)
        self.assertEqual(alarms[-4:], [3 * timeout, 0, timeout, 0])

    def check_probe(self, hit):
        self.store.cache_directory.assert_called_once_with(self.root)
        reply = self.sent[0]
        self.assertEqual(set(reply), {"dependencies", "hit", "cache_ms", "restore_ms"})
        self.assertEqual(reply["dependencies"], EXPECTED)
        self.assertIs(reply["hit"], hit)
        self.assertGreaterEqual(reply["cache_ms"], 0)
        self.assertGreaterEqual(reply["restore_ms"], 0)
        if not hit:
            self.assertEqual(reply["restore_ms"], 0)

    def test_require_exact_probe_and_explicit_opt_in_before_cache_access(self):
        self.request(b"quit\n")
        self.request(b"")
        with self.assertRaises(ValueError):
            self.request(PROBE, enabled=False)
        for header in (UPLOAD, b"one\n", b"dependencies", b"dependencies /other\n"):
            with self.subTest(header=header), self.assertRaises(ValueError):
                self.request(header)
        self.assertFalse(self.store.mock_calls)
        self.assertFalse(self.sent)
        self.app.run.assert_not_called()

    def test_hit_materializes_before_ack_and_runs_without_upload(self):
        def materialize(payload):
            self.assertFalse(self.sent)
            self.assertEqual(payload.read(), ARCHIVE)
            return self.root / "source"

        self.hit = True
        self.bundle.restore_dependencies.side_effect = materialize
        self.request(PROBE + b"one\nthree\nquit\n")
        self.check_probe(True)
        self.assertEqual(self.sent[1:], [["verified"], ["verified"] * 3])
        self.app.run.assert_called_with(self.root / "nativebuild", self.root / "source")
        self.bundle.decode_dependencies.assert_not_called()
        self.store.publish.assert_not_called()
        self.assertTrue(self.bundle.restore_dependencies.call_args.args[0].closed)

    def test_miss_publishes_rewound_verified_archive_before_upload_ack(self):
        def decode(staged, payload):
            self.check_probe(False)
            self.assertEqual(staged.read(), b"gzip")
            payload.write(ARCHIVE)
            payload.seek(0)

        def materialize(payload):
            self.assertEqual(payload.read(), ARCHIVE)
            return self.root / "source"

        def publish(cache, payload, expected, maximum):
            self.assertEqual((cache, expected, maximum), (self.cache, EXPECTED, 64))
            self.bundle.restore_dependencies.assert_called_once_with(payload)
            self.assertEqual(payload.read(), ARCHIVE)
            self.assertEqual(len(self.sent), 1)

        self.bundle.decode_dependencies.side_effect = decode
        self.bundle.restore_dependencies.side_effect = materialize
        self.store.publish.side_effect = publish
        self.request(PROBE + UPLOAD + b"one\n")
        self.store.publish.assert_called_once()
        self.assertEqual(self.sent[1]["payload"], hashlib.sha256(b"gzip").hexdigest())
        self.assertGreaterEqual(self.sent[1]["restore_ms"], 0)
        self.assertEqual(self.sent[2:], [["verified"]])
        self.bundle.restore.assert_not_called()

    def test_miss_allows_disconnect_but_refuses_second_probe_or_invalid_upload(self):
        self.request(PROBE)
        self.request(PROBE + b"quit\n")
        for data in (PROBE, b"one\n", frame(b"large"), UPLOAD[:-1], UPLOAD[:-1] + b"x"):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.request(PROBE + data)
        self.bundle.decode_dependencies.assert_not_called()
        self.store.publish.assert_not_called()
        self.app.run.assert_not_called()

    def test_unsafe_cache_cannot_fall_back_to_upload(self):
        self.store.snapshot.side_effect = ValueError("unsafe slot")
        with self.assertRaisesRegex(ValueError, "unsafe slot"):
            self.request(PROBE + UPLOAD + b"one\n")
        self.assertFalse(self.sent)
        self.bundle.decode_dependencies.assert_not_called()
        self.store.publish.assert_not_called()
        self.app.run.assert_not_called()

    def test_standalone_miss_can_only_quit(self):
        self.request(PROBE + b"quit\n", cache_only=True)
        self.check_probe(False)
        with self.assertRaises(ValueError):
            self.request(PROBE + UPLOAD, cache_only=True)
        with self.assertRaises(ValueError):
            self.request(UPLOAD, enabled=False, cache_only=True)
        self.store.publish.assert_not_called()
        self.bundle.decode_dependencies.assert_not_called()
        self.app.run.assert_not_called()

    def test_invalid_cached_content_never_acknowledged(self):
        self.hit = True
        self.bundle.restore_dependencies.side_effect = ValueError("invalid archive")
        with self.assertRaisesRegex(ValueError, "invalid archive"):
            self.request(PROBE + b"one\n")
        self.assertFalse(self.sent)
        self.store.publish.assert_not_called()
        self.app.run.assert_not_called()

    def test_failed_miss_aborts_before_ack_or_jobs(self):
        for failure in (self.bundle.decode_dependencies, self.bundle.restore_dependencies,
                        self.store.publish):
            self.sent.clear()
            failure.side_effect = ValueError("rejected")
            with self.subTest(stage=failure), self.assertRaisesRegex(ValueError, "rejected"):
                self.request(PROBE + UPLOAD + b"one\n")
            failure.side_effect = None
            failure.assert_called_once()
            self.assertEqual(len(self.sent), 1)
            if failure is not self.store.publish:
                self.store.publish.assert_not_called()
            self.app.run.assert_not_called()
