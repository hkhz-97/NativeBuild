import copy
import unittest

from measure_interactive import InvalidTrial, comparison, source, validate, verdict


def rows(times):
    return [dict(feedback_ms=value, wall_ms=1000) for value in times]


class InteractiveComparison(unittest.TestCase):
    def test_one_scenario_cannot_qualify_the_pair(self):
        light = dict(light_during_build=dict(verdict="within_budget"))
        self.assertEqual(verdict(light), "partial")
        for result in ("over_budget", "inconclusive", "smoke", "within_budget"):
            self.assertEqual(verdict(dict(light, watch_edit=dict(verdict=result))), result)

    def test_limit_applies_to_feedback_p95_per_scenario(self):
        static = rows([100] * 100)
        light = comparison(dict(static=static, adaptive=rows([105] * 100)))
        watch = comparison(dict(static=static, adaptive=rows([100] * 94 + [106] * 6)))
        self.assertEqual(light["verdict"], "within_budget")
        self.assertEqual(watch["verdict"], "over_budget")
        self.assertEqual(watch["ratio"], 1.06)

    def test_uncertain_tail_and_short_matched_runs_cannot_qualify(self):
        runs = dict(static=rows([100] * 100), adaptive=rows([100] * 95 + [120] * 5))
        result = comparison(runs)
        self.assertEqual(result["ratio"], 1)
        self.assertGreater(result["ratio_ci95"][1], 1.05)
        self.assertEqual(result["verdict"], "inconclusive")
        for size in (2, 20, 99):
            short = comparison({key: values[:size] for key, values in runs.items()})
            self.assertEqual(short["verdict"], "smoke")
            if size < 20:
                self.assertIsNone(short["ratio"])
        runs["adaptive"].pop()
        with self.assertRaises(InvalidTrial):
            comparison(runs)

    def test_same_size_edits_are_distinct(self):
        edits = {source(i) for i in range(101)}
        self.assertEqual(len(edits), 101)
        self.assertEqual(len({len(edit.encode()) for edit in edits}), 1)

    def test_watch_requires_current_approved_source_and_exactly_one_execution(self):
        watch = dict(session_id="session", generation=2, superseded_generation=None,
                     superseded_request_id=None)
        start = dict(project="project", source_hash="edited", task="check", status="running",
                     run_id=7, details=dict(request_id=12, watch=watch, adaptive={}))
        end = dict(start, status="passed", exit_code=0, checks=dict(fast="passed"))
        args = (("project", "edited"), "adaptive", "check")
        seen = set()
        validate([start, end], *args, seen, "session", 2)
        with self.assertRaises(InvalidTrial):
            validate([start, end], *args, seen, "session", 2)
        for modify in (lambda row: row.update(status="cancelled"),
                       lambda row: row.update(source_hash="old"),
                       lambda row: row["checks"].update(fast="pending"),
                       lambda row: row["details"].pop("adaptive"),
                       lambda row: row["details"].update(request_id=13)):
            changed = copy.deepcopy(end)
            modify(changed)
            with self.assertRaises(InvalidTrial):
                validate([start, changed], *args, set(), "session", 2)
        for patch in (dict(session_id="other"), dict(generation=1), dict(superseded_generation=1)):
            changed = copy.deepcopy([start, end])
            for event in changed:
                event["details"]["watch"].update(patch)
            with self.assertRaises(InvalidTrial):
                validate(changed, *args, set(), "session", 2)


if __name__ == "__main__":
    unittest.main()
