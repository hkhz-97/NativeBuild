"""Synthetic measurements only. No worker processes or network access."""
import json
import unittest

from results import summarize, validate_reply


def job(index, cpu=20):
    observed = cpu is not None
    return dict(job=index, wall_ms=10, inspect_ms=1, run_ms=9, queue_ms=0,
                cpu_pct=dict(low=cpu - 2, median=cpu, peak=cpu + 5) if observed else None,
                rss_bytes=dict(low=100, median=200, peak=700) if observed else dict.fromkeys(
                    ("low", "median", "peak")),
                sample_count=3 if observed else 0, missed_samples=1,
                unsampled_commands=1 if observed else 2)


def trial(serial, parallel, distributed):
    def batch(wall, groups):
        return dict(wall_ms=wall, hosts=[dict(elapsed_ms=wall - 1, jobs=[job(i) for i in group])
                                        for group in groups])
    return dict(serial=batch(serial, [[0, 1]]), parallel=batch(parallel, [[0, 1]]),
                distributed=batch(distributed, [[0], [1]]))


class ResultsTests(unittest.TestCase):
    def test_orders_replies_and_checks_assignments(self):
        self.assertEqual(validate_reply([job(7), job(1)], [1, 7]), [job(1), job(7)])
        for reply, jobs in [
            ([job(0)], [0, 1]), ([job(0), job(0)], [0, 1]), ([job(1)], [0]),
            ([job(1), job(1)], [1, 1]), ([job(True)], [1]), ([job(0)], [False]),
            (None, [0]), ({"job": 0}, [0]), ([None], [0]),
        ]:
            with self.assertRaises(ValueError):
                validate_reply(reply, jobs)

    def test_strict_schema_and_finite_measurements(self):
        for field in job(0):
            row = job(0)
            del row[field]
            with self.assertRaises(ValueError):
                validate_reply([row], [0])
        for field, value in [
            ("log", "unexpected"), ("wall_ms", float("inf")), ("queue_ms", -1),
            ("run_ms", float("nan")), ("inspect_ms", True), ("missed_samples", 0.5),
            ("wall_ms", 15), ("queue_ms", 10), ("unsampled_commands", 2),
            ("sample_count", 0), ("unsampled_commands", 3), ("cpu_pct", None),
            ("rss_bytes", {"peak": 2}), ("cpu_pct", dict(low=4, median=3, peak=5)),
            ("rss_bytes", dict(low=0, median=2, peak=float("inf"))),
        ]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_reply([{**job(0), field: value}], [0])

    def test_compares_paired_times_and_omits_job_ids(self):
        data = [trial(120, 100, 100), trial(130, 105, 80), trial(140, 50, 90)]
        summary = summarize(data)
        self.assertEqual(summary["rounds"], 3)
        self.assertEqual(summary["comparisons"]["parallel"], dict(median_delta_ms=0, wins=1, ties=1))
        self.assertEqual(summary["comparisons"]["serial"], dict(median_delta_ms=-50, wins=3, ties=0))
        route = summary["routes"]["distributed"]
        self.assertEqual(route["total_ms"], 270)
        self.assertEqual(route["wall_ms"], dict(low=80, median=90, peak=100))
        self.assertEqual(route["hosts"][1]["elapsed_ms"]["median"], 89)
        self.assertNotIn('"job":', json.dumps(summary, allow_nan=False))

    def test_aggregates_observed_jobs_without_summing_peaks(self):
        data = [trial(120, 100, 90), trial(120, 90, 100)]
        for sample in data:
            sample["distributed"]["hosts"][1]["jobs"] = [job(1, None)]
        data[1]["parallel"]["hosts"][0]["jobs"] = [job(0, 200), job(1, None)]
        routes = summarize(data)["routes"]
        host = routes["parallel"]["hosts"][0]
        self.assertEqual(host["jobs"], 4)
        self.assertEqual(host["sample_count"], 9)
        self.assertEqual(host["unsampled_commands"], 5)
        self.assertEqual(host["cpu_pct"], dict(low=18, median=20, peak=205))
        self.assertEqual(host["rss_bytes"]["peak"], 700)
        self.assertIsNone(routes["distributed"]["hosts"][1]["cpu_pct"]["median"])

    def test_rejects_missing_rounds_and_assignment_drift(self):
        for data in ([], [{}]):
            with self.assertRaises(ValueError):
                summarize(data)
        for groups in ([[job(0)]], [[job(0)], [job(0)]], [[job(1)], [job(0)]]):
            data = [trial(120, 100, 90), trial(120, 100, 90)]
            data[1]["distributed"]["hosts"] = [dict(elapsed_ms=80, jobs=rows) for rows in groups]
            with self.assertRaises(ValueError):
                summarize(data)
