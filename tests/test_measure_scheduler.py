"""Offline checks for scheduler measurements. No compiled CLI or Node installation required."""
import json
import subprocess
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from measure_scheduler import (FIELDS, TRACE, compare, distribution, invoke, qualify,
                               record, summarize, trace)


def message(**fields):
    measurements = dict.fromkeys(FIELDS, 0)
    measurements.update(fields)
    return TRACE + json.dumps(measurements) + "\n"


class Measurements(unittest.TestCase):
    def test_timeout_preserves_previous_measurements_and_blocks_qualification(self):
        args = SimpleNamespace(starts=20, short=1000, full=20,
                               baseline=Path(__file__), candidate=Path(__file__))
        passed = dict(returncode=0, stdout="Usage:", stderr="", wall_ms=2, samples=[])
        timeout = subprocess.TimeoutExpired(["secret"], 180)
        with tempfile.TemporaryDirectory() as work, patch("measure_scheduler.invoke",
                side_effect=[passed, timeout]):
            report = compare(args, Path(work))
        self.assertEqual(report["verdict"], "invalid")
        self.assertEqual(len(report["runs"]), 1)
        self.assertEqual(report["summary"]["help"]["baseline"]["wall_ms"]["median"], 2)
        self.assertIsNone(report["full_overhead_percent"])
        self.assertEqual(report["interruption"], dict(scenario="help", variant="candidate",
                                                     pair=1, reason="TimeoutExpired", timeout_s=180))
        self.assertNotIn("secret", json.dumps(report))

    def test_trace_requires_one_complete_nonoverlapping_record(self):
        valid = message(execute_ns=2, total_ns=2, children=1)
        self.assertEqual(trace("child stderr\n" + valid)["wait_ns"], 0)
        for text in ("", valid * 2, TRACE + "{}", message(total_ns=1),
                     message(children=True), message(wait_ns=-1, other_ns=1),
                     message(children=1.5), message(unknown=0)):
            with self.subTest(text=text), self.assertRaises(ValueError):
                trace(text)

    def test_external_clock_includes_failed_and_zero_duration_samples(self):
        process = SimpleNamespace(returncode=1, stdout=b"", stderr=b"")
        rows = []
        with tempfile.TemporaryDirectory() as work, patch("measure_scheduler.subprocess.run",
                return_value=process), patch("measure_scheduler.time.monotonic_ns",
                                             side_effect=[100, 100, 200, 2000200]):
            env = dict(TMPDIR=work, NATIVEBUILD_HOME=work)
            for pair in (1, 2):
                result = invoke(["cli"], work, env, False)
                result["stderr"] = message()
                rows.append(record(result, "short", "candidate", pair, env, ""))
        summary = summarize(rows)
        self.assertEqual(summary["errors"], 2)
        self.assertEqual(summary["wall_ms"], dict(low=0, median=1, peak=2, count=2, p95=None))
        self.assertEqual(summary["trace"]["wait_ns"]["count"], 2)
        self.assertEqual(summary["trace"]["wait_ns"]["median"], 0)
        self.assertEqual(distribution(range(20))["p95"], 18)

    def test_disagreeing_children_bad_output_and_leaked_snapshot_are_errors(self):
        start = dict(status="running", run_id=1)
        end = dict(status="passed", task="build", run_id=1, checks=dict(build="passed"),
                   artifact="builds/1")
        result = dict(stdout=json.dumps(start) + "\n" + json.dumps(end),
                      stderr="fixture.start\nfixture.complete\n" + message(children=2),
                      returncode=0, wall_ms=2)
        with tempfile.TemporaryDirectory() as work:
            output = Path(work) / "builds/1/index.html"
            output.parent.mkdir(parents=True)
            output.write_text("stale")
            (Path(work) / ".nativebuild-snapshot-test").mkdir()
            row = record(result, "short", "candidate", 1,
                         dict(TMPDIR=work, NATIVEBUILD_HOME=work), "expected")
        self.assertEqual(row["remaining_snapshots"], 1)
        self.assertIn("Child count disagrees with fixture", row["errors"])
        self.assertIn("Wrong published output", row["errors"])
        self.assertEqual(row["starts"], 1)

    def test_budget_requires_all_samples_and_valid_work(self):
        args = SimpleNamespace(starts=20, short=1000, full=20)
        self.assertEqual(qualify(args, 1, False), "within_budget")
        self.assertEqual(qualify(args, 1.01, False), "over_budget")
        self.assertEqual(qualify(args, -5, True), "invalid")
        self.assertEqual(qualify(args, None, False), "invalid")
        args.full = 19
        self.assertEqual(qualify(args, -2, False), "smoke")

    def test_full_build_reports_missed_samples_separately(self):
        result = dict(returncode=0, stdout="", wall_ms=100, samples=[{}],
                      stderr="fixture.start\nfixture.complete\n")
        with tempfile.TemporaryDirectory() as work, patch("measure_scheduler.sys.platform", "darwin"), \
                patch("measure_scheduler.usage", create=True, return_value={}), \
                patch("measure_scheduler.check_build"):
            env = dict(TMPDIR=work, NATIVEBUILD_HOME=work)
            rows = [record(dict(result, missed_samples=n), "full", "baseline", n, env, "")
                    for n in (1, 2)]
            summary = summarize(rows)
        self.assertEqual(summary["errors"], 0)
        self.assertEqual(summary["sample_count"], 2)
        self.assertEqual(summary["missed_samples"], 3)

    def test_pairs_alternate_with_independent_state_and_trace_scope(self):
        inspection = json.dumps(dict(tasks=dict(build=dict(approval="ok"))))

        def run(argv, project, env, sample):
            candidate = "candidate" in env["NATIVEBUILD_HOME"]
            self.assertEqual(env.get("NATIVEBUILD_MEASURE_SCHEDULER"), "1" if candidate else None)
            self.assertEqual(sample, project.name == "full")
            building = argv[1] == "run"
            result = dict(returncode=0, stdout=inspection if argv[1] == "inspect" else "Usage:",
                          wall_ms=103 if candidate else 100, samples=[], stderr="")
            if building:
                result["stderr"] = "fixture.start\nfixture.complete\n"
            if candidate and argv[1] != "--help":
                result["stderr"] += message(children=int(building))
            return result

        args = SimpleNamespace(starts=2, short=2, full=2, baseline=Path(__file__), candidate=Path(__file__))
        with tempfile.TemporaryDirectory() as work, patch("measure_scheduler.sys.platform", "linux"), \
                patch("measure_scheduler.subprocess.check_output", return_value=inspection), \
                patch("measure_scheduler.check_build"), patch("measure_scheduler.invoke", run):
            report = compare(args, Path(work))
        self.assertEqual(report["verdict"], "smoke")
        self.assertFalse(report["trace_baseline"])
        self.assertNotIn("added_admission_ns", report)
        self.assertNotIn("paired_wall_ms", report)
        self.assertEqual(report["full_overhead_percent"], 3)
        self.assertEqual([r["variant"] for r in report["runs"]],
                         ["baseline", "candidate", "candidate", "baseline"] * 4)
        self.assertEqual(report["summary"]["short"]["candidate"]["children"], 2)

    def test_paired_admission_preserves_order_and_rejects_missing_traces(self):
        inspection = json.dumps(dict(tasks=dict(build=dict(approval="ok"))))
        args = SimpleNamespace(starts=1, short=2, full=2, baseline=Path(__file__),
                               candidate=Path(__file__), trace_baseline=True, static=True)

        def output(command, **kwargs):
            return '{"requests":[]}' if command[1] == "queue" else inspection

        def run(argv, project, env, sample):
            state = Path(env["NATIVEBUILD_HOME"])
            candidate = "candidate" in state.name
            self.assertEqual(env["NATIVEBUILD_MEASURE_SCHEDULER"], "1")
            self.assertEqual((state / "config.json").exists(), candidate)
            result = dict(returncode=0, stdout=inspection if argv[1] == "inspect" else "Usage:",
                          wall_ms=100, samples=[], stderr="")
            if argv[1] == "run":
                pair, elapsed = next(times)
                event = json.dumps(dict(details=dict(request_id=pair)))
                result["stdout"] = event + "\n" + event
                result["stderr"] = "fixture.start\nfixture.complete\n"
                if elapsed is not None:
                    execute = (5 if candidate else 2) * 1_000_000
                    result["wall_ms"] = 101 if candidate else 100
                    result["stderr"] += message(admission_ns=elapsed, execute_ns=execute,
                                                total_ns=elapsed + execute, children=1)
            return result

        for missing in (False, True):
            times = iter([(1, None if missing else 10), (1, 7), (2, 19), (2, 11)] * 2)
            with tempfile.TemporaryDirectory() as work, patch("measure_scheduler.sys.platform", "linux"), \
                    patch("measure_scheduler.subprocess.check_output", output), \
                    patch("measure_scheduler.check_build"), patch("measure_scheduler.invoke", run):
                report = compare(args, Path(work))
            self.assertTrue(report["trace_baseline"])
            self.assertEqual(report["verdict"], "invalid" if missing else "smoke")
            for scenario in ("short", "full"):
                self.assertEqual(report["summary"][scenario]["baseline"]["errors"], int(missing))
                self.assertEqual(report["added_admission_ns"][scenario],
                                 distribution([8] if missing else [-3, 8]))
                count = 1 if missing else 2
                self.assertEqual(report["paired_wall_ms"][scenario],
                                 dict(wall=distribution([1] * count),
                                      execution=distribution([3] * count),
                                      outside_execution=distribution([-2] * count)))


if __name__ == "__main__":
    unittest.main()
