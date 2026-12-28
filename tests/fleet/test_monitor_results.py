"""Verify paired and standalone background placement summaries without workers."""
import unittest

from results import summarize_adaptive
from test_adaptive_results import host, trial


def monitored(parallel=140, distributed=65, adaptive=110, background=110, decision=3):
    sample = trial(parallel, distributed, adaptive)
    sample["background"] = dict(wall_ms=background, decision_ms=decision, slots=[0, 1, 2],
                                hosts=[None, host(3, 5), host(0, 1, 2, 4)])
    return sample


class MonitorResultsTests(unittest.TestCase):
    def test_paired_differences_against_all_three_controls(self):
        samples = [monitored(), monitored(200, 160, 160, 80, 2), monitored(100, 180, 80, 125, 6)]
        report = summarize_adaptive(samples, 6, 3, background=True)
        self.assertEqual(report["comparisons"], {
            "parallel": dict(median_delta_ms=-30, wins=2, ties=0),
            "distributed": dict(median_delta_ms=-55, wins=2, ties=0),
            "adaptive": dict(median_delta_ms=0, wins=1, ties=1),
        })
        routes = report["routes"]
        self.assertEqual(routes["background"]["total_ms"], 315)
        self.assertEqual(routes["background"]["decision_ms"], dict(low=2, median=3, peak=6))
        self.assertEqual(routes["adaptive"]["decision_ms"], dict(low=10, median=10, peak=10))
        self.assertNotIn("decision_ms", routes["distributed"])

    def test_standalone_background_preserves_idle_hosts_across_rounds(self):
        first = monitored()["background"]
        second = dict(first, slots=[0, 0, 3], hosts=[None, None, host(*range(6))])
        report = summarize_adaptive([{"background": first}, {"background": second}],
                                    6, 3, standalone=True, background=True)
        self.assertEqual(report["comparisons"], {})
        self.assertEqual(list(report["routes"]), ["background"])
        idle, intermittent, active = report["routes"]["background"]["hosts"]
        self.assertIsNone(idle)
        self.assertEqual(intermittent["jobs"], 2)
        self.assertEqual(active["jobs"], 10)

    def test_require_the_selected_routes_in_every_round(self):
        for missing in monitored():
            partial = monitored()
            del partial[missing]
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                summarize_adaptive([monitored(), partial], 6, 3, background=True)
        with self.assertRaises(ValueError):
            summarize_adaptive([monitored()], 6, 3)
        with self.assertRaises(ValueError):
            summarize_adaptive([monitored()], 6, 3, standalone=True, background=True)

    def test_both_placements_enforce_decision_time_and_exact_coverage(self):
        for name in ("adaptive", "background"):
            for change in (dict(decision_ms=111), dict(decision_ms=True),
                           dict(slots=[1, 1, 2]), dict(slots=[0, 0, 3], hosts=[None, None, host(0, 1, 2)]),
                           dict(slots=[1, 2, 0], hosts=[host(0), host(0, 1, 2, 3, 4), None]),
                           dict(slots=[1, 2, 0], hosts=[host(0), host(1, 2, 3, 4), host(5)])):
                sample = monitored()
                sample[name].update(change)
                with self.subTest(name=name, change=change), self.assertRaises(ValueError):
                    summarize_adaptive([sample], 6, 3, background=True)
