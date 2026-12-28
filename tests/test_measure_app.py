import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from benchmark_log import APPLICATION_MARKER, MARKER, record_application
from measure_app import check_vitest_results, main, measure_pairs, vitest, write_edit
from measure_scheduler import PHASES, TRACE
from measure_speed import order


class VitestComparison(unittest.TestCase):
    def test_uuid_diagnostic_still_requires_exact_identities(self):
        uid = "aabbccdd-0123-4abc-8123-aabbccddeeff"
        other = "19876543-4321-4FDC-BDDD-DEADBEEFCAFE"
        literal = f"x{uid} {uid.replace('-4abc', '-5abc')} {uid.replace('-8123', '-0123')} {uid}1"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "report.json"

            def counts(title):
                assertions = [dict(status="passed", fullName=title)] * 2
                assertions.append(dict(status="skipped", fullName=literal))
                file = dict(name=str(root / f"{uid}.test.ts"), status="passed",
                            assertionResults=assertions)
                path.write_text(json.dumps(dict(startTime=1, success=True, numFailedTestSuites=0,
                                                numTotalTestSuites=1, numPassedTestSuites=1,
                                                numTotalTests=3, numPassedTests=2, numFailedTests=0,
                                                numPendingTests=1, numTodoTests=0, numPendingTestSuites=0,
                                                testResults=[file])))
                return vitest(path, 1, root)

            original = counts(f"team {uid} → {other}")
            self.assertEqual(original["identity_sha256"],
                             "52cf17deb7195b917b1565dd12826adb86de301406341d261fbe4655b17b9d91")
            self.assertEqual(original["uuid_v4_titles"], 2)
            self.assertEqual(original["identity_without_uuid_v4_sha256"],
                             "a65c378a60b3953e6e46d2a9f8bd5f06dcbd3e916bf7bd58581a1ee0e3cbf4d1")
            check_vitest_results(original, original)
            legacy = original.copy()
            del legacy["uuid_v4_titles"], legacy["identity_without_uuid_v4_sha256"]
            check_vitest_results(original, legacy)
            with self.assertRaisesRegex(RuntimeError, "passed"):
                check_vitest_results(original, dict(original, passed=1))
            with self.assertRaisesRegex(RuntimeError, "UUIDv4"):
                check_vitest_results(original, counts(f"team {other} → {uid}"))
            with self.assertRaisesRegex(RuntimeError, "paths, titles or outcomes"):
                check_vitest_results(original, counts(f"teams {other} → {uid}"))
            self.assertNotIn("uuid_v4_titles", counts(literal))


    def test_teardown_failure_in_a_different_file_does_not_match(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            path = root / "report.json"
            files = [dict(name=str(root / name), assertionResults=[dict(status="passed", fullName="works")])
                     for name in ("a.test.ts", "b.test.ts")]
            report = dict(startTime=1, success=False, numTotalTestSuites=2, numFailedTestSuites=1,
                          numPassedTestSuites=1, numPendingTestSuites=0, numTotalTests=2, numPassedTests=2,
                          numFailedTests=0, numPendingTests=0, numTodoTests=0, testResults=files)

            def read(failed):
                for i, file in enumerate(files):
                    file["status"] = "failed" if i == failed else "passed"
                path.write_text(json.dumps(report))
                return vitest(path, 1, root, success=False)

            first, second = read(0), read(1)
            self.assertEqual(first["identity_sha256"], second["identity_sha256"])
            with self.assertRaisesRegex(RuntimeError, "nonpassing_files_sha256"):
                check_vitest_results(first, second)
            self.assertEqual(first["nonpassing_files_sha256"],
                             hashlib.sha256(b'["a.test.ts","failed"]').hexdigest())

    def test_failed_and_empty_suites_are_diagnostics_only(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work).resolve()
            path = root / "report.json"
            suite = dict(status="failed", name=str(root / "a.test.ts"), assertionResults=[])
            report = dict(startTime=1, success=False, numTotalTestSuites=1, numFailedTestSuites=1,
                          numPassedTestSuites=0, numPendingTestSuites=0, numTotalTests=0, numPassedTests=0,
                          numFailedTests=0, numPendingTests=0, numTodoTests=0, testResults=[suite])

            def read(**kwargs):
                path.write_text(json.dumps(report))
                return vitest(path, 1, root, **kwargs)

            with self.assertRaises(RuntimeError):
                read()
            first = read(success=False)
            self.assertEqual(first["failed"], 0)
            self.assertEqual(first["empty_files_sha256"],
                             hashlib.sha256(b'["a.test.ts","failed"]').hexdigest())
            suite["name"] = str(root / "b.test.ts")
            with self.assertRaisesRegex(RuntimeError, "empty_files_sha256"):
                check_vitest_results(first, read(success=False))

            suite["assertionResults"] = [dict(status="failed", fullName="private title")] * 2
            report.update(numTotalTests=2, numFailedTests=2)
            result = read(success=False)
            self.assertEqual(result["failed"], 2)
            self.assertNotIn("private title", json.dumps(result))
            self.assertNotIn("empty_files_sha256", result)
            for key, value in (("numFailedTests", 1), ("numTotalTestSuites", 2),
                               ("numFailedTestSuites", 0), ("numPassedTests", False)):
                with self.subTest(key=key):
                    old = report[key]
                    report[key] = value
                    with self.assertRaises(RuntimeError):
                        read(success=False)
                    report[key] = old

            suite.update(status="skipped", assertionResults=[dict(status="skipped", fullName="one")])
            report.update(success=True, numFailedTestSuites=0, numPendingTestSuites=1,
                          numTotalTests=1, numFailedTests=0, numPendingTests=1)
            with self.assertRaises(RuntimeError):
                read()
            self.assertEqual(read(allow_empty=True)["skipped_files"], 1)
            suite["name"] = str(root / ".." / "outside")
            with self.assertRaises(RuntimeError):
                read(allow_empty=True)

            report.update(success=False, testResults=[], numTotalTestSuites=0, numPendingTestSuites=0,
                          numTotalTests=0, numPendingTests=0)
            with self.assertRaises(RuntimeError):
                read()
            counts = read(success=False)
            self.assertEqual((counts["files"], counts["total"]), (0, 0))
            self.assertNotIn("nonpassing_files_sha256", counts)
            report.update(numTotalTestSuites=1, numFailedTestSuites=1)
            with self.assertRaises(RuntimeError):
                read(success=False)


class BuildComparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        package = self.root / "node_modules/next"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"version":"1.0.0"}')
        (package / "dist/bin").mkdir(parents=True)
        (package / "dist/bin/next").touch()
        (package.parent / ".bin").mkdir()
        (package.parent / ".bin/next").symlink_to("../next/dist/bin/next")
        self.args = SimpleNamespace(task="build", runs=1, profile=None, edit_asset=False, edit_route=False,
                                    binary=self.root / "cli", baseline=self.root / "prior")
        self.args.binary.touch()
        self.args.baseline.touch()
        self.commands = []
        self.prior_hash = "same"
        self.prior_cache = False
        self.children = 1

    def measure(self, argv, project, env, **kwargs):
        self.commands.append((argv, env))
        prior = argv[0] == str(self.args.baseline)
        stdout = stderr = ""
        if argv[1] == "inspect":
            task = dict(application=True, approval="token", source_hash=self.prior_hash if prior else "same")
            stdout = json.dumps(dict(tasks=dict(build=task)))
        elif argv[0] != "npm":
            phases = dict.fromkeys(PHASES, 0)
            phases.update(cleanup_ns=2000000, total_ns=2000000, children=self.children)
            stderr = TRACE + json.dumps(phases)
            stdout = json.dumps(dict(status="passed", task="build", source_hash="same", elapsed_ms=120,
                                     run_id=1, artifact="builds/1", checks=dict(build="passed"),
                                     details=dict(prepare_ms=10, cache_restored=prior and self.prior_cache)))
        return dict(stdout=stdout, stderr=stderr, wall_ms=150, returncode=0, samples=[])

    def compare(self, outputs=None):
        with patch("measure_app.measure", self.measure), patch("measure_app.subprocess.check_output", return_value="v1"), \
                patch("measure_app.build", side_effect=outputs, return_value=dict(routes={"a": "x"}, public={})), \
                patch("builtins.print"):
            return measure_pairs(self.args, self.root, self.root)

    def test_cache_misses_use_each_release_approval_for_the_same_edited_source(self):
        self.args.task = "build-reuse"
        self.args.edit_asset = True
        self.args.runs = 2
        with tempfile.NamedTemporaryFile(dir=self.root) as edit:
            steps = []

            def result(*args):
                digest = hashlib.sha256(Path(edit.name).read_bytes()).hexdigest()
                return dict(routes={"a": "x"}, public={Path(edit.name).name: digest})

            def release(argv, project, env, **kwargs):
                row = self.measure(argv, project, env, **kwargs)
                if argv[0] == "npm":
                    return row
                source = next(iter(result()["public"].values()))
                token = Path(argv[0]).name + "-" + source
                if argv[1] == "inspect":
                    entry = dict(approval=token, source_hash=source, application=True)
                    row["stdout"] = json.dumps(dict(tasks={"build-reuse": entry}))
                else:
                    self.assertEqual(argv[-1], token)
                    event = json.loads(row["stdout"])
                    number = steps.count(argv[0]) + 1
                    event.update(task="build-reuse", source_hash=source, run_id=number, artifact=f"builds/{number}")
                    event["details"].update(swc_restored=number > 1)
                    steps.append(argv[0])
                    row["stdout"] = json.dumps(dict(event, status="running")) + "\n" + json.dumps(event)
                return row

            with patch("measure_app.measure", release), patch("builtins.print"), \
                    patch("measure_app.subprocess.check_output", return_value="v1"), \
                    patch("measure_app.build", side_effect=result):
                evidence = measure_pairs(self.args, self.root, self.root, edit)
            self.assertEqual(len(steps), 4)
            self.assertEqual([r["swc_restored"] for r in evidence["runs"] if r["runner"] == "nativebuild"],
                             [False, True])
            self.assertTrue(all(not r["reused"] for r in evidence["runs"]))
            self.assertEqual(len({r["source_hash"] for r in evidence["runs"]}), 2)
            with self.assertRaisesRegex(ValueError, "edits"):
                measure_pairs(self.args, self.root, self.root)
            self.args.baseline = None
            self.children = 0
            with patch("measure_app.measure", release), patch("builtins.print"), \
                    patch("measure_app.subprocess.check_output", return_value="v1"), \
                    patch("measure_app.build", side_effect=result), self.assertRaisesRegex(RuntimeError, "one build"):
                measure_pairs(self.args, self.root, self.root, edit)

    def test_compiler_only_uses_regular_baseline_and_rejects_artifact_fingerprints(self):
        self.args.task = "build-reuse-compiler"
        bad = {}

        def release(argv, project, env, **kwargs):
            row = self.measure(argv, project, env, **kwargs)
            if argv[0] == "npm":
                return row
            candidate = argv[0] == str(self.args.binary)
            task = self.args.task if candidate else "build"
            if argv[1] == "inspect":
                entry = dict(approval=task, source_hash="same", application=True)
                row["stdout"] = json.dumps(dict(tasks={task: entry}))
            else:
                self.assertEqual(argv[3:], [task, "--approve", task])
                event = dict(json.loads(row["stdout"]), task=task)
                if candidate:
                    event["details"].update(swc_restored=False, **bad)
                row["stdout"] = json.dumps(dict(event, status="running")) + "\n" + json.dumps(event)
            return row

        with patch("measure_app.measure", release), patch("builtins.print"), \
                patch("measure_app.subprocess.check_output", return_value="v1"), \
                patch("measure_app.build", return_value=dict(routes={"a": "x"}, public={})):
            evidence = measure_pairs(self.args, self.root, self.root)
            self.assertEqual(len(evidence["runs"]), 3)
            self.assertTrue(all(not row["reused"] for row in evidence["runs"]))
            for key in ("lookup_ms", "modules_digest", "artifact_digest", "reuse_key"):
                bad = {key: 1}
                with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, "artifact"):
                    measure_pairs(self.args, self.root, self.root)

    def test_isolated_states_and_balanced_order(self):
        self.args.runs = 6
        report = self.compare()
        rows = report["runs"]
        self.assertEqual(len({tuple(r["runner"] for r in rows[i:i+3]) for i in range(0, 18, 3)}), 6)
        for name, binary in (("nativebuild", self.args.binary), ("baseline", self.args.baseline)):
            self.assertEqual(report["summary"][name]["phases_ms"]["cleanup"], 2)
            self.assertEqual(report["summary"][name]["total_ms"], 300)
            states = {env["NATIVEBUILD_HOME"] for cmd, env in self.commands if cmd[0] == str(binary)}
            self.assertEqual(states, {str(self.root / ("state" if name == "nativebuild" else "baseline-state"))})
        self.assertEqual(report["summary"]["npm"]["total_ms"], 150)

    def test_rejects_mismatched_inspections_before_running(self):
        self.prior_hash = "changed"
        with self.assertRaisesRegex(RuntimeError, "source hashes"):
            self.compare()
        self.assertEqual([cmd[1] for cmd, _ in self.commands], ["inspect", "inspect"])

    def test_rejects_unequal_cache_or_output_and_missing_execution(self):
        self.prior_cache = True
        with self.assertRaisesRegex(RuntimeError, "cache states"):
            self.compare()
        self.prior_cache = False
        with self.assertRaisesRegex(RuntimeError, "routes or public"):
            self.compare([dict(routes={"a": value}) for value in ("x", "x", "y")])
        self.children = 0
        with self.assertRaisesRegex(RuntimeError, "one build process"):
            self.compare()


