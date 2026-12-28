from contextlib import nullcontext
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import measure_preflight as benchmark
import measure_preflight_failure as failure


class PreflightTests(unittest.TestCase):
    def test_first_diagnostic_handles_split_writes_and_ignores_stdout(self):
        first = failure.FirstError()
        first.observe("stdout", first.marker, 1)
        first.observe("stderr", b"before\n" + first.marker[:-1], 2)
        self.assertIsNone(first.elapsed)
        first.observe("stderr", first.marker[-1:] + b"details", 3)
        first.observe("stderr", first.marker, 4)
        self.assertEqual(first.elapsed, 3)

    def setUp(self):
        self.stages = {
            task: dict(task_source_hashes=("app", "types", "app"), run=index,
                       inspect_ms=7, wall_ms=12.5, queue_ms=5, queued_ms=4)
            for index, task in enumerate(benchmark.TASKS, 1)
        }

    def test_wait_excludes_inspection_and_identifiers_are_removed(self):
        benchmark.validate(self.stages)
        for row in self.stages.values():
            self.assertEqual(row, dict(inspect_ms=7, wall_ms=12.5, queue_ms=5,
                                       queued_ms=4, outside_queue_ms=8.5))

    def test_immediate_admission_cost_counts_as_time_outside_queue(self):
        self.stages["typecheck"]["queued_ms"] = 0
        benchmark.validate(self.stages)
        self.assertEqual(self.stages["typecheck"]["outside_queue_ms"], 12.5)

    def test_changed_type_inputs_during_lint_inspection(self):
        self.stages["lint"]["task_source_hashes"] = ("app", "changed", "app")
        with self.assertRaises(ValueError):
            benchmark.validate(self.stages)

    def test_duplicate_run(self):
        self.stages["test"]["run"] = self.stages["lint"]["run"]
        with self.assertRaises(ValueError):
            benchmark.validate(self.stages)

    def test_missing_check(self):
        del self.stages["typecheck"]
        with self.assertRaises(ValueError):
            benchmark.validate(self.stages)

    def test_wait_must_fit_inside_run(self):
        for field in ("queue_ms", "queued_ms"):
            for wait in (-1, 13):
                stages = {name: dict(row) for name, row in self.stages.items()}
                stages["test"][field] = wait
                with self.subTest(field=field, wait=wait), self.assertRaises(ValueError):
                    benchmark.validate(stages)

    def test_each_runner_occupies_each_position_twice(self):
        rounds = 2 * len(benchmark.RUNNERS)
        orders = list(benchmark.schedule(rounds))
        self.assertEqual(len(orders), rounds)
        for order in orders:
            self.assertCountEqual(order, benchmark.RUNNERS)
        for position in zip(*orders):
            self.assertCountEqual(position, benchmark.RUNNERS * 2)

    def test_workflow_replaces_only_the_linked_control(self):
        runners = benchmark.WORKFLOW_RUNNERS
        self.assertEqual(runners, ("nativebuild", "node", "trusted", "npm", "workflow"))
        with patch.object(benchmark.quick_app, "checkout", side_effect=lambda *_: nullcontext(object())), \
                patch.object(benchmark, "trial", side_effect=lambda runner, *args: runner):
            self.assertEqual(list(benchmark.trials(None, None, None, 1, None, runners)), list(runners))
            names = list(benchmark.trials(None, None, None, 1, 10, runners))
        self.assertEqual(names[:10], list(runners) + list(reversed(runners)))
        for index in range(len(runners)):
            self.assertCountEqual(names[10 + index::len(runners)], runners * 2)

    def test_compiler_state_must_cover_the_current_edit(self):
        with tempfile.TemporaryDirectory() as work:
            project = Path(work).resolve()
            probe = project / benchmark.quick_types.PROBE
            probe.parent.mkdir(parents=True)
            probe.write_bytes(b"first")
            version = hashlib.sha256(probe.read_bytes()).hexdigest()
            info = dict(fileNames=[f"./{benchmark.quick_types.PROBE}"], fileInfos=[version])
            (project / "tsconfig.tsbuildinfo").write_text(json.dumps(info))
            benchmark.check_compilation(project, None)
            state = project / "state"
            (state / "incremental").mkdir(parents=True)
            info["fileInfos"] = [dict(version=version)]
            (state / "incremental/app.tsbuildinfo").write_text(json.dumps(info))
            benchmark.check_compilation(project, state)
            probe.write_bytes(b"other")
            for directory in (state, None):
                with self.assertRaisesRegex(ValueError, "Stale compiled"):
                    benchmark.check_compilation(project, directory)

    def test_type_graph_includes_the_edited_route_and_every_import_in_compiler_state(self):
        files = benchmark.type_graph_files()
        self.assertEqual(len(files), 273)
        self.assertEqual(sum(b"import { version }" in source for source in files.values()), 256)
        with tempfile.TemporaryDirectory() as work:
            project = Path(work).resolve()
            for name in ("src", "test"):
                (project / name).mkdir()
            benchmark.quick_tests.generated_files(project, files)
            probe = benchmark.quick_types.PROBE
            (project / probe.parent).mkdir(parents=True)
            (project / probe).write_bytes(b"first")
            inputs = {probe: b"first", **files}
            versions = [hashlib.sha256(source).hexdigest() for source in inputs.values()]
            info = dict(fileNames=[f"./{name}" for name in inputs], fileInfos=versions)
            state = project / "tsconfig.tsbuildinfo"
            state.write_text(json.dumps(info))
            benchmark.check_compilation(project, None, files)
            leaf = next(iter(files))
            (project / leaf).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "Changed generated"):
                benchmark.check_compilation(project, None, files)
            (project / leaf).write_bytes(files[leaf])
            versions[1] = dict(version="stale")
            state.write_text(json.dumps(info))
            with self.assertRaisesRegex(ValueError, "Stale compiled"):
                benchmark.check_compilation(project, None, files)
            info["fileNames"].pop()
            versions.pop()
            versions[1] = hashlib.sha256(files[leaf]).hexdigest()
            state.write_text(json.dumps(info))
            with self.assertRaisesRegex(ValueError, "Missing compiled"):
                benchmark.check_compilation(project, None, files)

    def test_graph_is_committed_before_measurement_and_kept_warm(self):
        files = benchmark.type_graph_files()
        with tempfile.TemporaryDirectory() as work, patch.object(benchmark, "invoke") as git, \
                patch.object(benchmark.quick_app, "check_launchers", create=True), \
                patch.object(benchmark, "check_compilation") as check:
            root = Path(work).resolve()
            project = root / "app"
            for name in ("src", "test"):
                (project / name).mkdir(parents=True)

            def measure(*args, **kwargs):
                init, add, commit = [call.args[0] for call in git.call_args_list]
                self.assertIn("init", init)
                self.assertEqual(add[add.index("--") + 1:], [*benchmark.quick_app.fixture.SOURCES, *files])
                self.assertIn("commit", commit)
                self.assertEqual(set((project / "src").rglob("*.ts")), {project / path for path in files})
                return dict(returncode=0, stderr="", stdout='{"gate_ms":1}', wall_ms=2, samples=[], missed_samples=0)

            checkout = ("cli", Path("node"), project, root)
            with patch.object(benchmark.quick_app, "measure", measure, create=True):
                for phase in ("cold", "warm"):
                    row = benchmark.trial("node", checkout, "npm", phase, 1, type_graph=True)
                    self.assertEqual(row["type_graph_modules"], 273)
                    check.assert_called_with(project, None, files)

    def test_edit_series_keeps_one_checkout_per_runner(self):
        def trial(runner, checkout, npm, phase, index, cached_references, inline, type_graph, compiler_trace):
            self.assertFalse(cached_references)
            self.assertFalse(inline)
            self.assertFalse(type_graph)
            self.assertFalse(compiler_trace)
            return runner, checkout, phase, index

        with patch.object(benchmark.quick_app, "checkout", side_effect=lambda *_: nullcontext(object())), \
                patch.object(benchmark, "trial", trial):
            rows = list(benchmark.trials(None, None, None, 1, 2))
        self.assertEqual(len({checkout for _, checkout, _, _ in rows}), len(benchmark.RUNNERS))
        for name in benchmark.RUNNERS:
            selected = [row for row in rows if row[0] == name]
            self.assertEqual(len({row[1] for row in selected}), 1)
            self.assertEqual([row[2:] for row in selected],
                             [("cold", 1), ("warm", 1), ("edited", 1), ("edited", 2)])

    @unittest.skipUnless(sys.platform == "darwin", "macOS reference helpers")
    def test_direct_node_generates_types_before_compilation(self):
        calls = []

        def fake_invoke(argv, project, env):
            calls.append((argv[0], Path(argv[1]).name, *argv[2:]))
            if argv[-1] == "typegen":
                (project / ".next/types").mkdir(parents=True)
                (project / ".next/types/routes.d.ts").write_text("export {};")
                (project / "next-env.d.ts").write_text("export {};")

        with tempfile.TemporaryDirectory() as work, patch.object(benchmark, "invoke", fake_invoke):
            project = Path(work)
            manifest = benchmark.ROOT / "fixtures/quick-app/package.json"
            (project / "package.json").write_bytes(manifest.read_bytes())
            with patch.object(benchmark.time, "perf_counter_ns", side_effect=[100, 1250100, 5000100]):
                row = benchmark.reference("node", "typecheck", "node", None, project, {}, None)
        self.assertEqual(row, dict(wall_ms=5, typegen_ms=1.25, compiler_ms=3.75))
        self.assertEqual(calls, [("node", "next", "typegen"), ("node", "tsc", "--noEmit")])

    def test_workflow_options_require_workflow(self):
        for flag in ("--cached-references", "--inline", "--type-graph", "--three-way"):
            with self.subTest(flag=flag), patch.object(sys, "argv", ["driver", flag]), \
                    self.assertRaisesRegex(ValueError, "workflow"):
                benchmark.main()

    def test_three_way_rotates_only_node_npm_and_workflow(self):
        argv = ["driver", "--workflow", "--three-way", "--edits", "6", "--cached-references",
                "--inline", "--type-graph", "--compiler-trace"]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdout", io.StringIO()), \
                patch.object(benchmark, "quick_app") as app, patch.object(benchmark, "report") as report, \
                patch.object(benchmark, "trial") as trial:
            trial.side_effect = lambda runner, checkout, npm, phase, *args: dict(phase=phase, runner=runner)
            benchmark.main()
        runners = ("node", "npm", "workflow")
        self.assertEqual(app.checkout.call_count, 3)
        self.assertEqual([call.args[2] for call in report.call_args_list], [runners] * 3)
        self.assertTrue(all(call.args[5:] == (True, True, True, True) for call in trial.call_args_list))
        cold, warm, edited = [[row["runner"] for row in call.args[0]] for call in report.call_args_list]
        self.assertEqual(cold, list(runners))
        self.assertEqual(warm, cold[::-1])
        for position in range(3):
            self.assertCountEqual(edited[position::3], runners * 2)

    def test_compiler_trace_requires_three_way(self):
        with patch.object(sys, "argv", ["driver", "--workflow", "--compiler-trace"]), \
                self.assertRaisesRegex(ValueError, "three-way"):
            benchmark.main()

    def test_paired_edits_match_by_round_and_keep_json_unchanged(self):
        edited = [dict(phase="edited", runner=name, round=i, gate_ms=ms)
                  for name, times in (("workflow", [100, 102, 1000]), ("node", [95, 990, 980]),
                                      ("npm", [110, 120, 1000]))
                  for i, ms in enumerate(times, 1)]
        rows = [dict(phase=phase, runner=name, round=1, gate_ms=1)
                for phase in ("cold", "warm") for name in benchmark.THREE_WAY_RUNNERS]
        rows.extend(edited[i] for i in (0, 7, 5, 6, 2, 4, 3, 1, 8))
        argv = ["driver", "--workflow", "--three-way", "--edits", "3", "--jsonl"]
        with patch.object(sys, "argv", argv), patch.object(sys, "stdout", io.StringIO()) as output, \
                patch.object(sys, "stderr", io.StringIO()) as summary, patch.object(benchmark, "quick_app"), \
                patch.object(benchmark, "trials", return_value=rows), patch.object(benchmark, "report"):
            benchmark.main()
            self.assertEqual([json.loads(line) for line in output.getvalue().splitlines()], rows)
            self.assertEqual(summary.getvalue().count("paired medians"), 2)
            self.assertIn("Workflow minus node, 1/3 wins, paired medians +5.0 ms and +2.0%", summary.getvalue())
            self.assertIn("Workflow minus npm, 2/3 wins, paired medians -10.0 ms and -9.1%", summary.getvalue())
            argv.append("--compiler-trace")
            benchmark.main()
            self.assertEqual(summary.getvalue().count("paired medians"), 2)

    def test_no_paired_summary_with_missing_duplicate_or_mismatched_rounds(self):
        rows = [dict(round=i, runner=runner, gate_ms=1)
                for i in (1, 2) for runner in benchmark.THREE_WAY_RUNNERS]
        for bad in (rows[:-1], [*rows, rows[0]], [*rows[:-1], rows[0]], [*rows[:-1], dict(rows[-1], round=3)]):
            output = io.StringIO()
            benchmark.report_pairs(bad, 2, output)
            self.assertEqual(output.getvalue(), "")

    def test_compiler_trace_counts_program_once_and_uses_last_event_end(self):
        events = [
            dict(name="process_name", ph="M", args=dict(name="tsc"), ts=1000),
            dict(name="createProgram", ph="B", ts=1200),
            dict(name="createSourceFile", ph="B", ts=1300, args=dict(path="private.ts")),
            dict(name="createSourceFile", ph="E", ts=1800),
            dict(name="createProgram", ph="E", ts=3200),
            dict(name="bindSourceFile", ph="B", ts=3400),
            dict(name="bindSourceFile", ph="E", ts=3900),
            dict(name="emitBuildInfo", ph="X", ts=4500, dur=500),
        ]
        result = dict(startup_ms=1, program_ms=2, parse_ms=0.5, bind_ms=0.5, check_ms=0, observed_ms=5)
        self.assertEqual(benchmark.trace_timings(events, None), result)
        self.assertEqual(benchmark.trace_timings(events, 7), dict(result, residual_ms=2))
        for bad in (events[1:], events[:3], events[:4], events + events[1:], [None], events + [None],
                    events + [dict(name="checkSourceFile", ts=5000)],
                    events + [dict(events[-1], ts=float("nan"))], events + [dict(events[-1], dur=-1)],
                    events + [dict(events[-1], ts=10**1000)]):
            with self.assertRaises(ValueError):
                benchmark.trace_timings(bad, 7)
        with self.assertRaisesRegex(ValueError, "clock"):
            benchmark.trace_timings(events, 4)

    def test_trace_requires_fresh_bounded_regular_files(self):
        with tempfile.TemporaryDirectory() as work:
            directory = Path(work).resolve()
            created = directory.stat()
            (directory / "types.json").write_text("[]")
            with self.assertRaisesRegex(ValueError, "fresh"):
                benchmark.collect_trace(directory, created, None)
            trace = directory / "trace.json"
            trace.symlink_to("types.json")
            with self.assertRaisesRegex(ValueError, "fresh"):
                benchmark.collect_trace(directory, created, None)
            trace.unlink()
            with trace.open("wb") as file:
                file.truncate(benchmark.MAX_TRACE_BYTES + 1)
            with self.assertRaisesRegex(ValueError, "too large"):
                benchmark.collect_trace(directory, created, None)

    def test_trace_is_fresh_and_outside_the_approved_source(self):
        with tempfile.TemporaryDirectory() as work, patch.object(benchmark, "repository") as repository, \
                patch.object(benchmark.quick_app, "check_launchers", create=True), \
                patch.object(benchmark, "check_compilation"):
            root = Path(work).resolve()
            project = root / "app"
            project.mkdir()
            config = project / "tsconfig.json"
            config.write_text('{"compilerOptions":{"strict":true}}')
            checkout = ("cli", Path("node"), project, root)
            directory = root / "ts-trace"
            events = [dict(name="process_name", ph="M", args=dict(name="tsc"), ts=1000),
                      dict(name="createProgram", ph="B", ts=1100), dict(name="createProgram", ph="E", ts=2100)]

            def measure(*args, **kwargs):
                self.assertEqual(json.loads(config.read_text())["compilerOptions"],
                                 dict(strict=True, generateTrace=str(directory)))
                self.assertEqual(list(directory.iterdir()), [])
                (directory / "trace.json").write_text(json.dumps(events))
                (directory / "types.json").write_text("[]")
                output = dict(gate_ms=10, stages=dict(typecheck=dict(wall_ms=7)))
                return dict(returncode=0, stderr="", stdout=json.dumps(output), wall_ms=12, samples=[], missed_samples=0)

            with patch.object(benchmark.quick_app, "measure", measure, create=True):
                for phase in ("cold", "warm"):
                    row = benchmark.trial("npm", checkout, "npm", phase, 1, compiler_trace=True)
                    self.assertNotIn("residual_ms", row["compiler_trace"])
                    self.assertEqual(row["compiler_trace"]["check_ms"], 0)
                    self.assertFalse(directory.exists())
                events[-1]["ts"] = 7001
                with self.assertRaisesRegex(ValueError, "npm typecheck clock"):
                    benchmark.trial("npm", checkout, "npm", "warm", 2, compiler_trace=True)
                repository.assert_called_once()
                directory.symlink_to(project, target_is_directory=True)
                with self.assertRaises(FileExistsError):
                    benchmark.trial("npm", checkout, "npm", "warm", 1, compiler_trace=True)

    def test_inline_flag_only_reaches_the_requested_workflow(self):
        result = dict(returncode=0, stderr="", stdout='{"gate_ms":1}', wall_ms=2, samples=[], missed_samples=0)
        with tempfile.TemporaryDirectory() as work, patch.object(benchmark, "check_compilation"), \
                patch.object(benchmark.quick_app, "measure", return_value=result, create=True) as measure:
            for index, (runner, inline) in enumerate((("workflow", False), ("workflow", True), ("node", True))):
                root = Path(work)
                checkout = ("cli", Path("node"), root / "app", root)
                benchmark.trial(runner, checkout, "npm", "warm", index, inline=inline)
                command = measure.call_args.args[0]
                self.assertEqual(command[11:], ["--inline"] if runner == "workflow" and inline else [])

    def test_persistent_reference_cache_keeps_new_temp_dirs_and_excludes_nativebuild(self):
        def measure(command, cwd, env, **kwargs):
            if runner in ("node", "npm") and cached:
                cache = Path(env["NODE_COMPILE_CACHE"])
                self.assertEqual(cache.parent, root)
                self.assertEqual(cache, caches.setdefault(runner, cache))
                self.assertNotIn(env["TMPDIR"], temps)
                temps.add(env["TMPDIR"])
                if phase == "cold":
                    (cache / "version").mkdir(parents=True)
                    (cache / "version/module").write_bytes(b"bytecode")
            else:
                self.assertNotIn("NODE_COMPILE_CACHE", env)
            return dict(returncode=0, stderr="", stdout='{"gate_ms":1}', wall_ms=2, samples=[], missed_samples=0)

        caches, temps = {}, set()
        with tempfile.TemporaryDirectory() as work, patch.object(benchmark, "repository"), \
                patch.object(benchmark.quick_app, "check_launchers", create=True), \
                patch.object(benchmark.quick_app, "measure", measure, create=True), \
                patch.object(benchmark, "check_compilation"):
            cached = True
            for runner in ("node", "npm", "workflow"):
                root = Path(work) / runner
                checkout = ("cli", Path("node"), root / "app", root)
                for phase in ("cold", "warm"):
                    row = benchmark.trial(runner, checkout, None, phase, 1, cached_references=True)
                    self.assertTrue(row["cached_references"])
                    self.assertEqual(row.get("node_compile_cache_files"), None if runner == "workflow" else 1)
            self.assertNotEqual(caches["node"], caches["npm"])
            runner = "node"
            root = Path(work) / "node"
            checkout = ("cli", Path("node"), root / "app", root)
            (caches["node"] / "version/module").write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "cache file"):
                benchmark.trial(runner, checkout, None, "warm", 2, cached_references=True)
            cached = False
            row = benchmark.trial(runner, checkout, None, "warm", 3)
            self.assertNotIn("cached_references", row)
            self.assertNotIn("node_compile_cache_files", row)


