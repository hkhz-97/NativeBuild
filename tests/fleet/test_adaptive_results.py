"""Synthetic adaptive rounds. No workers or network access."""
import json
import unittest

from results import summarize_adaptive
from test_results import job


def host(*indices):
    return dict(elapsed_ms=20, jobs=[job(i) for i in indices])


def trial(parallel=100, distributed=90, adaptive=80, decision=10):
    return dict(
        parallel=dict(wall_ms=parallel, hosts=[host(*range(6))]),
        distributed=dict(wall_ms=distributed, hosts=[host(0, 3), host(1, 4), host(2, 5)]),
        adaptive=dict(wall_ms=adaptive, decision_ms=decision, slots=[2, 1, 0],
                      hosts=[host(4, 3, 1, 0), host(5, 2), None]))


class AdaptiveResultsTests(unittest.TestCase):
    def test_idle_hosts_and_changed_assignments_preserve_host_order(self):
        first, second = trial(), trial()
        second["adaptive"].update(slots=[0, 3, 0], hosts=[None, host(*range(6)), None])
        first["adaptive"]["hosts"][1]["jobs"][0] = job(5, None)
        report = summarize_adaptive([first, second], 6, 3)
        self.assertEqual(report["rounds"], 2)
        routes = report["routes"]
        self.assertEqual([h["jobs"] for h in routes["parallel"]["hosts"]], [12])
        self.assertEqual([h["jobs"] for h in routes["distributed"]["hosts"]], [4, 4, 4])
        a, b, c = routes["adaptive"]["hosts"]
        self.assertEqual(a["jobs"], 4)
        self.assertEqual(b["jobs"], 8)
        self.assertEqual(b["sample_count"], 21)
        self.assertIsNone(c)
        self.assertNotIn('"job":', json.dumps(report, allow_nan=False))

    def test_paired_differences_include_placement_time(self):
        data = [trial(), trial(110, 50, 110, 2), trial(50, 100, 100, 6)]
        report = summarize_adaptive(data, 6, 6)
        route = report["routes"]["adaptive"]
        self.assertEqual(route["total_ms"], 290)
        self.assertEqual(route["wall_ms"], dict(low=80, median=100, peak=110))
        self.assertEqual(route["decision_ms"], dict(low=2, median=6, peak=10))
        for comparison in ("parallel", "distributed"):
            self.assertEqual(report["comparisons"][comparison],
                             dict(median_delta_ms=0, wins=1, ties=1))

    def test_reject_incomplete_rounds_and_invalid_limits(self):
        for rounds, count, slots in (([], 6, 3), ([{}], 6, 3), ([trial()], 6, 4),
                                     ([trial()], 6.0, 3), ([trial()], 3, 6)):
            with self.assertRaises(ValueError):
                summarize_adaptive(rounds, count, slots)

    def test_fixed_assignments_must_match_even_in_first_round(self):
        sample = trial()
        sample["distributed"]["hosts"].reverse()
        with self.assertRaises(ValueError):
            summarize_adaptive([sample], 6, 3)
        sample = trial()
        sample["parallel"]["hosts"] = [host(0, 1, 2), host(3, 4, 5)]
        with self.assertRaises(ValueError):
            summarize_adaptive([sample], 6, 3)

    def test_reject_dropped_duplicate_and_unverified_jobs(self):
        for replacement in (host(2), host(3, 2), host(2, 6), host(2, True), host(2, 5, 4),
                            dict(elapsed_ms=1, jobs=[job(2), {}]), None):
            sample = trial()
            sample["adaptive"]["hosts"][1] = replacement
            with self.assertRaises(ValueError):
                summarize_adaptive([sample], 6, 3)

    def test_reject_invalid_slots_inconsistent_hosts_and_timing(self):
        for key, items in [
                ("slots", [[2, 2, 0], [1, 1, 1], [1, 0, 0], [0, 0, 0], [1, 1], [True, 1, 0]]),
                ("hosts", [[host(*range(6))], [host(0), host(1, 2, 3, 4, 5), None],
                           [host(0, 1), host(2, 3), host(4, 5)]]),
                ("decision_ms", [-1, 81, float("inf"), float("nan"), True, None]),
                ("wall_ms", [-1, float("inf"), None])]:
            for value in items:
                sample = trial()
                sample["adaptive"][key] = value
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    summarize_adaptive([sample], 6, 3)
        sample = trial()
        sample["adaptive"]["slots"] = [4, 2, 0]
        with self.assertRaises(ValueError):
            summarize_adaptive([sample], 6, 6)
