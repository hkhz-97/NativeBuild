"""Verify runtime negotiation and per-host transfers without processes or network access."""
import hashlib
import io
import json
from pathlib import Path
from queue import SimpleQueue
import shlex
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import measure
import worker


FILES = {name: name.encode() for name in worker.FILES}
TOOLS = {name: hashlib.sha256(FILES[name]).hexdigest() for name in ("nativebuild", "node")}


def members(root, missing):
    return ((name, data) for name, data in FILES.items() if name not in TOOLS or name in missing)


class AdmissionTests(unittest.TestCase):
    capacity = dict(logical_cores=8, idle_cores=6, available_bytes=4 * 2**30, load_1m=2)
    options = dict(application=True, runtime_cache=True, dependency_cache=True, admission_probe=True)

    def session(self):
        session = measure.Session(None)
        session.application = session.dependency_cache = session.admission_probe = True
        return session

    def test_only_cached_application_bootstraps_can_probe(self):
        for key in ("application", "runtime_cache", "dependency_cache", "mixed", "adaptive", "background"):
            options = dict(self.options)
            options[key] = not options.get(key, False)
            with self.subTest(key=key), self.assertRaises(ValueError):
                measure.command(None, **options)
        boot = measure.command(None, **self.options)
        compile(boot[-1], "<worker>", "exec")
        self.assertIn("def snapshot(", boot[-1])
        self.assertIn("snapshot, None, application=True)", boot[-1])
        self.assertNotIn("def snapshot(", measure.command(None, **dict(self.options, admission_probe=False))[-1])
        with patch.object(measure.subprocess, "Popen") as start:
            self.session().launch(True)
        self.assertEqual(start.call_args.args[0], boot)

    def test_declined_peer_can_acknowledge_cleanup_without_a_bundle(self):
        for missing in ([], ["node"]):
            session = self.session()
            response = dict(missing=missing, capacity=dict(self.capacity, sample_ms=50))
            process = Mock()
            process.wait.return_value = 0
            with patch.object(measure.subprocess, "Popen", return_value=process), \
                    patch.object(measure, "elapsed", return_value=80), \
                    patch.object(session, "exchange", side_effect=[response, {"clean": True}]) as exchange:
                report = session.probe_application(TOOLS)
                self.assertEqual(report, dict(missing=missing, reading=dict(response["capacity"], rtt_ms=30)))
                self.assertEqual(json.loads(exchange.call_args.args[0]), TOOLS)
                self.assertTrue(session.ready)
                if missing:
                    with self.assertRaises(ValueError):
                        session.start(None)
                session.close()
                self.assertEqual(exchange.call_args.args[0], b"quit\n")
            process.stdin.close.assert_called_once()
            process.stdout.close.assert_called_once()

    def test_start_requires_fresh_complete_inventory_and_waits_for_bundle_ack(self):
        session = self.session()
        response = dict(missing=[], capacity=dict(self.capacity, sample_ms=0))
        digest = hashlib.sha256(b"runner").hexdigest()
        stream = SimpleQueue()
        stream.put(b"frame")
        stream.put(digest)
        with patch.object(measure.subprocess, "Popen"), patch.object(session, "write") as write, \
                patch.object(session, "exchange", side_effect=[response, {"ready": digest}]) as exchange:
            with self.assertRaises(ValueError):
                session.start(stream)
            session.probe_application(TOOLS)
            with self.assertRaises(ValueError):
                session.probe_application(TOOLS)
            for missing in (None, ("node",)):
                with self.assertRaises(ValueError):
                    measure.provision([session], missing)
                write.assert_not_called()
            session.start(stream)
            self.assertEqual([c.args[0] for c in write.call_args_list], [b"start\n", b"frame"])
            self.assertEqual(exchange.call_args.args[0], bytes(4) + digest.encode())
            self.assertTrue(session.ready)
            with self.assertRaises(ValueError):
                session.start(stream)

    def test_bad_inventory_or_capacity_never_allows_start(self):
        reply = dict(missing=[], capacity=dict(self.capacity, sample_ms=0))
        for invalid in (None, {}, {"missing": []}, dict(reply, extra=True),
                        dict(reply, missing=["node", "node"]), dict(reply, missing=["unknown"]),
                        dict(reply, capacity=dict(self.capacity, sample_ms=999999)),
                        dict(reply, capacity=dict(self.capacity, sample_ms=0, idle_cores=9))):
            session = self.session()
            with self.subTest(reply=invalid), patch.object(measure.subprocess, "Popen"), \
                    patch.object(session, "exchange", return_value=invalid):
                with self.assertRaises(ValueError):
                    session.probe_application(TOOLS)
                self.assertFalse(session.ready)
                with self.assertRaises(ValueError):
                    session.start(None)

    def test_worker_on_quit_or_eof_removes_workspace_and_never_accepts_files(self):
        for decision in (b"quit\n", b""):
            store = Mock()
            store.restore.return_value = False
            stream = io.BytesIO(json.dumps(TOOLS).encode() + b"\n" + decision)
            temp = tempfile.TemporaryDirectory()
            with patch.object(worker.platform, "system", return_value="Darwin"), \
                    patch.object(worker.platform, "machine", return_value="arm64"), \
                    patch.object(worker, "DEPENDENCY_CACHE", True), \
                    patch.object(worker.tempfile, "TemporaryDirectory", return_value=temp), \
                    patch.object(worker, "signal"), patch.object(worker.os, "umask"), \
                    patch.object(worker.os, "environ", {}), patch.object(worker.sys, "stdin", Mock(buffer=stream)), \
                    patch.object(worker, "read_bundle", side_effect=AssertionError), \
                    patch.object(worker, "send") as send:
                worker.serve(store, lambda: self.capacity, application=True)
            inventory, clean = [c.args[0] for c in send.call_args_list]
            self.assertGreaterEqual(inventory["capacity"].pop("sample_ms"), 0)
            self.assertEqual(inventory, dict(missing=list(TOOLS), capacity=self.capacity))
            self.assertEqual(clean, {"clean": True})
            self.assertFalse(Path(temp.name).exists())
            store.publish.assert_not_called()

    def test_worker_requires_both_hits_and_exact_start(self):
        for decision, cached in ((b"start\n", False), (b"start", True), (b"start \n", True),
                                 (b"one\n", True), (b"start\n", True)):
            store = Mock()
            store.restore.return_value = cached
            stream = io.BytesIO(json.dumps(TOOLS).encode() + b"\n" + decision)
            with self.subTest(decision=decision, cached=cached), patch.object(worker, "send"), \
                    patch.object(worker, "read_bundle", return_value=(b"data", "digest")) as read, \
                    patch.object(worker, "unpack") as unpack:
                if cached and decision == b"start\n":
                    digest = worker.receive(None, stream, store, admission=lambda: self.capacity)
                    self.assertEqual(digest, "digest")
                    unpack.assert_called_once_with(None, b"data", list(TOOLS))
                else:
                    with self.assertRaises(ValueError):
                        worker.receive(None, stream, store, admission=lambda: self.capacity)
                    read.assert_not_called()
                store.publish.assert_not_called()


