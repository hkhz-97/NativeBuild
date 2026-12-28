import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from measure_mixed import InvalidTrial
from measure_scheduler import TRACE
from measure_speed import SpeedTrial, contrast, main, order, verify_round, verdict


class SpeedTests(unittest.TestCase):
    def test_positions_and_pairwise_order_are_balanced(self):
        for size in (3, 4, 5, 6):
            names = tuple(range(size))
            rounds = [order(names, i) for i in range(2 * size)]
            for a in names:
                self.assertEqual(sorted(row.index(a) for row in rounds), sorted(names * 2))
                for b in names:
                    if a != b:
                        self.assertEqual(sum(row.index(a) < row.index(b) for row in rounds), size)

    def test_matched_outputs_and_distinct_edits_required(self):
        first = dict(inputs="abc", output_sha256="one")
        second = dict(inputs="def", output_sha256="two")
        seen = set()
        verify_round([first, first], seen)
        for row in (first, dict(second, output_sha256="one"), dict(second, inputs="abc")):
            with self.assertRaises(InvalidTrial):
                verify_round([row, row], seen)
        for row in (dict(second, inputs="stale"), dict(second, output_sha256="stale")):
            with self.assertRaises(InvalidTrial):
                verify_round([second, row], seen)
        with self.assertRaises(InvalidTrial):
            verify_round([second, dict(second, source_hash="old"), dict(second, source_hash="new")])
        verify_round([second, second], seen)

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_separate_static_homes_and_optional_node_flags(self, _which):
        args = SimpleNamespace(baseline="old", binary="new", runtime=None, node_arg=["--v8-pool-size=1"])
        with tempfile.TemporaryDirectory() as work:
            trials = {name: SpeedTrial(Path(work) / name, args, name)
                      for name in ("node", "baseline", "candidate", "tuned", "legacy")}
            self.assertEqual(len({t.state for t in trials.values()}), len(trials))
            self.assertEqual(trials["node"].command()[0], ["node", "workflow.mjs"])
            self.assertEqual(trials["tuned"].command()[0], ["node", "--v8-pool-size=1", "workflow.mjs"])
            self.assertEqual(trials["baseline"].binary, "old")
            self.assertEqual(trials["candidate"].binary, "new")
            self.assertTrue(trials["baseline"].scheduled and trials["candidate"].scheduled)
            self.assertFalse(trials["legacy"].scheduled)

    def test_runtime_changes_only_selected_routes(self):
        with tempfile.TemporaryDirectory() as work:
            base = Path(work).resolve()
            default, alternate = (base / name / "node" for name in ("default-bin", "other-bin"))
            for executable in (default, alternate):
                executable.parent.mkdir()
                executable.touch(mode=0o755)
            args = SimpleNamespace(baseline="old", binary="new", runtime=alternate, node_arg=[])
            with patch.dict(os.environ, PATH=str(default.parent)):
                trials = {name: SpeedTrial(base / name, args, name)
                          for name in ("node", "baseline", "candidate", "runtime", "legacy")}
                self.assertEqual(os.environ["PATH"], str(default.parent))
            for name in ("node", "baseline"):
                self.assertEqual(trials[name].executable, default)
                self.assertEqual(trials[name].runtime, "node")
            for name in ("candidate", "runtime", "legacy"):
                self.assertEqual(trials[name].executable, alternate)
                self.assertEqual(trials[name].runtime, "runtime")
            self.assertNotEqual(trials["node"].node_identity, trials["runtime"].node_identity)
            self.assertEqual(trials["runtime"].command(), trials["node"].command())

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_worker_count_must_match_approval_allocation_and_marker(self, _which):
        args = SimpleNamespace(baseline="old", binary="new", runtime=None, node_arg=[], workers=2)
        with tempfile.TemporaryDirectory() as work, patch("measure_pilot.Trial.record", return_value={}):
            trials = {name: SpeedTrial(Path(work) / name, args, name)
                      for name in ("node", "baseline", "candidate", "tuned")}
            direct, candidate = trials["tuned"], trials["candidate"]
            self.assertEqual(direct.command(), trials["node"].command())
            self.assertEqual(direct.env["NATIVEBUILD_WORKERS"], "2")
            for name in ("node", "baseline", "candidate"):
                self.assertNotIn("NATIVEBUILD_WORKERS", trials[name].env)
            task = dict(workflow=dict(workers=2, node_identity=candidate.node_identity,
                                      entry="workflow.mjs", expected_result=candidate.expected),
                        approval="digest", source_hash="inputs")
            with patch.object(candidate, "cli", return_value={"tasks": {"verify": task}}) as cli:
                self.assertEqual(candidate.command()[0], ["new", "verify", candidate.project,
                                                         "--workers", "2", "--approve", "digest"])
                cli.assert_called_once_with("inspect", candidate.project, "--workers", "2")
                task["workflow"]["workers"] = 1
                with self.assertRaises(InvalidTrial):
                    candidate.command()
                task["workflow"]["workers"] = 2
            marker = "workflow prepared 2 workers\n"
            out = dict(stderr=marker, stdout=json.dumps(dict(details=dict(requested_workers=2,
                                                                          effective_workers=2))))
            self.assertEqual(candidate.record(out, task)["source_hash"], "inputs")
            direct.record(out, None)
            for name in ("node", "baseline"):
                with self.assertRaises(InvalidTrial):
                    trials[name].record(out, None)
            for stderr in ("", marker * 2, "workflow prepared 1 workers"):
                for trial in (candidate, direct):
                    with self.assertRaises(InvalidTrial):
                        trial.record(dict(out, stderr=stderr), task)
            for limits in (dict(requested_workers=1, effective_workers=2), dict(requested_workers=2)):
                with self.assertRaises(InvalidTrial):
                    candidate.record(dict(out, stdout=json.dumps(dict(details=limits))), task)

    @patch("measure_speed.sys.platform", "darwin")
    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_worker_cli_uses_tuned_reference_and_rejects_mixed_modes(self, _which):
        with tempfile.TemporaryDirectory() as work:
            argv = ["measure_speed", "--binary", sys.executable, "--baseline", sys.executable, "--output"]
            workers = ["--workers", "2"]
            matched = ["--inline", "--matched-baseline"]
            for extra in (workers, workers + matched):
                output = str(Path(work) / f"comparison-{len(extra)}.json")
                with patch.object(sys, "argv", argv + [output] + extra), patch("measure_speed.compare") as compare, \
                        patch("sys.stdout", new_callable=io.StringIO):
                    main()
                    report = compare.call_args.args[2]
                    self.assertEqual(report["target"], "tuned")
                    self.assertEqual(report["matched_baseline"], "--matched-baseline" in extra)
            for extra in (workers + ["--legacy"], workers + ["--node-arg=--no-opt"], workers + ["--runtime=/bin/node"],
                          workers + ["--matched-baseline"], matched):
                with patch.object(sys, "argv", argv + [output] + extra), patch("sys.stderr", new_callable=io.StringIO), \
                        self.assertRaises(SystemExit) as exc:
                    main()
                self.assertEqual(exc.exception.code, 2)

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_matched_cli_clocks_include_inspection_and_validate_trace(self, _which):
        args = SimpleNamespace(baseline="old", binary="new", runtime=None, inline=True, workers=2,
                               matched_baseline=True, node_arg=[])
        phases = dict(prepare_ns=2000000, admission_ns=1000000, wait_ns=0, execute_ns=8000000,
                      publish_ns=0, cleanup_ns=500000, other_ns=500000, total_ns=12000000, children=1)
        with tempfile.TemporaryDirectory() as work:
            trials = {name: SpeedTrial(Path(work) / name, args, name)
                      for name in ("node", "baseline", "candidate", "tuned")}
            self.assertIsNone(trials["node"].workers)
            self.assertEqual(trials["tuned"].env["NATIVEBUILD_WORKERS"], "2")
            for name, binary in (("baseline", "old"), ("candidate", "new")):
                trial = trials[name]
                task = dict(workflow=dict(workers=2, node_identity=trial.node_identity,
                                          entry="workflow.mjs", expected_result=trial.expected),
                            approval="a" * 64, source_hash="inputs")

                def timed(command, env, *, cwd, feedback, reply):
                    self.assertEqual(command, [binary, "verify", trial.project, "--workers", "2", "--approve", "-"])
                    self.assertEqual(env["NATIVEBUILD_MEASURE_SCHEDULER"], "1")
                    self.assertEqual(reply(json.dumps(dict(tasks=dict(verify=task)))), b"a" * 64 + b"\n")
                    return dict(inspection_ms=2, feedback_ms=5, stderr=TRACE + json.dumps(phases))

                clocks = [0, 1_000_000, 15_000_000, 0, 1_000_000, 11_000_000]
                with patch("measure_speed.timed", side_effect=timed), patch.object(trial, "record", return_value={}), \
                        patch("measure_speed.time.monotonic_ns", side_effect=clocks):
                    row = trial.run()
                    self.assertEqual(row["inspection_ms"], 3)
                    self.assertEqual(row["run_ms"], 12)
                    self.assertEqual(row["wall_ms"], 15)
                    self.assertEqual(row["trace_total_ms"], 12)
                    self.assertEqual(row["outside_trace_ms"], 3)
                    self.assertEqual(row["cleanup_ms"], 0.5)
                    self.assertEqual(row["non_execute_ms"], 7)
                    with self.assertRaisesRegex(InvalidTrial, "scheduler duration"):
                        trial.run()
            result = contrast([row], [dict(row, non_execute_ms=6, wall_ms=14)])
            self.assertEqual(result["non_execute_delta_ms"]["median"], -1)
            self.assertNotIn("median_ci95", result["wall_delta_ms"])
            direct = contrast([dict(wall_ms=10)] * 20, [row] * 20)
            self.assertEqual(direct["wall_delta_ms"]["median_ci95"], [5, 5])
            self.assertNotIn("non_execute_delta_ms", direct)

    def test_verdict_requires_both_scenarios_and_paired_evidence(self):
        def compare(values):
            old = [dict(wall_ms=100, admission_ms=0.1)] * len(values)
            new = [dict(wall_ms=v, admission_ms=0.6) for v in values]
            return contrast(old, new)

        fast, slow, uncertain = compare([80] * 20), compare([120] * 20), compare([90] * 11 + [110] * 9)
        self.assertAlmostEqual(fast["median_change_pct"], -20)
        self.assertAlmostEqual(fast["admission_delta_ms"]["median"], 0.5)
        self.assertLess(fast["paired_change_pct"]["median_ci95"][1], 0)
        self.assertEqual(verdict(fast, fast), "faster")
        self.assertEqual(verdict(slow, slow), "slower")
        self.assertEqual(verdict(fast, slow), "inconclusive")
        self.assertEqual(verdict(fast, uncertain), "inconclusive")
        self.assertEqual(verdict(fast, compare([80] * 19)), "smoke")
        self.assertEqual(verdict(fast, dict(fast, median_change_pct=1)), "inconclusive")
        with self.assertRaises(InvalidTrial):
            contrast([dict(wall_ms=10)], [])

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_inline_review_waits_for_digest_and_retains_events(self, _which):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work).resolve()
            binary = path / "verify"
            args = SimpleNamespace(baseline="old", binary=binary, runtime=None, inline=True, workers=2)
            trial = SpeedTrial(path / "candidate", args, "candidate")
            self.assertFalse(SpeedTrial(path / "old", args, "baseline").inline)
            task = dict(workflow=dict(workers=2, node_identity=trial.node_identity,
                                      entry="workflow.mjs", expected_result=trial.expected),
                        approval="a" * 64, source_hash="inputs")
            binary.write_text(f"""#!{sys.executable}
import json, sys
assert sys.argv[1:] == ["verify", {str(trial.project)!r}, "--workers", "2", "--approve", "-"]
print(json.dumps({dict(tasks=dict(verify=task))!r}), flush=True)
assert input() == {"a" * 64!r}
print("start")
print("workflow ready", file=sys.stderr)
print("end")
""")
            binary.chmod(0o700)
            with patch.object(trial, "record", return_value={}) as check:
                row = trial.run()
                out, approved = check.call_args.args
                self.assertEqual(approved, task)
                self.assertEqual(out["stdout"], "start\nend\n")
                self.assertGreater(row["inspection_ms"], 0)
                self.assertGreaterEqual(row["feedback_ms"], row["inspection_ms"])
                self.assertAlmostEqual(row["run_ms"] + row["inspection_ms"], row["wall_ms"])

    @patch("measure_speed.shutil.which", return_value=sys.executable)
    def test_inline_resource_approval_must_match_inline_inspection(self, _which):
        with tempfile.TemporaryDirectory() as work:
            args = SimpleNamespace(binary="new", runtime=None, inline=True)
            trial = SpeedTrial(Path(work) / "new", args, "candidate")
            task = dict(workflow=dict(node_identity=trial.node_identity,
                                      entry="workflow.mjs", expected_result=trial.expected),
                        approval="a" * 64, source_hash="inputs")
            report = dict(tasks=dict(verify=task))

            def sample(command, cwd, env, *, timeout, interval, stdin):
                self.assertEqual(command, ["new", "verify", trial.project, "--approve", "-"])
                self.assertEqual(stdin.read(), ("a" * 64 + "\n").encode())
                return dict(stdout=json.dumps(report) + "\nstart\nend\n", samples=[1])

            with patch.object(trial, "cli", return_value=report), patch.object(trial, "record") as check, \
                    patch("measure_speed.measure", create=True, side_effect=sample) as measure:
                self.assertEqual(trial.run(sample=True), [1])
                self.assertEqual(check.call_args.args[0]["stdout"], "start\nend\n")
                measure.side_effect = None
                changed = dict(tasks=dict(verify=dict(task, source_hash="stale")))
                measure.return_value = dict(stdout=json.dumps(changed) + "\nstart\nend\n", samples=[1])
                with self.assertRaisesRegex(InvalidTrial, "inspection changed"):
                    trial.run(sample=True)
                task["approval"] = "\n"
                with self.assertRaisesRegex(InvalidTrial, "approval digest"):
                    trial.run(sample=True)
