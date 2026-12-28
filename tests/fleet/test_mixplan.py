"""Synthetic mixed batches without workers, compilers or connections."""
import unittest

import mixplan
import planner
from test_planner import host


def choose(hosts, count=12, capacity=6):
    return mixplan.choose(hosts, mixplan.initial_costs(len(hosts)), count, capacity)


class MixedPlannerTests(unittest.TestCase):
    def test_job_identity_and_isolated_estimates(self):
        self.assertEqual(list(map(mixplan.kind, range(12))), [
            "build", "suite", "sqlite", "suite", "sqlite", "build",
            "sqlite", "build", "suite", "build", "suite", "sqlite"])
        for bad in (-1, 12, 1.0, False):
            with self.assertRaises(ValueError):
                mixplan.kind(bad)
        costs = mixplan.initial_costs(3)
        costs[0]["build"] = 123
        self.assertEqual(costs[1], dict(build=350, suite=130, sqlite=80))
        self.assertEqual(costs[1], mixplan.initial_costs(1)[0])

    def test_each_job_once_in_cost_order_with_legal_widths(self):
        for hosts in ([host()], [host(), host(), host()], [host(), None, host()]):
            for count, capacity in ((3, 3), (6, 3), (6, 6), (9, 3), (12, 3), (12, 6)):
                with self.subTest(hosts=hosts, count=count, capacity=capacity):
                    plan = choose(hosts, count, capacity)
                    self.assertEqual(plan, choose(hosts, count, capacity))
                    assignments = plan["assignments"]
                    self.assertEqual(len(assignments), 3)
                    self.assertEqual(sorted(sum(assignments, [])), list(range(count)))
                    self.assertEqual(plan["jobs"], list(map(len, assignments)))
                    self.assertEqual(len(plan["slots"]), 3)
                    self.assertLessEqual(sum(plan["slots"]), capacity)
                    for i, (jobs, slots) in enumerate(zip(assignments, plan["slots"])):
                        self.assertIn(slots, (1, 2, 3, 6) if jobs else (0,))
                        self.assertLessEqual(slots, len(jobs))
                        if i >= len(hosts) or hosts[i] is None:
                            self.assertEqual(jobs, [])
                        costs = [mixplan.BASE_MS[mixplan.kind(j)] for j in jobs]
                        self.assertEqual(costs, sorted(costs, reverse=True))

    def test_parallel_builds_and_overlapping_short_jobs(self):
        plan = choose([host(), host(rtt=5), host(rtt=5)])
        self.assertEqual(plan["local_ms"], 630)
        self.assertEqual(plan["predicted_ms"], 425)
        self.assertEqual(plan["slots"], [2, 2, 2])
        self.assertEqual([list(map(mixplan.kind, jobs)).count("build")
                          for jobs in plan["assignments"]], [2, 1, 1])
        self.assertEqual(plan["jobs"], [2, 5, 5])

    def test_host_costs_can_outweigh_balancing(self):
        costs = [dict(build=350, suite=440, sqlite=200),
                 dict(build=1400, suite=220, sqlite=100),
                 dict(build=1400, suite=220, sqlite=100)]
        plan = mixplan.choose([host()] * 3, costs, 12, 6)
        self.assertEqual(plan["assignments"][0], [0, 5, 7, 9])
        self.assertLess(plan["predicted_ms"], plan["local_ms"])
        local = mixplan.choose([host()], costs[:1], 12, 6)
        self.assertEqual(local["assignments"][0][:4], [1, 3, 8, 10])
        self.assertEqual(plan["local_ms"], local["predicted_ms"])

    def test_pressure_round_trip_and_local_ties(self):
        for busy in [host(load_1m=80), host(idle_cores=0)]:
            plan = choose([busy, host(), host()])
            self.assertEqual(plan["slots"], [0, 3, 3])
        for hosts in ([host(), host(rtt=1500), host(rtt=1500)],
                      [host(logical_cores=12, idle_cores=12)] * 3):
            plan = choose(hosts)
            self.assertEqual(plan["jobs"], [12, 0, 0])
            self.assertEqual(plan["predicted_ms"], plan["local_ms"])

    def test_all_slots_reserve_build_memory(self):
        one = host(available_bytes=(planner.RESERVE_MIB + 512) * 2**20)
        low = host(available_bytes=one["available_bytes"] - 1)
        plan = choose([low, one, one])
        self.assertIsNone(plan["local_ms"])
        self.assertEqual(plan["slots"], [0, 1, 1])
        self.assertEqual(choose([one])["predicted_ms"], 4 * (350 + 130 + 80))
        with self.assertRaises(ValueError):
            choose([low, None, low])

    def test_learning_uses_each_job_id_and_adjusts_for_contention(self):
        hosts = [host(rtt=20, idle_cores=2), None, host()]
        costs = mixplan.initial_costs(3)
        plan = dict(slots=[2, 0, 1])
        replies = [dict(elapsed_ms=20000, jobs=[
            dict(job=0, wall_ms=1000), dict(job=1, wall_ms=0),
            dict(job=5, wall_ms=1200), dict(job=7, wall_ms=60000)]),
            None, dict(elapsed_ms=30000, jobs=[dict(job=2, wall_ms=30000)])]
        mixplan.learn(hosts, costs, plan, replies)
        self.assertEqual(costs, [dict(build=475, suite=97.5, sqlite=80),
                                 dict(build=350, suite=130, sqlite=80),
                                 dict(build=350, suite=130, sqlite=120)])
        self.assertEqual(mixplan.initial_costs(3), [costs[1]] * 3)

    def test_admission_accounts_for_bundle_and_longest_job(self):
        cached = mixplan.admission(host(), 12, 6, 24, True)
        full = mixplan.admission(host(), 12, 6, 24, False)
        self.assertTrue(cached["connect"])
        self.assertFalse(full["connect"])
        self.assertEqual(cached["potential_saving_ms"], 24 * (630 - 420))
        self.assertEqual(full["potential_saving_ms"], cached["potential_saving_ms"])
        self.assertGreater(cached["overhead_ms"], 3200)
        self.assertGreater(full["overhead_ms"], 8000)
        self.assertFalse(mixplan.admission(host(), 3, 3, 1, True)["connect"])
        remote = mixplan.admission(host(available_bytes=0), 3, 3, 1, False)
        self.assertTrue(remote["connect"])
        self.assertIsNone(remote["potential_saving_ms"])

    def test_one_busy_sample_cannot_authorize_ssh(self):
        busy = host(logical_cores=10, idle_cores=0)
        clear = host(logical_cores=10, idle_cores=10)
        for middle, last in [(clear, clear), (busy, clear)]:
            later = iter([middle, last])
            gate = mixplan.admission(busy, 12, 6, 12, True, confirm=later.__next__)
            self.assertFalse(gate["connect"])
            self.assertEqual(gate["reason"], "overhead")
            self.assertEqual(len(gate["estimates_ms"]), 3)
            self.assertEqual(gate["potential_saving_ms"], 12 * 84)
        self.assertFalse(mixplan.admission(busy, 12, 6, 12, True)["connect"])

    def test_sustained_pressure_is_bounded_and_newest_memory_wins(self):
        busy = host(logical_cores=10, idle_cores=0)
        gate = mixplan.admission(busy, 12, 6, 24, True, confirm=lambda: busy)
        self.assertTrue(gate["connect"])
        self.assertEqual(gate["reason"], "savings")
        self.assertEqual(gate["raw_saving_ms"], 97440)
        self.assertEqual(gate["potential_saving_ms"], 24 * 420)
        for readings in ((busy, host(available_bytes=0)), (host(available_bytes=0), busy)):
            gate = mixplan.admission(busy, 12, 6, 12, True, confirm=iter(readings).__next__)
            self.assertTrue(gate["connect"])
            self.assertEqual(gate["reason"], "memory" if readings[-1]["available_bytes"] == 0 else "savings")

    def test_no_extra_sampling_for_short_or_unambiguous_decisions(self):
        busy = host(idle_cores=0)
        self.assertFalse(mixplan.admission(busy, 12, 6, 6, True, confirm=self.fail)["connect"])
        self.assertTrue(mixplan.admission(host(available_bytes=0), 3, 3, 1, False,
                                          confirm=self.fail)["connect"])
        self.assertEqual(mixplan.admission(host(rtt=100), 12, 6, 12, True, confirm=self.fail),
                         mixplan.admission(host(), 12, 6, 12, True, confirm=self.fail))

    def test_local_memory_can_limit_parallelism_without_cpu_pressure(self):
        limited = host(logical_cores=10, idle_cores=10, available_bytes=3 * 2**30)
        short = mixplan.admission(limited, 12, 6, 12, True, confirm=self.fail)
        long = mixplan.admission(limited, 12, 6, 24, True, confirm=lambda: limited)
        self.assertFalse(short["connect"])
        self.assertEqual(short["potential_saving_ms"], 2520)
        self.assertTrue(long["connect"])
        self.assertEqual(long["potential_saving_ms"], 5040)

    def test_reconsider_uses_faster_batch_and_only_remaining_work(self):
        gate = mixplan.admission(host(), 12, 6, 12, True)
        self.assertIsNone(mixplan.reconsider(gate, 1200, 500, 10))
        self.assertIsNone(mixplan.reconsider(gate, 500, 1200, 10))
        self.assertIsNone(mixplan.reconsider(gate, 935, 1350, 10))  # Exactly the setup budget.
        self.assertIsNone(mixplan.reconsider(gate, 5000, 5000, 4))
        self.assertEqual(mixplan.reconsider(gate, 5000, 5000, 5)["potential_saving_ms"], 4200)
        change = mixplan.reconsider(gate, 1200, 1000, 10)
        self.assertEqual(change["target_ms"], 525)
        self.assertEqual(change["potential_saving_ms"], 4750)

    def test_reject_invalid_placement_and_admission_inputs(self):
        for count, capacity in [(0, 3), (6.0, 3), (9, 6), (12, 2), (12, True)]:
            with self.assertRaises(ValueError):
                choose([host()], count, capacity)
            with self.assertRaises(ValueError):
                mixplan.admission(host(), count, capacity, 1, True)
        for hosts in [[], [host()] * 2]:
            with self.assertRaises(ValueError):
                choose(hosts)
        for bad in [True, 0, -1, 60001, float("inf"), float("nan")]:
            with self.assertRaises(ValueError):
                mixplan.choose([host()], [dict(mixplan.BASE_MS, suite=bad)], 3, 3)
        for costs in ([], [700], [dict(build=700, suite=220)], [dict(mixplan.BASE_MS, extra=1)]):
            with self.assertRaises(ValueError):
                mixplan.choose([host()], costs, 3, 3)
        for local, rounds in [(None, 1), (host(), False), (host(), 0)]:
            with self.assertRaises(ValueError):
                mixplan.admission(local, 3, 3, rounds, True)
