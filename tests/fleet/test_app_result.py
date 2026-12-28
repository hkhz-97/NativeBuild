"""Verify the quick-app worker reply without opening SSH or launching a build."""
import json
import math
import unittest

import app_result


def usage(*values):
    low, middle, high = values or (None, None, None)
    return {key: dict(low=low, median=middle, peak=high) for key in ("cpu_pct", "rss_bytes")}


def example():
    def short(name):
        return dict(step=name, wall_ms=10, sample_count=0, missed_samples=0, usage=usage())

    verify = dict(step="verify", wall_ms=440, sample_count=3, missed_samples=1, usage=usage(1, 2, 4),
                  cache_restored=False, stages_ms=dict(lint=40, typecheck=120, test=60, build=190))
    build = dict(step="build", wall_ms=240, sample_count=2, missed_samples=0, usage=usage(2, 4, 6),
                 cache_restored=True, stages_ms=dict(build=210))
    return dict(wall_ms=920, measured_ms=710, interval_ms=100, sample_count=5, missed_samples=1,
                unsampled_commands=3, usage=usage(1, 2, 6), tests=6, http_checks=2,
                stale_approval_rejected=True, steps=[short("inspect"), verify, short("inspect edit"),
                                                     short("stale approval"), build])


class ApplicationResultTests(unittest.TestCase):
    def test_roundtrip_preserves_all_measurements(self):
        record = json.loads(json.dumps(example()))
        self.assertIs(app_result.validate(record), record)
        self.assertEqual(record, example())

    def test_no_samples_requires_explicit_absence(self):
        record = example()
        for row in [record, *record["steps"]]:
            row.update(sample_count=0, usage=usage())
        record["unsampled_commands"] = 5
        self.assertEqual(app_result.validate(record), record)
        record["usage"] = usage(0, 0, 0)
        with self.assertRaises(ValueError):
            app_result.validate(record)

    def test_step_order_and_required_fields(self):
        for key in example():
            record = example()
            del record[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                app_result.validate(record)
        record = example()
        steps = record["steps"]
        for wrong in (None, [], steps[:-1], steps[::-1], [steps[2], *steps[1:]], [None, *steps[1:]]):
            with self.assertRaises(ValueError):
                app_result.validate(dict(record, steps=wrong))

    def test_reject_incomplete_evidence_and_unexpected_metadata(self):
        for path, value in [
                (("tests",), 5), (("tests",), 6.0), (("http_checks",), 1),
                (("interval_ms",), 10), (("stale_approval_rejected",), 1),
                (("run_id",), 10), (("steps", 0, "source"), "unexpected"),
                (("steps", 1, "cache_restored"), True), (("steps", 4, "cache_restored"), 1),
                (("steps", 1, "stages_ms"), {"build": 5}), (("steps", 4, "stages_ms", "test"), 0),
                (("steps", 3, "stages_ms"), {}), (("steps", 1, "stages_ms", "lint"), True),
                (("steps", 4, "stages_ms", "build"), 241), (("steps", 1, "stages_ms", "lint"), 80),
                (("wall_ms",), 709), (("measured_ms",), 711), (("steps", 0, "wall_ms"), False),
                (("missed_samples",), True), (("unsampled_commands",), 2), (("sample_count",), 6),
                (("steps", 0, "usage", "cpu_pct"), None), (("usage", "host"), "unexpected"),
                (("usage", "cpu_pct", "low"), 0), (("usage", "rss_bytes", "peak"), 7),
                (("usage", "cpu_pct", "median"), 5), (("steps", 1, "usage", "rss_bytes", "peak"), -1),
                (("steps", 4, "usage", "cpu_pct", "median"), 3),
                (("steps", 1, "usage", "cpu_pct", "low"), True),
                (("steps", 0, "usage", "cpu_pct", "peak"), 0),
                (("steps", 1, "wall_ms"), float("inf")), (("usage", "cpu_pct", "peak"), float("nan")),
                (("measured_ms",), 10**400)]:
            record = example()
            target = record
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path, value=value), self.assertRaises(ValueError):
                app_result.validate(record)

    def test_impossible_sampling_cadence_rejected_even_when_counts_match(self):
        record = example()
        record["missed_samples"] += 1
        record["steps"][1]["missed_samples"] += 1
        with self.assertRaises(ValueError):
            app_result.validate(record)

    def test_deadline_rounding_allows_a_last_missed_reading(self):
        record = example()
        # Repeated target += 0.1 and subtracting the start clock can round down.
        delay = math.nextafter(100.0, 0)
        record["steps"][0].update(wall_ms=delay, missed_samples=1)
        record.update(measured_ms=800, missed_samples=2)
        self.assertEqual(app_result.validate(record)["unsampled_commands"], 3)
        record["steps"][0]["wall_ms"] = 99
        record["measured_ms"] = 799
        with self.assertRaises(ValueError):
            app_result.validate(record)

    def test_slow_sampler_can_skip_windows_and_report_fractional_median_rss(self):
        record = example()
        verify, build = record["steps"][1], record["steps"][4]
        verify.update(wall_ms=2100, sample_count=1, usage=usage(1, 1, 1))
        build.update(wall_ms=1300, sample_count=1, usage=usage(4, 4, 4))
        record.update(wall_ms=4000, measured_ms=3430, sample_count=2, usage=usage(1, 2.5, 4))
        self.assertEqual(app_result.validate(record)["usage"]["rss_bytes"]["median"], 2.5)
        verify["usage"]["cpu_pct"]["low"] = 0
        with self.assertRaises(ValueError):
            app_result.validate(record)
