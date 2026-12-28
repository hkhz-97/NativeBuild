"""Verify session monitoring with a controlled sensor and monotonic clock."""
from threading import Event
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import patch

import monitor


class MonitorTests(unittest.TestCase):
    def test_reads_during_sampling_return_only_the_latest_complete_copy(self):
        started = [Event() for _ in range(3)]
        release = [Event(), Event()]
        steps = iter(range(len(started)))
        now = 1.0

        def sample():
            index = next(steps)
            started[index].set()
            gate = release[index] if index < len(release) else session._stop
            if not gate.wait(3):
                raise TimeoutError("Reader waited for the pending sample")
            return {"idle_cores": index}

        # Entering the next sensor call proves the last sample was published.
        clock = SimpleNamespace(monotonic=lambda: now)
        with patch.object(monitor, "time", clock), patch.object(monitor.Monitor, "INTERVAL", 0):
            with monitor.Monitor(sample) as session:
                try:
                    self.assertTrue(started[0].wait(3))
                    self.assertIsNone(session.read())
                    now = 1.25
                    release[0].set()
                    self.assertTrue(started[1].wait(3))
                    state, age = session.read()
                    self.assertEqual(age, 250)
                    state["idle_cores"] = 99
                    self.assertEqual(session.read(), ({"idle_cores": 0}, 250))
                    now = 1.5
                    self.assertEqual(session.read(), ({"idle_cores": 0}, 500))
                    now = 1.625
                    self.assertIsNone(session.read())
                    release[1].set()
                    self.assertTrue(started[2].wait(3))
                    self.assertEqual(session.read(), ({"idle_cores": 1}, 375))
                finally:
                    for event in release:
                        event.set()
        self.assertFalse(session._thread.is_alive())
        self.assertIsNone(session.read())

    def test_sensor_failure_invalidates_previous_reading_and_propagates_on_exit(self):
        failure = ValueError("Invalid host capacity")
        samples = iter([{"idle_cores": 2}])

        def sample():
            state = next(samples, None)
            if state is None:
                raise failure
            return state

        with patch.object(monitor.Monitor, "INTERVAL", 0), self.assertRaises(ValueError) as exit_error:
            with monitor.Monitor(sample) as session:
                session._thread.join(timeout=3)
                self.assertFalse(session._thread.is_alive())
                with self.assertRaises(ValueError) as read_error:
                    session.read()
                self.assertIs(read_error.exception.__cause__, failure)
        self.assertIs(exit_error.exception.__cause__, failure)

    def test_worker_exception_stops_thread_and_remains_visible(self):
        started = Event()

        def sample():
            started.set()
            return {"idle_cores": 1}

        with self.assertRaisesRegex(RuntimeError, "worker stopped"):
            with monitor.Monitor(sample) as session:
                self.assertTrue(started.wait(3))
                raise RuntimeError("worker stopped")
        self.assertFalse(session._thread.is_alive())
        self.assertIsNone(session.read())


class OccupancyTests(unittest.TestCase):
    def test_completed_commands_overlap_published_and_in_flight_windows(self):
        state = dict(logical_cores=8, idle_cores=1.0, available_bytes=1024, load_1m=3.0)
        starts = [Event() for _ in range(3)]
        release = [Event(), Event()]
        steps = iter(range(3))
        now = 1000
        clock = SimpleNamespace(monotonic=lambda: now / 1000)
        # Half-millisecond ticks begin ten seconds before the monotonic origin.
        source = SimpleNamespace(_ticks=lambda: (now + 10000) * 2)

        def sample():
            index = next(steps)
            starts[index].set()
            gate = release[index] if index < 2 else session._stop
            if not gate.wait(3):
                raise TimeoutError("Accounting waited for the pending sample")
            return state

        with patch.object(monitor, "time", clock), patch.object(monitor.Monitor, "INTERVAL", 0), \
                patch.dict(sys.modules, {"process_usage": source}):
            with monitor.Monitor(sample) as session:
                try:
                    self.assertTrue(starts[0].wait(3))
                    now = 1020
                    # Only 20 ms fall inside the first window. Clamp the spike to two cores.
                    session.account([dict(mach_ticks=22040, interval_ms=40, cpu_pct=800)], 0.5)
                    now = 1050
                    release[0].set()
                    self.assertTrue(starts[1].wait(3))
                    self.assertAlmostEqual(session.read()[0]["idle_cores"], 1.8)
                    now = 1075
                    # The next command spans the last 30 ms of the first observation
                    # and the first 25 ms of the second, at one core throughout.
                    rows = [dict(mach_ticks=22150, interval_ms=55, cpu_pct=100)]
                    session.account(rows, 0.5)
                    session.account(rows, 0.5)
                    self.assertAlmostEqual(session.read()[0]["idle_cores"], 2.4)
                    now = 1100
                    release[1].set()
                    self.assertTrue(starts[2].wait(3))
                    self.assertEqual(session.read()[0], dict(state, idle_cores=1.5))
                    self.assertEqual(state["idle_cores"], 1)
                    # Multiple concurrent jobs can never free more than all logical cores.
                    for offset in range(5):
                        session.account([dict(mach_ticks=22200 - offset, interval_ms=50, cpu_pct=200)], 0.5)
                    self.assertEqual(session.read()[0], dict(state, idle_cores=8))
                finally:
                    for event in release:
                        event.set()

    def test_only_bounded_nonoverlapping_intervals_can_contribute(self):
        window = monitor._Occupancy(1)
        window.end = 1050
        rows = [dict(mach_ticks=t, interval_ms=30, cpu_pct=100)
                for t in (1000, 1030, 1030, 1050, 1080)]
        window.account(rows, 1, 0, 0)
        self.assertAlmostEqual(window.credit, 50)
        self.assertEqual(window.seen, {1030, 1050})
        # The deduplication index refuses excess rows instead of evicting keys.
        window.LIMIT = 3
        for end in range(1001, 1030):
            window.account([dict(mach_ticks=end, interval_ms=1, cpu_pct=200)], 1, 0, 0)
        self.assertEqual(len(window.seen), 3)
        self.assertEqual(window.credit, 52)

    def test_clock_uncertainty_and_invalid_samples_never_increase_credit(self):
        window = monitor._Occupancy(1)
        window.end = 1050
        window.account([dict(mach_ticks=1030, interval_ms=20, cpu_pct=100)], 1, -2, 1)
        self.assertEqual(window.credit, 17)
        for bad in (float("nan"), float("inf"), -1):
            for duration, cpu in ((bad, 100), (20, bad)):
                window.account([dict(mach_ticks=1050, interval_ms=duration, cpu_pct=cpu)], 1, 0, 0)
        self.assertEqual(window.credit, 17)
