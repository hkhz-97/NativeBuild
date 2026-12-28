"""Keep project selections local and exercise public admission without tools or SSH."""
from contextlib import ExitStack
import io
from pathlib import Path
import unittest
from unittest.mock import Mock, call, patch

import measure_project_tests as driver
from test_app_result import usage


PEERS = ["one@100.64.0.1", "two@100.64.0.2"]
DIGEST = "abcd" * 16
CHECKOUT = ["--project", "checkout"]
APPROVAL = ["--approve", DIGEST]
SELECTION = ["--file", "tests/a.test.ts"]
PROJECT = CHECKOUT + APPROVAL + SELECTION
CACHES = ["--runtime-cache", "--dependency-cache"]
HOSTS = ["--host", PEERS[0], "--host", PEERS[1]]
FLEET = ["--public", "--admission", "fleet"]


class ArgumentTests(unittest.TestCase):
    def reject(self, args):
        with self.subTest(args=args), patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as failure:
                driver.parse(args)
            self.assertTrue(failure.exception.code)

    def test_project_approval_worker_limits_and_repeated_files(self):
        single = driver.parse(PROJECT)
        self.assertFalse(single.stage_timings)
        self.assertTrue(driver.parse(PROJECT + ["--stage-timings"]).stage_timings)
        self.assertEqual((single.approve, single.shards, single.workers), (DIGEST, 1, 2))
        files = ["tests/a.test.ts", "tests/b.test.ts", "tests/c.test.ts"]
        for workers in (1, 4):
            args = driver.parse([*CHECKOUT, "--approve", "-", *SELECTION, "--file", files[1],
                                 "--file", files[2], "--shards", "3", "--workers", str(workers)])
            self.assertEqual((args.file, args.shards, args.workers), (files, 3, workers))
        self.reject(CHECKOUT + SELECTION)
        self.reject(CHECKOUT + APPROVAL)
        for invalid in ("", DIGEST.upper(), DIGEST[:-1], DIGEST + "0", "x" * 64):
            self.reject([*CHECKOUT, "--approve", invalid, *SELECTION])
        for extra in (["--shards", "2"], ["--workers", "0"], ["--workers", "5"]):
            self.reject(PROJECT + extra)

    def test_project_and_public_inputs_cannot_mix(self):
        for extra in (["--admission", "local"], ["--admission", "fleet"], HOSTS[:2],
                      CACHES[:1], CACHES[1:], FLEET + CACHES + HOSTS):
            self.reject(PROJECT + extra)
        for base in (["--public"], ["--public", "--admission", "local"], FLEET + CACHES + HOSTS):
            driver.parse(base)
            for extra in (CHECKOUT, APPROVAL, SELECTION, ["--shards", "1"], ["--workers", "2"], ["--stage-timings"]):
                self.reject(base + extra)
        for base in (["--public"], ["--public", "--admission", "local"]):
            for extra in (HOSTS[:2], CACHES[:1], CACHES[1:], CACHES + HOSTS):
                self.reject(base + extra)

    def test_fleet_requires_both_caches_and_two_distinct_tailnet_addresses(self):
        for flags in ([], CACHES[:1], CACHES[1:]):
            self.reject(FLEET + flags + HOSTS)
        for hosts in ([], HOSTS[:2], HOSTS * 2, HOSTS[:2] * 2):
            self.reject(FLEET + CACHES + hosts)
        for bad in ("alias@100.64.0.1", "user@127.0.0.1", "user@100.128.0.1", "localhost"):
            self.reject(FLEET + CACHES + HOSTS[:2] + ["--host", bad])

    def test_no_implicit_or_ambiguous_route(self):
        for args in ([], ["--pub"], ["--proj", *PROJECT[1:]], PROJECT + ["--public"],
                     PROJECT + ["--project", "another"], PROJECT + ["--approve", "-"],
                     ["--public", "--admission", "fleet", "--admission", "local"]):
            self.reject(args)

    def test_project_approval_from_stdin_never_opens_a_peer_or_appears_in_results(self):
        args = driver.parse([*CHECKOUT, "--approve", "-", *SELECTION])
        tools = dict(node=Path("node"), nativebuild=Path("nativebuild"))
        with patch.object(driver.measure, "tool_paths", return_value=tools), \
                patch.object(driver.measure, "verify"), \
                patch.object(driver, "AppSession", side_effect=AssertionError), \
                patch.object(driver.project_runner, "local", return_value={}) as local:
            for invalid in ("", DIGEST[:-1], DIGEST + "0", " " + DIGEST):
                with patch("sys.stdin", io.StringIO(invalid + "\n")), self.assertRaises(ValueError):
                    driver.run(args)
            local.assert_not_called()
            with patch("sys.stdin", io.StringIO(DIGEST + "\n")):
                report = driver.run(args)
        local.assert_called_once_with(tools["nativebuild"], tools["node"], Path("checkout").absolute(),
                                      DIGEST, ["tests/a.test.ts"], 1, 2, stage_timings=False)
        self.assertEqual((report["scope"], report["admission"]), ("project", "local"))
        for value in (DIGEST, "checkout", "tests/a.test.ts"):
            self.assertNotIn(value, str(report))


