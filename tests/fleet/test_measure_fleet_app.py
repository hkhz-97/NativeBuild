"""Controller checks without SSH, tools or a prepared Next.js project."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import measure_fleet_app as driver
from test_app_result import example


PEERS = ["one@100.64.0.1", "two@100.64.0.2"]


class AppControllerTests(unittest.TestCase):
    def test_validate_peer_count_and_rounds_before_packaging(self):
        for peers, rounds in (([], 2), (PEERS, True), (PEERS, 3), (PEERS[:1], 1),
                              ([PEERS[0], "two@100.64.0.1"], 1), ([PEERS[0], "invalid"], 1)):
            with self.subTest(peers=peers, rounds=rounds), \
                    patch.object(driver.app_bundle, "write", side_effect=AssertionError), \
                    self.assertRaises(ValueError):
                driver.compare(peers, rounds)

    def test_only_confirmed_uploads_can_run_jobs(self):
        session = driver.AppSession(None)
        session.write = Mock()
        digest = hashlib.sha256(b"sample").hexdigest()
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "app"
            file.write_bytes(b"sample")
            ack = dict(payload=digest, restore_ms=0)
            for reply in (dict(ack, payload="bad"), dict(ack, restore_ms=True),
                          dict(ack, restore_ms=-1), dict(ack, extra=0), {}):
                with patch.object(session, "exchange", return_value=reply), self.assertRaises(ValueError):
                    session.upload(file)
            with patch.object(session, "exchange", return_value=ack) as send:
                self.assertEqual(session.upload(file)["restore_ms"], 0)
                self.assertEqual(send.call_args.args[0], digest.encode())
            self.assertFalse(session.pending)

    def test_check_result_inventory_and_evidence(self):
        session = driver.AppSession(None)
        for reply in ([], [example()] * 3, [dict(example(), http_checks=1)], [None]):
            with patch.object(session, "exchange", return_value=reply), self.assertRaises(ValueError):
                session.verify(b"one\n")
        with patch.object(session, "exchange", return_value=[example()] * 3):
            self.assertEqual(len(session.verify(b"three\n")), 3)
        with patch.object(session, "exchange", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            session.verify(b"one\n")
        self.assertTrue(session.pending)

    def test_require_exact_pin_hit_and_bounded_times(self):
        session = driver.AppSession(None)
        ack = dict(dependencies=driver.app_bundle.DEPENDENCIES_SHA256,
                   hit=True, cache_ms=0, restore_ms=0)
        for reply in (dict(ack, dependencies="bad"), dict(ack, hit=1), dict(ack, cache_ms=True),
                      dict(ack, cache_ms=float("nan")), dict(ack, restore_ms=-1),
                      dict(ack, cache_ms=1, restore_ms=1), dict(ack, hit=False, restore_ms=0.1),
                      dict(ack, extra=0), {}, []):
            with self.subTest(reply=reply), patch.object(session, "exchange", return_value=reply), \
                    patch.object(driver.measure, "elapsed", return_value=0), self.assertRaises(ValueError):
                session.probe_dependencies()
        with patch.object(session, "exchange", return_value=ack) as send:
            self.assertTrue(session.probe_dependencies()["hit"])
            send.assert_called_once_with(b"dependencies\n", driver.app_worker.TRANSFER_SECONDS)

    def setUp(self):
        self.workers = [Mock() for _ in range(3)]
        for worker in self.workers:
            worker.verify.side_effect = lambda command: [example() for _ in range(driver.app_worker.COMMANDS[command])]
        self.paths = []

        def write(file):
            file.write(b"sample")
            self.paths.append(Path(file.name))

        for obj, name, kwargs in [(driver.app_bundle, "write", dict(side_effect=write)),
                                  (driver.measure, "provision_cached", dict(return_value={}))]:
            mock = patch.object(obj, name, **kwargs)
            self.addCleanup(mock.stop)
            mock.start()

    def test_balanced_routes_with_all_setup_charged_once(self):
        with patch.object(driver, "AppSession", side_effect=self.workers):
            report = driver.compare(PEERS, 2, True)
        rounds = report["rounds"]
        self.assertEqual([list(r) for r in rounds], [
            ["local", "distributed"], ["distributed", "local"]])
        for r in rounds:
            self.assertEqual(list(map(len, r["local"]["hosts"])), [3])
            self.assertEqual(list(map(len, r["distributed"]["hosts"])), [1, 1, 1])
        warm = sum(r["local"]["wall_ms"] - r["distributed"]["wall_ms"] for r in rounds)
        self.assertEqual(report["net_saving_ms"], warm - report["setup_ms"] - report["cleanup_ms"])
        for worker in self.workers:
            worker.upload.assert_called_once_with(self.paths[0])
            worker.probe_dependencies.assert_not_called()
            worker.close.assert_called_once()
        self.assertFalse(self.paths[0].exists())
        self.assertNotIn("dependency_cache", report)

    def test_only_misses_share_one_verified_payload(self):
        for hits in ([True] * 3, [True, False, True], [False] * 3):
            for worker, hit in zip(self.workers, hits):
                worker.reset_mock()
                worker.probe_dependencies.return_value = dict(
                    hit=hit, cache_ms=1, restore_ms=2 if hit else 0, elapsed_ms=3)
                worker.upload.return_value = dict(transfer_and_restore_ms=5, restore_ms=4)
            with self.subTest(hits=hits), patch.object(driver, "AppSession", side_effect=self.workers), \
                    patch.object(driver.app_bundle, "reviewed_sources"), \
                    patch.object(driver.app_bundle, "write_dependencies",
                                 side_effect=lambda f: f.write(b"deps")) as pack, \
                    patch.object(driver.measure, "provision", return_value={}):
                report = driver.compare(PEERS, dependency_cache=True)
            driver.app_bundle.write.assert_not_called()
            self.assertEqual(pack.call_count, int(not all(hits)))
            self.assertEqual(report["app_bytes"], 0 if all(hits) else 4)
            if all(hits):
                self.assertEqual(report["app_pack_ms"], 0)
            cache = report["dependency_cache"]
            self.assertEqual(cache["hits"], hits)
            self.assertEqual(cache["sent_bytes"], [0 if hit else 4 for hit in hits])
            for worker, hit, upload in zip(self.workers, hits, report["uploads"]):
                self.assertTrue(worker.dependency_cache)
                self.assertEqual(worker.upload.call_count, int(not hit))
                self.assertEqual(upload["transfer_and_restore_ms"], 3 if hit else 8)
                self.assertEqual(upload["restore_ms"], 2 if hit else 4)
                worker.close.assert_called_once()

    def test_invalid_sources_abort_before_connecting(self):
        with patch.object(driver.app_bundle, "reviewed_sources", side_effect=ValueError), \
                self.assertRaises(ValueError):
            driver.compare(PEERS, runtime_cache=True, dependency_cache=True)
        driver.measure.provision_cached.assert_not_called()

    def test_probe_or_pack_failure_closes_every_worker_before_any_build(self):
        for failure in ("probe", "pack"):
            for worker in self.workers:
                worker.reset_mock()
                worker.probe_dependencies.return_value = dict(
                    hit=False, cache_ms=1, restore_ms=0, elapsed_ms=1)
            self.workers[1].probe_dependencies.side_effect = ValueError if failure == "probe" else None
            with patch.object(driver, "AppSession", side_effect=self.workers), \
                    patch.object(driver.app_bundle, "reviewed_sources"), \
                    patch.object(driver.app_bundle, "write_dependencies", side_effect=ValueError) as pack, \
                    self.assertRaises(ValueError):
                driver.compare(PEERS, runtime_cache=True, dependency_cache=True)
            self.assertEqual(pack.call_count, int(failure == "pack"))
            for worker in self.workers:
                worker.upload.assert_not_called()
                worker.verify.assert_not_called()
                worker.close.assert_called_once()

    def test_one_failed_upload_aborts_all_builds_and_closes_every_worker(self):
        self.workers[1].upload.side_effect = ValueError("invalid")
        with patch.object(driver, "AppSession", side_effect=self.workers), \
                self.assertRaisesRegex(ValueError, "invalid"):
            driver.compare(PEERS, 1, True)
        for worker in self.workers:
            worker.verify.assert_not_called()
            worker.close.assert_called_once()
        self.assertFalse(self.paths[0].exists())
