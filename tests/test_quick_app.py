"""Offline tests for the disposable Next.js check. No real app processes or servers."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quick_app as app
from measure_scheduler import PHASES, TRACE


@unittest.skipUnless(sys.platform == "darwin", "macOS quick app")
class QuickApp(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "template"
        self.marker = Path("app", app.ROUTE, "version.ts")
        (self.source / self.marker.parent).mkdir(parents=True)
        (self.source / self.marker).write_text('export const version = "nb-quick-v1";\n')
        self.binary = self.root / "nativebuild"
        self.binary.touch(mode=0o700)
        self.failure = None
        self.node = self.root / "pinned/bin/node"
        for target in ("fixture", "measure", "probe_export", "clone"):
            mock = patch("quick_app." + target)
            self.addCleanup(mock.stop)
            setattr(self, target, mock.start())
        self.fixture.node_path.return_value = self.node
        self.fixture.EXPECTED_TESTS_SHA256 = "d" * 64
        self.measure.side_effect = self.command
        self.clone.side_effect = self.copy_fixture

    def copy_fixture(self, source, project):
        self.assertEqual(source, self.source)
        self.project = project
        shutil.copytree(source, project)

    def command(self, argv, project, env, **kwargs):
        self.assertEqual(argv[0], self.binary)
        self.assertEqual(project, self.project)
        self.assertEqual(Path(env["NATIVEBUILD_HOME"]).parent, project.parent)
        self.assertEqual(env["PATH"], f"{self.node.parent}:/usr/bin:/bin")
        self.assertEqual(kwargs["interval"], 0.1)
        version = (project / self.marker).read_text().split('"')[1]
        edited = version == "nb-quick-v2"
        digest = hashlib.sha256(version.encode()).hexdigest()
        result = dict(returncode=0, stdout="", stderr="", samples=[], missed_samples=1, wall_ms=10)
        if argv[1] == "inspect":
            tasks = {name: dict(application=True, install=False, database=False, source_hash=digest,
                                approval=hashlib.sha256((name + version).encode()).hexdigest())
                     for name in ("build", "verify")}
            if self.failure == "db":
                tasks["verify"]["database"] = True
            self.tasks = tasks
            if not edited:
                self.old_token = tasks["build"]["approval"]
            return dict(result, stdout=json.dumps(dict(tasks=tasks)))
        task, token = argv[3], argv[5]
        verify = task == "verify"
        if token == self.old_token:
            self.assertTrue(edited and task == "build")
            return dict(result, returncode=1, stderr="other" if self.failure == "stale" else "Approval does not match")
        self.assertEqual(token, self.tasks[task]["approval"])
        self.assertEqual(argv[6:], ["--workers", "2"] if verify else [])
        stages = app.VERIFY_STAGES if verify else ("build",)
        run_id = 1 if verify else 2
        start = dict(task=task, source_hash=digest, status="running", run_id=run_id)
        tests = dict(total=6, passed=6, skipped=0, todo=0, failed=0, files=2, skipped_files=0, pending_suites=0,
                     identity_sha256="changed" if self.failure == "tests" else "d" * 64)
        details = dict(application=True, workers=2, tests=tests, cache_restored=edited, typecheck_cache_restored=False,
                       completed=dict.fromkeys(stages, True), durations_ms=dict.fromkeys(stages, 5))
        if self.failure == "stage":
            details["completed"]["lint"] = False
        end = dict(start, status="passed", checks=dict.fromkeys(stages, "passed"), details=details,
                   artifact=f"builds/{run_id}")
        out = Path(env["NATIVEBUILD_HOME"]) / end["artifact"]
        server = out / ".next/server"
        (server / "app").mkdir(parents=True)
        (out / ".next/static").mkdir()
        (out / "server.js").write_text("ok")
        (out / ".next/static/bundle.js").touch()
        (server / "app/page.js").touch()
        (server / "app-paths-manifest.json").write_text('{"/":"app/page.js"}')
        (server / "app" / f"{app.ROUTE}.body").write_text("old" if edited and self.failure == "body" else version)
        stats = dict(dict.fromkeys(PHASES, 0), total_ns=0, children=5 if verify else 1)
        return dict(result, stdout=json.dumps(start) + "\n" + json.dumps(end), stderr=TRACE + json.dumps(stats),
                    samples=[dict(cpu_pct=50 if verify else 80, rss_bytes=2**20)], wall_ms=150)

    def test_isolated_edit_rejects_old_build_approval_and_serves_both_versions(self):
        report = app.run(self.binary, self.source)
        self.fixture.validate.assert_called_once_with(self.source)
        self.assertFalse(self.project.parent.exists())
        self.assertIn("nb-quick-v1", (self.source / self.marker).read_text())
        self.assertEqual([call.args[2] for call in self.probe_export.call_args_list],
                         [hashlib.sha256(s).hexdigest() for s in (b"nb-quick-v1", b"nb-quick-v2")])
        self.assertEqual(report["measured_ms"], 330)
        self.assertEqual(report["usage"]["cpu_pct"], dict(low=50, median=65, peak=80))
        self.assertEqual((report["sample_count"], report["missed_samples"], report["unsampled_commands"]), (2, 5, 3))
        self.assertTrue(report["stale_approval_rejected"])

    def test_refuses_untrusted_inputs_and_wrong_results(self):
        self.fixture.validate.side_effect = ValueError("untrusted")
        with self.assertRaisesRegex(ValueError, "untrusted"):
            app.run(self.binary, self.source)
        self.measure.assert_not_called()
        self.fixture.validate.side_effect = None
        for failure, reason in (("db", "isolated"), ("tests", "test paths"), ("stage", "lint"),
                                ("stale", "approval"), ("body", "nb-quick-v2")):
            with self.subTest(failure=failure), self.assertRaisesRegex(RuntimeError, reason):
                self.failure = failure
                app.run(self.binary, self.source)

    def pinned_tools(self):
        self.node.parent.mkdir(parents=True)
        self.node.touch()
        npm = self.node.parent / "npm-cli.js"
        npm.touch()
        (npm.parents[1] / "package.json").write_text('{"name":"npm","version":"11.0.0"}')
        self.fixture.NODE_VERSION = "26.12.1"
        self.fixture.executable.return_value = npm
        (self.source / "package.json").write_text("{}")
        (self.source / "node_modules/next").mkdir(parents=True)
        (self.source / "node_modules/next/package.json").write_text('{"version":"16.5.1"}')
        return dict(node=self.node, npm=npm)

    def verification_trial(self):
        tests = dict(total=6, passed=6, skipped=0, failed=0, todo=0, files=2,
                     pending_suites=0, skipped_files=0, identity_sha256="d" * 64)
        rows = [dict(pair=i, runner=name, http_verified=True, reused=False, workspace_cache_present=i > 1,
                     wall_ms=100, inspect_ms=1, total_ms=101, result={"tests": dict(tests)},
                     samples=[dict(cpu_pct=33, rss_bytes=1024)], inspect_samples=[], unsampled=["lint"],
                     missed_samples=1, inspect_missed_samples=2)
                for i, names in enumerate((("npm", "nativebuild", "node"), ("node", "nativebuild", "npm")), 1)
                for name in names]
        return dict(task="verify-in-place", runs=rows, interval_ms=100, node="v26.12.1")

    def test_three_way_smoke_requires_every_http_probe_and_the_exact_six_tests(self):
        tools = self.pinned_tools()
        trial = self.verification_trial()
        rows = trial["runs"]
        with patch("quick_app.quick_verification", return_value=trial) as invoke:
            report = app.compare(self.binary, self.source, in_place=True)
            invoke.assert_called_once_with(self.binary, self.project, self.project.parent, tools)
            self.assertEqual(report["http_checks"], 6)
            self.assertEqual(report["tests_per_run"], 6)
            self.assertEqual(report["edited"]["node"]["missed_samples"], 3)
            self.assertEqual(report["edited"]["node"]["unsampled_commands"], 1)
            self.assertEqual(report["first"]["nativebuild"]["usage"]["cpu_pct"]["peak"], 33)
            self.assertFalse(self.project.parent.exists())
            rows[4]["reused"] = True
            with self.assertRaisesRegex(RuntimeError, "fresh build"):
                app.compare(self.binary, self.source, in_place=True)
            rows[4]["reused"] = False
            rows[2]["http_verified"] = False
            with self.assertRaisesRegex(RuntimeError, "HTTP"):
                app.compare(self.binary, self.source, in_place=True)
            rows[2]["http_verified"] = True
            rows[-1]["result"]["tests"]["identity_sha256"] = "0" * 64
            with self.assertRaisesRegex(RuntimeError, "test paths"):
                app.compare(self.binary, self.source, in_place=True)

    def test_in_place_reports_only_numeric_typecheck_clocks_and_keeps_older_cli_totals(self):
        self.pinned_tools()
        trial = self.verification_trial()
        for row in trial["runs"]:
            row["stages_ms"] = dict(typecheck=30, build=40, private="/private/checkout")
            row["trace"] = "/private/trace"
            if row["runner"] != "npm":
                row["typecheck_timings_ms"] = dict(typegen=0.125, tsc=29.875)
                if row["runner"] == "nativebuild":
                    row["typecheck_timings_ms"].update(validate=0, restore=0, publish=0.25, handoff=2.5)
        with patch("quick_app.quick_verification", return_value=trial):
            report = app.compare(self.binary, self.source, in_place=True)
            self.assertNotIn("private", json.dumps(report))
            for phase in ("first", "edited"):
                self.assertEqual(report[phase]["npm"]["typecheck_ms"], 30)
                self.assertNotIn("typecheck_timings_ms", report[phase]["npm"])
                self.assertEqual(report[phase]["node"]["typecheck_timings_ms"], dict(typegen=0.125, tsc=29.875))
                self.assertEqual(report[phase]["nativebuild"]["typecheck_timings_ms"],
                                 dict(typegen=0.125, tsc=29.875, validate=0, restore=0, publish=0.25, handoff=2.5))
            for row in trial["runs"]:
                if row["runner"] == "nativebuild":
                    del row["typecheck_timings_ms"]
            older = app.compare(self.binary, self.source, in_place=True)
            self.assertEqual(older["edited"]["nativebuild"]["typecheck_ms"], 30)
            self.assertNotIn("typecheck_timings_ms", older["edited"]["nativebuild"])
            for clocks in (dict(typegen=1, tsc=29, private=3), dict(typegen="/private/path", tsc=29)):
                trial["runs"][2]["typecheck_timings_ms"] = clocks
                with self.assertRaises(ValueError):
                    app.compare(self.binary, self.source, in_place=True)

    def test_paired_builds_pin_node_and_keep_inspection_and_http_proof(self):
        tools = self.pinned_tools()
        npm = tools["npm"]
        name = "build"

        def paired(argv, project, env, **kwargs):
            route, = (p for p in (project / "app").glob("nb-measure-*") if p.name != app.ROUTE)
            version = (route / "version.ts").read_text().split('"')[1]
            source = hashlib.sha256(version.encode()).hexdigest()
            token = "token-" + source
            row = dict(returncode=0, wall_ms=10, samples=[], missed_samples=1, stdout="", stderr="")
            if argv[1] == "inspect":
                task = dict(application=True, install=False, database=False, source_hash=source, approval=token)
                return dict(row, stdout=json.dumps(dict(tasks={name: task})))
            if argv[0] == str(self.node):
                self.assertEqual(argv[1:], [str(npm), "run", "build"])
                out = project / ".next/standalone"
            else:
                self.assertEqual(argv, [str(self.binary), "run", ".", name, "--approve", token])
                run = 1 + int(version.split()[-1])
                start = dict(status="running", task=name, run_id=run, source_hash=source)
                end = dict(start, status="passed", elapsed_ms=120, artifact=f"builds/{run}",
                           checks=dict(build="passed"), details=dict(prepare_ms=10, cache_restored=run > 1))
                if name == "build-reuse-compiler":
                    end["details"]["swc_restored"] = run > 1 and self.failure != "compiler"
                if self.failure == "cache":
                    end["details"]["cache_restored"] = False
                if self.failure == "source":
                    end["source_hash"] = "stale"
                row["stdout"] = json.dumps(start) + "\n" + json.dumps(end)
                row["stderr"] = TRACE + json.dumps(dict(dict.fromkeys(PHASES, 0), total_ns=0, children=1))
                out = Path(env["NATIVEBUILD_HOME"]) / end["artifact"]
            server = out / ".next/server/app"
            server.mkdir(parents=True, exist_ok=True)
            (server / f"{route.name}.body").write_text(version)
            return dict(row, wall_ms=150, samples=[dict(cpu_pct=50, rss_bytes=1000)])

        with patch("measure_app.verification_tools", side_effect=lambda _: dict(tools)), patch("measure_app.measure", paired), \
                patch("measure_app.subprocess.check_output", return_value="v26.12.1"), \
                patch("measure_app.build", return_value=dict(routes={"a": "x"}, public={})), \
                patch("measure_app.probe_export") as probe:
            report = app.compare(self.binary, self.source)
            self.assertEqual(probe.call_count, 4)
            self.assertFalse(self.project.parent.exists())
            for phase in ("first", "edited"):
                self.assertEqual(report[phase]["npm"]["total_ms"], 150)
                row = report[phase]["nativebuild"]
                self.assertEqual((row["total_ms"], row["missed_samples"], row["unsampled_commands"]), (160, 2, 1))
                self.assertNotIn("samples", row)
            self.assertEqual(report["task"], "build")
            self.failure = "cache"
            with self.assertRaisesRegex(RuntimeError, "build cache"):
                app.compare(self.binary, self.source)
            name = "build-reuse-compiler"
            self.failure = None
            report = app.compare(self.binary, self.source, reuse_compiler=True)
            self.assertEqual(report["task"], name)
            self.assertNotIn("typecheck", json.dumps(report))
            self.assertIs(report["first"]["nativebuild"]["swc_restored"], False)
            self.assertIs(report["edited"]["nativebuild"]["swc_restored"], True)
            self.failure = "compiler"
            with self.assertRaisesRegex(RuntimeError, "SWC"):
                app.compare(self.binary, self.source, reuse_compiler=True)
            name = "build"
            self.failure = "source"
            with self.assertRaisesRegex(RuntimeError, "inspected source"):
                app.compare(self.binary, self.source)
            tools["node"] = self.binary
            with self.assertRaisesRegex(RuntimeError, "same Node"):
                app.compare(self.binary, self.source)
