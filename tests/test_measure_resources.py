"""Offline checks for the macOS resource comparison."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from measure_resources import DIGESTS, PREFIX, compare, record, summarize


def sample(stamp=100, **fields):
    return dict(dict(elapsed_ms=stamp, mach_ticks=stamp, cpu_pct=153, rss_bytes=1000, processes=3,
                     children=1, stale=False, host_cpu_pct=45, pressure="normal",
                     swap_bytes=200, swap_delta_bytes=0), **fields)


def result(enabled=True, **native):
    stdout = '\n'.join(json.dumps(dict(run_id=7, status=s, task="test")) for s in ("running", "passed"))
    stderr = "".join(f"done {name} {pid} {sha}\n" for pid, (name, sha) in enumerate(DIGESTS.items(), 1))
    if enabled:
        report = dict(dict(interval_ms=100, samples=[sample(), sample(200)], dropped=0, missed=0),
                      **native)
        stderr += PREFIX + json.dumps(report)
    return dict(stdout=stdout, stderr=stderr, returncode=0, wall_ms=240,
                samples=[sample(101, cpu_pct=152), sample(202, rss_bytes=1010)])


@patch("measure_resources.os.kill", side_effect=ProcessLookupError)
class Resources(unittest.TestCase):
    def setUp(self):
        ticker = patch("measure_resources.milliseconds_per_tick", return_value=1)
        ticker.start()
        self.addCleanup(ticker.stop)

    def row(self, data, enabled=True):
        with tempfile.TemporaryDirectory() as work:
            return record(data, 1, enabled, Path(work))

    def test_alignment_retains_real_zeroes_and_reports_missing_host_counters(self, kill):
        row = self.row(result(samples=[sample(host_cpu_pct=None),sample(200,host_cpu_pct=None)]))
        self.assertEqual(row["errors"], [])
        self.assertEqual(kill.call_count, 2)
        summary = summarize([row], 1)["summary"]
        self.assertEqual(summary["absolute_error"]["cpu_points"]["median"], 0.5)
        self.assertEqual(summary["absolute_error"]["rss_bytes"]["peak"], 10)
        self.assertEqual(summary["absolute_error"]["endpoint_skew_ms"]["peak"], 2)
        self.assertEqual(summary["host_unavailable"]["host_cpu_pct"], 2)
        self.assertEqual(summary["host_unavailable"]["swap_delta_bytes"], 0)

    def test_missing_samples_do_not_become_zeroes(self, _):
        data = result(samples=[])
        data["samples"] = []
        report = summarize([self.row(data)], 1)
        self.assertEqual(report["verdict"], "invalid")
        self.assertIsNone(report["overhead_percent"])
        self.assertIsNone(report["summary"]["native"]["cpu_pct"]["median"])
        self.assertIsNone(report["summary"]["on"]["reference"]["rss_bytes"]["low"])

    def test_invalid_or_unaccounted_windows_block_comparison(self, _):
        for fields in (dict(missed=1), dict(dropped=2), dict(interval_ms=50), dict(samples=[]),
                       dict(samples=[sample(mach_ticks=155), sample(200)]),
                       dict(samples=[sample(200)]), dict(samples=[sample(), sample(200, stale=True)]),
                       dict(samples=[sample(), sample(200, rss_bytes=None)]),
                       dict(samples=[sample(children=0), sample(200, children=0)])):
            with self.subTest(fields=fields):
                self.assertTrue(self.row(result(**fields))["errors"])
        self.assertTrue(self.row(result(), False)["errors"])
        self.assertTrue(self.row(result(False))["errors"])

    def test_bogus_readings_do_not_qualify(self, _):
        for values in (dict(cpu_pct=0), dict(rss_bytes=0), dict(pressure="bad"),
                       dict(host_cpu_pct=201), dict(swap_bytes=-1),
                       dict(swap_delta_bytes=9), dict(children=-1)):
            with self.subTest(values=values):
                samples = [sample(**values), sample(200, **values)]
                self.assertTrue(self.row(result(samples=samples))["errors"])

    def test_incomplete_fixture_or_surviving_worker_is_an_error(self, kill):
        data = result()
        data["stderr"] = data["stderr"].replace(DIGESTS["child"], "wrong")
        self.assertTrue(self.row(data)["errors"])
        kill.side_effect = None
        self.assertTrue(self.row(result())["errors"])

    def test_alternation_and_timeout_keep_existing_samples(self, _):
        def run(command, project, settings, interval, timeout, include_ticks):
            self.assertTrue(include_ticks)
            self.assertEqual(interval, 0.1)
            if runner.call_count == 5:
                raise subprocess.TimeoutExpired(command, timeout)
            return result(settings.get("NATIVEBUILD_MEASURE_RESOURCES") == "1")

        with tempfile.TemporaryDirectory() as work, patch("measure_resources.measure",
                side_effect=run, create=True) as runner, patch("measure_resources.subprocess.check_output",
                return_value='{"tasks":{"test":{"approval":"ok"}}}'):
            report = compare(Path(__file__), 3, Path(work))
        self.assertEqual([r["enabled"] for r in report["runs"]], [False, True, True, False])
        self.assertEqual(report["verdict"], "invalid")
        self.assertEqual(report["interruption"], "TimeoutExpired")

    def test_budget(self, _):
        rows = [self.row(result(False), False), self.row(result())]
        self.assertEqual(summarize(rows, 1)["verdict"], "smoke")
        rows[0]["wall_ms"] = 300
        rows[1]["wall_ms"] = 303
        self.assertEqual(summarize(rows * 20, 20)["verdict"], "within_budget")
        rows[1]["wall_ms"] = 304
        self.assertEqual(summarize(rows * 20, 20)["verdict"], "over_budget")


if __name__ == "__main__":
    unittest.main()
