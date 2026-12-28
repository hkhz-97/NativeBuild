from contextlib import nullcontext, redirect_stderr, redirect_stdout
import hashlib
import io
from itertools import permutations
import json
from pathlib import Path
import shutil
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

import measure_verify_recovery as trial


class RecoveryTests(unittest.TestCase):
    def test_failed_clocks_can_be_absent_only_for_an_older_control(self):
        error = dict(phase="error", runner="session", stages_ms={"lint": 1},
                     failed_typecheck_timings_ms=dict(typegen=2, dispatch_to_error=3, tsc=4, after_error=5))
        old = dict(error, runner="previous", failed_typecheck_timings_ms=None)
        stream = io.StringIO()
        trial.report_failures([old, error], trial.RELEASES, stream)
        self.assertIn("previous failed type check timings unavailable", stream.getvalue())
        self.assertIn("dispatch_to_error 3.0, tsc 4.0, after_error 5.0", stream.getvalue())
        for rows in ([dict(old, runner="session")], [error, old, dict(error, runner="previous")]):
            with self.assertRaisesRegex(ValueError, "Missing failed type check"):
                trial.report_failures(rows, trial.RELEASES, stream)

    def test_program_timings_require_an_isolated_shared_session(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in (["--session-only"], ["--session", "--share-typescript"],
                         ["--session-only", "--share-typescript", "--threads", "--vitest-timings"]):
                with patch.object(trial.sys, "argv", ["profile", "--compiler-timings", *args]), \
                        self.assertRaisesRegex(ValueError, "--compiler-timings"):
                    trial.main()
            prepare.assert_not_called()

    def test_program_counters_are_nested_within_the_project_check(self):
        probe = trial.verify_compiler_probe
        with tempfile.TemporaryDirectory() as root:
            path = Path(root).resolve() / "trace.json"
            durations = dict.fromkeys(probe.FIELDS, 1)
            path.write_text(json.dumps(durations))
            self.assertEqual(probe.read(path, 4), durations)
            for invalid in (dict(program=0), dict(program=2), dict(load=True), dict(load=-1),
                            dict(read=float("nan")), dict(extra=1), dict(loaded_to_check=10)):
                path.write_text(json.dumps({**durations, **invalid}))
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    probe.read(path, 4)

    def test_repair_memory_separates_compiler_and_build_peaks(self):
        output = io.StringIO()
        mib = 2 ** 20
        parts = dict(next_rss_bytes=3 * mib, descendants_rss_bytes=3 * mib, largest_descendant_rss_bytes=2 * mib)
        rows = [dict(compiler_peak=4 * mib, build_peak=dict(rss_bytes=8 * mib, compiler_rss_bytes=mib,
                                                           build_processes=parts)),
                dict(compiler_peak=2 * mib, build_peak=dict(rss_bytes=6 * mib, compiler_rss_bytes=None)),
                dict(compiler_peak=None, build_peak=None)]
        trial.report_memory({"session": rows}, output)
        text = output.getvalue()
        self.assertIn("compiler 3.0 (2/3)", text)
        self.assertIn("build window 7.0 (2/3)", text)
        self.assertIn("compiler at build peak 1.0 (1/3)", text)
        self.assertIn("Next parent 3.0 (1/3), descendants 3.0 (1/3), largest descendant 2.0 (1/3)", text)
        output = io.StringIO()
        trial.report_memory({"previous": rows[-1:]}, output)
        self.assertIn("compiler unavailable (0/1)", output.getvalue())
        self.assertIn("Next parent unavailable (0/1)", output.getvalue())

    def test_session_orders_balance_fresh_and_repeated_sequences(self):
        groups = trial.schedules(6, fresh=True, runners=trial.SESSION)
        for phases in zip(*groups):
            self.assertEqual({seq for _, _, seq in phases}, set(permutations(trial.SESSION)))
        for pair in (trial.PAIRED, trial.RELEASES):
            for fresh in (False, True):
                rows = [row for group in trial.schedules(6, fresh, pair) for row in group]
                for phase in ("error", "repair"):
                    orders = [order for name, _, order in rows if name == phase]
                    self.assertEqual(orders, [pair, pair[::-1]] * 3)
                for name, index, order in rows:
                    if name == "cold":
                        self.assertIn(("warm", index, order[::-1]), rows)
            with self.assertRaises(ValueError):
                trial.schedules(3, False, pair)

    def test_reverse_schedule_keeps_each_edit_in_its_original_round(self):
        for runners in (trial.SESSION, trial.RELEASES, trial.PAIRED, trial.RUNNERS):
            ordinary = trial.schedules(6, True, runners)
            reverse = trial.schedules(6, True, runners, reverse_order=True)
            self.assertEqual(reverse, [[(phase, i, order) for phase, _, order in group]
                                       for i, group in enumerate(reversed(ordinary), 1)])

    def test_stage_clocks_and_order_require_compatible_runs_before_checkout(self):
        cases = (["--session", "--reverse-order"], ["--session-only", "--fresh", "--reverse-order"],
                 ["--stage-timings"], ["--stage-timings", "--session-only", "--next-typescript"],
                 ["--stage-timings", "--session-only", "--threads", "--vitest-timings"],
                 ["--stage-timings", "--session-only", "--share-typescript", "--compiler-timings"])
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in cases:
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", *args]), \
                        self.assertRaisesRegex(ValueError, "--stage-timings|--reverse-order"):
                    trial.main()
            prepare.assert_not_called()

    def test_fresh_reversed_stage_comparison_marks_all_rows(self):
        argv = ["compare", "--session", "--fresh", "--reverse-order", "--stage-timings", "--rounds", "6",
                "--threads", "--workers", "4", "--native-imports", "--share-typescript", "--type-graph",
                "--expanded", "--next-timings"]

        def fake_trials(binary, source, sequence, idle, previous, trace_ids, **options):
            self.assertIsNotNone(trace_ids)
            self.assertTrue(options["stage_timings"])
            self.assertFalse(options["vitest_timings"] or options["compiler_timings"] or options["next_typescript"])
            self.assertEqual((options["suite_files"], options["workers"]), (12, 4))
            for phase, index, runners in sequence:
                for runner in runners:
                    row = dict(phase=phase, runner=runner, round=index, wall_ms=10, samples=[], build_peak=None)
                    if phase == "error":
                        row["first_error_ms"] = 1
                        if runner == "session":
                            row.update(stages_ms={"lint": 1},
                                       failed_typecheck_timings_ms=dict(typegen=1, dispatch_to_error=1,
                                                                         tsc=2, after_error=1))
                    else:
                        row.update(pool="threads", native_imports=True, next_build_ms={"turbopack": 2})
                        if runner == "session":
                            row["vitest_timings_ms"] = {"vitest": 1}
                    yield row
            yield dict(phase="exit", runner="session", round=index, wall_ms=1)

        out = io.StringIO()
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.sys, "argv", argv), \
                patch.object(trial.app.fixture, "prepare"), patch.object(trial.app.fixture, "validate"), \
                patch.object(trial, "trials", fake_trials), redirect_stdout(out), redirect_stderr(io.StringIO()):
            trial.main()
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertTrue(all(r["reverse_order"] and r["fresh"] and r["stage_timings"] for r in rows))
        self.assertEqual([(r["round"], r["runner"]) for r in rows if r["phase"] == "cold"],
                         [(i, name) for i in range(1, 7) for name in trial.order(trial.SESSION, 7 - i)])
        self.assertEqual(sum("vitest_timings_ms" in r for r in rows), 18)

    def test_stage_clocks_reach_both_session_releases(self):
        self.check_sessions(trial.RELEASES, sharing=True, both=True, stage_timings=True)

    def test_previous_requires_sessions_and_excludes_one_shot(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            with patch.object(trial.sys, "argv", ["compare", "--previous", "old"]), self.assertRaisesRegex(
                    ValueError, "--session"):
                trial.main()
            with patch.object(trial.sys, "argv", ["compare", "--session", "--previous", "old", "--one-shot"]), \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                trial.main()
            prepare.assert_not_called()

    def test_session_only_excludes_comparisons_before_checkout(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in (["--session"], ["--one-shot"], ["--previous", "old"]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", "--session-only", *args]), \
                        redirect_stderr(io.StringIO()), self.assertRaises((ValueError, SystemExit)):
                    trial.main()
            prepare.assert_not_called()

    def test_session_only_accepts_unbalanced_rounds_and_repeats_controls_only_when_fresh(self):
        sequence, = trial.schedules(999, False, trial.SESSION_ONLY)
        self.assertEqual(len(sequence), 2 + 999 * 2)
        self.assertEqual(sequence[-1], ("repair", 999, ("session",)))
        for i, sequence in enumerate(trial.schedules(3, True, trial.SESSION_ONLY), 1):
            self.assertEqual(sequence, [(phase, i, ("session",)) for phase in ("cold", "warm", "error", "repair")])
        for rounds in (0, 1000):
            with self.assertRaises(ValueError):
                trial.schedules(rounds, False, trial.SESSION_ONLY)

    def test_previous_uses_independent_verification_and_inspection_for_each_release(self):
        self.check_sessions(trial.RELEASES)

    def test_session_only_profiles_one_copy_and_one_pair_by_default(self):
        self.check_sessions(trial.SESSION_ONLY)

    def test_next_timings_read_only_current_successful_builds(self):
        self.check_sessions(trial.SESSION_ONLY, next_timings=True)

    def test_next_typescript_implies_trace_and_marks_the_entire_session(self):
        self.check_sessions(trial.SESSION_ONLY, next_typescript=True)

    def test_sharing_applies_only_to_the_candidate_and_allows_next_timings(self):
        self.check_sessions(trial.RELEASES, sharing=True)
        self.check_sessions(trial.SESSION_ONLY, next_timings=True, sharing=True)

    def test_graph_and_sharing_cover_both_pools(self):
        check = Mock()
        with patch.object(trial.verify_type_graph, "install", side_effect=lambda project: {"root": project}) as install:
            self.check_sessions(trial.RELEASES, sharing=True, both=True, graph=True, check=check, threads=True)
        projects = {call.args[0] for call in install.call_args_list}
        self.assertEqual(len(projects), 2)
        for project in projects:
            calls = [call.args for call in check.call_args_list if call.args[0] == project]
            self.assertEqual(len(calls), 7)  # Four live checks plus three successful checkpoints.
            self.assertTrue(all(args[2:] == ("../../", {"root": project}) for args in calls))

    def test_sharing_the_previous_compiler_requires_two_shared_sessions(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in (["--session", "--previous", "old"], ["--session", "--share-typescript"],
                         ["--session-only", "--share-typescript"]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", "--share-previous", *args]), \
                        self.assertRaisesRegex(ValueError, "--share-previous"):
                    trial.main()
            prepare.assert_not_called()

    def test_threads_reject_unmatched_one_shot_before_checkout(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in ([], ["--session", "--one-shot"]):
                with patch.object(trial.sys, "argv", ["profile", "--threads", *args]), \
                        self.assertRaisesRegex(ValueError, "--threads"):
                    trial.main()
            prepare.assert_not_called()

    def test_worker_limit_and_module_runner_comparisons(self):
        self.check_sessions(trial.RELEASES, threads=True, previous_threads=True, limit=4, old_limit=2)
        self.check_sessions(trial.RELEASES, threads=True, previous_threads=True, limit=4, native=True)

    def test_only_priming_comparisons_give_both_releases_native_imports(self):
        for prime, prime_previous in ((False, False), (True, False), (True, True)):
            self.check_sessions(trial.RELEASES, threads=True, previous_threads=True, limit=4,
                                sharing=True, both=True, native=True, prime=prime, prime_previous=prime_previous)

    def test_previous_priming_requires_a_primed_candidate_and_previous_release(self):
        opts = ["--session", "--threads", "--native-imports", "--share-typescript", "--prime-previous"]
        previous = ["--previous", "old", "--previous-threads", "--share-previous"]
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in ([*opts, "--prime-vitest"], [*opts, *previous]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", *args]), \
                        self.assertRaisesRegex(ValueError, "--prime-previous"):
                    trial.main()
            prepare.assert_not_called()

    def test_priming_requires_matched_sessions_before_checkout(self):
        opts = ["--session", "--threads", "--native-imports", "--share-typescript"]
        missing = [[flag for flag in opts if flag != omitted] for omitted in opts]
        previous = [*opts, "--previous", "old"]
        missing.extend([previous, [*previous, "--share-previous"], [*previous, "--previous-threads"]])
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in missing:
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", "--prime-vitest", *args]), \
                        self.assertRaisesRegex(ValueError, "--prime-vitest"):
                    trial.main()
            prepare.assert_not_called()

    def test_incompatible_worker_controls_fail_before_checkout(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in (["--session", "--native-imports"], ["--previous-workers", "2"],
                         ["--session", "--previous-threads"], ["--session", "--previous", "old", "--previous-threads"],
                         ["--session", "--native-imports", "--threads", "--previous", "old"],
                         ["--session-only", "--vitest-timings"], ["--session", "--threads", "--vitest-timings"],
                         ["--session-only", "--threads", "--vitest-timings", "--next-typescript"]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", *args]), \
                        self.assertRaises(ValueError):
                    trial.main()
            prepare.assert_not_called()

    def test_sharing_rejects_non_session_and_instrumented_launchers(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in ([], ["--next-timings"], ["--session-only", "--next-typescript"]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", "--share-typescript", *args]), \
                        self.assertRaisesRegex(ValueError, "--share-typescript"):
                    trial.main()
            prepare.assert_not_called()

    def test_typescript_probe_excludes_comparisons_before_checkout(self):
        with patch.object(trial.sys, "platform", "darwin"), patch.object(trial.app.fixture, "prepare") as prepare:
            for args in ([], ["--session"], ["--session", "--previous", "old"], ["--session", "--one-shot"]):
                with self.subTest(args=args), patch.object(trial.sys, "argv", ["profile", "--next-typescript", *args]), \
                        self.assertRaisesRegex(ValueError, "--session-only"):
                    trial.main()
            prepare.assert_not_called()

    def check_sessions(self, runners, next_timings=False, next_typescript=False, sharing=False, *,
                       both=False, graph=False, check=None, threads=False, previous_threads=False,
                       limit=2, old_limit=None, native=False, stage_timings=False, prime=False, prime_previous=False):
        use_threads = threads
        barrier = Barrier(len(runners), timeout=5)

        def idle(seconds):
            self.assertEqual(seconds, 10)
            barrier.wait()
            return dict(wall_ms=10000, samples=[{}])

        def inspect(binary, project, env, task, *, timeout):
            self.assertEqual(binary, executables[project])
            return dict(source_hash=trial.digest(project / trial.quick_types.PROBE)), {}

        def host(binary, project, env, workers, timeout, *, share_typescript, threads, suite_files, native_imports,
                 prime_vitest):
            self.assertEqual(binary, executables[project])
            state = Path(env["NATIVEBUILD_HOME"])
            runner = "previous" if binary == old else "session"
            self.assertIs(share_typescript, sharing if runner == "session" else both)
            self.assertIs(threads, use_threads if runner == "session" else previous_threads)
            self.assertIs(native_imports, native and (runner == "session" or prime))
            self.assertIs(prime_vitest, prime if runner == "session" else prime_previous)
            self.assertEqual(workers, limit if runner == "session" else old_limit or limit)
            self.assertEqual(suite_files, 2)
            self.assertEqual(state, root / (runner + "-state"))
            self.assertEqual(Path(env["HOME"]), root / (runner + "-home"))
            self.assertNotIn("NODE_COMPILE_CACHE", env)
            self.assertEqual(env.get("NATIVEBUILD_MEASURE_SCHEDULER"), "1" if stage_timings else None)
            peer = Mock(idle=idle, teardown=dict(wall_ms=2 if binary == old else 3, samples=[]))

            def request(phase, plan):
                self.assertEqual(plan["source_hash"], trial.digest(project / trial.quick_types.PROBE))
                row = dict(samples=[dict(compiler_rss_bytes=None)], wall_ms=10, build_peak=None)
                if phase == "error":
                    return dict(row, first_error_ms=9, diagnostic="TS2322"), None
                (project / ".next/cache").mkdir(parents=True, exist_ok=True)
                export = state / phase
                (export / trial.BODY).parent.mkdir(parents=True)
                (export / trial.BODY).write_text("001" if phase == "repair" else "000")
                for base in (export, project):
                    (base / ".next/BUILD_ID").write_text(phase)
                if next_timings or next_typescript:
                    (project / ".next/trace-build").write_text("private-" + phase)
                return dict(row, tests={}, stages_ms={"build": 7}), phase

            peer.request = request
            return nullcontext(peer)

        with tempfile.TemporaryDirectory() as work, patch.object(trial.app, "checkout") as checkout, \
                patch.object(trial.app, "npm_cli") as npm, patch.object(trial, "verification_tools") as tools, \
                patch.object(trial, "clone", shutil.copytree), patch.object(trial, "VerifySession", host), \
                patch.object(trial.in_place, "inspect", side_effect=inspect) as inspected, \
                patch.object(trial, "snapshot") as snapshot, patch.object(trial, "build"), \
                patch.object(trial, "check_probe", check or Mock()), patch.object(trial, "private_info"), \
                patch.object(trial.app.fixture, "node_cache_files", return_value=0), \
                patch.object(trial.app, "check_fixture_tests"), \
                patch.object(trial, "probe_export") as probe:
            root = Path(work).resolve()
            old, new, node = (root / name for name in ("previous", "session-cli", "node"))
            for tool in (old, new, node):
                tool.write_text(tool.name)
            if sharing:
                shutil.copyfile(new, old)
            first = root / "app"
            (first / "node_modules").mkdir(parents=True)
            source = first / trial.quick_types.PROBE
            source.parent.mkdir(parents=True)
            source.write_text('export const version: string = "000";\n')
            checkout.return_value = nullcontext((new, node, first, root))
            npm.return_value = node
            tools.return_value = dict(node=node, npm=node)
            if runners == trial.SESSION_ONLY:
                executables = {first: new}
                self.check_session_profile(checkout, inspected, snapshot, probe, next_timings, next_typescript, sharing)
                return
            executables = {first: old, root / "session": new}
            sequence = trial.schedules(2, True, trial.RELEASES)[0]
            rows = list(trial.trials(new, None, sequence, idle=10, previous=old, share_typescript=sharing,
                                     share_previous=both, type_graph=graph, threads=threads,
                                     previous_threads=previous_threads, workers=limit, previous_workers=old_limit,
                                     native_imports=native, stage_timings=stage_timings, prime_vitest=prime,
                                     prime_previous=prime_previous))
            self.assertEqual(inspected.call_count, 16)
            self.assertEqual(snapshot.call_count, 4)
            self.assertEqual(probe.call_count, 6)
            self.assertEqual([(r["phase"], r["runner"]) for r in rows[-4:]],
                             [(phase, runner) for phase in ("idle", "exit") for runner in trial.RELEASES])
            out = io.StringIO()
            trial.report(rows, out, trial.RELEASES)
            self.assertEqual(out.getvalue().splitlines()[1].split(), ["previous", "42.0"])
            self.assertEqual(out.getvalue().splitlines()[2].split(), ["session", "43.0"])

    def check_session_profile(self, checkout, inspected, snapshot, probe, next_timings, next_typescript, sharing):
        out, summary = io.StringIO(), io.StringIO()
        argv = ["profile", "--session-only", "--idle", "10"]
        if next_timings:
            argv.append("--next-timings")
        if next_typescript:
            argv.append("--next-typescript")
        if sharing:
            argv.append("--share-typescript")

        def parse(raw, build_ms, seen, *, typescript=None):
            self.assertEqual(typescript is not None, next_typescript)
            if typescript is not None:
                typescript.update(show_config=1, no_emit=2, other=3 - len(seen))
            self.assertEqual(build_ms, 7)
            self.assertEqual(len(seen), probe.call_count - 1)
            self.assertNotIn(raw, seen)
            seen.add(raw)
            return dict(turbopack=len(seen), typescript=7 - len(seen))

        with patch.object(trial.sys, "platform", "darwin"), \
                patch.object(trial.sys, "argv", argv), \
                patch.object(trial, "install_typescript_probe") as install, \
                patch.object(trial, "parse_build_trace", side_effect=parse) as parser, \
                patch.object(trial.app.fixture, "prepare"), patch.object(trial.app.fixture, "validate"), \
                patch.object(trial, "clone") as clone, redirect_stdout(out), redirect_stderr(summary):
            trial.main()
        checkout.assert_called_once()
        clone.assert_not_called()
        self.assertEqual(inspected.call_count, 8)
        self.assertEqual(snapshot.call_count, 2)
        self.assertEqual(probe.call_count, 3)
        rows = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertTrue(all(r.get("share_typescript", False) is sharing for r in rows))
        if next_typescript:
            install.assert_called_once()
            self.assertTrue(all(r["next_typescript_probe"] for r in rows))
            self.assertEqual([r["phase"] for r in rows if "next_typescript_ms" in r], ["cold", "warm", "repair"])
            self.assertEqual(rows[3]["next_typescript_ms"], dict(show_config=1, no_emit=2, other=1))
            self.assertIn("show_config", summary.getvalue())
            self.assertIn("no_emit", summary.getvalue())
        else:
            install.assert_not_called()
            self.assertNotIn("next_typescript", out.getvalue())
        self.assertEqual([(r["phase"], r["runner"]) for r in rows],
                         [(phase, "session") for phase in ("cold", "warm", "error", "repair", "idle", "exit")])
        self.assertNotIn("Wins", summary.getvalue())
        self.assertNotIn("private-", out.getvalue() + summary.getvalue())
        self.assertEqual([r["phase"] for r in rows if "next_build_ms" in r],
                         ["cold", "warm", "repair"] if next_timings or next_typescript else [])
        if next_timings or next_typescript:
            self.assertEqual([call.args[0] for call in parser.call_args_list],
                             [b"private-cold", b"private-warm", b"private-repair"])
            self.assertEqual(rows[3]["next_build_ms"], dict(turbopack=3, typescript=4))
            self.assertIn("session repair", summary.getvalue())
            self.assertIn("typescript", summary.getvalue())
        else:
            parser.assert_not_called()
            self.assertNotIn("Next.js timings", summary.getvalue())
        self.assertIn("Verified 1 expected type failure and 3 builds over HTTP", summary.getvalue())
        lines = [line.split() for line in summary.getvalue().splitlines()]
        self.assertIn(["session", "43.0"], lines)
        self.assertIn(["cycle", "20.0"], lines)

    def test_session_totals_include_exit_and_exclude_idle(self):
        rows = [dict(phase=phase, runner=name, round=1, first_error_ms=1,
                     wall_ms=10 if name == "nativebuild" else 8)
                for name in trial.PAIRED for phase in ("cold", "warm", "error", "repair")]
        rows.extend([dict(phase="idle", runner="session", round=0, wall_ms=5000),
                     dict(phase="exit", runner="session", round=0, wall_ms=2)])
        output = io.StringIO()
        trial.report(rows, output, trial.PAIRED)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[1].split(), ["nativebuild", "40.0"])
        self.assertEqual(lines[2].split(), ["session", "34.0"])
        self.assertEqual(lines[-1].split(), ["cycle", "20.0", "16.0", "1/1"])

    def test_schedule_balances_both_halves_of_each_pair(self):
        rows, = trial.schedules(6, fresh=False)
        self.assertEqual([phase for phase, _, _ in rows], ["cold", "warm"] + ["error", "repair"] * 6)
        self.assertEqual(rows[1][2], rows[0][2][::-1])
        self.assertEqual([row[1:] for row in rows[2::2]], [row[1:] for row in rows[3::2]])
        self.assertEqual({row[2] for row in rows[2::2]}, set(permutations(("node", "npm", "nativebuild"))))
        for rounds in (0, 5, 1002):
            with self.assertRaises(ValueError):
                trial.schedules(rounds, fresh=False)

    def test_fresh_checkouts_rotate_all_four_phases(self):
        groups = trial.schedules(6, fresh=True)
        self.assertEqual(len(groups), 6)
        for index, sequence in enumerate(groups, 1):
            self.assertEqual([p for p, _, _ in sequence], ["cold", "warm", "error", "repair"])
            self.assertEqual({i for _, i, _ in sequence}, {index})
        for phases in zip(*groups):
            self.assertEqual({seq for _, _, seq in phases}, set(permutations(trial.RUNNERS)))

    def test_total_uses_matching_edits_before_taking_the_median(self):
        rows = []
        for i, (fail, repair) in enumerate(((1, 5), (5, 1), (2, 2))):
            for name in trial.RUNNERS:
                for phase, ms in zip(("cold", "warm", "error", "repair"), (9, 8, fail, repair)):
                    rows.append(dict(phase=phase, runner=name, round=i, first_error_ms=0.5,
                                     wall_ms=ms if name == "nativebuild" else 3))
        output = io.StringIO()
        trial.report(reversed(rows), output)
        self.assertEqual(output.getvalue().splitlines()[-1].split(), ["cycle", "6.0", "6.0", "6.0", "1/3", "1/3"])
        with self.assertRaisesRegex(ValueError, "Unmatched"):
            trial.report(rows[:-1], output)
        with self.assertRaisesRegex(ValueError, "Repeated"):
            trial.report(rows + rows[:1], output)

    def test_unchanged_metadata_cannot_hide_a_stale_compilation(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            probe = root / trial.quick_types.PROBE
            probe.parent.mkdir(parents=True)
            probe.write_text('export const version: string = "001";\n')
            version = hashlib.sha256(probe.read_bytes()).hexdigest()
            info = root / "state"
            for prefix in ("./", "../../"):
                info.write_text(json.dumps(dict(fileNames=[prefix + str(trial.quick_types.PROBE)],
                                                fileInfos=[dict(version=version)])))
                trial.check_probe(root, info, prefix)
                trial.quick_types.edit(probe, "10002")
                with self.assertRaisesRegex(ValueError, "Stale"):
                    trial.check_probe(root, info, prefix)
                trial.quick_types.edit(probe, '"001"')

    def test_detects_replaced_server_and_unexpected_publication(self):
        with tempfile.TemporaryDirectory() as work:
            project = Path(work).resolve()
            state = project / "state"
            export = state / "builds/1"
            (state / "incremental").mkdir(parents=True)
            (state / "incremental/key.tsbuildinfo").write_bytes(b"private")
            for base in (project / ".next/standalone", export):
                for file in ("server.js", ".next/BUILD_ID", trial.BODY):
                    path = base / file
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"content")
            (project / ".next/BUILD_ID").write_bytes(b"build")
            before = trial.snapshot(project, state, export)
            self.assertEqual(before, trial.snapshot(project, state, export))
            (state / "builds/2").mkdir()
            self.assertNotEqual(before, trial.snapshot(project, state, export))
            (state / "builds/2").rmdir()
            (export / "server.js").write_bytes(b"changed")
            self.assertNotEqual(before, trial.snapshot(project, state, export))
