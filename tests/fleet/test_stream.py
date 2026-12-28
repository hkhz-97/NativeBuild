"""Exercise the bundle framing protocol in memory, without launching workers."""
import hashlib
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import runtime_store
from test_measure import bundle as archive
import worker


def bundle(*chunks):
    frames = b"".join(len(chunk).to_bytes(4, "big") + chunk for chunk in chunks)
    digest = hashlib.sha256(b"".join(chunks)).hexdigest().encode("ascii")
    return frames + bytes(4) + digest


class BundleStreamTests(unittest.TestCase):
    def test_multiple_binary_frames_leave_next_request_unread(self):
        parts = (b"a\x00\n", bytes(range(256)), b"last")
        payload = b"".join(parts)
        next_request = b'{"workload":"tiny","jobs":[1],"slots":1}\n'
        stream = io.BytesIO(bundle(*parts) + next_request)
        data, digest = worker.read_bundle(stream)
        self.assertIsInstance(data, bytes)
        self.assertEqual(data, payload)
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(stream.read(), next_request)

    def test_every_truncation_is_rejected(self):
        # Includes partial length words, short frames, absent terminator and short trailer.
        encoded = bundle(b"one", b"second")
        for size in range(len(encoded)):
            with self.subTest(size=size), self.assertRaises(ValueError):
                worker.read_bundle(io.BytesIO(encoded[:size]))

    def test_invalid_or_mismatched_trailer(self):
        frames = bundle(b"one", b"two")[:-64]
        for trailer in (b"0" * 64, b"x" * 64, b"\xff" * 64,
                        hashlib.sha256(b"two").hexdigest().encode("ascii")):
            with self.subTest(trailer=trailer), self.assertRaises(ValueError):
                worker.read_bundle(io.BytesIO(frames + trailer))

    def test_empty_bundle_with_correct_digest_is_rejected(self):
        with self.assertRaises(ValueError):
            worker.read_bundle(io.BytesIO(bundle()))

    @patch.object(worker, "MAX_BYTES", 5)
    def test_limit_applies_to_the_sum_of_payloads(self):
        for encoded in (bundle(b"12345"), bundle(b"1", b"23", b"45")):
            data, _ = worker.read_bundle(io.BytesIO(encoded))
            self.assertEqual(data, b"12345")
        for encoded in (bundle(b"123456"), bundle(b"123", b"456")):
            with self.subTest(encoded=encoded), self.assertRaises(ValueError):
                worker.read_bundle(io.BytesIO(encoded))

    @patch.object(worker, "MAX_BYTES", 5)
    def test_oversized_lengths_rejected_before_body_read(self):
        for size in (6, 0xFFFFFFFF):
            stream = io.BytesIO(size.to_bytes(4, "big") + b"unread")
            with self.subTest(size=size), self.assertRaises(ValueError):
                worker.read_bundle(stream)
            self.assertEqual(stream.tell(), 4)


class CachedWorkerTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name).resolve()
        self.cache = runtime_store.cache_directory(self.home)
        self.identity = {k: hashlib.sha256(b"abc").hexdigest() for k in worker.TOOLS}

    def receive(self, expected, names):
        payload = json.dumps(expected).encode() + b"\n" + bundle(archive(names))
        account = SimpleNamespace(pw_dir=str(self.home))
        with tempfile.TemporaryDirectory(dir=self.home) as directory, \
                patch.object(worker.pwd, "getpwuid", return_value=account), \
                patch.object(worker, "send") as send:
            root = Path(directory)
            worker.receive(root, io.BytesIO(payload), runtime_store)
            for name in worker.FILES:
                self.assertEqual((root / name).read_bytes(), b"abc")
            return send.call_args.args[0]["missing"]

    def test_partial_refill_and_cold_and_warm_inventory(self):
        self.assertEqual(self.receive(self.identity, worker.FILES), list(worker.TOOLS))
        self.assertEqual({p.name for p in self.cache.iterdir()}, set(worker.TOOLS))
        fixture = [n for n in worker.FILES if n not in worker.TOOLS]
        self.assertEqual(self.receive(self.identity, fixture), [])
        (self.cache / "nativebuild").write_bytes(b"bad")
        self.assertEqual(self.receive(self.identity, ["nativebuild", *fixture]), ["nativebuild"])
        self.assertEqual(self.receive(self.identity, fixture), [])
        with self.assertRaises(ValueError):
            self.receive(self.identity, worker.FILES)
        with self.assertRaises(ValueError):
            self.receive(self.identity, fixture[1:])

    def test_manifest_and_tool_digests_are_required(self):
        for manifest in ({}, {"node": "0" * 64}, dict(self.identity, node=True),
                         dict(self.identity, extra="0" * 64), dict(self.identity, nativebuild="0" * 64)):
            with self.subTest(manifest=manifest), self.assertRaises(ValueError):
                self.receive(manifest, worker.FILES)
            self.assertEqual(list(self.cache.iterdir()), [])