@unittest.skipUnless(sys.platform == "darwin", "macOS preflight helpers")
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.task = "preflight-in-place"
        self.plan = dict(source_hash="a" * 64, approval="b" * 64, install=False, database=False,
                         in_place=True, application=True)
        self.tasks = {name: dict(self.plan) for name in (*benchmark.TASKS, self.task)}
        self.tasks["typecheck"]["source_hash"] = "c" * 64
        self.start = dict(run_id=7, status="running", task=self.task, source_hash=self.plan["source_hash"])
        self.details = dict(application=True, in_place=True, workers=4, effective_workers=4,
                            overlap=True, typecheck_cache_restored=False, typegen_ms=0, compiler_ms=1,
                            completed=dict.fromkeys(benchmark.TASKS, True),
                            durations_ms=dict(lint=1, typecheck=2, test=3),
                            wait_reason=None, queue_ms=0, queued_ms=0, tests=dict(
                                total=6, passed=6, skipped=0, failed=0, todo=0, files=2,
                                pending_suites=0, skipped_files=0,
                                identity_sha256=benchmark.quick_app.fixture.EXPECTED_TESTS_SHA256))
        checks = dict(lint="passed", fast="passed", test="passed", typecheck="passed", full="pending")
        self.end = dict(self.start, status="passed", details=self.details, checks=checks, exit_code=0, artifact=None)
        self.trace = dict(children=4, prepare_ns=1000000, admission_ns=250000, wait_ns=0, execute_ns=3000000,
                          publish_ns=500000, cleanup_ns=125000, other_ns=62500, total_ns=4937500)

    def run_gate(self):
        inspected = SimpleNamespace(stdout=json.dumps(dict(tasks=self.tasks)))
        run = SimpleNamespace(stdout=json.dumps(self.start) + "\n" + json.dumps(self.end),
                              stderr=benchmark.quick_app.TRACE + json.dumps(self.trace), returncode=0)
        argv = ["driver", "workflow", "binary", "node", "npm", "/fixture", "cold", "1"]
        with patch.object(benchmark, "invoke", side_effect=[inspected, run]) as invoke, \
                patch.object(sys, "argv", argv), patch.object(sys, "stdout", new_callable=io.StringIO) as output:
            benchmark.gate()
        return [call.args[0] for call in invoke.call_args_list], json.loads(output.getvalue())["stages"]

    def test_failure_requires_fresh_approved_compiler_error(self):
        self.end.update(status="failed", exit_code=2)
        self.end["checks"].update(typecheck="failed", fast="failed")
        self.details["typecheck_cache_restored"] = True

        def verify(seen):
            output = json.dumps(self.start) + "\n" + json.dumps(self.end)
            return failure.check_failure(dict(stdout=output, returncode=2), self.plan, seen)

        seen = set()
        self.assertEqual(verify(seen), self.end)
        with self.assertRaises(ValueError):
            verify(seen)
        for fields, changes in ((self.end, dict(source_hash="other")), (self.end, dict(artifact="builds/7")),
                                (self.end["checks"], dict(typecheck="passed")),
                                (self.details, dict(typecheck_cache_restored=False))):
            with patch.dict(fields, changes), self.assertRaises(ValueError):
                verify(set())

        with patch.dict(self.end["checks"], test="pending"), patch.dict(self.details["tests"], passed=5), \
                self.assertRaisesRegex(RuntimeError, "Different Vitest results"):
            verify(set())

    def test_one_inspection_and_one_approval(self):
        commands, stages = self.run_gate()
        self.assertEqual(commands, [["binary", "inspect", "."],
                                    ["binary", "run", ".", self.task, "--workers", "4", "--approve", "b" * 64]])
        self.assertEqual(list(stages), ["workflow"])
        stage = stages["workflow"]
        self.assertEqual(stage["outside_queue_ms"], stage["wall_ms"])
        self.assertEqual(stage["durations_ms"], self.details["durations_ms"])
        self.assertEqual((stage["typegen_ms"], stage["compiler_ms"]), (0, 1))
        self.assertTrue(stage["overlap"])
        self.assertNotIn("inline_review_ms", stage)
        self.assertFalse({"run", "task_source_hashes", "approval"}.intersection(stage))

    def inline_gate(self):
        report = json.dumps(dict(tasks=self.tasks))
        events = json.dumps(self.start) + "\n" + json.dumps(self.end)
        trace = benchmark.quick_app.TRACE + json.dumps(self.trace)
        with tempfile.TemporaryDirectory() as work:
            (Path(work) / "app").mkdir()
            binary = Path(work) / "cli"
            binary.write_text(f"""#!{sys.executable}
import sys
assert sys.argv[1:] == ["run", ".", "{self.task}", "--workers", "4", "--approve", "-"]
print({report!r}, flush=True)
assert sys.stdin.readline() == {self.plan["approval"]!r} + "\\n"
print({events!r})
print({trace!r}, file=sys.stderr)
""")
            binary.chmod(0o700)
            argv = ["driver", "workflow", str(binary), "node", "npm", work, "cold", "1", "--inline"]
            with patch.object(sys, "argv", argv), patch.object(sys, "stdout", new_callable=io.StringIO) as output:
                benchmark.gate()
            return json.loads(output.getvalue())

    def test_inline_review_is_timed_within_the_run_and_preserves_evidence(self):
        row = self.inline_gate()
        stage = row["stages"]["workflow"]
        self.assertIs(stage["inline"], True)
        self.assertEqual(stage["inspect_ms"], 0)
        self.assertGreater(stage["inline_review_ms"], 0)
        self.assertLessEqual(stage["inline_review_ms"], stage["wall_ms"])
        self.assertLessEqual(stage["wall_ms"], row["gate_ms"])
        self.assertEqual(stage["durations_ms"], self.details["durations_ms"])
        self.assertEqual(stage["total_ms"], self.trace["total_ns"] / 1e6)
        self.assertNotIn(self.plan["approval"], json.dumps(row))

    def test_inline_rejects_an_unsafe_plan_and_reaps_the_waiting_cli(self):
        self.tasks[self.task]["install"] = True
        with patch.object(benchmark, "_stop", wraps=benchmark._stop) as stop, \
                self.assertRaisesRegex(ValueError, "installation mode"):
            self.inline_gate()
        stop.assert_called_once()
        self.assertIsNotNone(stop.call_args.args[0].poll())

    def test_workflow_preserves_exclusive_scheduler_clocks_in_milliseconds(self):
        _, stages = self.run_gate()
        stage = stages["workflow"]
        phases = dict(prepare_ms=1, admission_ms=0.25, wait_ms=0, execute_ms=3,
                      publish_ms=0.5, cleanup_ms=0.125, other_ms=0.0625)
        self.assertEqual({key: stage[key] for key in phases}, phases)
        self.assertEqual(stage["total_ms"], sum(phases.values()))
        with patch.dict(self.trace, total_ns=0), self.assertRaisesRegex(ValueError, "sum"):
            self.run_gate()

    def test_summary_handles_single_workflow_alongside_independent_stages(self):
        _, workflow = self.run_gate()
        rows = [dict(runner=name, gate_ms=10, with_setup_ms=10, wall_ms=12, samples=[], missed_samples=0,
                     stages=workflow if name == "workflow" else {"lint": {"queued_ms": 1}})
                for name in benchmark.WORKFLOW_RUNNERS]
        node = next(row for row in rows if row["runner"] == "node")
        node["stages"]["typecheck"] = dict(typegen_ms=1.5, compiler_ms=2.5)
        stream = io.StringIO()
        benchmark.report(rows, stream, benchmark.WORKFLOW_RUNNERS)
        self.assertIn("1.0 / 2.0 / 3.0 ms", stream.getvalue())
        self.assertIn("workflow 0.0 / 1.0 ms", stream.getvalue())
        self.assertIn("node 1.5 / 2.5 ms", stream.getvalue())
        self.assertNotIn("linked", stream.getvalue())
        self.assertNotIn("NODE_COMPILE_CACHE", stream.getvalue())
        self.assertNotIn("Diagnostic only", stream.getvalue())
        for row in rows:
            row["cached_references"] = True
            row["type_graph_modules"] = 273
            row["compiler_trace"] = dict(startup_ms=4, observed_ms=8)
        benchmark.report(rows, stream, benchmark.WORKFLOW_RUNNERS)
        self.assertIn("NODE_COMPILE_CACHE", stream.getvalue())
        self.assertIn("273 generated TypeScript modules", stream.getvalue())
        self.assertIn("Diagnostic only", stream.getvalue())
        self.assertIn("npm: startup_ms=4.00 observed_ms=8.00", stream.getvalue())

    def test_workflow_requires_both_compiler_timings_within_typecheck(self):
        for key in ("typegen_ms", "compiler_ms"):
            with self.subTest(missing=key), patch.dict(self.details), self.assertRaises(ValueError):
                del self.details[key]
                self.run_gate()
            for value in (True, -1, 0.5, 3):
                with self.subTest(key=key, value=value), patch.dict(self.details, {key: value}), \
                        self.assertRaises(ValueError):
                    self.run_gate()

    def test_rejects_mismatched_or_incomplete_work(self):
        for fields, changes in (
            (self.trace, dict(children=3)), (self.end, dict(artifact="builds/7")),
            (self.end["checks"], dict(full="passed")), (self.end["checks"], dict(fast="pending")),
            (self.end["checks"], dict(typecheck="pending")), (self.details, dict(overlap=False)),
            (self.details, dict(typecheck_cache_restored=True)),
            (self.details, dict(reused_from_run_id=6)), (self.details, dict(workers=2)),
            (self.details["completed"], dict(build=True)), (self.details["completed"], dict(lint=False)),
            (self.details["durations_ms"], dict(test=-1)), (self.details["tests"], dict(identity_sha256="wrong")),
            (self.tasks[self.task], dict(in_place=False)), (self.tasks[self.task], dict(source_hash="e" * 64)),
        ):
            with self.subTest(**changes), patch.dict(fields, changes), self.assertRaises((ValueError, RuntimeError)):
                self.run_gate()


if __name__ == "__main__":
    unittest.main()
