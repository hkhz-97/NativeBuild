"""Validate captured handoff timings without launching a database."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from measure_postgres_handoff import compare, validate


class HandoffReportTests(unittest.TestCase):
    def setUp(self):
        names = [str(n) for n in range(11)]
        self.lanes = [names[:2], names[2:5], names[5:8], names[8:]]
        self.row = dict(lanes=deepcopy(self.lanes), coverage=11, teardown_verified=True,
                        idle_ms=[0, 3, 5, 6], init_ms=20, start_ms=15, migration_ms=3,
                        copy_ms=5, parallel_ms=30, serial_ms=2, stop_ms=5, cleanup_ms=2, wall_ms=90,
                        calibration=dict(success=True, files=dict.fromkeys(names, 2),
                                         scenario_ms=10, reset_ms=8))

    def test_require_complete_timeline_and_teardown(self):
        validate(self.row, "reuse", self.lanes)
        for change in (dict(coverage=10), dict(teardown_verified=False), dict(idle_ms=[1] * 4),
                       dict(idle_ms=[12, 0, 0, 0]), dict(idle_ms=[0, 29, 0, 0]),
                       dict(wall_ms=70), dict(serial_ms=0), dict(migration_ms=-1)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(dict(self.row, **change), "reuse", self.lanes)
        for change in (dict(success=False), dict(files={}), dict(reset_ms=None),
                       dict(reset_ms=21), dict(scenario_ms=0)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate(dict(self.row, calibration=dict(self.row["calibration"], **change)), "reuse", self.lanes)

    def test_reject_drift_and_unapproved_second_jobs(self):
        with self.assertRaises(ValueError):
            validate(self.row, "rebalance", self.lanes)
        self.row["lanes"][0].reverse()
        with self.assertRaises(ValueError):
            validate(self.row, "reuse", self.lanes)

    def test_require_retirement_proof_only_for_retired_route(self):
        with self.assertRaises(ValueError):
            validate(self.row, "retire", self.lanes)
        self.row["retired"] = True
        validate(self.row, "retire", self.lanes)
        with self.assertRaises(ValueError):
            validate(self.row, "reuse", self.lanes)

    @patch("measure_postgres_handoff.trial")
    @patch("measure_postgres_handoff.timed")
    def test_frozen_plan_must_reproduce_before_running_workers(self, timed, trial):
        original = [[], self.lanes[1] + self.lanes[0], *self.lanes[2:]]
        sample = dict(self.row, mode="calibration", lanes=original)
        earlier = dict(mode="plan", fixed=original, rebalance=original, reuse=self.lanes)
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "comparison.jsonl"
            path.write_text(json.dumps(sample) + "\n" + json.dumps(earlier) + "\n")
            timed.return_value = (dict(earlier, reuse=original), [])
            with self.assertRaisesRegex(ValueError, "did not reproduce"):
                compare(work, "cli", 1, path)
            trial.assert_not_called()

    def test_only_calibration_resets_an_unused_worker(self):
        self.lanes[1] += self.lanes[0]
        self.lanes[0] = []
        self.row["lanes"] = self.lanes
        validate(self.row, "calibration", None)
        with self.assertRaises(ValueError):
            validate(self.row, "reuse", self.lanes)
        self.row["calibration"]["reset_ms"] = None
        for mode in ("fixed", "rebalance", "reuse"):
            validate(self.row, mode, self.lanes)