class PublicFleetTests(unittest.TestCase):
    def setUp(self):
        patches = ExitStack()
        self.addCleanup(patches.close)
        self.peers = [Mock(spec=driver.AppSession) for _ in PEERS]
        for peer in self.peers:
            peer.availability.return_value = dict(missing=[], reading={})
            peer.probe_dependencies.return_value = dict(hit=True)
        self.create = patches.enter_context(patch.object(driver, "AppSession", side_effect=self.peers))
        self.expected = dict(node="a" * 64, nativebuild="b" * 64)
        patches.enter_context(patch.object(driver.measure, "identities", return_value=self.expected))
        patches.enter_context(patch.object(driver.measure, "elapsed", return_value=10))
        self.provision = patches.enter_context(patch.object(driver.measure, "provision", return_value={}))
        self.local = patches.enter_context(patch.object(driver.project_public, "run"))
        patches.enter_context(patch.object(driver.measure.subprocess, "Popen", side_effect=AssertionError))
        metrics = dict(wall_ms=1, sample_count=0, missed_samples=0, usage=usage())
        self.hosts = []
        for index, proof in enumerate(driver.project_public.EXPECTED):
            group = dict(index=index, proof=proof.copy(), metrics=metrics)
            self.hosts.append(dict(inspection=metrics, groups=[group], test_ms=2))
        self.local.return_value = self.hosts[0]
        for peer, host in zip(self.peers, self.hosts[1:]):
            peer.exchange.return_value = host

    def fleet(self):
        return driver.fleet(Path("nativebuild"), Path("node"), Path("fixture"), PEERS)

    def assert_closed(self):
        self.assertEqual(self.create.call_args_list, list(map(call, PEERS)))
        for peer in self.peers:
            peer.availability.assert_called_once_with(self.expected)
            self.assertIs(peer.public_shards, True)
            self.assertIs(peer.dependency_cache, True)
            self.assertIs(peer.admission_probe, True)
            peer.upload.assert_not_called()
            peer.close.assert_called_once()

    def before_dispatch(self):
        self.assert_closed()
        self.local.assert_not_called()
        for peer in self.peers:
            peer.exchange.assert_not_called()

    def test_one_fixed_shard_per_host_after_admission(self):
        result = self.fleet()
        self.provision.assert_called_once_with(self.peers, missing=())
        self.assertEqual(result["hosts"], self.hosts)
        self.local.assert_called_once()
        self.assertEqual(tuple(self.local.call_args.args[-1]), (0,))
        for index, peer in enumerate(self.peers, 1):
            peer.probe_dependencies.assert_called_once()
            peer.exchange.assert_called_once()
            self.assertEqual(peer.exchange.call_args.args[0], f"shard {index}\n".encode())
        self.assert_closed()

    def test_duplicate_group_is_rejected_without_retry(self):
        self.peers[1].exchange.return_value = self.hosts[1]
        with self.assertRaises(ValueError):
            self.fleet()
        self.assert_closed()
        self.local.assert_called_once()
        for peer in self.peers:
            peer.exchange.assert_called_once()

    def test_reported_inspection_and_test_time_must_fit_the_dispatch_interval(self):
        self.hosts[1]["test_ms"] = 11
        with self.assertRaisesRegex(ValueError, "exceed dispatch time"):
            self.fleet()
        self.assert_closed()

    def test_unavailable_peer_stops_before_provision(self):
        self.peers[0].availability.return_value = None
        with self.assertRaises(ValueError):
            self.fleet()
        self.provision.assert_not_called()
        self.before_dispatch()

    def test_runtime_miss_stops_before_provision(self):
        self.peers[1].availability.return_value["missing"].append("node")
        with self.assertRaises(ValueError):
            self.fleet()
        self.provision.assert_not_called()
        self.before_dispatch()
        for peer in self.peers:
            peer.probe_dependencies.assert_not_called()

    def test_provision_failure_still_closes_both_peers(self):
        self.provision.side_effect = ValueError("runner rejected")
        with self.assertRaisesRegex(ValueError, "runner rejected"):
            self.fleet()
        self.before_dispatch()

    def test_dependency_miss_stops_without_upload_or_local_fallback(self):
        self.peers[1].probe_dependencies.return_value = dict(hit=False)
        with self.assertRaises(ValueError):
            self.fleet()
        self.provision.assert_called_once_with(self.peers, missing=())
        self.before_dispatch()
        for peer in self.peers:
            peer.probe_dependencies.assert_called_once()

    def test_failed_dispatch_never_retries_or_reassigns_shards(self):
        self.peers[0].exchange.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.fleet()
        self.assert_closed()
        self.local.assert_called_once()
        for peer in self.peers:
            peer.exchange.assert_called_once()
