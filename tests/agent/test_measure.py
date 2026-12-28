"""Synthetic CLI measurements. No binaries are launched."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import measure as driver


def row(wall, text=""):
    return dict(wall_ms=wall, stdout=text, stderr="", returncode=0, samples=[], missed_samples=0)


class CliProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.binaries = dict(baseline="a", candidate="b")

    def test_limit_is_larger_of_one_millisecond_and_five_percent(self):
        for base, limit in ((3, 1), (80, 4)):
            def report(extra):
                return driver.comparison([row(base)] * 20, [row(base + extra)] * 20)
            self.assertTrue(report(limit)["passed"])
            self.assertFalse(report(limit + 0.1)["passed"])
            self.assertEqual(report(limit)["paired_delta_ms"]["median"], limit)

    def test_catalog_schema_and_fingerprint(self):
        for version, fingerprint in [(True, "valid"), (2, "valid"), (1, "")]:
            with self.assertRaises(ValueError):
                driver.check_output("catalog", json.dumps(dict(schema_version=version, fingerprint=fingerprint)))

    @patch.object(driver, "sample_process")
    def test_alternates_and_reports_aggregate_only(self, sample):
        catalog = '{"schema_version":1,"fingerprint":"private-token"}'
        fixture = json.dumps(dict(source_hash="hash", tasks={
            name: dict(approval="private-token", source_hash="hash") for name in driver.TASKS
        }))
        sample.side_effect = lambda argv, *args, **kwargs: row(
            1.0, {"--help": "Usage: inspect", "inspect": fixture, "capabilities": catalog}[argv[1]])
        result = driver.probe(self.root, self.binaries, 20)
        self.assertTrue(result["passed"])
        self.assertEqual([call.args[0][0] for call in sample.call_args_list],
                         list("abba" * 20 + "b" * 20))
        self.assertEqual(result["catalog"]["output_bytes"], len(catalog))
        self.assertEqual(result["catalog"]["first"]["wall_ms"]["count"], 1)
        self.assertEqual(result["catalog"]["later"]["wall_ms"]["count"], 19)
        self.assertEqual(result["catalog"]["unsampled_commands"], 20)
        self.assertIsNone(result["catalog"]["usage"]["cpu_pct"]["median"])
        self.assertNotIn("private-token", json.dumps(result))

    @patch.object(driver, "sample_process")
    def test_detects_new_state(self, sample):
        def modify(argv, cwd, env, **kwargs):
            Path(env["NATIVEBUILD_HOME"]).mkdir()
            return row(1, "Usage: inspect")

        sample.side_effect = modify
        with self.assertRaisesRegex(ValueError, "changed the workspace"):
            driver.probe(self.root, self.binaries, 20)

    @patch.object(driver, "sample_process")
    def test_coverage_budget_applies_to_every_process(self, sample):
        report = json.dumps(dict(routes=3, pending=2, covered=0, local=1))
        sample.side_effect = [row(100, report), row(30001, report)]
        result = driver.measure_coverage("candidate", 2)
        self.assertFalse(result["passed"])
        self.assertEqual(result["check"]["first"]["wall_ms"]["median"], 100)
        self.assertEqual(result["check"]["later"]["wall_ms"]["median"], 30001)
        self.assertEqual(result["inventory"]["pending"], 2)

    @patch.object(driver, "sample_process")
    def test_coverage_fails_on_unstable_counts(self, sample):
        sample.side_effect = [row(100, json.dumps(dict(routes=3, pending=n, covered=2-n, local=1)))
                              for n in (1, 2)]
        with self.assertRaisesRegex(ValueError, "unstable"):
            driver.measure_coverage("candidate", 2)


@unittest.skipUnless(driver.sys.platform == "darwin", "Requires macOS process support")
class RequestProbeTests(unittest.TestCase):
    def test_limit_is_paired_p95(self):
        from measure_mcp import Call, compare

        def calls(values):
            rows = []
            for value in values:
                call = Call()
                call.wall = value
                rows.append(call)
            return rows

        baseline = calls([5] * 20)
        result = compare(baseline, calls([15] * 19 + [200]))
        self.assertTrue(result["passed"])
        self.assertEqual(result["paired_delta_ms"]["p95"], 10)
        self.assertEqual(result["connected"]["unsampled_commands"], 20)
        self.assertFalse(compare(baseline, calls([5] * 18 + [16] * 2))["passed"])

    def test_session_limit_excludes_execution(self):
        from measure_mcp import Call
        from measure_sessions import compare

        def calls(values):
            rows = []
            for wall, execution in values:
                call = Call()
                call.wall, call.execution = wall, execution
                rows.append(call)
            return rows

        direct = calls([(105, 100)] * 20)
        slower_task = compare(direct, calls([(515, 500)] * 20))
        self.assertTrue(slower_task["passed"])
        self.assertEqual(slower_task["paired_delta_ms"]["p95"], 410)
        self.assertEqual(slower_task["paired_outside_delta_ms"]["p95"], 10)
        self.assertFalse(compare(direct, calls([(105, 100)] * 18 + [(116, 100)] * 2))["passed"])
