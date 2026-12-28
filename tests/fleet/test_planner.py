"""Reproduce placement and connection decisions without worker processes."""
import unittest

import planner


def sample(**changes):
    values = dict(logical_cores=8, idle_cores=8.0, available_bytes=8192 * 2**20,
                  load_1m=2.0, sample_ms=50)
    return {**values, **changes}


def host(rtt=0, **changes):
    return planner.reading(sample(**changes), 50 + rtt)


def cpu(hosts):
    return planner.choose(hosts, [300] * len(hosts), 12, 6, "cpu")


class PlannerTests(unittest.TestCase):
    def test_round_trip_excludes_the_capacity_sample(self):
        self.assertEqual(planner.reading(sample(), 68)["rtt_ms"], 18)
        self.assertEqual(planner.reading(sample(), 49.5)["rtt_ms"], 0)

    def test_invalid_or_unexpected_capacity_is_rejected(self):
        for key, bad in [
                ("logical_cores", [False, 0, 3.5, 4097]),
                ("idle_cores", [True, -1, 9, float("nan")]),
                ("available_bytes", [True, -1, 1.5, 2**61]),
                ("load_1m", [False, -1, float("inf")]),
                ("sample_ms", [True, -1, 52, float("nan")])]:
            for value in bad:
                with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                    planner.reading(sample(**{key: value}), 50)
        for row, elapsed in [(None, 50), ({}, 50), (sample(extra=1), 50), (sample(), -1),
                             (sample(), True), (sample(), float("inf")), (sample(), 30001)]:
            with self.subTest(row=row, elapsed=elapsed), self.assertRaises(ValueError):
                planner.reading(row, elapsed)

    def test_pressure_shifts_work_to_both_idle_peers(self):
        balanced = cpu([host(), host(), host()])
        self.assertGreater(balanced["jobs"][0], 0)
        # A busy minute should limit optimism even after a quiet short sample.
        for busy in [host(idle_cores=0), host(load_1m=80)]:
            plan = cpu([busy, host(), host()])
            self.assertEqual(plan["slots"], [0, 3, 3])
            self.assertEqual(plan["jobs"], [0, 6, 6])
            self.assertLess(plan["predicted_ms"], plan["local_ms"])
            for peer in (1, 2):
                peers = [host(), host(), host()]
                peers[peer] = busy
                self.assertEqual(cpu(peers)["jobs"][peer], 0)

    def test_reserve_and_per_slot_memory_apply_before_assignment(self):
        one = host(available_bytes=(planner.RESERVE_MIB + 512) * 2**20)
        low = host(available_bytes=one["available_bytes"] - 1)
        plan = cpu([one, one, one])
        self.assertEqual(plan["slots"], [1, 1, 1])
        self.assertEqual(plan["jobs"], [4, 4, 4])
        plan = cpu([low, one, one])
        self.assertIsNone(plan["local_ms"])
        self.assertEqual(plan["jobs"], [0, 6, 6])
        with self.assertRaises(ValueError):
            cpu([low, low, low])

    def test_prefer_local_on_a_tie_and_avoid_slow_round_trips(self):
        tied = planner.choose([host()] * 3, [100] * 3, 6, 6, "tiny")
        self.assertEqual(tied["jobs"], [6, 0, 0])
        self.assertEqual(tied["predicted_ms"], tied["local_ms"])
        quick = cpu([host(), host(rtt=5), host(rtt=5)])
        self.assertEqual(quick["predicted_ms"], 605)
        self.assertLess(quick["predicted_ms"], quick["local_ms"])
        slow = cpu([host(), host(rtt=1000), host(rtt=1000)])
        self.assertEqual(slow["jobs"], [12, 0, 0])

    def test_learning_uses_only_active_replies_and_limits_extremes(self):
        hosts = [host(), host(rtt=10), host(rtt=10)]
        costs = [300, 300, 300]
        plan = dict(slots=[0, 3, 3], jobs=[0, 6, 6])
        replies = [None, dict(elapsed_ms=10), dict(elapsed_ms=60000)]
        planner.learn(hosts, costs, plan, replies, "cpu")
        self.assertEqual(costs, [300, 225, 450])
        self.assertEqual(planner.COST["cpu"][0], 300)
        # Two waves of 300 ms plus the connection cost should teach 300 ms.
        replies = [None, dict(elapsed_ms=610), dict(elapsed_ms=610)]
        planner.learn(hosts, costs, plan, replies, "cpu")
        self.assertEqual(costs, [300, 262.5, 375])

    def test_learning_removes_contention_before_updating_costs(self):
        hosts = [host(idle_cores=2)]
        costs = [300]
        plan = dict(slots=[3], jobs=[6])
        planner.learn(hosts, costs, plan, [dict(elapsed_ms=1800)], "cpu")
        self.assertEqual(costs, [300])

    def test_admit_only_when_potential_savings_cover_connection_cost(self):
        busy = host(idle_cores=0)
        self.assertFalse(planner.admission(busy, 3, 3, "tiny", 1, True)["connect"])
        self.assertTrue(planner.admission(busy, 12, 6, "cpu", 12, False)["connect"])
        reuse = planner.admission(host(), 12, 6, "cpu", 12, True)
        transfer = planner.admission(host(), 12, 6, "cpu", 12, False)
        self.assertEqual(reuse["potential_saving_ms"], transfer["potential_saving_ms"])
        self.assertLess(reuse["overhead_ms"], transfer["overhead_ms"])
        self.assertTrue(reuse["connect"])
        self.assertFalse(transfer["connect"])

    def test_invalid_batch_shape_or_cost_fails_before_placement(self):
        for hosts, costs, count, slots, case in [
                ([], [], 3, 3, "tiny"), ([host()] * 2, [100] * 2, 3, 3, "tiny"),
                ([host()], [], 3, 3, "tiny"), ([host()], [100], 6.0, 3, "tiny"),
                ([host()], [100], 9, 6, "tiny"), ([host()], [100], 6, 2, "tiny"),
                ([host()], [100], 6, 3, "other")]:
            with self.assertRaises(ValueError):
                planner.choose(hosts, costs, count, slots, case)
        for cost in [True, 0, -1, 60001, float("inf"), float("nan")]:
            with self.subTest(cost=cost), self.assertRaises(ValueError):
                planner.choose([host()], [cost], 3, 3, "tiny")
