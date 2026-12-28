import json
import unittest
from unittest.mock import patch

import measure_live_groups as benchmark


def result(mode, *, history=False, reuse=False, reset=None, reset_ms=None, decision=None):
    lanes = [["scenario", "a"], ["b"]] if reuse else [["scenario"], ["a", "b"]]
    row = dict(requested=mode, workers=2, plan="history" if history else "fixed",
               lanes=[dict(worker=i, files=files, idle_ms=0) for i, files in enumerate(lanes)],
               groups=[["a"], ["b"]], serial=["cleanup", "coverage"],
               reset=reset if reset is not None else reset_ms is not None, history=dict(reset_ms=reset_ms),
               slowest_ms=10, parallel_ms=11, serial_ms=1, total_ms=13)
    if decision:
        row["rebalance"] = {"reason": decision}
    return dict(returncode=0, stdout=json.dumps(row), wall_ms=14, samples=[], missed_samples=0)


class LiveGroupTests(unittest.TestCase):
    def setUp(self):
        samples = patch.object(benchmark, "measure", create=True)
        usage = patch.object(benchmark, "usage", create=True, return_value={})
        self.measure = samples.start()
        usage.start()
        self.addCleanup(samples.stop)
        self.addCleanup(usage.stop)

    def test_comparison_counts_only_actual_reuse(self):
        self.measure.side_effect = [
            result("sample", reset_ms=3), result("history"),
            result("fixed"), result("history", history=True),
            result("history", history=True, reuse=True, reset_ms=2), result("fixed"),
        ]
        report = benchmark.compare("node", 2, 2)
        self.assertEqual(report["history_reuses"], 1)
        self.assertEqual(report["summary"]["history"]["wall_ms"]["count"], 2)

    def test_cli_only_runs_for_cold_control_and_timed_plan(self):
        fixed = result("fixed")
        planned = result("history", history=True, decision="no_gain")
        self.measure.side_effect = [
            fixed, result("history", decision="no_history"), fixed, planned, planned, fixed,
        ]
        report = benchmark.compare("node", 2, 2, rebalance="nativebuild")
        self.assertEqual(report["route"], "rebalance")
        self.assertEqual(report["history_reuses"], 0)
        self.assertEqual([call.args[0][-1] for call in self.measure.call_args_list],
                         ["fixed", "nativebuild", "fixed", "nativebuild", "nativebuild", "fixed"])

    def test_cli_cannot_claim_a_restart_or_skip_a_decision(self):
        for row in [result("history", history=True),
                    result("history", history=True, decision="no_history"),
                    result("history", history=True, decision="faster", reuse=True, reset_ms=2)]:
            with self.subTest(row=row["stdout"]), self.assertRaises(ValueError):
                self.measure.return_value = row
                benchmark.trial("node", 2, "history", {"prior": True}, rebalance="nativebuild")

    def test_reject_inconsistent_reset_or_invalid_duration(self):
        for mode, prior, row in [
                ("sample", None, result("sample")),
                ("sample", None, result("sample", reuse=True, reset_ms=1)),
                ("fixed", None, result("fixed", reuse=True, reset_ms=1)),
                ("history", None, result("history", reuse=True, reset_ms=1)),
                ("history", True, result("history", history=True, reset_ms=1)),
                ("history", True, result("history", history=True, reuse=True)),
                ("history", True, result("history", history=True, reuse=True, reset=True)),
                ("history", True, result("history", history=True, reuse=True, reset=False, reset_ms=1)),
                ("history", True, result("history", history=True, reuse=True, reset_ms=0))]:
            with self.subTest(row=row["stdout"]), self.assertRaises(ValueError):
                self.measure.return_value = row
                benchmark.trial("node", 2, mode, prior)