class Reader:
    def __init__(self, missing):
        self.missing = missing
        self.interrupted = False

    def probe(self, identities):
        self.identities = identities
        return self.missing

    def start(self, stream):
        data = io.BytesIO()
        while True:
            frame = stream.get(timeout=2)
            if frame is None:
                self.interrupted = True
                return 0
            if isinstance(frame, str):
                data.write(bytes(4) + frame.encode("ascii"))
                break
            data.write(frame)
        data.seek(0)
        self.payload, _ = worker.read_bundle(data)
        return 1


class CacheProtocolTests(unittest.TestCase):
    def test_controller_and_peer_launch_the_same_worker(self):
        for enabled in (False, True):
            local = measure.command(None, enabled)
            peer = measure.command("guest@100.64.0.1", enabled)
            self.assertEqual(shlex.split(peer[-1]), local)
            compile(local[-1], "<worker>", "exec")
            self.assertEqual("NativeBuildFleet-v1" in local[-1], enabled)

    def check_transfers(self, misses):
        sessions = [Reader(missing) for missing in misses]
        with patch.object(measure, "identities", return_value=TOOLS), \
                patch.object(measure, "members", side_effect=members) as package:
            report = measure.provision_cached(sessions)
        self.assertTrue(report["setup_includes_pack"])
        self.assertEqual(report["cache_misses"], [list(m) for m in misses])
        self.assertEqual(report["host_bundle_bytes"], [len(s.payload) for s in sessions])
        self.assertEqual(package.call_count, len(set(misses)))
        for session in sessions:
            self.assertEqual(session.identities, TOOLS)
            with tarfile.open(fileobj=io.BytesIO(session.payload), mode="r:gz") as archive:
                expected = dict(members(measure.ROOT, session.missing))
                self.assertCountEqual(archive.getnames(), expected.keys())
                for name, data in expected.items():
                    self.assertEqual(archive.extractfile(name).read(), data)

    def test_only_missing_tools_travel_with_each_fresh_fixture(self):
        self.check_transfers([("node",), (), ("nativebuild",)])
        self.check_transfers([(), tuple(TOOLS), ()])

    def test_all_hits_share_one_fixture_archive(self):
        self.check_transfers([(), (), ()])

    def test_interrupted_packaging_unblocks_every_sender(self):
        sessions = [Reader(()) for _ in range(3)]
        with patch.object(measure, "identities", return_value=TOOLS), \
                patch.object(measure, "members", side_effect=ValueError("input changed")), \
                self.assertRaisesRegex(ValueError, "input changed"):
            measure.provision_cached(sessions)
        self.assertTrue(all(s.interrupted for s in sessions))

    def test_probe_sends_only_tool_identities_and_accepts_valid_misses(self):
        for missing in ([], ["nativebuild"], ["node"], list(TOOLS)):
            session = measure.Session(None)
            with patch.object(session, "launch") as launch, \
                    patch.object(session, "exchange", return_value={"missing": missing}) as send:
                self.assertEqual(session.probe(TOOLS), tuple(missing))
            launch.assert_called_once_with(True)
            request = send.call_args.args[0]
            self.assertTrue(request.endswith(b"\n"))
            self.assertEqual(json.loads(request), TOOLS)

    def test_probe_rejects_unexpected_or_ambiguous_misses(self):
        invalid = [None, [], {}, {"missing": [], "other": 1}]
        invalid.extend({"missing": value} for value in (
            None, "node", {}, [False], [[]], ["shell"], ["../node"], ["node", "node"]))
        for reply in invalid:
            session = measure.Session(None)
            with self.subTest(reply=reply), patch.object(session, "launch"), \
                    patch.object(session, "exchange", return_value=reply), \
                    self.assertRaises(ValueError):
                session.probe(TOOLS)

    def test_cli_requires_explicit_cache_opt_in(self):
        for flags in ([], ["--runtime-cache"]):
            with patch.object(sys, "argv", ["measure.py", "--loopback", *flags]), \
                    patch.object(measure, "compare", autospec=True, return_value={}) as compare, \
                    patch("sys.stdout", io.StringIO()):
                measure.main()
            compare.assert_called_once()
            self.assertIs(compare.call_args.kwargs["runtime_cache"], bool(flags))
