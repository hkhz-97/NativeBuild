"""Verify idle measurement windows and mode isolation without timing a process."""
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import measure_idle


def fixture():
    def row(tick, cpu):
        return dict(mach_ticks=tick, cpu_pct=cpu, rss_bytes=1000, processes=1)
    window = dict(start=10, end=50, cpu_ns=1000000, readings=2)
    return dict(returncode=0, stdout=json.dumps(window), missed_samples=1,
                samples=[row(5, 90), row(10, 80), row(30, 2), row(50, 0), row(60, 99)])


class IdleTests(unittest.TestCase):
    def setUp(self):
        self.proc = Mock()
        self.proc.usage.return_value = {}
        self.clock = SimpleNamespace(milliseconds_per_tick=lambda: 0.5)
        modules = patch.dict(sys.modules, {"process_usage": self.proc, "mach_clock": self.clock})
        modules.start()
        self.addCleanup(modules.stop)

    def test_only_complete_intervals_and_independent_cpu_average(self):
        report = measure_idle.summarize(fixture(), 0.5)
        self.assertEqual(report, dict(wall_ms=20, avg_cpu_pct=5, readings=2,
                                      sample_count=2, missed_samples=1))
        rows = self.proc.usage.call_args.args[0]
        self.assertEqual([s["cpu_pct"] for s in rows], [2, 0])

    def test_unobserved_failed_and_extra_processes_are_invalid(self):
        result = fixture()
        result["samples"][2]["processes"] = 2
        for invalid in [result, dict(fixture(), samples=[]), dict(fixture(), returncode=1)]:
            with self.assertRaises(ValueError):
                measure_idle.summarize(invalid, 0.5)

    def test_reverse_changes_only_the_order(self):
        self.proc.measure.side_effect = lambda *a, **k: fixture()
        for reverse in (True, False):
            self.proc.measure.reset_mock()
            report = measure_idle.run(5, reverse)
            calls = self.proc.measure.call_args_list
            modes = [c.args[0][-3] for c in calls]
            self.assertEqual(modes, ["monitored", "baseline"] if reverse else ["baseline", "monitored"])
            self.assertEqual(modes, list(report["order"]))
            self.assertEqual(calls[0].kwargs, calls[1].kwargs)
            self.assertTrue(calls[0].kwargs["include_ticks"])
            self.assertEqual(calls[0].kwargs["interval"], 0.010)

    def test_worker_excludes_warmup_and_stops_monitor(self):
        self.proc._ticks.side_effect = [10, 20]
        monitor = Mock()
        context = Mock()
        context.__enter__ = Mock(return_value=monitor)
        context.__exit__ = Mock(return_value=False)
        factory = Mock(return_value=context)
        with patch.dict(sys.modules, {"capacity": Mock(), "monitor": SimpleNamespace(Monitor=factory)}), \
                patch.object(measure_idle.time, "sleep", side_effect=lambda _: factory.call_args.args[0]()), \
                patch.object(measure_idle.time, "process_time_ns", side_effect=[100, 103]):
            self.assertEqual(measure_idle.worker("monitored", 1),
                             dict(start=10, end=20, cpu_ns=3, readings=1))
        context.__exit__.assert_called_once()

    def test_silent_monitor_cannot_pass_as_low_overhead(self):
        self.proc._ticks.side_effect = [10, 20]
        from contextlib import nullcontext
        factory = lambda _: nullcontext(Mock())
        with patch.dict(sys.modules, {"capacity": Mock(), "monitor": SimpleNamespace(Monitor=factory)}), \
                patch.object(measure_idle.time, "sleep"), self.assertRaises(ValueError):
            measure_idle.worker("monitored", 1)
