from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import measure_preflight_session_failure as benchmark


ERROR = b'src/consumer.ts(2,14): error TS2322: Type \'"xx-fail-001"\' is not assignable to type \'`nb-${string}`\'.\n'


class DownstreamTests(unittest.TestCase):
    def test_upstream_literal_changes_keep_size_and_timestamp(self):
        with tempfile.TemporaryDirectory() as root:
            probe = Path(root) / "version.ts"
            probe.write_text('export const version = "nb-quick-v1";\n')
            before = probe.stat()
            for phase, index, order in benchmark.schedule(2):
                if phase == "cold":
                    continue
                benchmark.edit(probe, phase, index)
                self.assertEqual(order[0], "previous" if index == 1 else "session")
                self.assertEqual(probe.stat().st_size, before.st_size)
                self.assertEqual(probe.stat().st_mtime_ns, before.st_mtime_ns)
                prefix = "xx-fail" if phase == "error" else "nb-good"
                self.assertIn(f'"{prefix}-{index:03d}"', probe.read_text())

    def test_failure_may_not_publish_and_repair_must_verify_the_graph(self):
        with tempfile.TemporaryDirectory() as root, \
                patch.object(benchmark.app, "checkout") as checkout, \
                patch.object(benchmark.approved, "session_env", return_value=({}, None)), \
                patch.object(benchmark, "FailureSession") as session, \
                patch.object(benchmark.quick_types, "saved_state") as saved, \
                patch.object(benchmark, "check_compilation") as check:
            probe = Path(root) / benchmark.quick_types.PROBE
            probe.parent.mkdir(parents=True)
            probe.write_text('export const version = "nb-quick-v1";\n')
            checkout.side_effect = lambda *args: nullcontext((None, None, Path(root), None))
            host = session.return_value.__enter__.return_value
            host.cwd, host.teardown = Path(root), {}
            host.request.return_value = {}
            rows = list(benchmark.trials(None, None, None, 1))
            self.assertEqual([r["phase"] for r in rows], ["cold"]*2 + ["error"]*2 + ["repair"]*2 + ["exit"]*2)
            self.assertEqual(check.call_count, 4)
            self.assertEqual(len(check.call_args.args[2]), 274)
            self.assertEqual(check.call_args.args[2][benchmark.CONSUMER], benchmark.CHECK)
            saved.side_effect = ["good", "changed"]
            with self.assertRaisesRegex(ValueError, "changed compiler state"):
                list(benchmark.trials(None, None, None, 1))


@unittest.skipUnless(sys.platform == "darwin", "Requires the macOS session sampler")
class DiagnosticTests(unittest.TestCase):
    def request(self, error=ERROR, changes=""):
        script = f"""
import json, os, sys, time
assert input() == "inspect"
review = dict(task="preflight-in-place", event="review", approval="a"*64, source_hash="b"*64,
              workers=4, preflight_session=True, session_reused=True, in_place=True)
print(json.dumps(review), flush=True)
assert input() == "run " + review["approval"]
start = dict(task=review["task"], run_id=1, source_hash=review["source_hash"], status="running")
print(json.dumps(start), flush=True)
details = dict(application=True, overlap=True, workers=4, preflight_session=True, session_reused=True,
               in_place=True, completed=dict(lint=True), typecheck_cache_restored=True, compiler_ms=1,
               queue_ms=0, queued_ms=0, wait_reason=None)
checks = dict(full="pending", typecheck="failed", fast="failed", test="pending")
end = dict(start, status="failed", checks=checks, exit_code=2, details=details)
{changes}
error = {error!r}
os.write(2, error[:28])
time.sleep(0.02)
os.write(2, error[28:])
print(json.dumps(end), flush=True)
assert not sys.stdin.read()
"""
        with benchmark.FailureSession(None, ".", {}) as host:
            host.argv = [sys.executable, "-B", "-c", script]
            host.timeout = 5
            return host.request("error", 1)

    def test_split_diagnostic_uses_request_clock_and_stays_private(self):
        row = self.request()
        self.assertGreaterEqual(row["first_error_ms"], 20)
        self.assertLessEqual(row["first_error_ms"], row["wall_ms"])
        self.assertTrue(row["test_pending"])
        self.assertEqual(set(row), {"samples", "missed_samples", "first_error_ms", "wall_ms", "test_pending"})
        self.assertNotIn("consumer", json.dumps(row))

    def test_slow_fixture_requires_a_pending_test_after_lint(self):
        row = self.request(changes='details["completed"] = {}')
        self.assertFalse(row["test_pending"])

    def test_reject_absent_duplicate_stale_and_unrelated_diagnostics(self):
        for error in (b"", ERROR * 2, ERROR.replace(b"001", b"002"), ERROR.replace(b"consumer", b"other"),
                      ERROR + b"error TS1234: unrelated error\n"):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, "diagnostic"):
                self.request(error)

    def test_reject_failed_protocol_or_wait_before_measurement(self):
        for change in ('details["queued_ms"] = 1', 'end["source_hash"] = "f"*64',
                       'details["session_reused"] = False', 'checks["typecheck"] = "passed"'):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.request(changes=change)
