"""Verify the timing boundary and wire format for session-only telemetry."""
from concurrent.futures import ThreadPoolExecutor
import io
import itertools
from queue import SimpleQueue
import shlex
import sys
import unittest
from unittest.mock import Mock, patch

import measure
from test_planner import host
from test_results import job
from test_scheduled import FakeSession


def reading(age=100):
    values = host()
    del values["rtt_ms"], values["sample_ms"]
    return [values, age]


class BackgroundTests(unittest.TestCase):
    def local_session(self, initial):
        with patch.object(measure, "tool_paths", return_value={"node": "node"}), \
                patch.object(measure, "verify"), patch.object(measure.tempfile, "TemporaryDirectory"):
            session = measure.LocalSession(initial, started=8)
        session.monitor = Mock()
        return session

    def test_first_local_fallback_reuses_fresh_admission_only_once(self):
        initial = host(idle_cores=2)
        with patch.object(measure.time, "monotonic", return_value=8.1), \
                patch.object(measure, "local_capacity", return_value=host()) as sample:
            session = self.local_session(initial)
            session.monitor.read.return_value = None
            self.assertIsNone(session.background_capacity())
            self.assertEqual(session.capacity(), initial)
            sample.assert_not_called()
            self.assertEqual(session.capacity(), host())
            sample.assert_called_once_with()

    def test_local_admission_expires_before_first_use(self):
        with patch.object(measure.time, "monotonic", return_value=8.1) as clock, \
                patch.object(measure, "local_capacity", return_value=host()) as sample:
            session = self.local_session(host(idle_cores=2))
            clock.return_value = 8.501
            self.assertEqual(session.capacity(), host())
            sample.assert_called_once_with()

    def test_first_background_reading_retires_local_admission(self):
        with patch.object(measure.time, "monotonic", return_value=8.1), \
                patch.object(measure, "local_capacity", return_value=host()) as sample:
            session = self.local_session(host(idle_cores=2))
            session.monitor.read.side_effect = [reading(), None]
            self.assertEqual(session.background_capacity()["source"], "local")
            self.assertIsNone(session.background_capacity())
            self.assertEqual(session.capacity(), host())
            sample.assert_called_once_with()

    def test_initial_reading_is_bound_to_verified_readiness(self):
        digest = "f" * 64
        for reply in (dict(ready=digest, latest=reading()), dict(ready=digest),
                      dict(ready="x" * 64, latest=reading())):
            session = measure.Session(None)
            session.process = Mock()
            session.started = measure.time.monotonic()
            session.background = True
            stream = SimpleQueue()
            stream.put(digest)
            with patch.object(session, "exchange", return_value=dict(reply)):
                if reply.get("ready") == digest and "latest" in reply:
                    session.start(stream)
                    self.assertTrue(session.ready)
                    self.assertEqual(session.background_capacity()["source"], "ready")
                else:
                    with self.assertRaises(ValueError):
                        session.start(stream)
                    self.assertFalse(session.ready)

    def test_explicit_and_identical_bootstraps(self):
        for cached in (True, False):
            local = measure.command(None, cached, True, True)
            self.assertEqual(shlex.split(measure.command("guest@100.64.0.1", cached, True, True)[-1]),
                             local)
            self.assertIn("class Monitor:", local[-1])
            self.assertNotIn("class Monitor:", measure.command(None, cached, True)[-1])
            compile(local[-1], "<worker>", "exec")
        with patch.object(sys, "argv", ["measure.py", "--loopback", "--background"]), \
                patch.object(measure, "compare") as run, patch("sys.stderr", io.StringIO()), \
                self.assertRaises(SystemExit):
            measure.main()
        run.assert_not_called()

    def test_age_includes_sampling_transport_and_controller_wait(self):
        self.assertIsNone(measure.observation(reading(490), 11, "request"))
        with patch.object(measure.time, "monotonic", return_value=8):
            sample = measure.observation(reading(125), 125, "request")
        with patch.object(measure.time, "monotonic", return_value=8.25):
            view = measure.fresh(sample)
            self.assertEqual(view["age_ms"], 500)
            self.assertNotIn("received", view)
        with patch.object(measure.time, "monotonic", return_value=8.251):
            self.assertIsNone(measure.fresh(sample))

    def test_invalid_sensor_data_is_rejected(self):
        for value in (False, [], [None, 42], [dict(sample_ms=1), 0],
                      reading(-1), reading(501), reading(True), reading(float("nan")),
                      [dict(reading()[0], load_1m=-1), 1]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                measure.observation(value, 1, "request")

    def test_piggyback_avoids_a_request_then_expires(self):
        session = measure.Session(None)
        session.background = True
        payload = dict(service_ms=1200, latest=reading(), rows=[job(0)])
        with patch.object(session, "exchange", return_value=payload) as exchange, \
                patch.object(measure, "elapsed", return_value=1210):
            self.assertEqual(session.run((1, [0], "tiny"))["jobs"], [job(0)])
            self.assertEqual(session.latest["rtt_ms"], 10)
            self.assertEqual(session.latest["age_ms"], 110)
        self.assertEqual(session.background_capacity()["source"], "job")
        exchange.assert_called_once()
        session.latest["received"] -= 1
        with patch.object(session, "exchange", return_value=reading(80)) as request:
            self.assertEqual(session.background_capacity()["source"], "request")
        request.assert_called_once_with(b"latest\n", 30)

    def test_timing_fields_do_not_allow_unverified_job_replies(self):
        session = measure.Session(None)
        session.background = True
        payload = dict(service_ms=0, latest=reading(), rows=[job(0)])
        for response in ([job(0)], dict(payload, rows=[]), dict(payload, service_ms=False),
                         dict(payload, service_ms=6000), dict(payload, other=0)):
            with patch.object(session, "exchange", return_value=response), self.assertRaises(ValueError):
                session.run((1, [0], "tiny"))

    def test_unavailable_peers_do_not_get_jobs(self):
        workers = [FakeSession(None) for _ in range(3)]
        for w in workers:
            w.background_capacity = Mock(return_value=None)
        with ThreadPoolExecutor(max_workers=3) as pool:
            probes = measure.Probes(workers, pool)
            result = measure.scheduled_trial(workers, 3, "tiny", 3, [100] * 3, probes, True)
            self.assertEqual(result["plan"]["jobs"], [3, 0, 0])
            self.assertEqual(result["plan"]["readings"][0]["source"], "fallback")
            self.assertFalse(workers[1].calls or workers[2].calls)

    def test_idle_refresh_never_interleaves_with_a_job(self):
        session = measure.Session(None)
        stop = Mock()
        with patch.object(session, "exchange", return_value=reading(85)) as exchange:
            with session.channel:
                stop.wait.side_effect = [False, True]
                session.refresh_idle(stop)
            exchange.assert_not_called()
            stop.wait.side_effect = [False, False, True]
            session.refresh_idle(stop)
            self.assertEqual(session.refreshes, 1)
            self.assertEqual(session.background_capacity()["source"], "idle")
            exchange.assert_called_once_with(b"latest\n", 30)

    def test_refresh_failure_does_not_hold_the_channel(self):
        session = measure.Session(None)
        stop = Mock()
        stop.wait.return_value = False
        with patch.object(session, "exchange", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            session.refresh_idle(stop)
        self.assertTrue(session.pending)
        self.assertFalse(session.channel.locked())
        self.assertIsNone(session.latest)

    def test_four_round_order_balances_positions_and_predecessors(self):
        orders = measure.route_orders(False, True)
        for column in zip(*orders):
            self.assertCountEqual(column, orders[0])
        pairs = [pair for order in orders for pair in zip(order, order[1:])]
        self.assertCountEqual(pairs, itertools.permutations(orders[0], 2))

    def test_background_and_on_demand_learn_separately(self):
        workers = [FakeSession(None) for _ in range(3)]
        for w in workers:
            w.background_capacity = lambda: measure.observation(reading(), 0, "request")
        report = measure.scheduled_rounds(workers, 3, 4, "tiny", 3, False, True)
        for key in ("plans", "background_plans"):
            self.assertEqual(report[key][0]["costs_ms"], [100, 100, 100])
            self.assertEqual(report[key][1]["costs_ms"], [75, 100, 100])
