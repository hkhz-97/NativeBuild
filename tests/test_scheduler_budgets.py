"""Controls for the NB-33 timing and memory screens."""
from copy import deepcopy
import unittest

from scheduler_budgets import admission, adaptive, evaluate
from measure_adaptive import POLICY


def build_report():
    counts = dict(help=20, inspect=20, short=1000, full=20)
    rows = []
    for kind, count in counts.items():
        for pair in range(1, count + 1):
            for name in ("baseline", "candidate"):
                children = int(kind in ("short", "full"))
                rows.append(dict(scenario=kind, variant=name, pair=pair, wall_ms=100,
                                 starts=children, completions=children, remaining_snapshots=0,
                                 errors=[], returncode=0,
                                 trace=dict(wait_ns=0, children=children, admission_ns=0)))
    return dict(schema_version=1, counts_per_variant=counts, verdict="within_budget", runs=rows,
                trace_baseline=True, static_scheduler=True, interruption=None)


def mixed_report():
    row = dict(builds=2, verified=1, posts=1, routes=1, wall_ms=100, samples=[dict(rss_bytes=1000)])
    runs = {}
    for name in ("static", "adaptive"):
        resources = dict(millicores=100, memory_mib=512) if name == "adaptive" else {}
        row["admissions"] = [dict(task=task, queue_ms=0, **resources) for task in ("build", "build", "verify")]
        runs[name] = [deepcopy(row) for _ in range(20)]
    return dict(schema_version=1, policy=POLICY.copy(), verdict="measured", pairs=20, runs=runs)


class BudgetTests(unittest.TestCase):
    def test_isolated_result_survives_an_unavailable_mixed_comparison(self):
        trial = build_report()
        trial["sha256"] = dict(baseline="a" * 64, candidate="a" * 64)
        result = evaluate(trial, None)
        self.assertEqual(result["admission"]["verdict"], "within_budget")
        self.assertIsNone(result["adaptive"])

    def test_require_the_same_release_for_both_policies_and_both_reports(self):
        trial, mixed = build_report(), mixed_report()
        for baseline, candidate, other in (("x", "x", "x"), (None, None, None),
                                           ("a" * 64, "b" * 64, "b" * 64),
                                           ("a" * 64, "a" * 64, "b" * 64)):
            trial["sha256"] = dict(baseline=baseline, candidate=candidate)
            mixed["sha256"] = other
            with self.assertRaises(ValueError):
                evaluate(trial, mixed)
        mixed["sha256"] = "a" * 64
        self.assertIsNone(evaluate(trial, mixed)["adaptive"]["gain"])

    def test_both_admission_limits_matter_even_if_build_time_is_unchanged(self):
        trial = build_report()
        short = [r for r in trial["runs"] if r["variant"] == "candidate" and r["scenario"] == "short"]
        for row in short:
            row["trace"]["admission_ns"] = 1_000_000
        self.assertEqual(admission(trial)["verdict"], "within_budget")
        for row in short[:51]:
            row["trace"]["admission_ns"] = 3_000_001
        self.assertEqual(admission(trial)["exceeded"], ["short.p95"])
        for row in short:
            row["trace"]["admission_ns"] = 1_000_001
        self.assertEqual(admission(trial)["exceeded"], ["short.median"])

    def test_full_build_interval_that_crosses_limit_blocks_promotion(self):
        trial = build_report()
        full = [r for r in trial["runs"] if r["variant"] == "candidate" and r["scenario"] == "full"]
        for row in full[:8]:
            row["wall_ms"] = 105
        self.assertEqual(admission(trial)["verdict"], "inconclusive")
        for row in full:
            row["wall_ms"] = 102
        self.assertEqual(admission(trial)["verdict"], "over_budget")

    def test_invalid_or_incomplete_admissions_do_not_pass(self):
        for change in (dict(pair=1), dict(errors=["stale"]), dict(wall_ms=float("nan")),
                       dict(trace=dict(children=1, wait_ns=1, admission_ns=5)), dict(completions=0),
                       dict(remaining_snapshots=1), dict(returncode=1)):
            trial = build_report()
            trial["runs"][-1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                admission(trial)
        trial = build_report()
        trial["runs"].pop()
        with self.assertRaises(ValueError):
            admission(trial)

    def test_adaptive_requires_time_or_memory_gain(self):
        trial = mixed_report()
        for wall, rss, gain in ((90, 1000, "time"), (91, 1000, None), (101, 850, "memory"),
                                (102, 850, None), (100, 851, None)):
            for row in trial["runs"]["adaptive"]:
                row.update(wall_ms=wall, samples=[dict(rss_bytes=rss)])
            self.assertEqual(adaptive(trial)["gain"], gain)

    def test_incomplete_or_unequal_mixed_work_is_invalid(self):
        for change in (dict(samples=[]), dict(samples=[dict(rss_bytes=False)]), dict(verified=0),
                       dict(routes=0), dict(posts=0), dict(builds=1)):
            trial = mixed_report()
            trial["runs"]["adaptive"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                adaptive(trial)

    def test_require_matched_policy_and_actual_adaptive_admissions(self):
        trial = mixed_report()
        trial["policy"]["max_heavy"] = 1
        with self.assertRaises(ValueError):
            adaptive(trial)
        trial = mixed_report()
        row = trial["runs"]["adaptive"][0]
        for events in ([], trial["runs"]["static"][0]["admissions"], row["admissions"][:2]):
            row["admissions"] = events
            with self.assertRaises(ValueError):
                adaptive(trial)

    def test_noisy_median_or_one_large_memory_peak_blocks_a_gain(self):
        trial = mixed_report()
        for row in trial["runs"]["adaptive"]:
            row.update(wall_ms=85, samples=[dict(rss_bytes=800)])
        for row in trial["runs"]["adaptive"][:8]:
            row.update(wall_ms=100)
        trial["runs"]["adaptive"][0]["samples"].append(dict(rss_bytes=970))
        self.assertIsNone(adaptive(trial)["gain"])


if __name__ == "__main__":
    unittest.main()
