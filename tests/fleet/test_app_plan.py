"""Reproduce the two Next.js admission decisions without running workers."""
import unittest
from unittest.mock import Mock

import app_plan
from test_planner import host


def inventory(missing=(), **values):
    return dict(missing=list(missing), reading=host(**values))


class ApplicationPlanTests(unittest.TestCase):
    def test_require_exact_round_and_cache_inputs_before_sampling(self):
        for rounds, cached in ((0, True), (True, True), (2.0, False), (3, True), (1, 1)):
            with self.subTest(rounds=rounds, cached=cached), self.assertRaises(ValueError):
                app_plan.initial(rounds, cached, self.fail)
        absent = app_plan.initial(2, False, self.fail)
        self.assertFalse(absent["connect"])
        self.assertEqual(absent["reason"], "cache-disabled")
        self.assertEqual(absent["readings"], [])
        self.assertIsNone(absent["saving_ms"])

    def test_one_unloaded_batch_stays_local_and_two_can_repay_startup(self):
        for rounds in (1, 2):
            gate = app_plan.initial(rounds, True, host)
            self.assertIs(gate["connect"], rounds == 2)
            self.assertEqual(gate["local_ms"], rounds * 14000)
            self.assertEqual(gate["split_ms"], rounds * 11000)
            self.assertEqual(gate["saving_ms"], rounds * 3000)
            self.assertEqual(gate["overhead_ms"], 5500)
            self.assertEqual(gate["readings"], [host()])

    def test_confirm_controller_contention_with_majority_and_latest_reading(self):
        idle = host()
        for busy in (host(idle_cores=4), host(load_1m=16), host(available_bytes=2304 * 2**20)):
            for samples, connect in (([busy, idle, idle], False), ([busy, busy, idle], False),
                                     ([busy, idle, busy], True), ([busy, busy, busy], True)):
                with self.subTest(samples=samples):
                    gate = app_plan.initial(1, True, Mock(side_effect=samples))
                    self.assertEqual(gate["readings"], samples)
                    self.assertIs(gate["connect"], connect)
                    self.assertEqual(gate["saving_ms"], 10000 if connect else 3000)

    def test_controller_keeps_a_job_and_never_predicts_unbounded_gain(self):
        gate = app_plan.initial(1, True, lambda: host(idle_cores=0))
        self.assertEqual((gate["local_ms"], gate["split_ms"], gate["saving_ms"]),
                         (28000, 22000, 6000))
        low = host(available_bytes=1408 * 2**20 - 1)
        busy = host(idle_cores=3)
        for gate in (app_plan.initial(2, True, lambda: low),
                     app_plan.initial(1, True, Mock(side_effect=[busy, busy, low]))):
            self.assertFalse(gate["connect"])
            self.assertEqual(gate["reason"], "controller-capacity")
            result = app_plan.peers(gate, [inventory(), inventory()], 100)
            self.assertFalse(result["connect"])

    def test_startup_is_charged_once_and_threshold_ties_stay_local(self):
        gate = app_plan.initial(2, True, host)
        pair = [inventory(rtt=1500), inventory(rtt=1800)]
        below = app_plan.peers(gate, pair, 1999)
        self.assertTrue(below["connect"])
        self.assertEqual(below["overhead_ms"], 5999)
        for duration in (2000, 9000):
            result = app_plan.peers(gate, pair, duration)
            self.assertFalse(result["connect"])
            self.assertEqual(result["reason"], "overhead")

    def test_forced_control_can_probe_even_if_initial_estimate_prefers_local(self):
        gate = app_plan.initial(1, True, host)
        result = app_plan.peers(gate, [inventory(), inventory()], 0)
        self.assertFalse(result["connect"])
        self.assertEqual(result["reason"], "overhead")
        self.assertEqual(result["overhead_ms"], gate["overhead_ms"])

    def test_controller_preparation_is_common_to_both_placements(self):
        gate = app_plan.initial(2, True, host)
        pair = [inventory(), inventory()]
        check = app_plan.peers(gate, pair, 2062, local_ready_ms=1924)
        self.assertEqual(check["extra_startup_ms"], 138)
        self.assertTrue(check["connect"])
        self.assertFalse(app_plan.peers(gate, pair, 3924, local_ready_ms=1924)["connect"])
        for duration in (-1, True, float("nan"), 2063):
            with self.assertRaises(ValueError):
                app_plan.peers(gate, pair, 2062, local_ready_ms=duration)

    def test_either_peer_can_block_the_split_before_staging(self):
        gate = app_plan.initial(2, True, host)
        enough = inventory(idle_cores=2, available_bytes=1408 * 2**20)
        self.assertTrue(app_plan.peers(gate, [enough, enough], 900)["connect"])
        for missing in (["node"], ["nativebuild"], ["nativebuild", "node"]):
            result = app_plan.peers(gate, [inventory(missing), enough], 900)
            self.assertFalse(result["connect"])
            self.assertEqual(result["reason"], "runtime-miss")
        for low in (inventory(idle_cores=1.99), inventory(load_1m=33),
                    inventory(available_bytes=1408 * 2**20 - 1)):
            for pair in ([enough, low], [low, enough]):
                result = app_plan.peers(gate, pair, 900)
                self.assertFalse(result["connect"])
                self.assertEqual(result["reason"], "peer-capacity")

    def test_refuse_invalid_capacity_on_both_sides_of_the_connection(self):
        gate = app_plan.initial(2, True, host)
        for bad in (None, {}, dict(host(), idle_cores=True), dict(host(), available_bytes=-1),
                    dict(host(), sample_ms="50"), dict(host(), load_1m=float("nan")),
                    dict(host(), rtt_ms=float("inf")), dict(host(), extra=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                app_plan.initial(2, True, lambda: bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                app_plan.peers(gate, [inventory(), dict(missing=[], reading=bad)], 10)

    def test_refuse_invalid_inventory_or_startup_measurements(self):
        gate = app_plan.initial(2, True, host)
        for pair in (None, [inventory()], [inventory()] * 3, [inventory(), None],
                     [inventory(), dict(inventory(), missing="node")],
                     [inventory(), inventory(["extra"])], [inventory(["node", "node"]), inventory()]):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                app_plan.peers(gate, pair, 5)
        for duration in (None, False, float("inf"), float("nan"), -1):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                app_plan.peers(gate, [inventory(), inventory()], duration)
