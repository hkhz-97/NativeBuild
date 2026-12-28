"""Verify that the database benchmark rejects stale evidence and incomplete teardown."""
from contextlib import contextmanager
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import measure_database_verify as driver
from measure_database_verify import check_teardown


class DatabaseEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.socket = Path("/tmp").resolve() / "nativebuild-pg-example"
        self.proof = dict(socket=str(self.socket), value="nb-quick-v1", version="180007", pid=42)

    def marker(self, **changes):
        return "NB_DB_PROOF " + json.dumps(dict(self.proof, **changes)) + "\n"

    def test_exactly_one_fresh_cluster_must_have_exited(self):
        sockets = set()
        with patch("os.path.lexists", return_value=False), patch("os.kill", side_effect=ProcessLookupError) as probe:
            self.assertEqual(check_teardown(self.marker(), "nb-quick-v1", sockets), 180007)
            probe.assert_called_once_with(42, 0)
            for marker in ("", self.marker() * 2, self.marker(socket="/tmp/other"),
                           self.marker(pid=True), self.marker(value="nb-quick-v2"), self.marker(version="170004")):
                with self.subTest(marker=marker), self.assertRaises(ValueError):
                    check_teardown(marker, "nb-quick-v1", set())
            with self.assertRaises(ValueError):
                check_teardown(self.marker(), "nb-quick-v1", sockets)
            probe.assert_called_once_with(42, 0)

    def test_leftover_data_or_live_server_fails_the_probe(self):
        with patch("os.path.lexists", return_value=True), self.assertRaises(ValueError):
            check_teardown(self.marker(), "nb-quick-v1", set())
        with patch("os.path.lexists", return_value=False), patch("os.kill"), self.assertRaises(RuntimeError):
            check_teardown(self.marker(), "nb-quick-v1", set())

    def failure(self):
        start = dict(task="verify-threads", run_id=2, source_hash="edit", status="running")
        checks = dict(lint="passed", typecheck="failed", database="pending", test="pending",
                      build="pending", full="pending")
        details = dict(stage="typecheck", completed={"lint": True}, durations_ms=dict(lint=1, typecheck=2),
                       application=True, typecheck_cache_restored=True)
        return start, dict(start, status="failed", exit_code=2, checks=checks, details=details)

    def test_only_the_expected_failing_prefix_can_leave_the_database_pending(self):
        start, end = self.failure()

        def verify(event=end, stderr="", seen=None):
            output = json.dumps(start) + "\n" + json.dumps(event)
            return driver.failed_event(output, stderr, "edit", seen if seen is not None else set())

        seen = set()
        self.assertEqual(verify(seen=seen), end)
        with self.assertRaises(ValueError):
            verify(seen=seen)
        with self.assertRaises(ValueError):
            verify(stderr=self.marker())
        for invalid in (dict(end, artifact="builds/2"), dict(end, checks=dict(end["checks"], database="passed")),
                        dict(end, details=dict(end["details"], migration_files=2)),
                        dict(end, details=dict(end["details"], database_start_ms=0)), dict(end, source_hash="stale")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                verify(invalid)

    def test_split_diagnostic_includes_review_and_preserves_previous_output(self):
        from verify_type_failure import DIAGNOSTIC

        plan = dict(application=True, database=True, install=False, command="SQL marker verification",
                    approval="new", source_hash="edit")

        def measure(argv, project, env, *, interval, timeout, observe=None):
            if argv[1] == "inspect":
                return dict(returncode=0, wall_ms=2, samples=[], missed_samples=0, stderr="",
                            stdout=json.dumps({"tasks": {"verify-threads": plan}}))
            self.assertEqual(argv[5], "new")
            observe("stdout", (DIAGNOSTIC + "\n").encode(), 1)
            stages = "Running lint\nRunning typecheck\n"
            observe("stderr", (stages + DIAGNOSTIC[:-1]).encode(), 3)
            observe("stderr", (DIAGNOSTIC[-1:] + "\n").encode(), 4)
            return dict(returncode=2, wall_ms=5, samples=[dict(cpu_pct=80, rss_bytes=1000)], missed_samples=1,
                        stdout="\n".join(map(json.dumps, self.failure())), stderr=stages + DIAGNOSTIC + "\n")

        with tempfile.TemporaryDirectory() as work, patch("process_usage.measure", measure), \
                patch.object(driver.app, "trace", create=True, return_value=dict(wait_ns=0, children=3)), \
                patch.object(driver, "saved_output", side_effect=[1, 1, 1, 2]):
            def error():
                return driver.run("cli", Path(work), Path(work), dict(NATIVEBUILD_HOME=work), "error", None,
                                  {}, set(), set(), dict(approval="old", source_hash="cold"))

            row, _ = error()
            self.assertEqual((row["first_error_ms"], row["first_error_with_review_ms"], row["total_ms"]), (4, 6, 7))
            self.assertIsNone(row["integration_start_ms"])
            self.assertEqual((row["sample_count"], row["missed_samples"], row["inspect_samples"]), (1, 1, 0))
            with self.assertRaisesRegex(ValueError, "intact prior"):
                error()

    def test_compare_alternates_and_keeps_each_checkout_and_approval_separate(self):
        states = {}

        @contextmanager
        def checkout(binary, source):
            with tempfile.TemporaryDirectory() as work:
                root = Path(work).resolve()
                project = root / "app"
                path = project / driver.quick_types.PROBE
                path.parent.mkdir(parents=True)
                path.write_text('export const version = "nb-quick-v1";\n')
                yield binary, Path("/node"), project, root

        def run(binary, project, root, env, phase, version, expected, seen, sockets, prior):
            probe = project / driver.quick_types.PROBE
            home = env["NATIVEBUILD_HOME"]
            state = (home, probe.stat().st_mtime_ns)
            if phase == "cold":
                states.setdefault(binary, []).append(state)
            self.assertEqual(state, states[binary][-1])
            self.assertEqual(prior and prior["approval"], None if phase == "cold" else binary)
            if phase == "error":
                self.assertIn("string = 10000;", probe.read_text())
            else:
                self.assertEqual(probe.read_text(), f'export const version = "{version}";\n')
            return dict(phase=phase), dict(approval=binary, source_hash=phase)

        with patch.object(driver.app, "checkout", checkout), patch.object(driver, "prepare"), \
                patch.object(driver, "run", run):
            rows = list(driver.trials("current", None, Path("/pg"), previous="previous", failure=True, rounds=2))
        order = [
            ("previous", "cold"), ("current", "cold"), ("current", "error"),
            ("previous", "error"), ("previous", "repair"), ("current", "repair")]
        self.assertEqual([(r["runner"], r["phase"]) for r in rows],
                         order + [("current" if name == "previous" else "previous", phase) for name, phase in order])
        self.assertEqual([r["round"] for r in rows], [1] * 6 + [2] * 6)
        self.assertEqual(len({home for runs in states.values() for home, _ in runs}), 4)