class BuildRecording(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        self.log = root / "log.md"
        self.original = f"{MARKER}\n\n{APPLICATION_MARKER}\n\nOlder entry\n"
        self.log.write_text(self.original)
        self.output = root / "raw.json"
        self.binary, self.baseline = root / "cli", root / "prior"
        self.binary.write_bytes(b"new")
        self.baseline.write_bytes(b"old")
        self.args = ["measure_app", "--task", "build", "--disposable", str(root), "--edit-route",
                     "--binary", str(self.binary), "--baseline", str(self.baseline),
                     "--output", str(self.output), "--record", "homebrew", "--runs", "7"]

    def report(self, rounds=7):
        rows = []
        for i in range(rounds):
            response = write_edit(io.BytesIO(), True, i)
            for name in order(["npm", "nativebuild", "baseline"], i):
                inspect = 0 if name == "npm" else 5
                wall = dict(npm=100, baseline=135, nativebuild=120)[name] + i
                rows.append(dict(runner=name, pair=i + 1, returncode=0, reused=False,
                                 result=dict(routes=4, public=1), response_sha256=response,
                                 wall_ms=wall, inspect_ms=inspect, total_ms=wall + inspect,
                                 cache_restored=i > 0, phases_ms=dict(prepare=10, execute=45, publish=2, cleanup=15),
                                 samples=[dict(cpu_pct=200, rss_bytes=5 * 2**20)],
                                 inspect_samples=[dict(cpu_pct=10, rss_bytes=2**20)] if inspect else []))
        return dict(rounds=rounds, runs=rows, task="build", node="v26.12.1", next="16.5.1",
                    edit_asset=False, edit_route=True, interval_ms=100, summary={}, sandboxed=False,
                    sha256=dict(nativebuild="a" * 64, baseline="b" * 64), project="private-name")

    def test_records_only_checked_aggregates_once_after_private_json(self):
        def append(report, build):
            self.assertEqual(json.loads(self.output.read_text()), report)
            self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)
            record_application(report, build, self.log)
            record_application(report, build, self.log)

        with patch.object(sys, "argv", self.args), patch("builtins.print"), \
                patch("measure_app.compare", return_value=self.report()), \
                patch("benchmark_log.record_application", side_effect=append):
            main()
        text = self.log.read_text()
        self.assertTrue(text.startswith(f"{MARKER}\n\n{APPLICATION_MARKER}\n"))
        self.assertTrue(text.endswith("Older entry\n"))
        self.assertEqual(text.count("Homebrew Node v26.12.1 · Next.js 16.5.1"), 1)
        for item in ("First · npm | 100.0 | —", "6 edits · NativeBuild | 128.5 | 10.0 | 45.0 | 2.0 | 15.0",
                     "10.0 / 105.0 / 200.0", "1.0 / 3.0 / 5.0", "-15.0 ms", "+25.0 ms",
                     hashlib.sha256(b"old").hexdigest(), hashlib.sha256(b"new").hexdigest()):
            self.assertIn(item, text)
        self.assertNotIn("private-name", text)
        record_application(self.report(13), "standalone", self.log)
        self.assertIn("12 edits · npm", self.log.read_text())

    def misses(self):
        report = dict(self.report(), task="build-reuse")
        for r in report["runs"]:
            r.update(source_hash=f"{r['pair']:064x}", output_sha256="b" * 64, http_verified=True)
            if r["runner"] != "npm":
                r["lookup_ms"] = 1
            if r["runner"] == "nativebuild":
                r["swc_restored"] = r["pair"] > 1
        return report

    def test_records_only_verified_misses_and_labels_compiler_restores(self):
        args = ["build-reuse" if option == "build" else option for option in self.args]
        with patch.object(sys, "argv", args), patch("sys.stderr"), self.assertRaises(SystemExit):
            main()
        self.assertFalse(self.output.exists())

        def append(report, build):
            self.assertEqual(json.loads(self.output.read_text()), report)
            record_application(report, build, self.log)

        with patch.object(sys, "argv", args + ["--probe-http"]), patch("builtins.print"), \
                patch("measure_app.compare", return_value=self.misses()), \
                patch("benchmark_log.record_application", side_effect=append):
            main()
        text = self.log.read_text()
        self.assertIn("build --reuse", text)
        self.assertIn("HTTP", text)
        self.assertIn("6/6", text)
        self.assertNotIn("private-name", text)

    def test_rejects_hits_unprobed_results_and_different_inputs_for_miss_history(self):
        for changes in (dict(http_verified=False), dict(reused=True), dict(source_hash="a" * 64),
                        dict(output_sha256="c" * 64), dict(lookup_ms=None), dict(swc_restored="yes")):
            report = self.misses()
            row = next(r for r in report["runs"] if r["runner"] == "nativebuild")
            row.update(changes)
            with self.subTest(fields=changes), self.assertRaises(ValueError):
                record_application(report, "homebrew", self.log)
        report = self.misses()
        for row in report["runs"]:
            row["source_hash"] = "c" * 64
        with self.assertRaises(ValueError):
            record_application(report, "homebrew", self.log)
        self.assertEqual(self.log.read_text(), self.original)

    def test_records_compiler_only_builds_apart_from_artifact_reuse(self):
        report = dict(self.misses(), task="build-reuse-compiler")
        for r in report["runs"]:
            r.pop("lookup_ms", None)
        record_application(report, "homebrew", self.log)
        text = self.log.read_text()
        self.assertIn("build --reuse-compiler", text)
        self.assertIn("6/6", text)
        self.assertNotIn("missed the artifact cache", text)
        for override in (dict(lookup_ms=0), dict(reused=True), dict(http_verified=False)):
            row = next(r for r in report["runs"] if r["runner"] == "nativebuild")
            old = row.copy()
            row.update(override)
            with self.assertRaises(ValueError):
                record_application(report, "homebrew", self.log)
            row.clear()
            row.update(old)

    def test_rejects_bad_metadata_and_incomplete_edits_before_appending(self):
        for fields in (dict(node="v1\n# private"), dict(next="1.0.0-private"), dict(rounds=6),
                       dict(sha256=dict(nativebuild="a" * 64, baseline="a" * 64)),
                       dict(sha256=dict(nativebuild="a" * 12, baseline="b" * 64)),
                       dict(failure="timeout"), dict(task="build-reuse"), dict(edit_route=False)):
            with self.assertRaises(ValueError):
                record_application(dict(self.report(), **fields), "homebrew", self.log)
        for fields in (dict(reused=True), dict(returncode=1), dict(response_sha256="stale"),
                       dict(cache_restored=False), dict(samples=[]), dict(total_ms=float("nan")),
                       dict(runner="npm"), dict(pair=1)):
            report = self.report()
            report["runs"][-1].update(fields)
            with self.assertRaises(ValueError):
                record_application(report, "homebrew", self.log)
        self.assertEqual(self.log.read_text(), self.original)

    def test_rejects_unbalanced_or_identical_releases_before_comparison(self):
        with patch("measure_app.compare") as run, patch("sys.stderr", new_callable=io.StringIO):
            for args in (self.args[:-1] + ["8"], self.args):
                with patch.object(sys, "argv", args), self.assertRaises(SystemExit):
                    main()
                self.binary.write_bytes(b"old")
            run.assert_not_called()

    def test_changed_binary_does_not_publish(self):
        def changed(args, scratch):
            args.binary.write_bytes(b"replaced")
            return self.report()

        with patch.object(sys, "argv", self.args), patch("measure_app.compare", side_effect=changed), \
                patch("benchmark_log.record_application") as append:
            with self.assertRaisesRegex(RuntimeError, "binary changed"):
                main()
            append.assert_not_called()


class VerificationComparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "app"
        self.bin = self.project / "node_modules/.bin"
        self.bin.mkdir(parents=True)
        self.tools = {name: self.root / "tools/bin" / name for name in ("node", "npm")}
        self.tools["node"].parent.mkdir(parents=True)
        (self.root / "tools/package.json").write_text('{"name":"npm","version":"11.0.0"}')
        for path in self.tools.values():
            path.touch()
        for name, tool in (("next", "next/dist/bin/next"), ("tsc", "typescript/bin/tsc"),
                           ("eslint", "eslint/bin/eslint.js"), ("vitest", "vitest/vitest.mjs")):
            target = self.project / "node_modules" / tool
            target.parent.mkdir(parents=True, exist_ok=True)
            target.touch()
            (self.bin / name).symlink_to("../" + tool)
        for package in ("next", "vitest"):
            directory = self.project / "node_modules" / package
            (directory / "package.json").write_text('{"version":"1.0.0"}')
        self.args = SimpleNamespace(task="verify-threads", workers=3, runs=1, profile=None,
                                    binary=self.root / "cli", edit_asset=False, edit_route=False)
        self.args.binary.touch()
        self.args.baseline = None
        self.plan = dict(approval="ok", source_hash="same", application=True, database=False)
        self.commands = []
        self.overrides = {}
        self.prior_details = {}
        self.children = 5
        self.runs = {}
        self.bad_edit = None
        self.fixed_hash = False
        self.change_tool = False
        self.route = self.project / "app/nb-route"
        self.route.mkdir(parents=True)
        self.stale = False
        self.status = dict.fromkeys(("lint", "typecheck", "test", "build"), "passed")

    def measure(self, argv, project, env, **kwargs):
        self.commands.append((argv, env))
        if self.args.profile:
            self.assertEqual(argv[:3], ["/usr/bin/sandbox-exec", "-f", str(self.args.profile)])
            argv = argv[3:]
        if argv[0] == "npm":
            argv = [str(self.tools["node"]), str(self.tools["npm"]), *argv[1:]]
        stdout = stderr = ""
        version = project / "app/nb-route/version.ts"
        plan = dict(self.plan)
        if self.args.edit_route:
            edit = version.read_text().split('"')[1]
            plan.update(approval="token" + edit, source_hash="stale" if self.fixed_hash else edit)
        if project == self.project:
            plan["approval"] = "original-" + plan["approval"]

        def response(root, name):
            if self.args.edit_route:
                body = root / ".next/server/app/nb-route.body"
                body.parent.mkdir(parents=True, exist_ok=True)
                body.write_text("stale" if name == self.bad_edit else edit)

        if argv[1] == "inspect":
            stdout = json.dumps({"tasks": {self.args.task: plan}})
        elif argv[0] == str(self.tools["node"]):
            self.assertEqual(argv[1:3], [str(self.tools["npm"]), "run"])
            if argv[3] == "test":
                start = time.time_ns() // 10**6
                file = dict(name=str(project / "a.test.ts"), status="passed",
                            assertionResults=[dict(status="passed", fullName="private title")])
                output = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--outputFile.json=")))
                output.write_text(json.dumps(dict(startTime=start, success=True, numFailedTestSuites=0,
                                                numTotalTestSuites=1, numPassedTestSuites=1,
                                                  numTotalTests=1, numPassedTests=1, numFailedTests=0,
                                                  numPendingTests=0, numTodoTests=0, numPendingTestSuites=0,
                                                  testResults=[file])))
                self.counts = vitest(output, start, project)
            if argv[3] == "build":
                if self.change_tool:
                    self.tools["node"].write_text("replaced")
                (project / ".next/cache").mkdir(parents=True, exist_ok=True)
                response(project / ".next/standalone", "npm")
                marker = project / ".next/BUILD_ID"
                marker.write_text("current")
                if self.stale:
                    os.utime(marker, (1, 1))
        else:
            self.assertEqual(argv[argv.index("--approve") + 1], plan["approval"])
            state = Path(env["NATIVEBUILD_HOME"])
            prior = argv[0] == str(self.args.baseline)
            run = self.runs.get(state, 0) + 1
            self.runs[state] = run
            artifact = f"builds/{run}"
            response(state / artifact, "baseline" if prior else "nativebuild")
            details = dict(tests={**self.counts, **self.overrides}, prepare_ms=10, workers=3,
                           cache_restored=run > 1, typecheck_cache_restored=run > 1,
                           pool="threads" if self.args.task.endswith("-threads") else "forks",
                           durations_ms=dict.fromkeys(self.status, 20), completed=dict.fromkeys(self.status, True))
            if prior:
                details.update(self.prior_details)
            start = dict(status="running", task=self.args.task, run_id=run, source_hash=plan["source_hash"])
            end = dict(start, status="passed", artifact=artifact, elapsed_ms=120, details=details, checks=self.status)
            stdout = json.dumps(start) + "\n" + json.dumps(end)
            phases = dict.fromkeys(PHASES, 0)
            phases.update(execute_ns=100000000, total_ns=100000000, children=self.children)
            stderr = TRACE + json.dumps(phases)
        return dict(stdout=stdout, stderr=stderr, wall_ms=150, returncode=0, missed_samples=2,
                    samples=[dict(elapsed_ms=100, cpu_pct=50, rss_bytes=2048)])

    def run_pair(self, *outputs):
        self.runs.clear()
        with patch("measure_app.measure", self.measure), patch("measure_app.subprocess.check_output", return_value="v1"), \
                patch("measure_app.shutil.which", side_effect=self.tools.get), \
                patch("measure_app.build", side_effect=outputs or None, return_value=dict(routes={"a": "x"}, public={})), \
                patch("builtins.print"):
            if self.args.edit_route:
                with (self.route / "version.ts").open("wb") as marker:
                    return measure_pairs(self.args, self.root, self.project, marker)
            return measure_pairs(self.args, self.root, self.project)

    def test_refuses_custom_or_database_verify_before_any_run(self):
        for plan in [dict(application=False, database=False), dict(application=True, database=True), {}]:
            self.plan = dict(plan, approval="ok")
            with self.assertRaisesRegex(RuntimeError, "non-database"):
                self.run_pair()
        self.assertEqual([cmd[1] for cmd, _ in self.commands], ["inspect"] * 3)

    def test_isolated_tasks_keep_npm_cache_out_of_both_cli_inputs(self):
        measure = self.measure
        cache = Path("node_modules/.vitest-cache")
        for task in ("test", "test-threads", "verify", "verify-threads"):
            with self.subTest(task=task):
                self.args.task = task
                self.args.runs = 2
                if task.startswith("verify"):
                    self.args.baseline = self.root / "prior"
                    self.args.baseline.touch()
                roots = set()
                npm_tests = []

                def observe(argv, project, env, **kwargs):
                    if argv[0] in ("npm", str(self.tools["node"])):
                        self.assertEqual(project, self.project)
                        if "test" in argv:
                            npm_tests.append((project / cache).exists())
                            (project / cache).mkdir(exist_ok=True)
                    elif argv[1] == "run":
                        roots.add(project)
                        self.assertEqual(project.parent.stat().st_mode & 0o077, 0)
                        self.assertFalse((project / cache).exists())
                        self.assertFalse((project / "node_modules/.bin/vitest").samefile(self.bin / "vitest"))
                    return measure(argv, project, env, **kwargs)

                self.measure = observe
                report = self.run_pair()
                self.assertEqual(npm_tests, [False, True])
                self.assertEqual(len(roots), 1)
                self.assertFalse(roots.pop().exists())
                self.assertEqual({row["source_hash"] for row in report["runs"]}, {"same"})
                (self.project / cache).rmdir()

    def test_existing_vitest_state_and_linked_installation_are_rejected_before_launch(self):
        for path in (".vite", "node_modules/.vitest-cache", "node_modules/.vite", "node_modules/.vitest"):
            target = self.project / path
            target.symlink_to("missing")
            with self.assertRaisesRegex(RuntimeError, "Vitest"):
                self.run_pair()
            target.unlink()
        modules = self.project / "node_modules"
        modules.rename(self.root / "other")
        modules.symlink_to(self.root / "other")
        with self.assertRaisesRegex(RuntimeError, "node_modules"):
            self.run_pair()
        self.assertEqual(self.commands, [])

    def test_test_only_output_is_private_and_never_overwritten(self):
        report = self.root / "private.json"
        args = ["measure_app", "--task", "test", "--disposable", str(self.project), "--output", str(report)]
        with patch("measure_app.compare", return_value={"summary": {}}) as run, \
                patch.object(sys, "argv", args), patch("builtins.print"), patch("sys.stderr", new_callable=io.StringIO):
            main()
            self.assertEqual(report.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(SystemExit):
                main()
            run.assert_called_once()

    def test_test_only_checks_workers_and_script_launchers(self):
        self.args.task = "test-threads"
        self.args.workers = 2
        with self.assertRaisesRegex(RuntimeError, "worker"):
            self.run_pair()
        self.args.workers = 3
        (self.bin / "node").touch()
        with self.assertRaisesRegex(RuntimeError, "different Node"):
            self.run_pair()

    def test_both_roots_require_matching_inputs_before_and_after_a_pair(self):
        measure = self.measure
        for original, after in ((True, False), (False, False), (True, True), (False, True)):
            with self.subTest(original=original, after=after):
                inspections = []

                def changed(argv, project, env, **kwargs):
                    row = measure(argv, project, env, **kwargs)
                    if argv[1] == "inspect" and (project == self.project) == original:
                        inspections.append(project)
                        if len(inspections) > int(after):
                            plan = json.loads(row["stdout"])
                            plan["tasks"][self.args.task]["source_hash"] = "different"
                            row["stdout"] = json.dumps(plan)
                    return row

                self.measure = changed
                with self.assertRaisesRegex(RuntimeError, "Approval changed" if after else "source hash"):
                    self.run_pair()
                self.assertEqual(bool(self.runs), after)

    def test_threaded_workflow_times_each_command_and_keeps_test_flags_local(self):
        result = self.run_pair()
        npm = [(cmd, env) for cmd, env in self.commands if cmd[0] == str(self.tools["node"])]
        self.assertEqual([cmd[3] for cmd, _ in npm], ["lint", "typecheck", "test", "build"])
        self.assertEqual({env["PATH"] for _, env in self.commands}, {str(self.tools["node"].parent) + ":/usr/bin:/bin"})
        self.assertEqual([i for i, (_, env) in enumerate(npm) if "NODE_COMPILE_CACHE" in env], [2])
        self.assertTrue({"--isolate", "--pool=threads", "--maxWorkers=3"}.issubset(npm[2][0]))
        self.assertEqual([cmd[-2:] for cmd, _ in self.commands if cmd[1] == "run"], [["--workers", "3"]])
        direct, native = result["runs"]
        self.assertEqual(direct["wall_ms"], 600)
        self.assertEqual(result["summary"]["npm"]["usage"]["missed_samples"], 8)
        self.assertEqual(result["summary"]["nativebuild"]["usage_total"]["missed_samples"], 4)
        self.assertEqual([s["elapsed_ms"] for s in direct["samples"]], [100, 250, 400, 550])
        self.assertEqual(direct["stages_ms"], dict.fromkeys(self.status, 150))
        self.assertEqual(direct["result"], dict(tests=self.counts, routes=1, public=0))
        self.assertEqual(direct["result"], native["result"])
        self.assertNotIn("private title", json.dumps(result))

    def test_standard_verify_rejects_missing_stage(self):
        self.args.task = "verify"
        self.status["typecheck"] = "pending"
        with self.assertRaisesRegex(RuntimeError, "typecheck"):
            self.run_pair()
        self.assertFalse(any("--pool=threads" in cmd for cmd, _ in self.commands))

    def test_verify_compares_both_exports(self):
        with self.assertRaisesRegex(RuntimeError, "routes or public"):
            self.run_pair(dict(routes={"a": "x"}, public={}), dict(routes={"a": "y"}, public={}))

    def test_verify_rejects_stale_npm_output(self):
        self.stale = True
        with self.assertRaisesRegex(RuntimeError, "stale npm build"):
            self.run_pair()

    def test_verify_rejects_different_test_identities(self):
        self.overrides = dict(identity_sha256="changed")
        with self.assertRaisesRegex(RuntimeError, "paths, titles or outcomes"):
            self.run_pair()

    def test_http_probe_is_untimed_and_required_for_every_export(self):
        self.args.runs = 2
        self.args.edit_route = True
        self.args.probe_http = True
        self.args.profile = self.root / "profile"
        self.args.profile.touch()
        with patch("measure_app.probe_export", create=True) as probe:
            report = self.run_pair()
            self.assertEqual(probe.call_count, 4)
            self.assertTrue(all(r["http_verified"] for r in report["runs"]))
            self.assertEqual([call.args[2] for call in probe.call_args_list],
                             [r["response_sha256"] for r in report["runs"]])
            self.assertTrue(all(call.args[5] == ["/usr/bin/sandbox-exec", "-f", str(self.args.profile)]
                                for call in probe.call_args_list))
            self.assertTrue(all(r["total_ms"] == 300 for r in report["runs"] if r["runner"] != "npm"))
            probe.side_effect = RuntimeError("stale HTTP response")
            with self.assertRaisesRegex(RuntimeError, "stale HTTP"):
                self.run_pair()

    def test_verify_routes_rotate_three_runners_and_exclude_first_from_pairs(self):
        self.args.runs = 25
        self.args.edit_route = True
        self.args.baseline = self.root / "prior"
        self.args.baseline.touch()
        report = self.run_pair()
        self.assertEqual(len({r["response_sha256"] for r in report["runs"]}), 25)
        self.assertEqual(len({r["source_hash"] for r in report["runs"]}), 25)
        sequences = [tuple(r["runner"] for r in report["runs"] if r["pair"] == i) for i in range(2, 8)]
        self.assertEqual(len(set(sequences)), 6)
        self.assertEqual(report["periods"]["first"]["summary"]["nativebuild"]["runs"], 1)
        edited = report["periods"]["edited"]
        self.assertEqual(edited["summary"]["baseline"]["runs"], 24)
        self.assertEqual(edited["summary"]["nativebuild"]["stages_ms"]["typecheck"], 20)
        self.assertEqual(edited["comparisons"]["npm"]["total_delta_ms"]["median_ci95"], [-300, -300])
        self.assertEqual(edited["comparisons"]["baseline"]["total_change_pct"]["median_ci95"], [0, 0])

    def test_unedited_verify_has_a_separate_warm_summary(self):
        self.args.runs = 3
        self.args.task = "verify"
        report = self.run_pair()
        self.assertEqual(report["periods"]["warm"]["summary"]["nativebuild"]["runs"], 2)

    def test_verify_rejects_mismatches_in_prior_cli(self):
        self.args.baseline = self.root / "prior"
        self.args.baseline.touch()
        self.run_pair()
        for values, error in [(dict(tests=dict(self.counts, identity_sha256="changed")), "paths, titles"),
                              (dict(tests=dict(self.counts, skipped=1)), "skipped"),
                              (dict(completed={"lint": True}), "typecheck"),
                              (dict(typecheck_cache_restored=True), "cache"),
                              (dict(cache_restored=True), "cache"), (dict(workers=1), "worker"),
                              (dict(pool="forks"), "worker")]:
            self.prior_details = values
            with self.assertRaisesRegex(RuntimeError, error):
                self.run_pair()

    def test_verify_rejects_stale_response_from_every_runner(self):
        self.args.edit_route = True
        self.args.baseline = self.root / "prior"
        self.args.baseline.touch()
        for runner in ("npm", "baseline", "nativebuild"):
            self.bad_edit = runner
            with self.assertRaisesRegex(RuntimeError, runner + " did not build"):
                self.run_pair()

    def test_verify_rejects_missing_process_or_shadowed_node(self):
        self.children = 4
        with self.assertRaisesRegex(RuntimeError, "five"):
            self.run_pair()
        (self.bin / "node").touch()
        with self.assertRaisesRegex(RuntimeError, "Node"):
            self.run_pair()

    def test_verify_rejects_repeated_source_and_changed_runtime(self):
        self.args.edit_route = True
        self.args.runs = 2
        self.fixed_hash = True
        with self.assertRaisesRegex(RuntimeError, "source hash"):
            self.run_pair()
        self.fixed_hash = False
        self.change_tool = True
        with self.assertRaisesRegex(RuntimeError, "tool changed"):
            self.run_pair()

    def test_edited_verification_accepts_baseline_but_keeps_reports_private(self):
        report = self.root / "private.json"
        args = ["measure_app", "--task", "verify", "--baseline", "previous", "--edit-route",
                "--runs", "7", "--disposable", str(self.project), "--output", str(report)]
        with patch("measure_app.compare", return_value={"summary": {}}) as run, \
                patch("builtins.print"), patch("sys.stderr", new_callable=io.StringIO):
            with patch.object(sys, "argv", args):
                main()
                self.assertEqual(report.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(SystemExit):
                    main()
            report.unlink()
            with patch.object(sys, "argv", [*args, "--record", "homebrew"]), self.assertRaises(SystemExit):
                main()
            run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
