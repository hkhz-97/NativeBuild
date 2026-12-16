import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from measure_mixed import InvalidTrial
from measure_speed import SpeedTrial, contrast, order, verify_round, verdict


class SpeedTests(unittest.TestCase):
    def test_positions_and_pairwise_order_are_balanced(self):
        for size in (3, 4, 5, 6):
            names = tuple(range(size))
            rounds = [order(names, i) for i in range(2 * size)]
            for a in names:
                self.assertEqual(sorted(row.index(a) for row in rounds), sorted(names * 2))
                for b in names:
                    if a != b:
                        self.assertEqual(sum(row.index(a) < row.index(b) for row in rounds), size)

    def test_matched_outputs_and_distinct_edits_required(self):
        first = dict(inputs="abc", output_sha256="one")
        second = dict(inputs="def", output_sha256="two")
        seen = set()
        verify_round([first, first], seen)
        for row in (first, dict(second, output_sha256="one"), dict(second, inputs="abc")):
            with self.assertRaises(InvalidTrial):
                verify_round([row, row], seen)
        for row in (dict(second, inputs="stale"), dict(second, output_sha256="stale")):
            with self.assertRaises(InvalidTrial):
                verify_round([second, row], seen)
        verify_round([second, second], seen)

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_separate_static_homes_and_optional_node_flags(self, _which):
        args = SimpleNamespace(baseline="old", binary="new", runtime=None, node_arg=["--v8-pool-size=1"])
        with tempfile.TemporaryDirectory() as work:
            trials = {name: SpeedTrial(Path(work) / name, args, name)
                      for name in ("node", "baseline", "candidate", "tuned", "legacy")}
            self.assertEqual(len({t.state for t in trials.values()}), len(trials))
            self.assertEqual(trials["node"].command()[0], ["node", "workflow.mjs"])
            self.assertEqual(trials["tuned"].command()[0], ["node", "--v8-pool-size=1", "workflow.mjs"])
            self.assertEqual(trials["baseline"].binary, "old")
            self.assertEqual(trials["candidate"].binary, "new")
            self.assertTrue(trials["baseline"].scheduled and trials["candidate"].scheduled)
            self.assertFalse(trials["legacy"].scheduled)

    def test_runtime_changes_only_selected_routes(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work).resolve()
            default, alternate = (base / name / "node" for name in ("default-bin", "other-bin"))
            for executable in (default, alternate):
                executable.parent.mkdir()
                executable.touch(mode=0o755)
            args = SimpleNamespace(baseline="old", binary="new", runtime=alternate, node_arg=[])
            with patch.dict(os.environ, PATH=str(default.parent)):
                trials = {name: SpeedTrial(base / name, args, name)
                          for name in ("node", "baseline", "candidate", "runtime", "legacy")}
                self.assertEqual(os.environ["PATH"], str(default.parent))
            for name in ("node", "baseline"):
                self.assertEqual(trials[name].executable, default)
                self.assertEqual(trials[name].runtime, "node")
            for name in ("candidate", "runtime", "legacy"):
                self.assertEqual(trials[name].executable, alternate)
                self.assertEqual(trials[name].runtime, "runtime")
            self.assertNotEqual(trials["node"].node_identity, trials["runtime"].node_identity)
            self.assertEqual(trials["runtime"].command(), trials["node"].command())

    def test_verdict_requires_both_scenarios_and_paired_evidence(self):
        def compare(values):
            old = [dict(wall_ms=100, admission_ms=0.1)] * len(values)
            new = [dict(wall_ms=v, admission_ms=0.6) for v in values]
            return contrast(old, new)

        fast, slow, uncertain = compare([80] * 20), compare([120] * 20), compare([90] * 11 + [110] * 9)
        self.assertAlmostEqual(fast["median_change_pct"], -20)
        self.assertAlmostEqual(fast["admission_delta_ms"]["median"], 0.5)
        self.assertLess(fast["paired_change_pct"]["median_ci95"][1], 0)
        self.assertEqual(verdict(fast, fast), "faster")
        self.assertEqual(verdict(slow, slow), "slower")
        self.assertEqual(verdict(fast, slow), "inconclusive")
        self.assertEqual(verdict(fast, uncertain), "inconclusive")
        self.assertEqual(verdict(fast, compare([80] * 19)), "smoke")
        self.assertEqual(verdict(fast, dict(fast, median_change_pct=1)), "inconclusive")
        with self.assertRaises(InvalidTrial):
            contrast([dict(wall_ms=10)], [])
