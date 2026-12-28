"""Check scheduling boundaries without starting workers or opening connections."""
from concurrent.futures import Future
import io
import shlex
import sys
import unittest
from unittest.mock import Mock, patch

import measure
from test_planner import host
from test_results import job


class FakeSession:
    def __init__(self, _):
        self.adaptive = False
        self.closed = False
        self.calls = []

    def capacity(self):
        return host()

    def run(self, assignment):
        slots, jobs, case = assignment
        self.calls.append(assignment)
        return dict(elapsed_ms=20, jobs=[job(i) for i in jobs])

    def close(self):
        self.closed = True


class ScheduledTests(unittest.TestCase):
    def test_same_capacity_bootstrap_on_every_mac(self):
        for cached in (True, False):
            cmd = measure.command(None, cached, True)
            self.assertEqual(shlex.split(measure.command("guest@100.64.0.1", cached, True)[-1]), cmd)
            compile(cmd[-1], "<worker>", "exec")
            self.assertIn("def snapshot(", cmd[-1])
            self.assertNotIn("def snapshot(", measure.command(None, cached)[-1])

    def test_explicit_workload_and_exclusive_modes(self):
        for args in (["--adaptive-only"], ["--adaptive-only", "--adaptive", "--workload", "cpu"]):
            with patch.object(sys, "argv", ["measure.py", "--loopback", *args]), \
                    patch.object(measure, "compare") as run, patch("sys.stderr", io.StringIO()), \
                    self.assertRaises(SystemExit):
                measure.main()
            run.assert_not_called()

    def test_small_batch_never_opens_sessions_or_touches_cache(self):
        local = FakeSession(None)
        with patch.object(measure, "local_capacity", return_value=host()), \
                patch.object(measure, "LocalSession", return_value=local), \
                patch.object(measure, "Session", side_effect=AssertionError), \
                patch.object(measure, "provision_cached", side_effect=AssertionError):
            result = measure.compare(["one", "two"], 3, 1, ["tiny"], 3, True, standalone=True)
        self.assertTrue(local.closed)
        self.assertEqual(result["transport"], "local")
        self.assertEqual(len(local.calls), 1)
        self.assertNotIn("first_wave", result)
        self.assertNotIn("net_saving_ms", result)

    def test_repeated_work_can_skip_the_busy_controller(self):
        workers = [FakeSession(None) for _ in range(3)]
        workers[0].capacity = lambda: host(available_bytes=1)
        with patch.object(measure, "local_capacity", return_value=host(idle_cores=0)), \
                patch.object(measure, "Session", side_effect=workers), \
                patch.object(measure, "provision_cached", return_value={"setup_ms": 8}):
            report = measure.compare(["one", "two"], 12, 6, ["cpu"], 6, True, standalone=True)
        self.assertEqual(report["transport"], "ssh")
        self.assertTrue(all(w.adaptive and w.closed for w in workers))
        self.assertEqual([len(w.calls) for w in workers], [0, 6, 6])
        results = report["workloads"]["cpu"]
        self.assertEqual(results["comparisons"], {})
        self.assertTrue(all(p["jobs"] == [0, 6, 6] for p in results["plans"]))
        self.assertEqual(list(results["routes"]), ["adaptive"])

    def test_budget_failure_stops_before_jobs_and_closes(self):
        workers = [FakeSession(None) for _ in range(3)]
        for w in workers:
            w.capacity = lambda: host(available_bytes=0)
        with patch.object(measure, "local_capacity", return_value=host(available_bytes=0)), \
                patch.object(measure, "Session", side_effect=workers), \
                patch.object(measure, "provision", return_value={}), self.assertRaises(ValueError):
            measure.compare(["one", "two"], 3, 1, ["tiny"], 3, standalone=True)
        self.assertTrue(all(w.closed and not w.calls for w in workers))

    def test_late_peers_receive_no_jobs_and_stale_readings_are_discarded(self):
        local, peer, stale = host(), host(rtt=1), Future()
        workers = [FakeSession(None) for _ in range(3)]
        pool = Mock()
        def resolved(state):
            f = Future()
            f.set_result(state)
            return f
        pool.submit.side_effect = [
            resolved(local), stale, resolved(peer),
            resolved(local), resolved(peer),
            resolved(local), resolved(host(rtt=20)), resolved(peer)]
        probes = measure.Probes(workers, pool)
        with patch.object(measure, "wait", side_effect=lambda fs, timeout: (
                {f for f in fs if f.done()}, {f for f in fs if not f.done()})):
            trial = measure.scheduled_trial(workers, 12, "cpu", 6, [300] * 3, probes)
            self.assertIsNone(trial["hosts"][1])
            self.assertFalse(workers[1].calls)
            self.assertEqual(probes.collect(), [local, None, peer])
            self.assertEqual(pool.submit.call_count, 5)
            stale.set_result(host(rtt=3000))
            self.assertEqual(probes.collect()[1]["rtt_ms"], 20)
        probes.drain()

    def test_late_protocol_errors_invalidate_the_report(self):
        probes = measure.Probes([], None)
        error = Future()
        error.set_exception(ValueError("invalid"))
        probes.pending[1] = error
        with self.assertRaisesRegex(ValueError, "invalid"):
            probes.drain()
