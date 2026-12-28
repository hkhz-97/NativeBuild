"""Offline Vitest parity checks using the bundled titles and synthetic runner reports."""
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quick_tests as tests
import prepare_quick_app as fixture


@unittest.skipUnless(sys.platform == "darwin", "macOS Vitest check")
class QuickTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.binary = self.root / "nativebuild"
        self.binary.touch(mode=0o700)
        self.node = self.root / "bin/node"
        self.npm = self.root / "npm-cli.js"
        self.app = shutil.copytree(fixture.FIXTURE, self.root / "fixture")
        (self.app / "cache").mkdir(exist_ok=True)
        modules = self.app / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        (modules / "vitest").mkdir()
        (modules / "vitest/vitest.mjs").touch()
        (modules / ".bin/vitest").symlink_to("../vitest/vitest.mjs")
        self.runs = 0
        self.fault = None
        self.live = False
        self.cached = False
        self.generated_types = False
        self.repeat_success = False
        self.threads = False
        self.native_imports = False
        self.workers = 2
        self.selected = ()
        self.trace = False
        self.clocks = dict(open=0, inputs=200, before=500, vitest=1_000_000, after=300, recheck=40, report=1)
        env = patch.dict(os.environ, NATIVEBUILD_MEASURE_SCHEDULER="0")
        env.start()
        self.addCleanup(env.stop)
        for name, value in (("quick_app.fixture.validate", lambda path: None),
                            ("quick_app.fixture.node_path", lambda: self.node), ("quick_app.npm_cli", lambda: self.npm),
                            ("quick_app.clone", lambda src, dst: shutil.copytree(src, dst, symlinks=True)),
                            ("measure", self.command)):
            mock = patch("quick_tests." + name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def command(self, args, project, env, **kwargs):
        temp = Path(env["TMPDIR"])
        phase = temp.name
        self.assertFalse((project / "vitest.config.mjs").exists())
        probe = (project / tests.PROBE).read_text()
        failed = "expect(subtotal([])).toBe(1)" in probe
        repeated = phase == "repeat" or phase.startswith("repeat-")
        self.assertEqual(failed, phase == "failed" or (repeated and not self.repeat_success))
        self.assertEqual('it.skip("returns zero' in probe, phase == "skipped")
        self.assertEqual('it.todo("multiplies item' in probe, phase == "skipped")
        code = int(failed)
        digest = hashlib.sha256(probe.encode()).hexdigest()
        result = dict(returncode=code, stdout="", stderr="", samples=[], missed_samples=1, wall_ms=2)
        task = "test-in-place" if self.live else "test"
        if self.cached:
            task = "test-in-place-compile-cache"
        if self.threads:
            task = "test-in-place-compile-cache-threads"
        if self.native_imports:
            task += "-native-imports"
        selection = ()
        if self.selected:
            self.assertTrue((project / "test/shipping.test.mjs").is_file())
            task = "test-files-in-place-compile-cache-threads" if self.live else "test-files"
            selection = tuple(arg for path in self.selected for arg in ("--file", str(path)))
        cache = project / ".next/cache/nativebuild-node"
        expected = str(cache) if self.cached and args[0] == self.node else None
        self.assertEqual(env.get("NODE_COMPILE_CACHE"), expected)
        self.assertEqual(env.get("NATIVEBUILD_MEASURE_SCHEDULER"),
                         "1" if self.trace and args[0] == self.binary else None)
        token = hashlib.sha256((task + digest).encode()).hexdigest()
        inline = args[0] == self.binary and args[1] == "test"
        if args[1] == "inspect" or inline:
            plan = dict(application=True, install=False, database=False, approval=token, source_hash=digest)
            if self.live and self.fault != "plan":
                plan["in_place"] = True
            if self.cached != (self.fault == "cache-plan"):
                plan["node_compile_cache"] = True
            if self.threads and self.fault != "missing-plan-pool":
                plan["pool"] = "forks" if self.fault == "wrong-plan-pool" else "threads"
            tasks_by_name = {task: plan}
            if self.threads and not self.selected and self.fault != "old-reporter":
                plan["command"] = "vitest run --reporter=<private first-failure preview on stderr>"
            if self.native_imports:
                ordinary = hashlib.sha256((tests.THREADS_TASK + digest).encode()).hexdigest()
                tasks_by_name[tests.THREADS_TASK] = dict(plan, approval=token if self.fault == "same-token" else ordinary)
            if self.native_imports != (self.fault == "native-plan"):
                plan["native_imports"] = True
            inspection = json.dumps(dict(tasks=tasks_by_name))
            if not inline:
                return dict(result, returncode=0, stdout=inspection)
            flags = ("--compile-cache",) if self.cached else ()
            if self.threads:
                flags += ("--threads",)
            if self.native_imports:
                flags += ("--native-imports",)
            self.assertEqual(args, (self.binary, "test", ".", "--in-place", *flags, *selection,
                                    "--workers", str(self.workers), "--approve", "-"))
            self.assertIsNone(kwargs["stdin"])
            self.assertEqual(kwargs["reply"]((inspection + "\n").encode()), (token + "\n").encode())
        if self.cached:
            version = cache / "version"
            entry = version / "bytecode"
            if phase == "failed":
                if self.generated_types:
                    self.assertEqual(os.listdir(project / ".next"), ["types"])
                else:
                    self.assertFalse((project / ".next").exists())
                version.mkdir(parents=True)
                if self.fault == "cache-link":
                    version.rmdir()
                    version.symlink_to(self.app)
                elif self.fault == "file-link":
                    entry.symlink_to(project / "package.json")
                elif self.fault == "hard-link":
                    os.link(self.app / "package.json", entry)
                elif self.fault != "empty":
                    entry.write_text(temp.parent.name)
                if self.fault == "sibling":
                    (cache.parent / "other").mkdir()
            else:
                self.assertEqual(entry.read_text(), temp.parent.name)
        files = []
        for path in sorted((project / "test").glob("*.mjs")):
            if self.selected and path.relative_to(project) not in self.selected and self.fault != "extra-file":
                continue
            data = path.read_text()
            group = re.search(r'describe\("([^"]+)"', data)[1]
            assertions = []
            for flag, title in re.findall(r'it(\.skip|\.todo)?\("([^"]+)"', data):
                status = {".skip": "skipped", ".todo": "todo", "": "passed"}[flag]
                if failed and title.startswith("returns zero"):
                    status = "failed"
                assertions.append(dict(status=status, fullName=group + " " + title))
            if self.fault == "swap" and phase == "skipped" and group == "cart total":
                assertions[0]["status"], assertions[1]["status"] = "todo", "skipped"
            if group == "cart batch 1":
                if self.fault == "renamed":
                    assertions[0]["fullName"] += " changed"
                if self.fault == "generated-edit":
                    path.write_text(data + "// unexpected edit")
                if self.fault == "leaf-edit":
                    (project / "src/price-01-00.mjs").write_text("export default 0;")
                if self.fault == "resource-edit":
                    with (project / "src/resource-33.json").open("r+b") as resource:
                        resource.seek(-4, os.SEEK_END)
                        resource.write(b"X")
                if self.fault == "module-edit":
                    (project / "src/totals.mjs").write_text("// unexpected edit")
            status = "failed" if any(a["status"] == "failed" for a in assertions) else "passed"
            files.append(dict(name=str(path), status=status, assertionResults=assertions))
        skipped = int(phase == "skipped")
        total = sum(len(file["assertionResults"]) for file in files)
        report = dict(testResults=files, startTime=time.time_ns() // 10**6, success=not failed,
                      numTotalTestSuites=len(files), numPassedTestSuites=len(files)-code, numFailedTestSuites=code,
                      numPendingTestSuites=0, numTotalTests=total, numPassedTests=total-code-2*skipped,
                      numFailedTests=code, numPendingTests=skipped, numTodoTests=skipped)
        if self.cached and args[0] == self.node and args[1] != self.npm:
            self.assertEqual(env["HOME"], str(temp))
            self.assertEqual(env["TMPDIR"], str(temp))
            path = temp / ".nativebuild" / ("app-files.json" if self.selected else "app-all.json")
        else:
            path = temp / "tests.json"
        path.write_text(json.dumps(report))
        if self.threads and not self.selected and failed:
            fields = ["test/cart.test.mjs", "cart total > returns zero for an empty cart",
                      "expected +0 to be 1 // Object.is equality"]
            result["stderr"] = "NB_FAIL " + json.dumps(fields, separators=(",", ":")) + "\n"
        if args[0] == self.node:
            if args[1] == self.npm:
                self.assertEqual(args[2:5], ("run", "test", "--"))
                self.assertEqual(env["npm_config_offline"], "true")
                self.assertEqual(env["HOME"], str(temp.parent))
                self.assertEqual(env["TMPDIR"], f"{temp}/")
            else:
                self.assertEqual(args[1:3], (project / "node_modules/vitest/vitest.mjs", "run"))
            if self.selected:
                start = 5 if args[1] == self.npm else 3
                self.assertEqual(args[start:args.index(f"--maxWorkers={self.workers}")],
                                 tuple(project / path for path in self.selected))
            self.assertEqual([x for x in args if str(x).startswith("--maxWorkers=")],
                             [f"--maxWorkers={self.workers}"])
            self.assertEqual([x for x in args if str(x).startswith("--pool=")], ["--pool=threads"] if self.threads else [])
            self.assertEqual(args.count("--isolate"), int(self.threads))
            self.assertEqual([x for x in args if str(x).startswith("--experimental.")],
                             ["--experimental.viteModuleRunner=false"] if self.native_imports else [])
            reporters = [arg for arg in args if str(arg).startswith("--reporter=")]
            expected = ["--reporter=default", "--reporter=json"]
            if self.threads and not self.selected:
                reporter = path.parent / "first_failure.mjs"
                expected.append(f"--reporter={reporter}")
                self.assertEqual(reporter.read_bytes(), (fixture.ROOT / "src/node/first_failure.mjs").read_bytes())
            self.assertEqual(reporters, expected)
            self.assertIn(f"--outputFile.json={path}", args)
            (project / "node_modules/.vite").mkdir(exist_ok=repeated)
            return result
        if not inline:
            self.assertEqual(args, (self.binary, "run", ".", task, *selection, "--approve", token,
                                    "--workers", str(self.workers)))
        if self.live:
            cache = project / "node_modules/.vite"
            if self.fault == "link":
                cache.symlink_to(self.app)
            else:
                cache.mkdir(exist_ok=repeated)
                (project / "node_modules/.vite-temp").mkdir()
            if self.fault == "source":
                (project / "src/cart.mjs").write_text("unexpected edit")
            if self.fault == "build":
                (project / ".next").mkdir()
        self.runs += 1
        counts = tests.vitest(path, 0, project, success=not failed)
        if self.fault == "count":
            counts["failed"] = 0
        if self.fault == "exit":
            result["returncode"] = 7
        status = "failed" if failed else "passed"
        start = dict(task=task, run_id=1 if self.fault == "stale" else self.runs, status="running", source_hash=digest)
        details = dict(application=True, workers=self.workers, selection="all", tests=counts)
        if self.trace and (not failed or self.fault == "failed-clocks") and self.fault != "missing-clocks":
            details["test_timings_ns"] = self.clocks
        if self.fault == "worker-limit":
            details["workers"] = 2
        if self.live != (self.fault == "mode"):
            details["in_place"] = True
        if self.cached != (self.fault == "cache-mode"):
            details["node_compile_cache"] = True
        if self.threads and self.fault != "missing-event-pool":
            details["pool"] = "forks" if self.fault == "wrong-event-pool" else "threads"
        if self.native_imports != (self.fault == "native-event"):
            details["native_imports"] = True
        if self.trace:
            result["stderr"] += self.trace_lines()
        end = dict(start, status=status, exit_code=result["returncode"], checks=dict(test=status), details=details)
        if self.selected:
            details["selection"] = "all" if self.fault == "all" else "files"
            end["checks"] = dict(fast=status, full="pending")
            if self.fault == "full":
                end["checks"]["full"] = "passed"
            if self.fault == "suite":
                end["checks"]["test"] = status
            if self.fault == "fallback":
                details["fallback"] = True
        if self.fault == "artifact":
            end["artifact"] = "builds/1"
        return dict(result, stdout=json.dumps(start) + "\n" + json.dumps(end), samples=[dict(cpu_pct=91, rss_bytes=1000)])

    @staticmethod
    def trace_lines():
        scheduler = dict(total_ns=1_500_000, prepare_ns=250_000, admission_ns=0, wait_ns=0,
                         execute_ns=1_000_000, publish_ns=0, cleanup_ns=250_000, other_ns=0, children=1)
        window = dict(before_ns=250_000, vitest_ns=1_000_000, after_ns=250_000)
        return ("nativebuild.scheduler.v1 " + json.dumps(scheduler)
                + "\nnativebuild-test-window " + json.dumps(window) + "\n")

    def test_rejects_malformed_or_ambiguous_test_windows(self):
        scheduler, line = self.trace_lines().splitlines(keepends=True)
        for stderr in (scheduler, scheduler + line * 2, scheduler + line.replace("after_ns", "extra"),
                       scheduler + line.replace("1000000", "true"), scheduler + line.replace("250000", "-1"),
                       scheduler + line.replace("250000", "250001"), scheduler.replace('"children": 1', '"children": 2') + line):
            with self.subTest(stderr=stderr), self.assertRaises(ValueError):
                tests.test_window(dict(stderr=stderr, wall_ms=2))
        with self.assertRaises(ValueError):
            tests.test_window(dict(stderr=self.trace_lines(), wall_ms=1))

    def test_matches_fresh_reports_and_recovers(self):
        report = tests.run(self.binary, self.app, compare=True)
        self.assertEqual(self.runs, 3)
        self.assertEqual(report["task"], "test")
        self.assertIs(report["in_place"], False)
        self.assertNotIn("repeat_failure", report)
        self.assertNotIn("repeat_count", report)
        self.assertEqual(list(report["rows"]), ["failed", "skipped", "fixed"])
        for phase, rows in report["rows"].items():
            self.assertEqual(set(rows), {"node", "nativebuild", "npm"})
            native = rows["nativebuild"]
            self.assertEqual(native["exit_code"], int(phase == "failed"))
            self.assertEqual(native["total_ms"], 4)
            self.assertEqual(native["unsampled_commands"], 1)
            self.assertEqual(native["usage"]["cpu_pct"]["median"], 91)
            self.assertEqual(rows["node"]["tests"], native["tests"])
            self.assertEqual(rows["npm"]["tests"], native["tests"])
        for private in (str(self.root), "run_id", "approval", "source_hash", "cart total"):
            self.assertNotIn(private, json.dumps(report))

    def test_failure_markers_never_join_streams_or_require_an_order(self):
        observe = tests.FailureTimings()
        observe("stdout", b"returns zero for an ", 0)
        observe("stderr", b"empty cart\nexpected +0 to be 1", 1)
        self.assertEqual(observe.report(0), dict(title=None, assertion=None, summary=None))
        observe("stdout", b"empty cart\nTest ", 2)
        observe("stderr", b"Files", 3)
        self.assertEqual(observe.report(0), dict(title=2, assertion=2, summary=None))
        observe("stdout", b"Files\nreturns zero for an empty cart", 4)
        self.assertEqual(observe.report(1), dict(title=3, assertion=3, summary=5))

    def test_failure_feedback_includes_only_separate_inspection_time(self):
        def command(args, project, env, **kwargs):
            result = self.command(args, project, env, **kwargs)
            observe = kwargs.get("observe")
            if args[1] == "inspect" or Path(env["TMPDIR"]).name != "failed":
                self.assertIsNone(observe)
            else:
                observe("stdout", b"private output\nreturns zero for an empty cart", 0)
                observe("stderr", b"expected +0 ", 0.25)
                self.assertEqual(observe.report(0), dict(title=0, assertion=None, summary=None))
                observe("stderr", b"to be 1", 0.75)
                observe("stdout", b"Test Files", 1.5)
            return result

        self.live = True
        for inline in (False, True):
            with self.subTest(inline=inline), patch("quick_tests.measure", command):
                report = tests.run(self.binary, self.app, compare=True, in_place=True, inline=inline)
                self.assertNotIn("private output", json.dumps(report))
                for phase, rows in report["rows"].items():
                    for name, row in rows.items():
                        if phase == "failed":
                            offset = 2 if name == "nativebuild" and not inline else 0
                            self.assertEqual(row["failure_timings_ms"],
                                             dict(title=offset, assertion=offset + 0.75, summary=offset + 1.5))
                            self.assertEqual(row["total_ms"], offset + 2)
                        else:
                            self.assertNotIn("failure_timings_ms", row)

    def cached_results(self, project, duration=0, *, failed=True):
        version = json.loads((project / "package.json").read_bytes())["devDependencies"]["vitest"]
        rows = [[f":test/{path.name}", dict(failed=failed and path.name == tests.PROBE.name, duration=duration)]
                for path in (project / "test").glob("*.test.mjs")
                if not self.selected or path.relative_to(project) in self.selected]
        return json.dumps(dict(version=version, results=rows)).encode()

    def test_repeat_scenarios_keep_distinct_edits_and_recover_at_the_limit(self):
        original = (self.app / tests.PROBE).read_bytes()
        cases = list(tests.scenarios(original, repeat_failure=24))
        repeats = ["repeat", *(f"repeat-{i}" for i in range(2, 25))]
        self.assertEqual([phase for phase, _, _ in cases], ["failed", *repeats, "skipped", "fixed"])
        self.assertEqual(len({contents for _, contents, _ in cases}), len(cases))
        for _, contents, expected in cases[:-2]:
            self.assertIn(b"expect(subtotal([])).toBe(1)", contents)
            self.assertEqual(expected, cases[0][2])
        self.assertEqual(cases[-1][1], original)
        self.assertEqual(list(tests.scenarios(original, repeat_failure=True)),
                         list(tests.scenarios(original, repeat_failure=1)))
        self.assertEqual(list(tests.scenarios(original, repeat_failure=False)), list(tests.scenarios(original)))

    def test_invalid_repeat_counts_are_rejected_before_launch(self):
        original = (self.app / tests.PROBE).read_bytes()
        for count in (0, -1, 25, None, "2", 1.0, []):
            with self.subTest(count=count), patch("quick_tests.measure") as measure:
                with self.assertRaises(ValueError):
                    list(tests.scenarios(original, repeat_failure=count))
                with self.assertRaises(ValueError):
                    tests.run(self.binary, self.app, in_place=True, repeat_failure=count)
                with self.assertRaises(ValueError):
                    tests.run(self.binary, self.app, in_place=True, repeat_success=count)
                measure.assert_not_called()
        with self.assertRaisesRegex(ValueError, "Choose either"):
            tests.run(self.binary, self.app, in_place=True, repeat_success=1, repeat_failure=True)

    def test_repeat_summary_pairs_edits_and_pools_samples(self):
        def row(total, marker):
            return dict(total_ms=total, failure_timings_ms=dict(assertion=marker),
                        missed_samples=1, unsampled_commands=int(marker is None))

        edits = [dict(nativebuild=row(10, 4), node=row(13, 5)),
                 dict(nativebuild=row(20, None), node=row(11, 6)),
                 dict(nativebuild=row(30, 8), node=row(32, 7))]
        samples = [dict(cpu_pct=i, rss_bytes=i * 1024) for i in (10, 8, 24, 14)]
        summary = tests.repeat_summary(edits, dict(nativebuild=samples, node=[]))
        native, node = summary["nativebuild"], summary["node"]
        self.assertIsNone(native["assertion_ms"])
        self.assertEqual(native["usage"]["cpu_pct"], dict(low=8, median=12, peak=24))
        self.assertEqual(native["usage"]["rss_bytes"]["median"], 12 * 1024)
        self.assertEqual((native["sample_count"], native["missed_samples"], native["unsampled_commands"]), (4, 3, 1))
        self.assertIsNone(node["usage"]["cpu_pct"]["low"])
        self.assertEqual(node["assertion_ms"]["median"], 6)
        delta = node["nativebuild_minus_reference_ms"]
        self.assertEqual((delta["median"], delta["faster"]), (-2, 2))
        self.assertNotIn("median_ci95", delta)
        self.assertNotIn("nativebuild_minus_reference_ms", native)
        from quick_check import table
        display = table({}, summary)
        self.assertIn("3 repeated edits only", display)
        self.assertIn("paired median -2.00 ms", display)
        self.assertIn("faster on 2/3 edits", display)
        self.assertIn("unavailable", display)
        self.assertIn("—", display)
        repeated = tests.repeat_summary(edits * 8, dict(nativebuild=samples, node=[]))
        self.assertIn("95% interval", table({}, repeated))

    def test_repeat_runs_all_files_with_only_each_runners_prior_result(self):
        with self.assertRaisesRegex(ValueError, "requires in-place"):
            tests.run(self.binary, self.app, repeat_failure=True)
        self.live = True

        def command(args, project, env, **kwargs):
            temp = Path(env["TMPDIR"])
            phase = temp.name
            runner = "nativebuild" if args[0] == self.binary else "npm" if args[1] == self.npm else "node"
            self.assertEqual(temp.parent.name, f"{runner}-home")
            cache = project / "node_modules/.vite"
            self.assertFalse((project / "node_modules/.vite-temp").exists())
            if phase in repeats:
                self.assertEqual((cache / tests.RESULTS).read_bytes(), retained[runner])
            else:
                self.assertFalse(cache.exists())
            result = self.command(args, project, env, **kwargs)
            if args[1] != "inspect":
                order.setdefault(phase, []).append(runner)
                contents = (project / tests.PROBE).read_bytes()
                self.assertEqual(edits.setdefault(phase, contents), contents)
                if phase in repeats:
                    result["wall_ms"] = {"node": 1, "nativebuild": 2, "npm": 3}[runner]
                    if runner == "nativebuild":
                        kwargs["observe"]("stderr", b"returns zero for an empty cart expected +0 to be 1", 0.5)
                if phase == "failed" or phase in repeats:
                    # A unique duration distinguishes both the runner and the preceding edit.
                    retained[runner] = self.cached_results(project, next(durations))
                    (cache / tests.RESULTS).parent.mkdir(parents=True, exist_ok=True)
                    (cache / tests.RESULTS).write_bytes(retained[runner])
            return result

        runners = {"node", "nativebuild", "npm"}
        for count, self.cached in ((True, False), (True, True), (1, True), (6, True)):
            with self.subTest(count=count, cache=self.cached), patch("quick_tests.measure", command):
                retained, order, edits = {}, {}, {}
                durations = itertools.count(1)
                repeats = ["repeat", *(f"repeat-{i}" for i in range(2, count + 1))]
                self.threads = self.native_imports = count == 6
                report = tests.run(self.binary, self.app, compare=True, in_place=True, repeat_failure=count,
                                   expanded=self.cached, compile_cache=self.cached, inline=self.cached,
                                   threads=self.threads, module_graph=self.native_imports,
                                   native_imports=self.native_imports)
                self.assertIs(report["repeat_failure"], True)
                if count > 1:
                    self.assertEqual(report["repeat_count"], count)
                    for position in range(len(runners)):
                        column = [order[phase][position] for phase in repeats]
                        self.assertCountEqual(column, list(runners) * (count // len(runners)))
                    summary = report["repeat_summary"]
                    self.assertEqual(set(summary), runners)
                    self.assertEqual(summary["nativebuild"]["sample_count"], count)
                    self.assertEqual(summary["nativebuild"]["assertion_ms"]["median"], 0.5)
                    for name, difference in (("node", 1), ("npm", -1)):
                        self.assertEqual(summary[name]["total_ms"]["count"], count)
                        self.assertIsNone(summary[name]["assertion_ms"])
                        self.assertEqual(summary[name]["unsampled_commands"], count)
                        delta = summary[name]["nativebuild_minus_reference_ms"]
                        self.assertEqual(delta["median"], difference)
                        self.assertEqual(delta["faster"], count if difference < 0 else 0)
                else:
                    self.assertNotIn("repeat_count", report)
                    self.assertNotIn("repeat_summary", report)
                rows = report["rows"]
                self.assertEqual(list(rows), ["failed", *repeats, "skipped", "fixed"])
                self.assertEqual(list(order), list(rows))
                self.assertEqual(len(set(edits.values())), len(rows))
                for phase, phase_rows in rows.items():
                    self.assertCountEqual(order[phase], runners)
                    self.assertEqual(set(phase_rows), runners)
                    for name, row in phase_rows.items():
                        if phase in repeats:
                            self.assertIs(row["prior_vitest_results"], True)
                            self.assertIn("failure_timings_ms", row)
                            self.assertEqual(row["exit_code"], 1)
                            self.assertEqual(row["tests"], rows["failed"][name]["tests"])
                        else:
                            self.assertNotIn("prior_vitest_results", row)

    def test_successful_edits_use_only_the_preceding_pass_after_recovery(self):
        self.live = self.repeat_success = self.threads = self.cached = True

        def command(args, project, env, **kwargs):
            temp = Path(env["TMPDIR"])
            phase, runner = temp.name, temp.parent.name
            cache = project / "node_modules/.vite" / tests.RESULTS
            if phase.startswith("repeat"):
                self.assertEqual(cache.read_bytes(), previous[runner])
                self.assertIsNone(kwargs["observe"])
            else:
                self.assertFalse(cache.exists())
            result = self.command(args, project, env, **kwargs)
            if args[1] != "inspect" and (phase == "fixed" or phase.startswith("repeat")):
                cache.parent.mkdir(parents=True, exist_ok=True)
                previous[runner] = self.cached_results(project, next(durations), failed=False)
                cache.write_bytes(previous[runner])
            return result

        for selected, count in ((1, True), (2, 6), (None, 6)):
            self.selected = tests.BASE_TESTS[:selected] if selected else ()
            previous = {}
            durations = itertools.count(1)
            with self.subTest(selected=selected), patch("quick_tests.measure", command):
                report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True,
                                   threads=True, inline=selected != 1, expanded=True, selected_files=selected,
                                   repeat_success=count)
                self.assertIs(report["repeat_success"], True)
                self.assertNotIn("repeat_failure", report)
                rows = report["rows"]
                edits = ["repeat", *(f"repeat-{i}" for i in range(2, count + 1))]
                self.assertEqual(list(rows), ["failed", "skipped", "fixed", *edits])
                for phase, runners in rows.items():
                    for name, row in runners.items():
                        self.assertEqual(row.get("prior_vitest_results", False), phase in edits)
                        self.assertEqual("failure_timings_ms" in row, phase == "failed")
                        if phase in edits:
                            self.assertEqual(row["exit_code"], 0)
                            self.assertEqual(row["tests"], rows["fixed"][name]["tests"])
                            self.assertEqual(row["tests"]["passed"], 3 * selected if selected else 246)
                if count == 1:
                    self.assertNotIn("repeat_summary", report)
                else:
                    self.assertEqual(len({tuple(rows[phase]) for phase in edits}), 6)
                    self.assertEqual(report["repeat_count"], count)
                    summary = report["repeat_summary"]
                    self.assertEqual(summary["nativebuild"]["sample_count"], count)
                    for values in summary.values():
                        self.assertEqual(values["total_ms"]["count"], count)
                        self.assertNotIn("assertion_ms", values)
                    from quick_check import table
                    self.assertNotIn("Assertion", table({}, summary))

    def test_prior_results_reject_other_caches_invalid_outcomes_and_links(self):
        cache = self.root / ".vite"
        result = cache / tests.RESULTS
        result.parent.mkdir(parents=True)
        data = self.cached_results(self.app)
        for invalid in (b"{}", data.replace(b"true", b"false"), data.replace(b"shipping", b"other")):
            result.write_bytes(invalid)
            with self.assertRaisesRegex(ValueError, "Vitest results"):
                tests.prior_results(cache, {})
        result.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "Vitest results"):
            tests.prior_results(cache, {}, failed=False)
        with self.assertRaisesRegex(ValueError, "Vitest results"):
            tests.prior_results(cache, {}, single_file=True)
        extra = cache / "unexpected"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "Vitest results"):
            tests.prior_results(cache, {})
        extra.unlink()
        outside = self.root / "outside"
        result.rename(outside)
        for link in (os.link, os.symlink):
            link(outside, result)
            with self.assertRaisesRegex(ValueError, "Vitest results"):
                tests.prior_results(cache, {})
            result.unlink()
        outside.rename(result)
        result.parent.rename(outside)
        result.parent.symlink_to(outside)
        with self.assertRaises(OSError):
            tests.prior_results(cache, {})
        self.assertEqual((outside / result.name).read_bytes(), data)

    def test_one_file_checks_three_identities_without_widening_on_repeated_edits(self):
        self.selected = (tests.PROBE,)

        def command(args, project, env, **kwargs):
            if assets:
                files = list((project / "public").glob("group-*/part-*.txt"))
                self.assertEqual(len(files), 576)
                self.assertEqual(len({path.parent for path in files}), 24)
                self.assertEqual((project / "public/group-23/part-575.txt").read_bytes(),
                                 tests.layout_inputs("nested")[Path("src/group-23/part-575.ts")])
            result = self.command(args, project, env, **kwargs)
            if self.live and args[1] != "inspect" and result["returncode"]:
                cache = project / "node_modules/.vite" / tests.RESULTS
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(self.cached_results(project))
            return result

        for self.live, inline, assets in ((False, False, False), (True, False, False),
                                          (True, True, False), (True, True, True)):
            self.cached = self.threads = self.live
            with self.subTest(live=self.live, inline=inline, assets=assets), patch("quick_tests.measure", command):
                report = tests.run(self.binary, self.app, compare=True, in_place=self.live, compile_cache=self.live,
                                   threads=self.live, inline=inline, single_file=True, repeat_failure=self.live,
                                   public_assets=assets)
                self.assertIs(report.get("public_assets", False), assets)
                self.assertEqual(report.get("public_asset_files", 0), 576 if assets else 0)
                self.assertIs(report["single_file"], True)
                self.assertNotIn("aged_cache", report)
                self.assertEqual(report["task"], tests.FILES_THREADS_TASK if self.live else tests.FILES_TASK)
                for phase, rows in report["rows"].items():
                    counts = rows["nativebuild"]["tests"]
                    self.assertEqual((counts["files"], counts["total"]), (1, 3))
                    self.assertEqual(rows["node"]["tests"], counts)
                    self.assertEqual(rows["npm"]["tests"], counts)
                    self.assertEqual(counts["passed"], {"skipped": 1, "fixed": 3}.get(phase, 2))
                    self.assertEqual(rows["nativebuild"].get("prior_vitest_results", False), phase == "repeat")

    def test_generated_types_are_private_and_reused_on_every_edit(self):
        self.live = self.cached = self.threads = self.generated_types = self.repeat_success = True
        identities = {}

        def command(args, project, env, **kwargs):
            temp = Path(env["TMPDIR"])
            app = project / ".next/types/app"
            first = app / "group-000/page-0000.d.ts"
            last = app / "group-063/page-2047.d.ts"
            self.assertEqual(first.read_bytes(), b"export type Page0 = { readonly slug: string };\n")
            self.assertEqual(last.read_bytes(), b"export type Page2047 = { readonly slug: string };\n")
            inode = last.stat().st_ino
            self.assertEqual(identities.setdefault(temp.parent.name, inode), inode)
            result = self.command(args, project, env, **kwargs)
            if temp.name == "fixed":
                cache = project / "node_modules/.vite" / tests.RESULTS
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(self.cached_results(project, failed=False))
            return result

        with patch("quick_tests.measure", command):
            report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True,
                               inline=True, threads=True, expanded=True, generated_types=True, repeat_success=True)
        self.assertIs(report["generated_types"], True)
        self.assertEqual(report["generated_type_files"], 2048)
        self.assertEqual(len(set(identities.values())), 3)
        for rows in report["rows"].values():
            self.assertEqual(set(rows), {"node", "nativebuild", "npm"})
            self.assertTrue(all(row["tests"]["total"] == 246 for row in rows.values()))
        fixture.validate_sources(self.app)

    def test_generated_types_reject_links_extra_entries_and_same_size_edits(self):
        outside = self.root / "outside"
        outside.mkdir()
        output = self.app / ".next"
        output.symlink_to(outside)
        with self.assertRaises(FileExistsError):
            tests.generated_type_tree(self.app)
        self.assertEqual(list(outside.iterdir()), [])
        output.unlink()
        with patch.object(tests, "TYPE_GROUPS", 1):
            tree = tests.generated_type_tree(self.app)
            group = output / "types/app/group-000"
            page = group / "page-0000.d.ts"
            data = page.read_bytes()
            page.write_bytes(data.replace(b"slug", b"name"))
            with self.assertRaises(ValueError):
                tests.generated_type_tree(self.app, verify=tree)
            page.write_bytes(data)
            extra = group / "extra.d.ts"
            extra.touch()
            with self.assertRaises(ValueError):
                tests.generated_type_tree(self.app, verify=tree)
            extra.unlink()
            os.link(page, outside / "linked")
            with self.assertRaises(ValueError):
                tests.generated_type_tree(self.app, verify=tree)
            (outside / "linked").unlink()
            group.rename(outside / "group")
            group.symlink_to(outside / "group")
            with self.assertRaises(OSError):
                tests.generated_type_tree(self.app, verify=tree)

    def test_aged_cache_starts_after_cold_failure_on_each_copy(self):
        self.assertEqual(tests.AGED_CACHE_FILES, 4096)
        self.live = self.cached = self.threads = True
        self.selected = (tests.PROBE,)
        identities = set()

        def command(args, project, env, **kwargs):
            folder = project / tests.NODE_CACHE / "v0-synthetic-unused"
            if Path(env["TMPDIR"]).name == "failed":
                self.assertFalse(folder.exists())
            else:
                identities.add(folder.stat().st_ino)
                self.assertEqual((folder / "0000000f").read_bytes(), b"simulated older bytecode entry\n")
            result = self.command(args, project, env, **kwargs)
            if result["returncode"]:
                cache = project / "node_modules/.vite" / tests.RESULTS
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(self.cached_results(project))
            return result

        with patch("quick_tests.measure", command), patch.object(tests, "AGED_CACHE_FILES", 16):
            report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True,
                               inline=True, threads=True, single_file=True, repeat_failure=2, aged_cache=True)
        self.assertIs(report["aged_cache"], True)
        self.assertEqual(report["aged_cache_files"], 16)
        self.assertEqual(len(identities), 3)
        self.assertFalse((self.app / ".next").exists())
        for phase, rows in report["rows"].items():
            for row in rows.values():
                self.assertEqual(row["node_compile_cache_files"], 1 if phase == "failed" else 17)

    def test_aged_cache_refuses_links_and_same_size_edits(self):
        with self.assertRaisesRegex(ValueError, "repeated single-file"):
            tests.run(self.binary, self.app, aged_cache=True)
        cache = self.app / tests.NODE_CACHE
        cache.parent.mkdir(parents=True)
        outside = self.root / "outside"
        outside.mkdir()
        cache.symlink_to(outside)
        with self.assertRaises(OSError):
            tests.synthetic_cache(self.app, create=True)
        self.assertEqual(list(outside.iterdir()), [])
        cache.unlink()
        cache.mkdir()
        with patch.object(tests, "AGED_CACHE_FILES", 2):
            tests.synthetic_cache(self.app, create=True)
            with self.assertRaises(FileExistsError):
                tests.synthetic_cache(self.app, create=True)
            entry = cache / "v0-synthetic-unused/00000001"
            entry.write_bytes(entry.read_bytes().replace(b"older", b"newer"))
            with self.assertRaisesRegex(ValueError, "synthetic Node cache"):
                tests.synthetic_cache(self.app)
            entry.unlink()
            entry.symlink_to(self.app / "package.json")
            with self.assertRaises(OSError):
                tests.synthetic_cache(self.app)

    def test_public_assets_verify_contents_and_directory_identity_before_cleanup(self):
        with self.assertRaisesRegex(ValueError, "single-file"):
            tests.run(self.binary, self.app, public_assets=True)
        path = Path("public/group-00/part-000.txt")
        files = {path: b"original"}
        dirs = tests.generated_files(self.app, files)
        generated = self.app / path
        generated.write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "Changed generated input"):
            tests.generated_files(self.app, files, verify=dirs)
        generated.write_bytes(files[path])
        saved = self.root / "saved"
        generated.parent.rename(saved)
        shutil.copytree(saved, generated.parent)
        with self.assertRaisesRegex(ValueError, "Replaced fixture directory"):
            tests.generated_files(self.app, files, verify=dirs)
        self.assertEqual(generated.read_bytes(), files[path])
        shutil.rmtree(generated.parent)
        saved.rename(generated.parent)
        tests.generated_files(self.app, files, verify=dirs)
        self.assertFalse(generated.parent.exists())
        fixture.validate_sources(self.app)

    def test_one_file_rejects_full_coverage_fallback_and_other_files(self):
        self.selected = (tests.PROBE,)
        for self.fault in ("all", "suite", "full", "fallback", "extra-file"):
            with self.subTest(fault=self.fault), self.assertRaises((ValueError, RuntimeError)):
                tests.run(self.binary, self.app, single_file=True)
        for flags in (dict(in_place=True), dict(in_place=True, compile_cache=True),
                      dict(expanded=True), dict(module_graph=True)):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "Single-file"):
                tests.run(self.binary, self.app, single_file=True, **flags)

    def test_selected_files_keep_the_expanded_inputs_and_match_each_runner(self):
        self.live = self.cached = self.threads = self.trace = True

        def command(args, project, env, **kwargs):
            self.assertEqual(len(list((project / "test").glob("*.test.mjs"))), 12)
            result = self.command(args, project, env, **kwargs)
            if args[1] != "inspect" and result["returncode"]:
                cache = project / "node_modules/.vite" / tests.RESULTS
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_bytes(self.cached_results(project))
            return result

        for count, inline in ((1, False), (2, True)):
            self.selected = (Path("test/cart.test.mjs"), Path("test/shipping.test.mjs"))[:count]
            with self.subTest(count=count), patch("quick_tests.measure", command), patch("builtins.print"), \
                    patch.dict(os.environ, NATIVEBUILD_MEASURE_SCHEDULER="1"):
                report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True,
                                   threads=True, inline=inline, expanded=True, selected_files=count, repeat_failure=2)
                self.assertEqual(report["task"], tests.FILES_THREADS_TASK)
                self.assertIs(report["expanded"], True)
                self.assertNotIn("single_file", report)
                self.assertEqual(report["selected_files"], count)
                self.assertEqual(report["selected_paths"], list(map(str, self.selected)))
                self.assertEqual(report["repeat_count"], 2)
                for phase, rows in report["rows"].items():
                    self.assertIn("test_window_ms", rows["nativebuild"])
                    counts = rows["nativebuild"]["tests"]
                    self.assertEqual((counts["files"], counts["total"]), (count, count * 3))
                    self.assertEqual(counts["passed"], count * 3 - {"skipped": 2, "fixed": 0}.get(phase, 1))
                    for row in rows.values():
                        self.assertEqual(row["tests"], counts)
                        self.assertEqual(row.get("prior_vitest_results", False), phase.startswith("repeat"))
            fixture.validate_sources(self.app)

    def test_selected_files_reject_extra_matches_and_unsupported_counts(self):
        self.live = self.cached = self.threads = True
        self.selected = (Path("test/cart.test.mjs"), Path("test/shipping.test.mjs"))
        options = dict(in_place=True, compile_cache=True, threads=True, expanded=True)
        for count in (0, 3, True, 1.0):
            with self.subTest(count=count), self.assertRaises(ValueError):
                tests.run(self.binary, self.app, selected_files=count, **options)
        self.fault = "extra-file"
        with self.assertRaisesRegex(RuntimeError, "identity_sha256"):
            tests.run(self.binary, self.app, selected_files=2, **options)

    def test_expanded_suite_uses_disposable_inputs_and_checks_all_three_reports(self):
        for self.live in (False, True):
            self.cached = self.threads = self.live
            report = tests.run(self.binary, self.app, compare=True, in_place=self.live, compile_cache=self.cached,
                               inline=self.live, threads=self.threads, expanded=True)
            self.assertIs(report["expanded"], True)
            for phase, passed in (("failed", 245), ("skipped", 244), ("fixed", 246)):
                rows = report["rows"][phase]
                counts = rows["nativebuild"]["tests"]
                self.assertEqual((counts["files"], counts["total"], counts["passed"]), (12, 246, passed))
                self.assertEqual(rows["node"]["tests"], counts)
                self.assertEqual(rows["npm"]["tests"], counts)
            fixture.validate_sources(self.app)

    def test_timing_opt_in_targets_only_native_checkout_and_reports_ms_on_success(self):
        with patch.dict(os.environ, NATIVEBUILD_MEASURE_SCHEDULER="1"), patch("builtins.print"):
            isolated = tests.run(self.binary, self.app)
            self.assertNotIn("scheduler_trace", isolated)
            self.live = self.trace = True
            for inline in (False, True):
                report = tests.run(self.binary, self.app, compare=True, in_place=True, inline=inline)
                self.assertIs(report["scheduler_trace"], True)
                for phase, rows in report["rows"].items():
                    for name, row in rows.items():
                        if name == "nativebuild":
                            self.assertEqual(row["test_window_ms"], dict(before=0.25, vitest=1, after=0.25,
                                                                         outside_trace=0.5))
                            self.assertEqual(sum(row["test_window_ms"].values()) + row["inspect_ms"], row["total_ms"])
                        else:
                            self.assertNotIn("test_window_ms", row)
                        if name == "nativebuild" and phase != "failed":
                            self.assertEqual(row["test_timings_ms"], {k: v / 1e6 for k, v in self.clocks.items()})
                        else:
                            self.assertNotIn("test_timings_ms", row)
        self.trace = False
        untraced = tests.run(self.binary, self.app, in_place=True)
        self.assertNotIn("scheduler_trace", untraced)
        self.assertNotIn("test_window_ms", untraced["rows"]["failed"]["nativebuild"])
        self.assertNotIn("test_timings_ms", untraced["rows"]["fixed"]["nativebuild"])

    @patch.dict(os.environ, NATIVEBUILD_MEASURE_SCHEDULER="1")
    def test_rejects_missing_malformed_or_failed_run_timings(self):
        self.live = self.trace = True
        for self.fault in ("missing-clocks", "failed-clocks"):
            with self.subTest(fault=self.fault), self.assertRaisesRegex(ValueError, "test timings"):
                tests.run(self.binary, self.app, in_place=True)
        self.fault = None
        for self.clocks in (None, {}, dict(self.clocks, extra=0), dict(self.clocks, open=True),
                            dict(self.clocks, inputs=-1), dict(self.clocks, recheck=1.5), dict(self.clocks, vitest=999_999)):
            with self.subTest(clocks=self.clocks), self.assertRaisesRegex(ValueError, "test timings"):
                tests.run(self.binary, self.app, in_place=True)

    def test_module_graph_reaches_shared_and_batch_sources(self):
        generated = tests.expanded_files(module_graph=True)
        sources = {path for path in generated if path.parent == Path("src")}
        self.assertEqual(len(sources), 42)
        roots = [path for path in generated if path.parent == Path("test")]
        self.assertEqual(len(roots), 10)
        imports = []
        for root in roots:
            seen, pending = set(), [root]
            while pending:
                path = pending.pop()
                for name in re.findall(r'from "(\.[^"]+)"', generated[path].decode()):
                    target = Path(os.path.normpath(path.parent / name))
                    if target not in seen:
                        seen.add(target)
                        if target != Path("src/cart.mjs"):
                            pending.append(target)
            self.assertEqual(len(seen), 7)
            imports.append(seen)
        self.assertEqual(set.intersection(*imports), {Path("src/cart.mjs"), Path("src/item.mjs"),
                                                       Path("src/totals.mjs")})
        self.assertEqual(set.union(*imports), sources | {Path("src/cart.mjs")})

    def test_module_graph_preserves_expanded_outcomes_and_checks_sources(self):
        report = tests.run(self.binary, self.app, compare=True, module_graph=True)
        self.assertIs(report["expanded"], True)
        self.assertIs(report["module_graph"], True)
        self.assertNotIn("native_imports", report)
        for phase, passed in (("failed", 245), ("skipped", 244), ("fixed", 246)):
            for row in report["rows"][phase].values():
                self.assertEqual(row["tests"]["passed"], passed)
        fixture.validate_sources(self.app)
        self.fault = "module-edit"
        with self.assertRaisesRegex(ValueError, "totals.mjs"):
            tests.run(self.binary, self.app, module_graph=True)

    def test_price_graph_distributes_each_price_and_checks_leaf_contents(self):
        generated = tests.expanded_files(module_graph=True, price_modules=True)
        self.assertEqual(len(generated), 282 + 10)
        for quantity in range(1, 11):
            imports = generated[Path(f"src/prices-{quantity:02}.mjs")]
            for index in range(24):
                leaf = f"price-{quantity:02}-{index:02}.mjs"
                self.assertIn(f'import price{index} from "./{leaf}";'.encode(), imports)
                self.assertEqual(generated[Path("src") / leaf],
                                 f"export default {(index + 1) * 100 + quantity};\n".encode())
        self.fault = "leaf-edit"
        with self.assertRaisesRegex(ValueError, "Changed generated module: price-01-00"):
            tests.run(self.binary, self.app, module_graph="prices")

    def test_mixed_inputs_pin_sizes_paths_and_contents(self):
        files = tests.mixed_inputs()
        self.assertEqual(len(files), 34)
        self.assertEqual(sum(map(len, files.values())), 5760 * 1024)
        sizes = [64, 8, 8, 256, 8, 8, 512, 8, 64, 64, 8, 8, 8, 8, 8, 256, 64,
                 64, 256, 64, 256, 8, 64, 512, 256, 8, 64, 8, 8, 256, 8, 512, 8, 2048]
        for index, kib in enumerate(sizes):
            extension = "ts" if kib == 8 else "json"
            data = files[Path(f"src/resource-{index:02}.{extension}")]
            self.assertEqual(len(data), kib * 1024)
            header, payload, footer = data.rsplit(b'"', 2)
            self.assertEqual((header, footer), (b"export const data = ", b";\n") if kib == 8
                             else (b'{"value":', b"}\n"))
            letter = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ"[index % 26]
            self.assertEqual(payload.count(letter), len(payload))

    def test_mixed_graph_keeps_imports_and_rejects_same_size_resource_edits(self):
        graph = tests.expanded_files(module_graph=True)

        def check_files(args, project, env, **kwargs):
            for path, data in graph.items():
                self.assertEqual((project / path).read_bytes(), data)
            self.assertEqual(len(list((project / "src").glob("resource-*"))), 34)
            return self.command(args, project, env, **kwargs)

        with patch.object(tests, "measure", check_files):
            report = tests.run(self.binary, self.app, compare=True, module_graph="mixed")
        self.assertIs(report["mixed_inputs"], True)
        self.assertNotIn("price_modules", report)
        fixture.validate_sources(self.app)
        self.fault = "resource-edit"
        with self.assertRaisesRegex(ValueError, "Changed generated input: resource-33.json"):
            tests.run(self.binary, self.app, module_graph="mixed")
        fixture.validate_sources(self.app)

    def test_source_layouts_vary_only_the_paths(self):
        flat, nested = tests.layout_inputs("flat"), tests.layout_inputs("nested")
        self.assertEqual(len(flat), 576)
        self.assertEqual(len(nested), 576)
        for index in range(576):
            name = f"part-{index:03}.ts"
            data = flat[Path("src") / name]
            self.assertEqual(len(data), 1024)
            self.assertEqual(data, (f"export const item = {index}; //".ljust(1023, "x") + "\n").encode())
            self.assertEqual(data, nested[Path(f"src/group-{index // 24:02}") / name])

    def test_layout_inputs_reject_same_size_changes(self):
        def corrupt(args, project, env, **kwargs):
            result = self.command(args, project, env, **kwargs)
            if args[1] != "inspect":
                directory = project / ("src" if layout == "flat" else "src/group-23")
                with (directory / "part-575.ts").open("r+b") as output:
                    output.write(b"X")
            return result

        for layout in ("flat", "nested"):
            with self.subTest(layout=layout), patch.object(tests, "measure", corrupt), \
                    self.assertRaisesRegex(ValueError, "Changed generated input: part-575.ts"):
                tests.run(self.binary, self.app, module_graph=layout)
            fixture.validate_sources(self.app)

    def test_replaced_generated_files_are_rejected_before_removal(self):
        path = Path("src/group-00/part-000.ts")
        files = {path: b"original"}
        dirs = tests.generated_files(self.app, files)
        outside = self.root / "outside.ts"
        outside.write_bytes(files[path])
        generated = self.app / path
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__):
                generated.unlink()
                link(outside, generated)
                with self.assertRaisesRegex(ValueError, "Expected independent file"):
                    tests.generated_files(self.app, files, verify=dirs)
                self.assertTrue(generated.samefile(outside))
                self.assertEqual(outside.read_bytes(), files[path])

    def test_nested_groups_are_exclusive_and_never_follow_links(self):
        group = self.app / "src/group-00"
        file = Path("src/group-00/part-000.ts")
        files = {file: b"original"}
        group.mkdir()
        with self.assertRaises(FileExistsError):
            tests.generated_files(self.app, files)
        group.rmdir()
        dirs = tests.generated_files(self.app, files)
        moved = self.root / "outside"
        group.rename(moved)
        group.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(FileExistsError):
            tests.generated_files(self.app, files)
        with self.assertRaises(OSError):
            tests.generated_files(self.app, files, verify=dirs)
        self.assertEqual((moved / file.name).read_bytes(), b"original")
        group.unlink()
        group.mkdir()
        (self.app / file).write_bytes(b"original")
        with self.assertRaisesRegex(ValueError, "Replaced fixture directory"):
            tests.generated_files(self.app, files, verify=dirs)
        self.assertEqual((self.app / file).read_bytes(), b"original")

    def test_native_imports_use_a_distinct_task_and_match_both_references(self):
        self.live = self.cached = self.threads = self.native_imports = True
        self.workers = 4
        for inline, graph in ((False, True), (True, "prices"), (True, "mixed"), (True, "flat"), (True, "nested")):
            report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True, threads=True,
                               inline=inline, module_graph=graph, native_imports=True, workers=4)
            self.assertEqual(report["task"], "test-in-place-compile-cache-threads-native-imports")
            self.assertIs(report["native_imports"], True)
            self.assertIs(report["module_graph"], True)
            self.assertIs(report.get("price_modules", False), graph == "prices")
            if graph == "mixed":
                self.assertIs(report["mixed_inputs"], True)
            else:
                self.assertNotIn("mixed_inputs", report)
            if graph in ("flat", "nested"):
                self.assertEqual(report["source_layout"], graph)
            else:
                self.assertNotIn("source_layout", report)
            for rows in report["rows"].values():
                self.assertEqual(set(rows), {"node", "nativebuild", "npm"})
                self.assertEqual(rows["node"]["tests"], rows["nativebuild"]["tests"])
                self.assertEqual(rows["npm"]["tests"], rows["nativebuild"]["tests"])
        fixture.validate_sources(self.app)

    def test_native_imports_reject_wrong_approvals_and_event_modes(self):
        self.live = self.cached = self.threads = True
        options = dict(in_place=True, compile_cache=True, threads=True, inline=True)
        with self.assertRaisesRegex(ValueError, "Native imports require"):
            tests.run(self.binary, self.app, native_imports=True, **options)
        for self.native_imports in (False, True):
            for self.fault, text in (("native-plan", "approval"), ("native-event", "fresh test-in-place")):
                with self.subTest(fault=self.fault, native=self.native_imports), self.assertRaisesRegex(ValueError, text):
                    tests.run(self.binary, self.app, native_imports=self.native_imports, module_graph=True, **options)
        self.fault = "old-reporter"
        with self.assertRaisesRegex(ValueError, "matching Vitest failure reporter"):
            tests.run(self.binary, self.app, native_imports=True, module_graph=True, **options)
        self.fault = "same-token"
        with self.assertRaisesRegex(ValueError, "distinct native import approval"):
            tests.run(self.binary, self.app, native_imports=True, module_graph=True, **options)

    def test_every_runner_uses_the_same_worker_limit(self):
        for self.workers, self.live in ((1, False), (3, False), (4, True)):
            self.cached = self.threads = self.live
            report = tests.run(self.binary, self.app, compare=True, in_place=self.live, compile_cache=self.cached,
                               inline=self.live, threads=self.threads, expanded=True, workers=self.workers)
            self.assertEqual(report["workers"], self.workers)
        self.fault = "worker-limit"
        with self.assertRaisesRegex(ValueError, "worker limit 4"):
            tests.run(self.binary, self.app, in_place=True, compile_cache=True, threads=True, workers=4)
        for invalid in (0, 5, True):
            with self.assertRaisesRegex(ValueError, "1 to 4"):
                tests.run(self.binary, self.app, workers=invalid)

    def test_expanded_suite_rejects_renamed_tests_and_modified_inputs(self):
        for fault, error, text in (("renamed", RuntimeError, "test paths"),
                                   ("generated-edit", ValueError, "Changed generated test")):
            self.fault = fault
            with self.subTest(fault=fault), self.assertRaisesRegex(error, text):
                tests.run(self.binary, self.app, expanded=True)

    def test_live_check_moves_caches_before_each_edit_and_compares_every_runner(self):
        self.live = True
        report = tests.run(self.binary, self.app, compare=True, in_place=True)
        self.assertEqual(self.runs, 3)
        self.assertEqual(report["task"], "test-in-place")
        self.assertIs(report["in_place"], True)
        self.assertNotIn("node_compile_cache", report)
        self.assertNotIn("matched_checkout_path", report)
        for rows in report["rows"].values():
            self.assertEqual(rows["node"]["tests"], rows["nativebuild"]["tests"])
            self.assertEqual(rows["npm"]["tests"], rows["nativebuild"]["tests"])

    def test_checkout_path_restores_the_original_directory_on_failure(self):
        active = self.root / "work"
        original = self.app.stat()
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            with tests.checkout_path(self.app, active) as cwd:
                self.assertTrue(os.path.samestat(original, cwd.stat()))
                self.assertFalse(self.app.exists())
                raise RuntimeError("interrupted")
        self.assertTrue(os.path.samestat(original, self.app.stat()))
        self.assertFalse(active.exists())

    def test_checkout_path_rejects_symlinks_and_replaced_directories(self):
        active = self.root / "work"
        link = self.root / "link"
        link.symlink_to(self.app)
        for source, target in ((link, active), (self.app, link)):
            with self.assertRaisesRegex(ValueError, "checkout location"):
                with tests.checkout_path(source, target):
                    self.fail("unexpected checkout")
        self.assertTrue(link.is_symlink())
        saved = self.root / "saved"
        with self.assertRaisesRegex(ValueError, "checkout location"):
            with tests.checkout_path(self.app, active):
                active.rename(saved)
                active.symlink_to(saved)
        self.assertFalse(os.path.lexists(self.app))
        self.assertTrue(active.is_symlink())
        self.assertTrue(saved.is_dir())

    def test_cache_survives_failure_and_recovery_per_runner(self):
        self.live = self.cached = True
        paths, checkouts = set(), {}

        def command(args, project, env, **kwargs):
            paths.add(project)
            runner = Path(env["TMPDIR"]).parent.name
            inode = project.stat().st_ino
            self.assertEqual(checkouts.setdefault(runner, inode), inode)
            return self.command(args, project, env, **kwargs)

        with patch("quick_tests.measure", command):
            report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True)
        self.assertIs(report["matched_checkout_path"], True)
        self.assertEqual(len(paths), 1)
        self.assertEqual(len(set(checkouts.values())), 3)
        self.assertNotIn(str(paths.pop().parent), json.dumps(report))
        self.assertEqual(report["task"], "test-in-place-compile-cache")
        self.assertNotIn("pool", report)
        self.assertIs(report["in_place"], True)
        self.assertIs(report["node_compile_cache"], True)
        self.assertFalse((self.app / ".next").exists())
        for phase, rows in report["rows"].items():
            self.assertEqual(set(rows), {"node", "nativebuild", "npm"})
            for row in rows.values():
                self.assertIs(row["node_compile_cache_present"], phase != "failed")
                self.assertEqual(row["node_compile_cache_files"], 1)
                self.assertEqual(row["tests"], rows["nativebuild"]["tests"])

    def test_inline_review_validates_the_same_plan_and_counts_one_command(self):
        with self.assertRaisesRegex(ValueError, "requires in-place"):
            tests.run(self.binary, self.app, inline=True)
        self.live = True
        for self.cached in (False, True):
            with self.subTest(cache=self.cached):
                report = tests.run(self.binary, self.app, compare=True, in_place=True,
                                   compile_cache=self.cached, inline=True)
                self.assertIs(report["inline"], True)
                for rows in report["rows"].values():
                    native = rows["nativebuild"]
                    self.assertEqual(native["inspect_ms"], 0)
                    self.assertEqual(native["total_ms"], 2)
                    self.assertEqual(rows["node"]["tests"], native["tests"])
                    self.assertEqual(rows["npm"]["tests"], native["tests"])
        self.fault = "cache-plan"
        with self.assertRaisesRegex(ValueError, "compile-cache approval"):
            tests.run(self.binary, self.app, in_place=True, compile_cache=True, inline=True)
        self.assertEqual(self.runs, 6)

    def test_threads_match_all_runners_in_both_review_modes(self):
        self.live = self.cached = self.threads = True
        for inline in (False, True):
            report = tests.run(self.binary, self.app, compare=True, in_place=True, compile_cache=True,
                               inline=inline, threads=True)
            self.assertEqual(report["task"], "test-in-place-compile-cache-threads")
            self.assertEqual(report["pool"], "threads")
            self.assertIs(report["node_compile_cache"], True)
            for phase, rows in report["rows"].items():
                for runner in ("nativebuild", "node", "npm"):
                    self.assertIs(rows[runner]["node_compile_cache_present"], phase != "failed")
                    self.assertEqual(rows[runner]["tests"], rows["nativebuild"]["tests"])
        self.assertEqual(self.runs, 6)

    def test_full_threads_require_a_matching_preview_and_reject_extra_lines(self):
        self.live = self.cached = self.threads = True
        options = dict(in_place=True, compile_cache=True, threads=True, inline=True, compare=True)
        self.fault = "old-reporter"
        with self.assertRaisesRegex(ValueError, "matching Vitest failure reporter"):
            tests.run(self.binary, self.app, **options)
        self.fault = None

        def command(args, project, env, **kwargs):
            result = self.command(args, project, env, **kwargs)
            if args[0] == self.node:
                result["stderr"] = mutate(result["stderr"])
            return result

        for mutate in (lambda s: "", lambda s: s * 2, lambda s: s.replace("+0", "2"),
                       lambda s: s.replace("empty cart", "wrong title"), lambda s: s or "NB_FAIL []\n"):
            with self.subTest(mutate=mutate), patch("quick_tests.measure", command), \
                    self.assertRaisesRegex(ValueError, "first-failure preview"):
                tests.run(self.binary, self.app, **options)

    def test_threads_reject_missing_cache_and_wrong_pool(self):
        with self.assertRaisesRegex(ValueError, "require a Node compile cache"):
            tests.run(self.binary, self.app, in_place=True, threads=True)
        self.live = self.cached = self.threads = True
        for stage, message in (("plan", "threads approval"), ("event", "fresh test-in-place-compile-cache-threads")):
            for fault in ("wrong", "missing"):
                self.fault = f"{fault}-{stage}-pool"
                with self.subTest(fault=self.fault), self.assertRaisesRegex(ValueError, message):
                    tests.run(self.binary, self.app, in_place=True, compile_cache=True, inline=True, threads=True)

    def test_requires_matching_cache_approval_evidence_and_safe_output(self):
        with self.assertRaisesRegex(ValueError, "requires in-place"):
            tests.run(self.binary, self.app, compile_cache=True)
        self.live = self.cached = True
        for fault, text in (("cache-plan", "compile-cache approval"), ("cache-mode", "fresh test-in-place-compile"),
                            ("plan", "compile-cache approval"), ("mode", "fresh test-in-place-compile"),
                            ("empty", "Empty Node"), ("sibling", "Unexpected layout"), ("source", "Changed quick app"),
                            ("cache-link", "Unexpected Node"), ("file-link", "Unexpected Node"),
                            ("hard-link", "Unexpected Node")):
            self.fault = fault
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, text):
                tests.run(self.binary, self.app, in_place=True, compile_cache=True)

    def test_rejects_mismatched_execution_mode_and_live_writes(self):
        self.live = True
        for fault, text in (("plan", "test-in-place approval"), ("mode", "fresh test-in-place"),
                            ("cache-plan", "test-in-place approval"), ("cache-mode", "fresh test-in-place"),
                            ("artifact", "fresh Vitest"), ("build", "Unexpected layout"),
                            ("source", "Changed quick app"), ("link", "Unexpected Vitest cache")):
            self.fault = fault
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, text):
                tests.run(self.binary, self.app, in_place=True)
        self.live = False
        self.fault = "mode"
        with self.assertRaisesRegex(ValueError, "fresh test run"):
            tests.run(self.binary, self.app)

    def test_rejects_equally_wrong_identities_even_when_counts_match(self):
        self.fault = "swap"
        with self.assertRaisesRegex(RuntimeError, "test paths"):
            tests.run(self.binary, self.app, compare=True)

    def test_rejects_wrong_count_stale_result_or_an_unrelated_failure(self):
        for fault, error, text in (("count", RuntimeError, "failed"), ("stale", ValueError, "fresh Vitest"),
                                   ("exit", ValueError, "Unexpected nativebuild exit")):
            self.fault = fault
            with self.subTest(fault=fault), self.assertRaisesRegex(error, text):
                tests.run(self.binary, self.app)
