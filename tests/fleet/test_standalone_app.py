"""Replay complete admission workflows without contacting another host."""
from contextlib import ExitStack
import subprocess
import sys
import unittest
from unittest.mock import Mock, call, patch

import app_local
import app_worker
import measure_fleet_app as driver
from test_app_result import example
from test_measure_fleet_app import PEERS
from test_planner import host


class StandaloneTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.local = Mock()
        self.local.start.return_value = 0
        self.local_class = stack.enter_context(patch.object(app_local, "LocalAppSession", return_value=self.local))
        self.peers = [Mock(), Mock()]
        self.remote = stack.enter_context(patch.object(driver, "AppSession", side_effect=self.peers))
        for peer in self.peers:
            peer.availability.return_value = dict(missing=[], reading=host())
            peer.probe_dependencies.return_value = dict(hit=True)
        for session in [self.local, *self.peers]:
            session.verify.side_effect = lambda command: [example()] * app_worker.COMMANDS[command]
        for name in ("write", "write_dependencies"):
            stack.enter_context(patch.object(driver.app_bundle, name, side_effect=AssertionError))
        self.review = stack.enter_context(patch.object(driver.app_bundle, "reviewed_sources"))
        self.sample = stack.enter_context(patch.object(driver.measure, "local_capacity", side_effect=host))
        self.identities = stack.enter_context(patch.object(driver.measure, "identities", return_value={}))
        self.provision = stack.enter_context(patch.object(driver.measure, "provision", return_value={}))

    def test_bad_arguments_and_changed_sources_stop_before_contact(self):
        for args in (([], 1), (PEERS[:1], 1), (PEERS * 2, 1), ([PEERS[0]] * 2, 1),
                     (PEERS, True), (PEERS, 3), (PEERS, 1, True, 1), (PEERS, 1, False, True, "fleet"),
                     (PEERS, 1, True, True, "remote")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                driver.standalone(*args)
        self.review.assert_not_called()
        self.review.side_effect = ValueError
        with self.assertRaises(ValueError):
            driver.standalone(PEERS, 2, True, True)
        self.local_class.assert_not_called()
        self.remote.assert_not_called()

    def test_short_local_or_uncached_run_never_opens_ssh(self):
        for args in ((PEERS, 1, True, True), (PEERS, 2, True, False), (PEERS, 2, False, True),
                     ([], 2, True, True, "local")):
            self.local.reset_mock()
            report = driver.standalone(*args)
            self.assertFalse(report["admission"]["contacted"])
            self.assertEqual(report["route"], "local")
            self.assertEqual(self.local.verify.call_args_list, [call(b"three\n")] * args[1])
            self.local.close.assert_called_once()
        self.remote.assert_not_called()
        self.identities.assert_not_called()
        self.provision.assert_not_called()

    def test_longer_run_contacts_only_two_peers_and_runs_one_job_per_mac(self):
        report = driver.standalone(PEERS, 2, True, True)
        self.assertEqual(report["route"], "distributed")
        self.assertEqual(report["jobs"], 6)
        self.assertEqual(self.remote.call_args_list, list(map(call, PEERS)))
        self.provision.assert_called_once_with(self.peers, missing=())
        self.assertEqual([list(map(len, r["hosts"])) for r in report["rounds"]], [[1, 1, 1]] * 2)
        for peer in self.peers:
            self.assertTrue(peer.admission_probe and peer.dependency_cache)
            peer.upload.assert_not_called()
        for session in [self.local, *self.peers]:
            session.close.assert_called_once()
            self.assertEqual(session.verify.call_args_list, [call(b"one\n")] * 2)

    def test_runtime_miss_declines_before_sending_the_bootstrap(self):
        self.peers[1].availability.return_value["missing"].append("node")
        self.check_declined("runtime-miss")
        self.provision.assert_not_called()

    def test_unavailable_peer_declines_before_sending_the_bootstrap(self):
        self.peers[0].availability.return_value = None
        self.check_declined("unavailable")
        self.provision.assert_not_called()

    def test_low_peer_capacity_declines_before_staging_sources(self):
        self.peers[0].availability.return_value["reading"] = host(idle_cores=0)
        self.check_declined("peer-capacity")
        self.provision.assert_not_called()

    def test_dependency_miss_closes_both_peers_without_upload(self):
        self.peers[0].probe_dependencies.return_value = dict(hit=False)
        self.check_declined("dependency-miss")
        self.provision.assert_called_once()

    def check_declined(self, reason):
        def run(command):
            for peer in self.peers:
                peer.close.assert_called_once()
            self.assertEqual(command, b"three\n")
            return [example()] * 3

        self.local.verify.side_effect = run
        report = driver.standalone(PEERS, 2, True, True)
        self.assertEqual(report["admission"]["fallback"], reason)
        self.assertEqual(report["route"], "local")
        self.assertEqual(self.local.verify.call_count, 2)
        for peer in self.peers:
            peer.verify.assert_not_called()
            peer.upload.assert_not_called()
            peer.close.assert_called_once()
        self.local.close.assert_called_once()

    def test_forced_split_never_silently_substitutes_local_jobs(self):
        self.peers[1].probe_dependencies.return_value = dict(hit=False)
        with self.assertRaisesRegex(ValueError, "dependencies"):
            driver.standalone(PEERS, 1, True, True, "fleet")
        for session in [self.local, *self.peers]:
            session.verify.assert_not_called()
            session.close.assert_called_once()

    def test_no_retry_after_dispatch(self):
        self.peers[0].verify.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            driver.standalone(PEERS, 2, True, True)
        for session in [self.local, *self.peers]:
            session.verify.assert_called_once_with(b"one\n")
            session.close.assert_called_once()


class TransportTests(unittest.TestCase):
    def test_only_early_transport_failures_mean_unavailable(self):
        for code in (255, 1):
            session = driver.AppSession(PEERS[0])
            process = session.process = Mock()
            process.wait.return_value = code
            session.probe_application = Mock(side_effect=driver.measure.WorkerDisconnected)
            if code == 255:
                self.assertIsNone(session.availability({}))
                self.assertIsNone(session.process)
                process.stdin.close.assert_called_once()
                process.stdout.close.assert_called_once()
            else:
                with self.assertRaises(ValueError):
                    session.availability({})

    def test_invalid_reply_never_becomes_a_transport_fallback(self):
        session = driver.AppSession(PEERS[0])
        session.process = Mock()
        session.process.wait.return_value = 255
        session.probe_application = Mock(side_effect=ValueError("Invalid inventory"))
        with self.assertRaisesRegex(ValueError, "Invalid inventory"):
            session.availability({})
        session.process.wait.assert_not_called()

    def test_stalled_ssh_never_triggers_job_submission(self):
        session = driver.AppSession(PEERS[0])
        process = session.process = Mock()
        session.probe_application = Mock(side_effect=TimeoutError)
        process.communicate.side_effect = [subprocess.TimeoutExpired("ssh", 1), (b"", b"")]
        self.assertIsNone(session.availability({}))
        process.terminate.assert_called_once()
        self.assertIsNone(session.process)

    def test_cli_rejects_mixed_modes_before_starting_anything(self):
        for args in ([], ["--admission", "auto"], ["--loopback", "--admission", "local"],
                     ["--host", PEERS[0], "--host", PEERS[1], "--admission", "fleet"]):
            with patch.object(sys, "argv", ["driver", *args]), patch.object(sys, "stderr"), \
                    patch.object(driver, "standalone", side_effect=AssertionError), \
                    patch.object(driver, "compare", side_effect=AssertionError), self.assertRaises(SystemExit) as exc:
                driver.main()
            self.assertEqual(exc.exception.code, 2)
