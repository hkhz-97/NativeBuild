import copy
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from check_rebalance_vitest import check, validate_listing, validate_plan


class PlanTests(unittest.TestCase):
    def setUp(self):
        plan = dict(scenario="scenario", lanes=[["a", "b", "c"], ["d"], ["e"]],
                    serial=["end", "cleanup"], together=[["a", "b"]])
        history = dict(success=True, scenario="scenario", scenario_ms=10, serial=plan["serial"],
                       lanes=[dict(overhead_ms=1, files=[["a", 30], ["b", 30], ["c", 30]]),
                              dict(overhead_ms=1, files=[["d", 10]]),
                              dict(overhead_ms=130, files=[["e", 10]])])
        self.request = dict(version=1, plan=plan, history=history)
        next_plan = dict(plan, lanes=[["a", "b"], ["c", "d", "e"], []])
        self.report = dict(version=1, reason="faster", plan=next_plan, before_ms=140, after_ms=61)

    def test_skip_empty_lanes_without_losing_scenario_or_serial_order(self):
        self.assertEqual(validate_plan(self.request, self.report),
                         [["scenario"], ["a", "b"], ["c", "d", "e"], ["end", "cleanup"]])

    def test_require_exact_score_and_reason(self):
        for change in [dict(before_ms=141), dict(after_ms=60), dict(reason="no_gain"),
                       dict(reason="faster", after_ms=True)]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_plan(self.request, dict(self.report, **change))

    def test_scenario_dominates_and_mismatched_history_is_ignored(self):
        plan = self.request["plan"]
        history = self.request["history"]
        history["scenario_ms"] = 200
        report = dict(version=1, plan=plan, reason="no_gain", before_ms=200, after_ms=200)
        validate_plan(self.request, report)
        history["serial"] = []
        with self.assertRaises(ValueError):
            validate_plan(self.request, report)
        validate_plan(self.request, dict(version=1, plan=plan, reason="history_mismatch"))
        history["success"] = False
        validate_plan(self.request, dict(version=1, plan=plan, reason="failed_history"))

    def test_no_history_and_no_serial_files(self):
        plan = dict(self.request["plan"], serial=[])
        request = dict(version=1, plan=plan)
        report = dict(version=1, plan=plan, reason="no_history", before_ms=None, after_ms=None)
        self.assertEqual(validate_plan(request, report), [["scenario"], *plan["lanes"]])

    def test_reject_invalid_coverage_or_placement(self):
        for change in [
                dict(lanes=[["a", "b"], ["c", "d"], []]),
                dict(lanes=[["a", "b"], ["c", "d", "e"], ["extra"]]),
                dict(lanes=[["a", "b"], ["c", "d", "e"], ["c"]]),
                dict(lanes=[["a"], ["b", "c", "d", "e"], []]),
                dict(lanes=[["b", "a"], ["c", "d", "e"], []]),
                dict(lanes=[["a", "b"], ["c", "d", "e"]]),
                dict(scenario="c", lanes=[["a", "b"], ["scenario", "d", "e"], []]),
                dict(serial=["cleanup", "end"]),
                dict(together=[])]:
            with self.subTest(change=change), self.assertRaises(ValueError):
                report = copy.deepcopy(self.report)
                report["plan"].update(change)
                validate_plan(self.request, report)


class ListingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "project"
        self.root.mkdir()
        self.files = ["a.test.ts", "b.test.ts"]
        for name in [*self.files, "extra.test.ts", "other/a.test.ts", "../a.test.ts"]:
            path = self.root / name
            path.parent.mkdir(exist_ok=True)
            path.touch()

    def entry(self, name, project="live"):
        return dict(file=str((self.root / name).resolve()), projectName=project)

    def test_file_discovery_can_return_a_different_order(self):
        listing = [self.entry(name) for name in reversed(self.files)]
        self.assertIsNone(validate_listing(self.root, "live", self.files, listing))

    def test_reject_symlink_and_non_file(self):
        (self.root / "link").symlink_to(self.root.parent / "a.test.ts")
        for name in ["link", "other", "absent"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                validate_listing(self.root, "live", [name],
                                 [dict(file=str(self.root / name), projectName="live")])

    @patch("check_rebalance_vitest.subprocess.run")
    def test_discover_full_inventory_then_only_nonempty_selections(self, run):
        a, b = self.files
        plan = dict(scenario=a, lanes=[[], [b]], serial=[])
        data = json.dumps(dict(version=1, plan=plan)).encode()
        report = dict(version=1, plan=plan, reason="no_history")
        results = [report, [self.entry(a), self.entry(b)], [self.entry(a)], [self.entry(b)]]
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=json.dumps(r)) for r in results]
        summary = check(self.root, "live", "nativebuild", data)
        self.assertEqual(summary["discovery_calls"], 3)
        self.assertFalse(summary["tests_executed"])
        commands = [call.args[0] for call in run.call_args_list]
        discovery = ["node", self.root / "node_modules/vitest/vitest.mjs", "list",
                     "--filesOnly", "--json", "--project", "live"]
        self.assertEqual(commands, [["nativebuild", "scheduler", "rebalance"], discovery,
                                    [*discovery, a], [*discovery, b]])

    @patch("check_rebalance_vitest.subprocess.run")
    def test_reject_substring_overlap_even_if_full_discovery_matches(self, run):
        a = self.files[0]
        plan = dict(scenario=a, lanes=[["other/" + a]], serial=[])
        data = json.dumps(dict(version=1, plan=plan)).encode()
        report = dict(version=1, plan=plan, reason="no_history")
        both = [self.entry(a), self.entry("other/" + a)]
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=json.dumps(r))
                           for r in [report, both, both]]
        with self.assertRaises(ValueError):
            check(self.root, "live", "nativebuild", data)
        self.assertEqual(run.call_count, 3)

    @patch("check_rebalance_vitest.subprocess.run")
    def test_reject_project_patterns_before_discovery(self, run):
        for name in ["", "-h", "!live", "live*", "one,two"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                check(self.root, name, "nativebuild", b"{}")
        run.assert_not_called()

    def test_exact_inventory_in_one_project(self):
        a, b = map(self.entry, self.files)
        for listing in [[a], [a, a], [a, b, b], [a, b, self.entry("extra.test.ts")],
                        [a, b, self.entry("other/a.test.ts")], [self.entry("../a.test.ts"), b],
                        [a, self.entry("b.test.ts", "unit")]]:
            with self.subTest(listing=listing), self.assertRaises(ValueError):
                validate_listing(self.root, "live", self.files, listing)
