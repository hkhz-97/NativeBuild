"""Exercise standalone admission with synthetic workers, without SSH or local jobs."""
import io
import sys
import unittest
from unittest.mock import call, patch

import measure
from test_planner import host
from test_scheduled import FakeSession


class AdmissionTests(unittest.TestCase):
    def check_run(self, mode, rounds, recommended, connect, background=False):
        local = FakeSession(None)
        workers = [FakeSession(None) for _ in range(3)]
        for session in [local, *workers]:
            session.background_capacity = session.capacity
            session.refresh_idle = lambda stop: None
            session.refreshes = 0
        with patch.object(measure, "local_capacity", side_effect=host), \
                patch.object(measure, "LocalSession", return_value=local) as direct, \
                patch.object(measure, "Session", side_effect=workers) as start, \
                patch.object(measure, "provision_cached", return_value={"setup_ms": 8}) as setup, \
                patch.object(measure, "Monitor"):
            result = measure.compare(["one", "two"], 12, rounds, ["mixed"], 6, runtime_cache=True,
                                     standalone=True, admission=mode, background=background)

        gate = result["admission"]
        self.assertEqual(gate["mode"], mode)
        self.assertIs(gate["recommended_connect"], recommended)
        self.assertIs(gate["connect"], connect)
        if connect:
            direct.assert_not_called()
            self.assertEqual(start.call_args_list, [call(None), call("one"), call("two")])
            setup.assert_called_once_with(workers)
            self.assertEqual(result["transport"], "ssh")
        else:
            direct.assert_called_once()
            start.assert_not_called()
            setup.assert_not_called()
            self.assertEqual(result["transport"], "local")

        self.assertNotIn("first_wave", result)
        self.assertEqual(list(result["workloads"]), ["mixed"])
        work = result["workloads"]["mixed"]
        self.assertEqual(work["rounds"], rounds)
        self.assertEqual(work["comparisons"], {})
        self.assertEqual(list(work["routes"]), ["background" if background else "adaptive"])
        plans = work["background_plans" if background else "plans"]
        self.assertEqual(len(plans), rounds)
        for plan in plans:
            self.assertCountEqual([j for ids in plan["assignments"] for j in ids], range(12))
        for i, session in enumerate(workers if connect else [local]):
            self.assertTrue(session.closed)
            expected = [(p["slots"][i], p["assignments"][i], "mixed")
                        for p in plans if p["assignments"][i]]
            self.assertEqual(session.calls, expected)

    def test_auto_uses_the_recommended_route(self):
        self.check_run("auto", 12, recommended=False, connect=False)
        self.check_run("auto", 24, recommended=True, connect=True)

    def test_fixed_controls_preserve_recommendation_and_run_only_requested_jobs(self):
        for background in (False, True):
            with self.subTest(background=background):
                self.check_run("local", 24, recommended=True, connect=False, background=background)
                self.check_run("fleet", 12, recommended=False, connect=True, background=background)

    def test_local_control_with_no_memory_never_falls_back_to_peers(self):
        local = FakeSession(None)
        local.capacity = lambda: host(available_bytes=0)
        with patch.object(measure, "local_capacity", side_effect=local.capacity), \
                patch.object(measure, "LocalSession", return_value=local) as direct, \
                patch.object(measure, "Session", side_effect=AssertionError), \
                self.assertRaises(ValueError):
            measure.compare(["one", "two"], 12, 24, ["mixed"], 6, runtime_cache=True,
                            standalone=True, admission="local")
        self.assertFalse(local.calls)
        if direct.called:
            self.assertTrue(local.closed)

    def test_api_rejects_controls_before_starting_any_session(self):
        for mode in ("local", "fleet"):
            for standalone, case in ((False, "mixed"), (True, "tiny"), (True, "cpu")):
                with self.subTest(mode=mode, standalone=standalone, case=case), \
                        patch.object(measure, "Session", side_effect=AssertionError), \
                        patch.object(measure, "LocalSession", side_effect=AssertionError), \
                        patch.object(measure, "local_capacity", side_effect=host), \
                        self.assertRaises(ValueError):
                    measure.compare(["one", "two"], 12, 12, [case], 6, runtime_cache=True,
                                    standalone=standalone, admission=mode)

    def test_cli_rejects_controls_outside_standalone_mixed(self):
        for mode in ("local", "fleet"):
            for args in (["--workload", "mixed"], ["--adaptive", "--workload", "mixed"],
                         ["--adaptive-only", "--workload", "tiny"],
                         ["--adaptive-only", "--workload", "cpu"]):
                argv = ["measure.py", "--loopback", "--admission", mode, *args]
                with self.subTest(args=argv), patch.object(sys, "argv", argv), \
                        patch.object(measure, "compare") as run, patch("sys.stderr", io.StringIO()), \
                        self.assertRaises(SystemExit) as error:
                    measure.main()
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_cli_forwards_standalone_controls(self):
        for mode in ("local", "fleet"):
            argv = ["measure.py", "--loopback", "--adaptive-only", "--workload", "mixed",
                    "--admission", mode]
            with patch.object(sys, "argv", argv), patch.object(measure, "compare", return_value={}) as run, \
                    patch("sys.stdout", io.StringIO()):
                measure.main()
            self.assertEqual(run.call_args.kwargs["admission"], mode)


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.local = FakeSession(None)
        self.workers = [FakeSession(None) for _ in range(3)]
        for session in [self.local, *self.workers]:
            session.background_capacity = session.capacity
            session.refresh_idle = lambda stop: None
            session.refreshes = 0
        self.batch_sizes = []
        self.slow_rounds = 12
        trial = measure.scheduled_trial

        def timed_trial(sessions, *args, **kwargs):
            result = trial(sessions, *args, **kwargs)
            self.batch_sizes.append(len(sessions))
            slow = len(sessions) == 1 and len(self.batch_sizes) <= self.slow_rounds
            result["wall_ms"] = 1200 if slow else 500
            return result

        def replace(name, **kwargs):
            mock = patch.object(measure, name, **kwargs)
            self.addCleanup(mock.stop)
            return mock.start()

        replace("Monitor")
        replace("local_capacity", side_effect=host)
        replace("scheduled_trial", side_effect=timed_trial)
        self.direct = replace("LocalSession", return_value=self.local)
        self.start = replace("Session", side_effect=self.workers)
        self.setup = replace("provision_cached", return_value={"setup_ms": 8})

    def compare(self, mode="auto", background=False):
        return measure.compare(["one", "two"], 12, 12, ["mixed"], 6, runtime_cache=True,
                               standalone=True, admission=mode, background=background)

    def check_local_jobs(self, rounds):
        self.direct.assert_called_once()
        self.assertTrue(self.local.closed)
        self.assertEqual(len(self.local.calls), rounds)
        for _, jobs, case in self.local.calls:
            self.assertEqual(case, "mixed")
            self.assertCountEqual(jobs, range(12))

    def check_promotion(self, background):
        result = self.compare(background=background)
        self.assertEqual(self.batch_sizes, [1] * 2 + [3] * 10)
        self.check_local_jobs(2)
        self.setup.assert_called_once_with(self.workers)
        self.assertTrue(all(w.closed for w in self.workers))
        self.assertEqual(result["transport"], "ssh")
        self.assertIs(result["admission"]["recommended_connect"], False)
        self.assertIs(result["admission"]["connect"], True)
        self.assertEqual(result["promotion"]["completed_rounds"], 2)
        self.assertNotIn("first_wave", result)

        work = result["workloads"]["mixed"]
        self.assertEqual(work["rounds"], 12)
        self.assertEqual(work["comparisons"], {})
        route = "background" if background else "adaptive"
        self.assertEqual(list(work["routes"]), [route])
        summary = work["routes"][route]
        self.assertEqual({k: v["jobs"] for k, v in summary["by_kind"].items()},
                         {"build": 48, "suite": 48, "sqlite": 48})
        plans = work["background_plans" if background else "plans"]
        self.assertEqual(len(plans), 12)
        for p in plans:
            self.assertCountEqual([j for ids in p["assignments"] for j in ids], range(12))
        for i, worker in enumerate(self.workers):
            expected = [(p["slots"][i], p["assignments"][i], "mixed")
                        for p in plans[2:] if p["assignments"][i]]
            self.assertEqual(worker.calls, expected)

    def test_sustained_slowdown_moves_only_remaining_rounds(self):
        self.check_promotion(background=False)

    def test_background_promotion_preserves_completed_rounds(self):
        self.check_promotion(background=True)

    def test_forced_local_never_promotes(self):
        result = self.compare(mode="local")
        self.assertEqual(result["transport"], "local")
        self.check_local_jobs(12)
        self.start.assert_not_called()
        self.setup.assert_not_called()

    def test_one_slow_round_is_insufficient(self):
        self.slow_rounds = 1
        result = self.compare()
        self.assertIs(result["admission"]["connect"], False)
        self.assertEqual(result["transport"], "local")
        self.check_local_jobs(12)
        self.start.assert_not_called()
        self.setup.assert_not_called()

    def test_setup_failure_closes_every_session_without_replaying_work(self):
        self.setup.side_effect = ValueError("setup failed")
        with self.assertRaisesRegex(ValueError, "setup failed"):
            self.compare()
        self.setup.assert_called_once_with(self.workers)
        self.assertEqual(self.batch_sizes, [1, 1])
        self.check_local_jobs(2)
        self.assertTrue(all(w.closed and not w.calls for w in self.workers))
