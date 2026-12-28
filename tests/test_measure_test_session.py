"""Check the NativeBuild test-session protocol and benchmark accounting without Node."""
from io import BytesIO, StringIO
from itertools import product
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import measure_test_session as benchmark


def line(record):
    return json.dumps(record).encode() + b"\n"


@unittest.skipUnless(sys.platform == "darwin", "macOS session sampler")
class TestSessionBenchmark(unittest.TestCase):
    def setUp(self):
        self.host = benchmark.TestCommandSession([], ".", {})
        self.host.process = SimpleNamespace(stdin=BytesIO(), stdout=SimpleNamespace(fileno=lambda: 1))
        self.seen = set()
        self.cases = list(benchmark.fixture.cases(2))
        self.review = dict(event="review", task=benchmark.tests.THREADS_TASK,
                           approval="a" * 64, source_hash="b" * 64)

    def request(self, chunks, expected):
        def measure(*, data):
            self.assertEqual(data, b"inspect\n")
            with patch("os.read", side_effect=chunks):
                for _ in chunks:
                    reply = self.host._read(self.host.last_id)
                    if reply is not None:
                        return dict(reply=reply, wall_ms=10)
            self.fail("Missing session reply")

        with patch.object(self.host, "_measure", side_effect=measure):
            return self.host.request(expected, self.seen)

    def events(self, run_id, expected, reused):
        common = dict(task=self.review["task"], run_id=run_id, source_hash=self.review["source_hash"])
        status = "failed" if expected["failed"] else "passed"
        details = dict(test_session=True, session_reused=reused, application=True, selection="all",
                       pool="threads", workers=2, in_place=True, node_compile_cache=True, tests=expected)
        return line(dict(common, status="running")) + line(dict(common, status=status, checks={"test": status},
                                                                exit_code=expected["failed"], details=details))

    def test_fragmented_review_and_failure_recovery(self):
        for run_id, (_, _, counts) in enumerate(self.cases[:3], 1):
            self.review["source_hash"] = str(run_id) * 64
            review = line(self.review)
            events = self.events(run_id, counts, run_id > 1)
            row = self.request([review[:8], review[8:], events[:-5], events[-5:]], counts)
            self.assertEqual(row, {"wall_ms": 10})
        self.assertEqual(self.seen, {1, 2, 3})
        self.assertEqual(self.host.process.stdin.getvalue(), (b"run " + b"a" * 64 + b"\n") * 3)

    def test_unexpected_review_does_not_send_approval(self):
        for bad in (dict(self.review, task="build"), dict(self.review, approval="a\nrun"), {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.request([line(bad)], {})
        self.host.source_hash = self.review["source_hash"]
        with self.assertRaises(ValueError):
            self.request([line(self.review)], {})
        self.assertEqual(self.host.process.stdin.getvalue(), b"")

    def test_reject_session_that_cold_starts_again(self):
        self.seen.add(1)
        counts = self.cases[2][2]
        with self.assertRaisesRegex(ValueError, "reuse"):
            self.request([line(self.review), self.events(2, counts, False)], counts)

    def test_idle_refusal_and_teardown_are_separate_from_passing_edits(self):
        def sample(ms):
            return dict(wall_ms=ms, samples=[], missed_samples=0)

        rows = [dict(phase=phase, tests=expected, runners={"nativebuild": sample(10), "session": sample(6)})
                for phase, _, expected in self.cases]
        rows[0]["runners"]["session"] = sample(30)
        rows[3]["stale_refusal"] = sample(25)
        rows[-1]["idle"] = sample(40)
        summary = benchmark.summarize(dict(rows=rows, teardown=sample(3)))
        self.assertEqual(summary["active_ms"], {"nativebuild": 70, "session": 69})
        self.assertEqual(summary["paired_ms"]["median"], -4)
        self.assertEqual(summary["session_faster"], 2)
        self.assertEqual(summary["idle"]["repeat-2"]["wall_ms"], 40)
        self.assertEqual(summary["stale_refusals"], 1)
        self.assertEqual(summary["outcomes"], 14 * 246)

    def test_compare_rejects_partial_runner_orders_before_preparing_fixture(self):
        with patch.object(benchmark.app.fixture, "prepare") as prepare, self.assertRaises(ValueError):
            benchmark.run(None, 2, 0, compare=True)
        prepare.assert_not_called()

    def test_warm_reruns_reject_partial_orders_before_preparing_fixture(self):
        with patch.object(benchmark.app.fixture, "prepare") as prepare:
            for edits, previous in ((3, None), (2, Path("previous"))):
                with self.subTest(edits=edits), self.assertRaisesRegex(ValueError, "order blocks"):
                    benchmark.run_warm(None, edits, 0, previous_binary=previous)
            prepare.assert_not_called()

    def test_failure_order_rotates_each_case_and_compares_feedback_separately(self):
        cases = benchmark.warm_cases(6, idle=1, suite_files=48, failure_order=True)
        self.assertEqual(len(cases), 48)
        self.assertEqual(cases[-1][0], "resume")
        self.assertEqual(cases[-1][1:], cases[2][1:])
        names = ("vitest", "previous", "session")

        def sample(wall=10):
            return dict(wall_ms=wall, samples=[], missed_samples=0)

        rows = []
        groups = {"direct": "failed", "direct-again": "failed",
                  "shared": "dependency-failed", "shared-again": "dependency-failed"}
        for phase, _, expected in cases:
            group = phase.rpartition("-")[0]
            values = {}
            for name in names:
                row = sample(100 if name == "session" else 99)
                if expected["failed"]:
                    row.update(preview_kind=groups.get(group, phase), preview_ms=10 if name == "session" else 90)
                benchmark.check_failure_preview(row, phase)
                values[name] = row
            rows.append(dict(phase=phase, tests=expected, runners=values))
        result = dict(rows=rows, suite_files=48, failure_order=True, resting={},
                      shutdown={name: sample() for name in names})
        summary = benchmark.summarize(result)
        self.assertEqual(summary["suite_requests"], 144)
        self.assertEqual(summary["outcomes"], 144 * 1110)
        self.assertEqual(len(summary["failure_feedback"]), 26)
        for group in groups:
            self.assertEqual({i % 6 for i, (phase, _, _) in enumerate(cases)
                              if phase.rpartition("-")[0] == group}, set(range(6)))
        for comparison in summary["comparisons"].values():
            self.assertEqual(comparison["paired_ms"]["count"], 6)
            self.assertEqual(comparison["failure_order"].keys(), groups.keys())
            for pair in comparison["failure_order"].values():
                self.assertEqual(pair["preview_ms"]["count"], 6)
                self.assertEqual(pair["preview_ms"]["median"], -80)
                self.assertEqual(pair["wall_ms"]["median"], 1)

    def test_failure_order_requires_warm_reruns(self):
        with patch.object(sys, "argv", ["benchmark", "--failure-order"]), \
                patch.object(sys, "stderr", StringIO()), self.assertRaises(SystemExit):
            benchmark.main()
        with patch.object(sys, "argv", ["benchmark", "--rerun", "--failure-order"]), \
                patch.object(benchmark, "run_warm", return_value={}) as run, \
                patch.object(benchmark, "summarize", return_value={}), patch.object(sys, "stdout", StringIO()):
            benchmark.main()
        self.assertTrue(run.call_args.kwargs["failure_order"])

    def test_suite_files_rejects_invalid_cli_combinations_before_fixture_setup(self):
        for args in (["--suite-files", "12"], ["--compare", "--suite-files", "24"],
                     ["--rerun", "--suite-files", "13"], ["--rerun", "--prices", "--suite-files", "48"]):
            with self.subTest(args=args), patch.object(sys, "argv", ["benchmark", *args]), \
                    patch.object(sys, "stderr", StringIO()), patch.object(benchmark.app.fixture, "prepare") as prepare:
                with self.assertRaises(SystemExit) as error:
                    benchmark.main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn("--suite-files", sys.stderr.getvalue())
                prepare.assert_not_called()

    def test_larger_suites_keep_all_tests_through_resume_and_summary(self):
        def sample():
            return dict(wall_ms=10, samples=[], missed_samples=0)

        runners = ("vitest", "previous", "session")
        for size, total in ((24, 534), (48, 1110)):
            with self.subTest(size=size):
                cases = benchmark.warm_cases(6, idle=10, suite_files=size)
                self.assertEqual(cases[-1], ("resume", *cases[2][1:]))
                self.assertEqual({counts["files"] for _, _, counts in cases}, {size})
                self.assertEqual({counts["total"] for _, _, counts in cases}, {total})
                rows = [dict(phase=phase, tests=counts, runners={name: sample() for name in runners})
                        for phase, _, counts in cases]
                result = dict(rows=rows, suite_files=size, shutdown={name: sample() for name in runners},
                              resting={name: sample() for name in runners})
                summary = benchmark.summarize(result)
                self.assertEqual(summary["suite_files"], size)
                self.assertEqual(summary["suite_requests"], 36)
                self.assertEqual(summary["outcomes"], 36 * total)

    def test_preview_must_match_the_edit_and_arrive_by_the_terminal_result(self):
        for phase in ("failed", "dependency-failed"):
            with self.subTest(phase=phase):
                result = dict(wall_ms=30, preview_kind=phase, preview_ms=10)
                benchmark.check_failure_preview(result, phase)
                self.assertEqual(result, dict(wall_ms=30, preview_ms=10))
        for phase, kind, elapsed in (("skipped", "failed", 1), ("failed", None, None),
                                     ("failed", "dependency-failed", 2), ("failed", "failed", 31),
                                     ("dependency-failed", "dependency-failed", -1)):
            with self.subTest(phase=phase, kind=kind, elapsed=elapsed), self.assertRaises(ValueError):
                benchmark.check_failure_preview(dict(wall_ms=30, preview_kind=kind, preview_ms=elapsed), phase)

    def test_failure_feedback_separates_preview_and_completion_for_both_failures(self):
        def sample():
            return dict(wall_ms=10, samples=[], missed_samples=0)

        runners = ("vitest", "session")
        rows = [dict(phase=phase, tests=counts, runners={name: sample() for name in runners})
                for phase, _, counts in self.cases]
        for row in rows:
            if row["tests"]["failed"]:
                row["runners"]["vitest"]["preview_ms"] = 6
                row["runners"]["session"]["preview_ms"] = 7
        result = dict(rows=rows, shutdown={name: sample() for name in runners}, resting={})
        summary = benchmark.summarize(result)
        self.assertEqual(summary["failure_feedback"], {
            phase: dict(vitest=dict(wall_ms=10, preview_ms=6), session=dict(wall_ms=10, preview_ms=7))
            for phase in ("failed", "dependency-failed")
        })
        self.assertEqual(summary["active_ms"], {"vitest": 80, "session": 80})

    def test_warm_changes_include_same_size_edits_and_dependency_repairs(self):
        cases = benchmark.warm_cases(2, idle=10)
        self.assertEqual(benchmark.warm_cases(2, idle=0), self.cases)
        self.assertEqual(cases[-1], ("resume", *self.cases[2][1:]))
        for i in (3, 4, 6):
            before, after = cases[i - 1][1], cases[i][1]
            paths = benchmark.changed_paths(before, after)
            self.assertEqual(paths, ["src/edit.txt", "test/cart.test.mjs"] if i == 6 else ["src/empty.mjs"])
            for path in map(Path, paths):
                self.assertEqual(len(before[path]), len(after[path]))
        fixed = cases[2][1]
        for invalid in (fixed, {}, {**fixed, Path("extra"): b""}):
            with self.assertRaises(ValueError):
                benchmark.changed_paths(fixed, invalid)

    def test_price_graph_keeps_warm_test_identities_guards_and_edits(self):
        baseline = benchmark.warm_cases(2, idle=10)
        prices = benchmark.warm_cases(2, idle=10, prices=True)
        self.assertEqual([(phase, counts) for phase, _, counts in prices],
                         [(phase, counts) for phase, _, counts in baseline])
        files = prices[0][1]
        modules = files.keys() - baseline[0][1].keys()
        self.assertEqual(len(modules), 282)
        self.assertEqual(sum(p.name.startswith("price-") for p in modules), 240)
        self.assertIn(b'../src/quote-01.mjs', files[Path("test/cart-01.test.mjs")])
        self.assertIn(b'./price-01-00.mjs', files[Path("src/prices-01.mjs")])
        for i, (_, current, _) in enumerate(prices):
            guarded = [body for path, body in current.items() if path.name.endswith(".test.mjs")]
            self.assertEqual(len(guarded), 12)
            self.assertTrue(all(benchmark.fixture.GUARD in body for body in guarded))
            if i:
                self.assertEqual(benchmark.changed_paths(prices[i - 1][1], current),
                                 benchmark.changed_paths(baseline[i - 1][1], baseline[i][1]))

    def test_wide_inputs_require_prices_and_preserve_every_edit(self):
        with patch.object(benchmark.app.fixture, "prepare") as prepare, self.assertRaisesRegex(ValueError, "--prices"):
            benchmark.run_warm(None, 2, 0, wide_inputs=True)
        prepare.assert_not_called()
        prices = benchmark.warm_cases(2, idle=10, prices=True)
        wide = benchmark.warm_cases(2, idle=10, prices=True, wide_inputs=True)
        self.assertEqual(len(wide), len(prices))
        extras = {Path(f"src/extra-{i:04}.mjs") for i in range(1536)}
        for i, (phase, files, counts) in enumerate(wide):
            name, original, expected = prices[i]
            self.assertEqual((phase, counts), (name, expected))
            self.assertEqual(files.keys() - original.keys(), extras)
            self.assertEqual({path: files[path] for path in original}, original)
            if i:
                self.assertEqual(benchmark.changed_paths(wide[i - 1][1], files),
                                 benchmark.changed_paths(prices[i - 1][1], original))

    def test_wide_variants_control_file_count_and_message_size_independently(self):
        for flag in ("nested_inputs", "overflow_inputs", "long_inputs"):
            with self.assertRaisesRegex(ValueError, "--wide-inputs"):
                benchmark.run_warm(None, 2, 0, prices=True, **{flag: True})
        prices = benchmark.warm_cases(2, idle=10, prices=True)
        for nested, overflow, long_inputs in product((False, True), repeat=3):
            cases = benchmark.warm_cases(2, idle=10, prices=True, wide_inputs=True,
                                         nested_inputs=nested, overflow_inputs=overflow, long_inputs=long_inputs)
            count = 1792 if overflow else 1536
            extras = cases[0][1].keys() - prices[0][1].keys()
            self.assertEqual(len(extras), count)
            self.assertEqual(len(cases[0][1]) > 2048, overflow)
            entries = [(str(path), "a" * 64) for path in cases[0][1]]
            size = len(json.dumps(entries, separators=(",", ":"), ensure_ascii=False).encode())
            self.assertEqual(size > 256 * 1024, long_inputs)
            suffix = "x" * 80 if long_inputs else ""
            if nested:
                self.assertEqual(extras, {
                    Path(f"src/area-{group + 1:02}/items/extra-{group * 64 + offset:04}{suffix}.mjs")
                    for group in range(count // 64) for offset in range(64)
                })
            else:
                self.assertEqual(extras, {Path(f"src/extra-{i:04}{suffix}.mjs") for i in range(count)})
            self.assertEqual({cases[0][1][path] for path in extras}, {b"export default 0;\n"})
            self.assertEqual(len(cases), len(prices))
            for i, (phase, files, counts) in enumerate(cases):
                name, original, expected = prices[i]
                self.assertEqual((phase, counts), (name, expected))
                self.assertEqual({p: files[p] for p in original}, original)
                if i:
                    self.assertEqual(benchmark.changed_paths(cases[i - 1][1], files),
                                     benchmark.changed_paths(prices[i - 1][1], original))

    def test_input_depth_changes_only_shared_directories_at_fixed_path_width(self):
        options = dict(prices=True, wide_inputs=True, nested_inputs=True, overflow_inputs=True)
        base = benchmark.warm_cases(2, idle=10, **options)
        for depth in (1, 2, 4, 8):
            with self.subTest(depth=depth):
                cases = benchmark.warm_cases(2, idle=10, input_depth=depth, **options)
                files = cases[0][1]
                self.assertEqual(len(files), 2101)
                extras = files.keys() - base[0][1].keys()
                self.assertEqual(len(extras), 1792)
                prefix, = {path.parents[2] for path in extras}
                self.assertEqual(len(prefix.relative_to("src").parts), depth)
                self.assertEqual(len(str(prefix.relative_to("src")).encode()) + 1, 16)
                self.assertEqual(len(cases), len(base))
                for (phase, current, counts), (name, original, expected) in zip(cases, base):
                    self.assertEqual((phase, counts), (name, expected))
                    restored = {Path("src") / path.relative_to(prefix) if path in extras else path: body
                                for path, body in current.items()}
                    self.assertEqual(restored, original)

    def test_invalid_input_depth_is_rejected_before_fixture_setup(self):
        options = dict(prices=True, wide_inputs=True, nested_inputs=True, input_depth=4)
        for invalid in (dict(input_depth=3), dict(input_depth=0), dict(nested_inputs=False),
                        dict(long_inputs=True), dict(wide_inputs=False), dict(prices=False)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                benchmark.run_warm(None, 2, 0, **dict(options, **invalid))

    def test_install_checks_every_new_path_in_a_prepared_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            absolute = project / "src/unexpected.mjs"
            inputs = {Path("src/one.mjs"): b"one", absolute: b"two"}
            with self.assertRaisesRegex(ValueError, "relative fixture path"):
                benchmark.fixture.install(project, {}, inputs)
            self.assertFalse(absolute.exists())

    def test_install_creates_nested_inputs_and_detects_stale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve()
            inputs = {Path("src/area-01/items/extra-0000.mjs"): b"one",
                      Path("src/area-01/items/extra-0001.mjs"): b"two"}
            benchmark.fixture.install(project, {}, inputs)
            benchmark.fixture.verify(project, inputs)
            (project / "src/area-01/items/stale.mjs").touch()
            with self.assertRaisesRegex(ValueError, "Unexpected fixture contents"):
                benchmark.fixture.install(project, inputs, inputs)

    def test_warm_totals_include_controls_resume_and_each_shutdown_but_exclude_idle(self):
        def sample(ms):
            return dict(wall_ms=ms, samples=[], missed_samples=0)

        rows = [dict(phase=phase, tests=expected, runners={
            "vitest": sample(10), "previous": sample(12), "session": sample(8 if phase.startswith("repeat") else 30)
        }) for phase, _, expected in benchmark.warm_cases(6, idle=10)]
        shutdown = {"vitest": sample(3), "previous": sample(4), "session": sample(5)}
        resting = {name: sample(10000 + i) for i, name in enumerate(shutdown)}
        record = dict(rows=rows, shutdown=dict(sorted(shutdown.items())), resting=resting)
        summary = benchmark.summarize(record)
        self.assertNotIn("suite_files", summary)
        self.assertNotIn("price_modules", summary)
        self.assertNotIn("extra_inputs", summary)
        self.assertTrue(benchmark.summarize(dict(record, price_modules=True))["price_modules"])
        wide = benchmark.summarize(dict(record, price_modules=True, extra_inputs=benchmark.EXTRA_INPUTS))
        self.assertEqual(wide["extra_inputs"], 1536)
        self.assertNotIn("nested_inputs", wide)
        self.assertNotIn("long_inputs", wide)
        long_names = benchmark.summarize(dict(record, price_modules=True, extra_inputs=1536, long_inputs=True))
        self.assertTrue(long_names["long_inputs"])
        self.assertNotIn("nested_inputs", long_names)
        nested = benchmark.summarize(dict(record, price_modules=True, extra_inputs=1792, nested_inputs=True))
        self.assertEqual(nested["extra_inputs"], 1792)
        self.assertTrue(nested["nested_inputs"])
        self.assertNotIn("input_depth", nested)
        deep = benchmark.summarize(dict(record, price_modules=True, extra_inputs=1792, nested_inputs=True,
                                        input_depth=8))
        self.assertEqual(deep["input_depth"], 8)
        self.assertEqual(deep["outcomes"], nested["outcomes"])
        self.assertEqual(summary["active_ms"], {"vitest": 123, "previous": 148, "session": 233})
        self.assertEqual(summary["suite_requests"], 36)
        self.assertEqual(summary["outcomes"], 36 * 246)
        self.assertEqual({name: row["wall_ms"] for name, row in summary["idle"].items()},
                         {"vitest": 10000, "previous": 10001, "session": 10002})
        self.assertEqual(summary["passing_edits"]["session"]["wall_ms"]["peak"], 8)
        for name, delta in (("vitest", -2), ("previous", -4)):
            paired = summary["comparisons"][name]
            self.assertNotIn("paired_timings_ms", paired)
            self.assertEqual(paired["session_faster"], 6)
            self.assertEqual(paired["paired_ms"]["count"], 6)
            self.assertEqual(paired["paired_ms"]["median"], delta)

    def test_warm_timings_pair_the_same_edit_before_taking_medians(self):
        def sample(ms):
            return dict(wall_ms=ms, samples=[], missed_samples=0)

        rows = []
        for i, (old, new) in enumerate([(10, 14), (20, 33), (30, 18)] * 2):
            previous = dict(sample(old + 8), review_ms=1, test_timings_ms=dict(vitest=old, report=1))
            session = dict(sample(new + 7), review_ms=2, test_timings_ms=dict(vitest=new, report=1))
            runners = dict(vitest=sample(15), previous=previous, session=session)
            rows.append(dict(phase=f"repeat-{i + 1}", tests={"total": 246}, runners=runners))
        record = dict(rows=rows, shutdown={name: sample(1) for name in runners}, resting={})
        summary = benchmark.summarize(record)
        comparisons = summary["comparisons"]
        self.assertNotIn("paired_timings_ms", comparisons["vitest"])
        # The host medians differ by -2 ms, but the paired median is +4 ms.
        paired = comparisons["previous"]["paired_timings_ms"]
        self.assertEqual(paired, {
            "outside_host": benchmark.paired_summary([-1] * 6),
            "vitest": benchmark.paired_summary([4, 13, -12] * 2),
            "review": benchmark.paired_summary([1] * 6),
            "other": benchmark.paired_summary([-2] * 6),
        })
        for row in rows:
            row["runners"]["previous"] = sample(10)
        self.assertNotIn("paired_timings_ms", benchmark.summarize(record)["comparisons"]["previous"])
        rows[0]["runners"]["session"]["wall_ms"] = 1
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            benchmark.summarize(record)

    def test_warm_timings_keep_review_and_overhead_separate(self):
        rows = [dict(wall_ms=20, review_ms=1, test_timings_ms={"vitest": 14, "report": 2}),
                dict(wall_ms=30, review_ms=3, test_timings_ms={"vitest": 23, "report": 1})]
        self.assertEqual(benchmark.timing_medians(rows),
                         dict(vitest=18.5, report=1.5, review=2, outside_host=6.5, other=3))
        rows[0]["wall_ms"] = 16
        with self.assertRaisesRegex(ValueError, "Overlapping"):
            benchmark.timing_medians(rows)

    def test_reference_launches_match_reporters_workers_and_cache(self):
        counts = self.cases[2][2]
        for name, prefix in (("node", ["vitest.mjs", "run"]), ("npm", ["npm-cli.js", "run", "test", "--"])):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp).resolve()
                env = {"TMPDIR": str(project)}
                result = dict(wall_ms=4, samples=[], missed_samples=1)
                command = dict(result, returncode=0, stdout="", stderr="")
                with patch.object(benchmark.tests, "direct_commands", return_value=({"test": prefix}, False)), \
                        patch.object(benchmark.app, "measure", return_value=command) as measure, \
                        patch.object(benchmark.app.fixture, "node_cache_files") as cache, \
                        patch.object(benchmark.tests, "vitest", return_value=counts) as report:
                    actual = benchmark.reference(name, "node", "npm-cli.js", project, env, "fixed", counts)
                self.assertEqual(actual, result)
                path = project / ".nativebuild"
                self.assertEqual(measure.call_args.args[0], [
                    "node", *prefix, "--maxWorkers=2", "--pool=threads", "--isolate", "--reporter=json",
                    f"--outputFile.json={path / 'app-all.json'}", f"--reporter={path / 'first_failure.mjs'}"])
                self.assertEqual(report.call_args.args[0], path / "app-all.json")
                self.assertEqual(env["NODE_COMPILE_CACHE"], str(project / benchmark.tests.NODE_CACHE))
                cache.assert_called_once_with(project / benchmark.tests.NODE_CACHE)

    def test_compare_pairs_passing_edits_against_each_fresh_launcher(self):
        def sample(ms):
            return dict(wall_ms=ms, samples=[], missed_samples=0)

        rows = [dict(phase=phase, tests=expected, runners={
            "session": sample(5), "node": sample(10), "npm": sample(20)
        }) for phase, _, expected in benchmark.fixture.cases(6)]
        rows[0]["runners"]["session"] = sample(50)
        summary = benchmark.summarize(dict(rows=rows, teardown=sample(4)))
        self.assertEqual(summary["active_ms"], {"session": 104, "node": 110, "npm": 220})
        self.assertEqual(summary["suite_requests"], 33)
        self.assertEqual(summary["outcomes"], 33 * 246)
        self.assertEqual(summary["stale_refusals"], 0)
        self.assertNotIn("paired_ms", summary)
        for name, delta, percent in (("node", -5, -50), ("npm", -15, -75)):
            comparison = summary["comparisons"][name]
            self.assertEqual(comparison["session_faster"], 6)
            self.assertEqual(comparison["paired_ms"]["median"], delta)
            self.assertEqual(comparison["paired_percent"], percent)
