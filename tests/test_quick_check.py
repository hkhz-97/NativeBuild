import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quick_check as quick
from measure_mixed import InvalidTrial


class QuickCheckTests(unittest.TestCase):
    def test_only_the_bundled_files_are_approved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in quick.FILES:
                (root / name).touch()
            quick.check_files(root)
            extra = root / ".env"
            extra.write_text("unexpected")
            with self.assertRaises(InvalidTrial):
                quick.check_files(root)
            extra.unlink()
            entry = root / "workflow.mjs"
            entry.unlink()
            entry.symlink_to("worker.mjs")
            with self.assertRaises(InvalidTrial):
                quick.check_files(root)

    def test_stale_approval_requires_rejection_before_launch(self):
        out = dict(returncode=1, stderr="Approval does not match the project, task or snapshot.",
                   stdout="")
        quick.rejected(out)
        for override in (dict(returncode=0), dict(stderr="missing executable"),
                         dict(stdout='{"status":"running"}'), dict(stderr="workflow ready")):
            with self.assertRaises(InvalidTrial):
                quick.rejected({**out, **override})

    def test_only_the_expected_assertion_failure_counts(self):
        start = dict(status="running", run_id=4, task="verify", source_hash="edited")
        end = dict(start, status="failed", exit_code=1, checks={"full": "failed", "database": "failed"}, details={})

        def events(last, first=start):
            return json.dumps(first) + "\n" + json.dumps(last)

        out = dict(returncode=1, stdout=events(end), stderr="ERR_ASSERTION nb-deliberate-failure")
        seen = set()
        quick.failed(out, "edited", seen)
        with self.assertRaises(InvalidTrial):
            quick.failed(out, "edited", seen)
        for override in (dict(returncode=0), dict(stderr="worker terminated"),
                         dict(stderr="ERR_ASSERTION wrong fixture"),
                         dict(stdout=events(dict(end, status="passed"))),
                         dict(stdout=events(dict(end, exit_code=0))),
                         dict(stdout=events(end, dict(start, source_hash="unknown"))),
                         dict(stdout=events(end, dict(start, task="build"))),
                         dict(stdout=events(dict(end, checks=dict(full="failed", database="pending")))),
                         dict(stdout=events(dict(end, run_id="4"), dict(start, run_id="4"))),
                         dict(stdout=events(dict(end, checks=dict(full="passed")))),
                         dict(stdout=events(dict(end, details=dict(workflow_result={"stale": True})))),
                         dict(stdout=events(dict(end, source_hash="old")))):
            with self.assertRaises(InvalidTrial):
                quick.failed({**out, **override}, "edited", set())

    def test_report_never_overwrites_or_includes_private_command_output(self):
        result = dict(wall_ms=7.5, samples=[], missed_samples=1, stderr="private")
        row = quick.summary([result])
        self.assertIsNone(row["usage"]["cpu_pct"]["low"])
        self.assertEqual(row["missed_samples"], 1)
        self.assertEqual(row["unsampled_commands"], 1)
        self.assertNotIn("private", json.dumps(row))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "result.json"
            quick.save(dest, row)
            self.assertEqual(dest.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(FileExistsError):
                quick.save(dest, {})
            self.assertEqual(json.loads(dest.read_text()), row)

    def test_cargo_uses_the_built_executable_even_with_a_target_override(self):
        artifact = {"reason": "compiler-artifact", "target": {"name": "nativebuild"},
                    "executable": str(Path(sys.executable).resolve())}
        with patch("quick_check.subprocess.check_output", return_value=json.dumps(artifact)) as cargo:
            self.assertEqual(quick.build(False), Path(sys.executable).resolve())
            self.assertNotIn("--release", cargo.call_args.args[0])
            self.assertIn("--locked", cargo.call_args.args[0])
            quick.build(True)
            self.assertIn("--release", cargo.call_args.args[0])

    def test_comparison_shows_total_including_inspection_and_unobserved_samples(self):
        row = quick.summary([dict(wall_ms=7, samples=[], missed_samples=1)])
        lines = quick.table({"edited": {"nativebuild": dict(row, total_ms=12)}})
        self.assertIn("12.0", lines)
        self.assertIn("unavailable", lines)
        self.assertIn("low/median/peak", lines)

    def test_failure_table_shows_zero_missing_and_exit_including_inspection(self):
        row = quick.summary([dict(wall_ms=7, samples=[], missed_samples=1)])
        self.assertNotIn("Vitest failure", quick.table({"failed": {"nativebuild": row}}))
        groups = {"failed": {
            "nativebuild": dict(row, total_ms=12, failure_timings_ms=dict(title=5, assertion=6.125, summary=10)),
            "node": dict(row, total_ms=7, failure_timings_ms=dict(title=0, assertion=None, summary=None)),
        }, "repeat": {"node": dict(row, total_ms=8, failure_timings_ms=dict(title=1, assertion=2, summary=4))},
                  "fixed": {"node": row}}
        lines = quick.table(groups).splitlines()
        self.assertIn("A dash means unavailable", lines[-5])
        self.assertEqual(lines[-4].split(), ["Phase", "Runner", "Title", "Assertion", "Summary", "Exit"])
        self.assertEqual(lines[-3].split(), ["failed", "nativebuild", "5.000", "6.125", "10.000", "12.000"])
        self.assertEqual(lines[-2].split(), ["failed", "node", "0.000", "—", "—", "7.000"])
        self.assertEqual(lines[-1].split(), ["repeat", "node", "1.000", "2.000", "4.000", "8.000"])
        groups["repeat-24"] = groups["repeat"]
        lines = quick.table(groups).splitlines()
        self.assertEqual(lines[-1].index("node"), lines[-2].index("node"))

    def test_typecheck_table_shows_combined_totals_and_only_measured_children(self):
        row = quick.summary([dict(wall_ms=40, samples=[], missed_samples=1)])
        self.assertNotIn("Typecheck", quick.table({"warm": {"node": row}}))
        groups = {"first": {"npm": dict(row, typecheck_ms=30), "nativebuild": dict(row, typecheck_ms=27)}}
        self.assertNotIn("Typecheck", quick.table(groups))
        groups["first"]["node"] = dict(row, typecheck_ms=20, typecheck_timings_ms=dict(typegen=0, tsc=20))
        groups["edited"] = {"nativebuild": dict(row, typecheck_ms=25,
                                                typecheck_timings_ms=dict(typegen=3.125, tsc=21, handoff=0.5))}
        lines = quick.table(groups).splitlines()
        self.assertTrue(any("npm reports only the combined total" in line for line in lines))
        self.assertEqual(lines[-4].split(), ["first", "npm", "30.000", "—", "—"])
        self.assertEqual(lines[-3].split(), ["first", "nativebuild", "27.000", "—", "—"])
        self.assertEqual(lines[-2].split(), ["first", "node", "20.000", "0.000", "20.000"])
        self.assertEqual(lines[-1].split(), ["edited", "nativebuild", "25.000", "3.125", "21.000"])

    def test_offline_app_is_opt_in_and_explicitly_builds_release(self):
        with patch.object(sys, "argv", ["quick_check.py", "--app"]), \
                patch.object(quick, "build", return_value=Path("nativebuild")) as cargo, \
                patch.object(quick, "application", return_value=dict(wall_ms=1)) as app, \
                patch.object(quick, "run") as workflow, patch("builtins.print"):
            quick.main()
            cargo.assert_called_once_with(True)
            app.assert_called_once_with(Path("nativebuild"), False, False, None,
                                        inline=False, threads=False, expanded=False,
                                        module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                        repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                        selected_files=None, generated_types=False)
            workflow.assert_not_called()

    def test_online_flag_cannot_enable_network_for_the_basic_workflow(self):
        with patch.object(sys, "argv", ["quick_check.py", "--online"]), \
                patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), \
                self.assertRaises(SystemExit) as exc:
            quick.main()
        self.assertEqual(exc.exception.code, 2)
        cargo.assert_not_called()

    def test_compiler_requires_a_pair_of_real_builds(self):
        for flags in ([], ["--app"], ["--compare"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", "--reuse-compiler", *flags]), \
                    patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), \
                    self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        with patch.object(sys, "argv", ["quick_check.py", "--app", "--compare", "--reuse-compiler"]), \
                patch.object(quick, "build", return_value=Path("nativebuild")), patch("builtins.print"), \
                patch.object(quick, "application", return_value=dict(first={}, edited={}, wall_ms=2)) as app:
            quick.main()
            app.assert_called_once_with(Path("nativebuild"), True, False, "compiler",
                                        inline=False, threads=False, expanded=False,
                                        module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                        repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                        selected_files=None, generated_types=False)

    def test_in_place_without_tests_still_requires_full_app_comparison(self):
        for flags in ([], ["--app"], ["--compare"], ["--app", "--compare", "--reuse-compiler"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", "--in-place", *flags]), \
                    patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        with patch.object(sys, "argv", ["quick_check.py", "--app", "--in-place", "--compare"]), \
                patch.object(quick, "build", return_value=Path("nativebuild")), patch("builtins.print"), \
                patch.object(quick, "application", return_value=dict(first={}, edited={}, wall_ms=2)) as app:
            quick.main()
            app.assert_called_once_with(Path("nativebuild"), True, False, "in-place",
                                        inline=False, threads=False, expanded=False,
                                        module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                        repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                        selected_files=None, generated_types=False)

    def test_focused_checks_only_use_the_bundled_app_without_builds(self):
        for variant in ("types", "tests"):
            with self.subTest(variant=variant):
                self.check_variant(variant)
        self.check_variant("tests", in_place=True)

    def test_compile_cache_is_explicit_and_requires_in_place_vitest(self):
        for flags in ([], ["--app", "--tests"], ["--app", "--types"], ["--tests", "--in-place"],
                      ["--app", "--in-place", "--compare"], ["--app", "--compare", "--reuse-compiler"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", "--compile-cache", *flags]), \
                    patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--compare"]):
            argv = ["quick_check.py", "--app", "--tests", "--in-place", "--compile-cache", *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                run.assert_called_once_with(Path("nativebuild"), Path("fixture"), compare=bool(flags),
                                            in_place=True, compile_cache=True,
                                            inline=False, threads=False, expanded=False,
                                            module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                            repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                            selected_files=None, generated_types=False)
                self.assertIn("cold, then warm", str(output.call_args_list))

    def test_workers_require_focused_vitest_even_at_the_default_limit(self):
        for flags in ([], ["--app"], ["--tests"], ["--app", "--types"], ["--app", "--in-place", "--compare"]):
            self.reject_workers(flags, "2")
        for value in ("0", "5", "1.5"):
            self.reject_workers(["--app", "--tests"], value)
        for value in range(1, 5):
            argv = ["quick_check.py", "--app", "--tests", "--workers", str(value)]
            with patch.object(sys, "argv", argv), patch("builtins.print"), \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertEqual(run.call_args.kwargs["workers"], value)

    def reject_workers(self, flags, value):
        argv = ["quick_check.py", "--workers", value, *flags]
        with self.subTest(argv=argv), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
            quick.main()
        self.assertEqual(exc.exception.code, 2)
        cargo.assert_not_called()

    def test_single_file_requires_the_base_suite_and_supported_execution_modes(self):
        base = ["--app", "--tests"]
        live = ["--in-place", "--compile-cache", "--threads"]
        invalid = [[], ["--app"], ["--app", "--types"], [*base, "--expanded"], [*base, "--module-graph"],
                   [*base, "--inline"], [*base, "--repeat-failure"], [*base, "--in-place"],
                   [*base, *live, "--native-imports"], [*base, *live, "--aged-cache"]]
        invalid.extend([*base, *(flag for flag in live if flag != missing)] for missing in live)
        for flags in invalid:
            argv = ["quick_check.py", "--single-file", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], live, [*live, "--inline", "--repeat-failure", "6"], [*live, "--public-assets"],
                      [*live, "--inline", "--repeat-failure", "6", "--aged-cache"]):
            argv = ["quick_check.py", *base, "--single-file", "--compare", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertIs(run.call_args.kwargs["single_file"], True)
                self.assertIs(run.call_args.kwargs["public_assets"], "--public-assets" in flags)
                self.assertEqual("576 static files" in str(output.call_args_list), "--public-assets" in flags)
                self.assertIs(run.call_args.kwargs["aged_cache"], "--aged-cache" in flags)
                self.assertEqual("4096 older Node cache files" in str(output.call_args_list), "--aged-cache" in flags)
                self.assertIs(run.call_args.kwargs["in_place"], bool(flags))
                self.assertEqual(run.call_args.kwargs["repeat_failure"], 6 if "--inline" in flags else False)
                self.assertIn("one selected file, three identities", str(output.call_args_list))

    def test_selected_files_require_expanded_cached_threads(self):
        flags = ["--app", "--tests", "--expanded", "--in-place", "--compile-cache", "--threads"]
        invalid = [[arg for arg in flags if arg != missing] + ["--selected-files", "1"] for missing in flags]
        invalid.extend([*flags, "--selected-files", "1", arg]
                       for arg in ("--module-graph", "--single-file", "--aged-cache", "--public-assets"))
        invalid.extend([*flags, "--selected-files", count] for count in ("0", "3"))
        for args in invalid:
            with self.subTest(args=args), patch.object(sys, "argv", ["quick_check.py", *args]), \
                    patch.object(sys, "stderr"), patch.object(quick, "build") as cargo, self.assertRaises(SystemExit):
                quick.main()
            cargo.assert_not_called()
        for count, identities in ((1, "three"), (2, "six")):
            argv = ["quick_check.py", *flags, "--selected-files", str(count), "--compare", "--inline",
                    "--repeat-failure", "6"]
            with self.subTest(count=count), patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertEqual(run.call_args.kwargs["selected_files"], count)
                self.assertEqual(run.call_args.kwargs["repeat_failure"], 6)
                self.assertIn(f"12-file fixture, {identities} identities", str(output.call_args_list))
                self.assertNotIn("246 tests", str(output.call_args_list))

    def test_public_assets_require_a_single_file_check(self):
        for flags in ([], ["--app", "--compare"], ["--app", "--tests"], ["--app", "--types"]):
            argv = ["quick_check.py", "--public-assets", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()

    def test_expanded_only_enlarges_focused_vitest_copies(self):
        for flags in ([], ["--app"], ["--tests"], ["--app", "--types"], ["--app", "--compare", "--in-place"]):
            argv = ["quick_check.py", "--expanded", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--in-place", "--compile-cache", "--inline", "--threads", "--compare"]):
            argv = ["quick_check.py", "--app", "--tests", "--expanded", *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                run.assert_called_once_with(Path("nativebuild"), Path("fixture"), compare=bool(flags),
                                            in_place=bool(flags), compile_cache=bool(flags),
                                            inline=bool(flags), threads=bool(flags), expanded=True,
                                            module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                            repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                            selected_files=None, generated_types=False)
                self.assertIn("246 identities", str(output.call_args_list))

    def test_generated_types_require_expanded_cached_in_place_tests(self):
        flags = ["--app", "--tests", "--in-place", "--compile-cache", "--expanded"]
        argv = ["quick_check.py", "--generated-types"]
        for missing in flags:
            args = [arg for arg in flags if arg != missing]
            with self.subTest(missing=missing), patch.object(sys, "argv", argv + args), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit):
                quick.main()
            cargo.assert_not_called()
        with patch.object(sys, "argv", [*argv, *flags, "--compare", "--repeat-success", "6"]), \
                patch.object(quick, "build", return_value=Path("nativebuild")), patch("builtins.print") as output, \
                patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
            quick.main()
        self.assertIs(run.call_args.kwargs["generated_types"], True)
        self.assertEqual(run.call_args.kwargs["repeat_success"], 6)
        self.assertIn("2048 declarations in .next/types", str(output.call_args_list))

    def test_module_graph_implies_expanded_only_for_vitest(self):
        for flags in ([], ["--app"], ["--tests"], ["--app", "--types"], ["invalid", "--app", "--tests"]):
            argv = ["quick_check.py", "--module-graph", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--expanded", "--workers", "4", "--compare"]):
            argv = ["quick_check.py", "--app", "--tests", "--module-graph", *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertIs(run.call_args.kwargs["module_graph"], True)
                self.assertIs(run.call_args.kwargs["expanded"], True)
                self.assertIn("246 identities", str(output.call_args_list))

    def test_native_imports_require_the_threaded_module_graph(self):
        required = ["--app", "--tests", "--in-place", "--compile-cache", "--threads", "--module-graph"]
        for missing in required:
            argv = ["quick_check.py", "--native-imports", *(flag for flag in required if flag != missing)]
            with self.subTest(missing=missing), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["prices"], ["prices", "--native-imports", "--compare", "--inline", "--workers", "4"],
                      ["mixed", "--native-imports", "--compare", "--inline", "--workers", "4"],
                      ["flat"], ["nested", "--native-imports", "--compare", "--inline", "--workers", "4"]):
            argv = ["quick_check.py", *required, *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertEqual(run.call_args.kwargs["module_graph"], flags[0] if flags else True)
                self.assertIs(run.call_args.kwargs["native_imports"], "--native-imports" in flags)
                self.assertIs(run.call_args.kwargs["expanded"], True)
                self.assertIn("282 generated" if "prices" in flags else "42 generated", str(output.call_args_list))
                self.assertEqual("34 extra files for source capture" in str(output.call_args_list), "mixed" in flags)
                if flags and flags[0] in ("flat", "nested"):
                    self.assertIn(f"576 extra files for source capture ({flags[0]}", str(output.call_args_list))

    def test_threads_require_cached_in_place_vitest(self):
        required = ["--app", "--tests", "--in-place", "--compile-cache"]
        for missing in required:
            argv = ["quick_check.py", "--threads", *(flag for flag in required if flag != missing)]
            with self.subTest(missing=missing), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--inline", "--compare"]):
            argv = ["quick_check.py", *required, "--threads", *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print"), \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                run.assert_called_once_with(Path("nativebuild"), Path("fixture"), compare=bool(flags),
                                            in_place=True, compile_cache=True,
                                            inline=bool(flags), threads=True, expanded=False,
                                            module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                            repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                            selected_files=None, generated_types=False)

    def test_repeat_failure_requires_in_place_vitest(self):
        for flags in ([], ["--app", "--tests"], ["--app", "--types"], ["--app", "--compare", "--in-place"]):
            argv = ["quick_check.py", "--repeat-failure", *flags]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), patch.object(sys, "stderr"), \
                    patch.object(quick, "build") as cargo, self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        argv = ["quick_check.py", "--app", "--tests", "--in-place", "--repeat-failure"]
        with patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                patch.object(quick, "build", return_value=Path("nativebuild")), \
                patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
            quick.main()
            self.assertIs(run.call_args.kwargs["repeat_failure"], True)
            self.assertIn("prior Vitest results", str(output.call_args_list))
            self.assertIn("two expected failures", str(output.call_args_list))

    def test_repeat_failure_counts_only_additional_edits(self):
        for count in (1, 3, 24):
            argv = ["quick_check.py", "--app", "--tests", "--in-place", "--repeat-failure", str(count),
                    "--compare", "--compile-cache"]
            with self.subTest(count=count), patch.object(sys, "argv", argv), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                value = run.call_args.kwargs["repeat_failure"]
                self.assertIs(type(value), int)
                self.assertEqual(value, count)
                text = str(output.call_args_list)
                self.assertIn("a second failing edit" if count == 1 else f"{count} additional failing edits", text)
                self.assertIn("two expected failures" if count == 1 else f"{1 + count} expected failures", text)

    def test_repeat_success_is_separate_from_failures_and_supports_selection(self):
        base = ["quick_check.py", "--app", "--tests", "--in-place", "--compile-cache", "--threads"]
        for flags, count in ((["--single-file", "--aged-cache", "--repeat-success"], True),
                             (["--expanded", "--selected-files", "2", "--repeat-success", "24"], 24)):
            with self.subTest(flags=flags), patch.object(sys, "argv", base + flags), patch("builtins.print") as output, \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                self.assertEqual(run.call_args.kwargs["repeat_success"], count)
                self.assertIs(run.call_args.kwargs["repeat_failure"], False)
                self.assertIn("one passing edit" if count == 1 else "24 passing edits", str(output.call_args_list))
                self.assertNotIn("two expected failures", str(output.call_args_list))

    def test_repeat_failure_rejects_bad_counts_and_other_modes_before_build(self):
        focused = ["--app", "--tests", "--in-place"]
        invalid = [[*focused, "--repeat-failure", value] for value in ("0", "-1", "25", "1.5", "many")]
        invalid.extend(([*focused, "--compile-cache", "--threads", "--aged-cache", "--repeat-failure"],
                        ["--app", "--tests", "--repeat-failure", "2"],
                        ["--app", "--compare", "--in-place", "--repeat-failure", "2"]))
        invalid += [[flag.replace("--repeat-failure", "--repeat-success") for flag in flags] for flags in invalid]
        invalid.append([*focused, "--repeat-success", "--repeat-failure"])
        for flags in invalid:
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", *flags]), \
                    patch.object(sys, "stderr"), patch.object(quick, "build") as cargo, \
                    self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()

    def test_inline_review_requires_in_place_vitest(self):
        for flags in ([], ["--app", "--tests"], ["--app", "--types"], ["--app", "--compare", "--in-place"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", "--inline", *flags]), \
                    patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--compare", "--compile-cache"]):
            argv = ["quick_check.py", "--app", "--tests", "--in-place", "--inline", *flags]
            with patch.object(sys, "argv", argv), patch("builtins.print"), \
                    patch.object(quick, "build", return_value=Path("nativebuild")), \
                    patch("prepare_quick_app.prepare", return_value=Path("fixture")), \
                    patch("quick_tests.run", return_value=dict(rows={}, wall_ms=2)) as run:
                quick.main()
                run.assert_called_once_with(Path("nativebuild"), Path("fixture"), compare=bool(flags),
                                            in_place=True, compile_cache=bool(flags),
                                            inline=True, threads=False, expanded=False,
                                            module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                            repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                            selected_files=None, generated_types=False)

    def check_variant(self, variant, in_place=False):
        invalid = [[], ["--compare"], ["--in-place"], ["--app", "--types", "--tests"],
                   ["--app", "--compare", "--reuse-compiler"]]
        if variant == "types":
            invalid.append(["--app", "--compare", "--in-place"])
        for flags in invalid:
            with self.subTest(flags=flags), patch.object(sys, "argv", ["quick_check.py", f"--{variant}", *flags]), \
                    patch.object(quick, "build") as cargo, patch.object(sys, "stderr"), self.assertRaises(SystemExit) as exc:
                quick.main()
            self.assertEqual(exc.exception.code, 2)
            cargo.assert_not_called()
        for flags in ([], ["--compare"]):
            with tempfile.TemporaryDirectory() as tmp:
                output = Path(tmp) / "summary.json"
                argv = ["quick_check.py", "--app", f"--{variant}", "--output", str(output), *flags]
                if in_place:
                    argv.append("--in-place")
                with patch.object(sys, "argv", argv), patch("builtins.print"), \
                        patch.object(quick, "build", return_value=Path("nativebuild")) as cargo, \
                        patch.object(quick, "application", return_value=dict(rows={}, wall_ms=2)) as app:
                    quick.main()
                cargo.assert_called_once_with(True)
                app.assert_called_once_with(Path("nativebuild"), bool(flags), False,
                                            "tests-in-place" if in_place else variant,
                                            inline=False, threads=False, expanded=False,
                                            module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                                            repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
                                            selected_files=None, generated_types=False)
                report = json.loads(output.read_text())
                self.assertEqual(report["workload"], f"next-{variant}")
                self.assertEqual(report["comparison"], bool(flags))
