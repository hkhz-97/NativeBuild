from copy import deepcopy
import hashlib
from itertools import permutations
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from benchmark_log import TRUSTED_MARKER, record_trusted
from measure_in_place import (ROUTE, RUNNERS, TASK, compare, direct_commands, main, prepare, published,
                              quick_verification, reference_verify, summarize)
from measure_mixed import InvalidTrial
from measure_scheduler import PHASES, TRACE


def events(edit, source, **details):
    start = dict(task=TASK, source_hash=source, run_id=edit + 1, status="running")
    end = dict(start, status="passed", checks=dict(build="passed"), artifact=f"builds/{edit + 1}",
               details=dict({"in_place": True, "workspace_cache_present": edit > 0}, **details))
    times = dict.fromkeys(PHASES, 0)
    times.update(children=1, cleanup_ns=3000000, execute_ns=5000000, total_ns=8000000)
    return json.dumps(start) + "\n" + json.dumps(end), TRACE + json.dumps(times)


class InPlaceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source = self.root / "source"
        (source / "src/app").mkdir(parents=True)
        modules = source / "node_modules"
        (modules / "next/dist/bin").mkdir(parents=True)
        (modules / "next/dist/bin/next").touch()
        (modules / "next/package.json").write_text('{"version":"16.5.1"}')
        (modules / ".bin").mkdir()
        (modules / ".bin/next").symlink_to("../next/dist/bin/next")
        self.tools = dict(node=self.root / "node", npm=self.root / "bin/npm")
        (self.root / "bin").mkdir()
        (self.root / "package.json").write_text('{"version":"11.0.0"}')
        for path in self.tools.values():
            path.touch()
        for name, tool in (("tsc", "typescript/bin/tsc"), ("vitest", "vitest/vitest.mjs"),
                           ("eslint", "eslint/bin/eslint.js")):
            (modules / tool).parent.mkdir(parents=True, exist_ok=True)
            (modules / tool).touch()
            (modules / ".bin" / name).symlink_to("../" + tool)
        self.args = SimpleNamespace(verify=False, workers=2, warm=False, disposable=source, binary=self.root / "cli", runs=3, npm_compile_cache=False)
        self.args.binary.write_text("cli")
        self.order = []
        self.direct = []
        self.failure = None

    def enable_node(self, extended=True):
        self.args.verify = self.args.include_node = True
        self.args.runs = 7
        scripts = (dict(lint="eslint --max-warnings=0", test="vitest run --project unit",
                        typecheck="next typegen && NODE_OPTIONS=--max-old-space-size=4096 tsc --noEmit",
                        build="next build --turbopack") if extended else
                   dict(lint="eslint", typecheck="next typegen && tsc --noEmit", test="vitest run", build="next build"))
        (self.args.disposable / "package.json").write_text(json.dumps(dict(scripts=scripts)))
        return scripts

    def fake_measure(self, command, project, env, **kwargs):
        self.assertEqual(kwargs["interval"], 0.1)
        self.assertEqual(kwargs["timeout"], self.timeout)
        name = project.parent.name
        version = (project / "src/app" / ROUTE / "version.ts").read_text().split('"')[1]
        source_hash = hashlib.sha256(version.encode()).hexdigest()
        edit = int(version.split()[-1])
        approval = f"{name}-{edit}"
        task_name = "verify-in-place" if self.args.verify else TASK
        if self.args.warm:
            edit = sum(item[0] == name for item in self.order)
        stdout = stderr = ""
        if command[1] == "inspect":
            source = "different" if self.failure == "input" and name == "npm" else source_hash
            if self.failure == "node-input" and name == "node":
                source = "other"
            if self.failure == "node-mutated" and name == "node" and (project / ".next/BUILD_ID").exists():
                source = "mutated"
            task = dict(application=True, source_hash=source, approval=approval,
                        database=self.failure == "db", install=self.failure == "install",
                        in_place=self.failure != "isolated")
            stdout = json.dumps(dict(tasks={task_name: task}))
            duration, cpu = 110, 30
        else:
            self.order.append((name, edit))
            native = name == "nativebuild"
            direct = name == "node"
            if direct:
                self.assertEqual(command[0], self.tools["node"])
                tool = str(command[1].relative_to(project / "node_modules"))
                self.direct.append(([tool, *command[2:]], env.get("NODE_OPTIONS")))
                stage = command[2] if tool == "next/dist/bin/next" else {
                    "eslint/bin/eslint.js": "lint", "typescript/bin/tsc": "typecheck", "vitest/vitest.mjs": "test"}[tool]
            elif not native:
                self.assertEqual(command[:3], [self.tools["node"], self.tools["npm"], "run"])
                stage = command[3]
            if self.args.npm_compile_cache and not native:
                self.assertEqual(env["NODE_COMPILE_CACHE"], str(project / ".next/cache/nativebuild-node"))
            else:
                self.assertNotIn("NODE_COMPILE_CACHE", env)
            if native:
                expected = ["run", ".", task_name, "--approve", approval]
                if self.args.verify:
                    expected += ["--workers", "2"]
                self.assertEqual(command[1:], expected)
                self.assertEqual(env["NATIVEBUILD_MEASURE_SCHEDULER"], "1")
                stdout, stderr = events(edit, source_hash)
                if self.args.verify:
                    start, end = map(json.loads, stdout.splitlines())
                    start["task"] = end["task"] = task_name
                    checks = ("lint", "typecheck", "test", "build")
                    end["checks"] = dict.fromkeys(checks, "passed")
                    end["details"].update(workers=3 if self.failure == "workers" else 2,
                                          typecheck_cache_restored=edit > 0 and self.failure != "cache",
                                          completed=dict.fromkeys(checks, True),
                                          durations_ms=dict.fromkeys(checks, 3), tests=dict(self.counts))
                    if self.failure == "test":
                        end["checks"]["test"] = "pending"
                    if self.failure == "identity":
                        end["details"]["tests"]["identity_sha256"] = "stale"
                    stdout = json.dumps(start) + "\n" + json.dumps(end)
                    if self.failure != "child":
                        stderr = stderr.replace('"children": 1', '"children": 5')
            elif self.args.verify and stage != "build":
                self.assertIn(stage, ("lint", "typecheck", "typegen", "test"))
                if stage == "typegen" and self.failure != "node-types":
                    (project / "next-env.d.ts").write_text("ok")
                    (project / ".next/types").mkdir(parents=True, exist_ok=True)
                    (project / ".next/types/routes.d.ts").write_text("ok")
                if stage == "test":
                    self.assertIn("--maxWorkers=2", command)
                    output = Path(next(a.split("=", 1)[1] for a in command[3:] if a.startswith("--outputFile.json=")))
                    self.assertFalse(output.exists())
                    now = time.time_ns() // 10**6
                    if direct and self.failure == "node-stale":
                        now -= 5000
                    title = "other" if direct and self.failure == "node-identity" else "test"
                    file = dict(name=str(project / "a.test.ts"), status="passed",
                                assertionResults=[dict(status="passed", fullName=title)])
                    output.write_text(json.dumps(dict(startTime=now, success=True, numFailedTestSuites=0,
                                                      numTotalTestSuites=1, numPassedTestSuites=1,
                                                      numTotalTests=1, numPassedTests=1, numFailedTests=0,
                                                      numPendingTests=0, numTodoTests=0, numPendingTestSuites=0,
                                                      testResults=[file])))
                    from measure_app import vitest
                    if not direct:
                        self.counts = vitest(output, now, project)
                return dict(returncode=int(direct and self.failure == "node-tsc" and stage == "typecheck"),
                            wall_ms=100, stdout="", stderr="", missed_samples=1,
                            samples=[] if direct and stage == "lint" else [dict(elapsed_ms=10, cpu_pct=8, rss_bytes=2**20)])
            else:
                if not direct:
                    self.assertEqual(command, [self.tools["node"], self.tools["npm"], "run", "build"])
                self.assertNotIn("NATIVEBUILD_MEASURE_SCHEDULER", env)
            (project / ".next/cache").mkdir(parents=True, exist_ok=True)
            (project / ".next/BUILD_ID").write_text("new")
            server = project / ".next/server"
            (server / "app").mkdir(parents=True, exist_ok=True)
            (server / "app/page.js").touch()
            (server / "app-paths-manifest.json").write_text('{"/":"app/page.js"}')
            (project / ".next/static").mkdir(exist_ok=True)
            (project / ".next/static/bundle.js").touch()
            (project / "public").mkdir(exist_ok=True)
            mismatch = self.failure == "asset" or direct and self.failure == "node-asset"
            (project / "public/foo").write_text(name if mismatch else "same")
            standalone = project / ".next/standalone"
            (standalone / ".next/server/app").mkdir(parents=True, exist_ok=True)
            (standalone / "server.js").write_text("ok")
            if direct and self.failure == "node-response":
                version = "old"
            (standalone / ".next/server/app" / f"{ROUTE}.body").write_text(version)
            if native:
                out = Path(env["NATIVEBUILD_HOME"]) / "builds" / str(edit + 1)
                shutil.copytree(standalone, out)
                for entry in ("public", ".next/server", ".next/static"):
                    shutil.copytree(project / entry, out / entry, dirs_exist_ok=True)
                if self.failure == "stale":
                    (out / ".next/server/app" / f"{ROUTE}.body").write_text("old")
            duration, cpu = (200 if native else 300) + (1000 if not edit else 0), 150
        return dict(returncode=0, wall_ms=duration, stdout=stdout, stderr=stderr, missed_samples=2,
                    samples=[dict(elapsed_ms=10, cpu_pct=cpu, rss_bytes=cpu * 2**20)])

    def trial(self, *, short=False):
        self.timeout = 60 if short else 1200
        def clone(source, project):
            shutil.copytree(source, project, symlinks=True)

        report = {}
        with tempfile.TemporaryDirectory(dir=self.root) as scratch, \
                patch("measure_in_place.shutil.which", side_effect=self.tools.get), \
                patch("measure_in_place.clone", side_effect=clone), \
                patch("measure_in_place.subprocess.check_output", return_value="v26.12.1"), \
                patch("measure_in_place.measure", side_effect=self.fake_measure), patch("builtins.print"):
            if short:
                return quick_verification(self.args.binary, self.args.disposable, Path(scratch), self.tools)
            compare(self.args, Path(scratch), report)
        return report

    def test_short_verification_uses_both_versions_and_all_three_tools_without_recording(self):
        self.enable_node()
        self.args.npm_compile_cache = True
        with patch("measure_in_place.probe_export") as probe:
            report = self.trial(short=True)
        self.assertEqual(probe.call_count, 6)
        self.assertNotIn("summary", report)
        self.assertEqual([r["runner"] for r in report["runs"]],
                         ["npm", "nativebuild", "node", "node", "nativebuild", "npm"])
        self.assertTrue(all(r["http_verified"] for r in report["runs"]))
        self.assertEqual(len({r["response_sha256"] for r in report["runs"]}), 2)
        for failure in ("isolated", "install", "db", "node-asset", "node-identity"):
            with self.subTest(failure=failure), patch("measure_in_place.probe_export"), \
                    self.assertRaises((InvalidTrial, RuntimeError)):
                self.failure = failure
                self.trial(short=True)

    def test_short_verification_rejects_other_executables_before_launch(self):
        with patch("measure_in_place.shutil.which", side_effect=self.tools.get), \
                patch("measure_in_place.measure") as invoke, self.assertRaisesRegex(InvalidTrial, "pinned"):
            quick_verification(self.args.binary, self.args.disposable, self.root,
                               dict(self.tools, node=self.args.binary))
        invoke.assert_not_called()

    def test_balanced_clones_and_paired_edits_include_inspection_but_exclude_cold_start(self):
        self.args.runs = 25
        report = self.trial()
        self.assertNotIn("node_comparisons", report)
        self.assertEqual(self.order[:6], [("npm", 0), ("nativebuild", 0), ("nativebuild", 1),
                                          ("npm", 1), ("npm", 2), ("nativebuild", 2)])
        self.assertEqual(len(set(self.order)), 50)
        self.assertFalse((self.args.disposable / ".next").exists())
        self.assertEqual(report["summary"]["first"]["npm"]["total_ms"]["median"], 1300)
        edited = report["summary"]["edited"]["nativebuild"]
        self.assertEqual(edited["total_ms"]["median"], 310)
        self.assertEqual(edited["phases_ms"]["cleanup"]["median"], 3)
        self.assertEqual(edited["usage_total"]["cpu_pct"], dict(low=30, median=90, peak=150))
        self.assertEqual(edited["usage_total"]["count"], 48)
        self.assertEqual(edited["usage"]["count"], 24)
        self.assertEqual(report["comparisons"]["total_delta_ms"]["median_ci95"], [10, 10])
        self.assertEqual(report["comparisons"]["wall_delta_ms"]["median"], -100)

    def test_verify_requires_five_children_and_all_checks_on_every_edit(self):
        for failure, error in (("workers", "worker"), ("test", "complete"), ("child", "five"),
                               ("db", "database"), ("identity", "test paths"), ("cache", "typecheck"), (None, None)):
            with self.subTest(failure=failure):
                self.args.verify = True
                self.args.workers = 2
                self.args.npm_compile_cache = True
                self.failure = failure
                self.order.clear()
                if error:
                    with self.assertRaisesRegex((InvalidTrial, RuntimeError), error):
                        self.trial()
                else:
                    report = self.trial()
                    self.assertEqual(len(report["runs"]), self.args.runs * 2)
                    self.assertTrue(all(r["result"]["tests"]["passed"] == 1 for r in report["runs"]))
                    self.assertEqual(report["runs"][0]["stages_ms"]["typecheck"], 100)
                    self.assertEqual(report["runs"][1]["stages_ms"]["typecheck"], 3)
                    self.assertEqual(report["runs"][0]["wall_ms"], 1600)

    def verification_row(self, **details):
        checks = ("lint", "typecheck", "test", "build")
        stdout, stderr = events(0, "source", workers=2, typecheck_cache_restored=False,
                                completed=dict.fromkeys(checks, True), durations_ms=dict.fromkeys(checks, 3),
                                tests={}, **details)
        start, end = map(json.loads, stdout.splitlines())
        start["task"] = end["task"] = "verify-in-place"
        end["checks"] = dict.fromkeys(checks, "passed")
        row = {}
        published(row, json.dumps(start) + "\n" + json.dumps(end), stderr.replace('"children": 1', '"children": 5'),
                  self.root, "source", False, set(), workers=2)
        return row

    def test_native_typecheck_timings_preserve_precision_and_allow_older_cli(self):
        self.assertNotIn("typecheck_timings_ms", self.verification_row())
        timings = dict(typegen=500_000, tsc=2_000_001, validate=3, restore=0, publish=10_000, handoff=100)
        row = self.verification_row(typecheck_timings_ns=timings)
        self.assertEqual(row["typecheck_timings_ms"], dict(typegen=0.5, tsc=2.000001, validate=0.000003,
                                                          restore=0, publish=0.01, handoff=0.0001))
        self.assertEqual(row["stages_ms"]["typecheck"], 3)

    def test_native_typecheck_timings_reject_malformed_values(self):
        timings = dict(typegen=1, tsc=2, validate=3, restore=4, publish=5, handoff=6)
        for invalid in (None, [], dict(typegen=1, tsc=2), dict(timings, extra=0), dict(timings, validate=-1),
                        dict(timings, typegen=True), dict(timings, publish=1.0), dict(timings, tsc="2")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(InvalidTrial, "typecheck timings"):
                self.verification_row(typecheck_timings_ns=invalid)

    def test_vitest_clocks_are_optional_and_bounded_by_the_test_stage(self):
        self.assertNotIn("vitest_timings_ms", self.verification_row())
        clocks = dict(vitest=3_000_001, recheck=999_998, report=0)
        row = self.verification_row(vitest_timings_ns=clocks)
        self.assertEqual(row["vitest_timings_ms"], dict(vitest=3.000001, recheck=0.999998, report=0))
        for bad in (None, [], dict(vitest=1), dict(clocks, extra=0), dict(clocks, report=-1),
                    dict(clocks, report=True), dict(clocks, vitest=1.0), dict(clocks, report=1),
                    dict(clocks, report=2)):
            with self.subTest(bad=bad), self.assertRaisesRegex(InvalidTrial, "Vitest timings"):
                self.verification_row(vitest_timings_ns=bad)
        with self.assertRaisesRegex(InvalidTrial, "Vitest timings"):
            published({}, *events(0, "source", vitest_timings_ns=clocks), self.root, "source", False, set())

    def test_direct_node_keeps_separate_typecheck_clocks_and_npm_only_the_total(self):
        self.enable_node()
        measure = self.fake_measure

        def timed(command, project, env, **kwargs):
            result = measure(command, project, env, **kwargs)
            if command[-1] == "typegen":
                result["wall_ms"] = 42.375
            elif command[-1] == "--noEmit":
                result["wall_ms"] = 158.25
            return result

        with patch.object(self, "fake_measure", timed):
            npm, native, node = self.trial()["runs"][:3]
        self.assertNotIn("typecheck_timings_ms", npm)
        self.assertNotIn("typecheck_timings_ms", native)
        self.assertEqual(node["typecheck_timings_ms"], dict(typegen=42.375, tsc=158.25))
        self.assertEqual(node["stages_ms"]["typecheck"], 200.625)
        self.assertEqual(node["wall_ms"], 1700.625)

    def test_unchanged_inputs_keep_a_separate_warm_summary(self):
        self.args.warm = True
        report = self.trial()
        self.assertIn("warm", report["summary"])
        self.assertNotIn("edited", report["summary"])
        self.assertEqual(len({r["source_hash"] for r in report["runs"]}), 1)

    def test_reference_verification_matches_isolated_threads_only_on_request(self):
        self.enable_node()
        project = self.args.disposable
        output = self.root / "tests.json"
        node, npm = self.tools["node"], self.tools["npm"]

        def run_test(run, project, command, env):
            return run(command, env)

        for direct in (False, True):
            for threads, native_imports in ((False, False), (True, False), (True, True)):
                result = dict(wall_ms=10, samples=[]), "", ""
                with self.subTest(direct=direct, threads=threads, native_imports=native_imports), \
                        patch("measure_in_place.npm_verify", side_effect=run_test), \
                        patch("measure_in_place.vitest", return_value={}), \
                        patch("measure_in_place.invoke", return_value=result) as invoke:
                    row = reference_verify(node, npm, project, {}, 2, output, direct=direct, threads=threads,
                                           native_imports=native_imports)
                    runner = ([node, project / "node_modules/vitest/vitest.mjs", "run", "--project", "unit"]
                              if direct else [node, npm, "run", "test", "--"])
                    flags = ["--maxWorkers=2", "--reporter=default", "--reporter=json", f"--outputFile.json={output}"]
                    if threads:
                        flags.extend(["--pool=threads", "--isolate"])
                    if native_imports:
                        flags.append("--experimental.viteModuleRunner=false")
                    self.assertEqual(invoke.call_args.args[0], runner + flags)
                    self.assertEqual(row.get("pool"), "threads" if threads else None)
                    self.assertIs(row.get("native_imports"), True if native_imports else None)

    def test_native_imports_require_threads_before_launching_references(self):
        for direct in (False, True):
            with self.subTest(direct=direct), patch("measure_in_place.invoke") as invoke:
                with self.assertRaisesRegex(InvalidTrial, "threads"):
                    reference_verify("node", "npm", self.args.disposable, {}, 2, self.root / "tests.json",
                                     direct=direct, native_imports=True)
                invoke.assert_not_called()

    def test_direct_node_balances_six_edits_and_preserves_flags_and_measurements(self):
        self.enable_node()
        self.args.npm_compile_cache = True
        report = self.trial()
        self.assertTrue(report["include_node"])
        names = [r["runner"] for r in report["runs"]]
        self.assertEqual(names[:3], ["npm", "nativebuild", "node"])
        self.assertCountEqual([tuple(names[i:i+3]) for i in range(3, len(names), 3)], permutations(names[:3]))
        self.assertEqual(len(self.direct), 35)
        self.assertEqual(self.direct[:3], [(["eslint/bin/eslint.js", "--max-warnings=0"], None),
                                           (["next/dist/bin/next", "typegen"], None),
                                           (["typescript/bin/tsc", "--noEmit"], "--max-old-space-size=4096")])
        self.assertEqual(self.direct[3][0][:-1], ["vitest/vitest.mjs", "run", "--project", "unit", "--maxWorkers=2",
                                                 "--reporter=default", "--reporter=json"])
        self.assertIsNone(self.direct[3][1])
        self.assertEqual(self.direct[4], (["next/dist/bin/next", "build", "--turbopack"], None))
        first = report["runs"][2]
        self.assertEqual(first["stages_ms"]["typecheck"], 200)
        self.assertEqual([s["elapsed_ms"] for s in first["samples"]], [110, 210, 310, 410])
        self.assertEqual(first["unsampled"], ["lint"])
        edited = report["summary"]["edited"]
        self.assertEqual(edited["node"]["usage"]["missed_samples"], 36)
        self.assertEqual(edited["node"]["unsampled_commands"], 6)
        self.assertEqual(edited["nativebuild"]["usage_total"]["missed_samples"], 24)
        self.assertEqual(report["comparisons"]["total_delta_ms"]["median"], -290)
        paired = report["node_comparisons"]
        self.assertEqual(paired["total_delta_ms"]["median"], -390)
        self.assertEqual(paired["wall_delta_ms"]["median"], -500)
        self.assertEqual(paired["usage_delta"]["cpu_pct"]["median"]["median"], 142)
        self.assertEqual(paired["usage_total_delta"]["rss_bytes"]["median"]["median"], 89 * 2**20)

    def test_direct_warm_unmodified_scripts_and_no_compile_cache(self):
        self.enable_node(extended=False)
        self.args.warm = True
        report = self.trial()
        self.assertEqual(len({r["source_hash"] for r in report["runs"]}), 1)
        self.assertEqual(report["summary"]["warm"]["node"]["wall_ms"]["count"], 6)
        self.assertEqual(self.direct[0][0], ["eslint/bin/eslint.js"])
        self.assertTrue(all(heap is None for _, heap in self.direct))
        self.assertEqual(self.direct[3][0][2], "--maxWorkers=2")
        self.assertEqual(self.direct[4][0], ["next/dist/bin/next", "build"])

    def test_direct_rejects_unsupported_scripts_and_hooked_stages(self):
        scripts = self.enable_node()
        for change in (dict(test="vitest run --project other"), dict(lint="eslint --fix"),
                       dict(typecheck="tsc --noEmit"), dict(build="next build --webpack"),
                       dict(pretest="extra"), dict(postbuild="change")):
            with self.subTest(change=change), self.assertRaisesRegex(InvalidTrial, "Unsupported direct"):
                (self.args.disposable / "package.json").write_text(json.dumps(dict(scripts={**scripts, **change})))
                direct_commands(self.args.disposable)

    def test_direct_rejects_changed_inputs_test_identities_types_stale_export_and_failure(self):
        self.enable_node()
        for failure, reason in (("node-input", "source trees"), ("node-identity", "test paths"),
                                ("node-mutated", "approved inputs"), ("node-stale", "stale"),
                                ("node-asset", "public assets"),
                                ("node-types", "generated Next types"), ("node-response", "response"),
                                ("node-tsc", "exited 1")):
            with self.subTest(failure=failure), self.assertRaisesRegex((InvalidTrial, RuntimeError), reason):
                self.failure = failure
                self.trial()

    def test_direct_build_only_matches_script_flags_and_all_orderings(self):
        for command, options in (("next build", []), ("next build --turbopack", ["--turbopack"])):
            with self.subTest(command=command):
                self.args.runs = 7
                self.args.include_node = True
                self.args.npm_compile_cache = bool(options)
                self.direct.clear()
                (self.args.disposable / "package.json").write_text(json.dumps(dict(scripts={"build": command})))
                report = self.trial()
                self.assertEqual(self.direct, [(["next/dist/bin/next", "build", *options], None)] * 7)
                sequence = [r["runner"] for r in report["runs"]]
                self.assertEqual(len(sequence), 21)
                self.assertEqual(len({tuple(sequence[i:i + 3]) for i in range(3, 21, 3)}), 6)
                self.assertEqual(report["node_comparisons"]["total_delta_ms"]["median"], 10)
                self.assertNotIn("tests", report["runs"][2]["result"])

    def test_direct_build_only_rejects_lifecycle_and_different_outputs(self):
        self.enable_node()
        self.args.verify = False
        for failure, reason in (("node-response", "response"), ("node-asset", "public assets")):
            with self.subTest(failure=failure), self.assertRaisesRegex(InvalidTrial, reason):
                self.failure = failure
                self.trial()
        self.failure = None
        self.order.clear()
        (self.args.disposable / "package.json").write_text(
            json.dumps(dict(scripts={"build": "next build", "postbuild": "extra"})))
        with self.assertRaisesRegex(InvalidTrial, "Unsupported direct"):
            self.trial()
        self.assertEqual(self.order, [])

    def test_direct_requires_complete_cycles(self):
        args = ["measure_in_place", "--binary", str(self.args.binary), "--disposable", str(self.args.disposable),
                "--output", str(self.root / "private.json"), "--include-node"]
        for options in (["--runs", "3"], ["--verify", "--runs", "5"]):
            with patch.object(sys, "argv", args + options), patch("sys.stderr"), self.assertRaises(SystemExit):
                main()
        self.assertFalse((self.root / "private.json").exists())
        self.args.include_node = True
        with self.assertRaisesRegex(InvalidTrial, "groups of six"):
            self.trial()
        self.assertEqual(self.order, [])

    def test_matched_cache_is_opt_in_for_npm(self):
        self.args.npm_compile_cache = True
        self.assertTrue(self.trial()["npm_compile_cache"])

    def recording(self, *, verify=True):
        self.enable_node()
        self.args.verify = self.args.npm_compile_cache = verify
        self.args.warm = not verify
        self.args.probe_http = True
        self.args.record = "homebrew"
        self.args.runs = 7 if verify else 25
        self.history = self.root / "benchmarks.md"
        self.history.write_text(TRUSTED_MARKER + "\nEarlier results\n")
        with patch("measure_in_place.probe_export"):
            return self.trial()

    def test_seed_shuffles_edits_separately_from_balanced_runner_blocks(self):
        self.enable_node()
        self.args.runs = 13
        self.args.probe_http = True
        self.args.order_seed = 0
        with patch("measure_in_place.probe_export"):
            report = self.trial()
            repeat = self.trial()
        self.assertEqual(report["order_seed"], 0)
        rows = report["runs"]
        self.assertEqual(rows, repeat["runs"])
        expected = [0, 7, 10, 4, 6, 8, 2, 12, 11, 3, 1, 5, 9]
        orders = []
        for pair, edit in enumerate(expected, 1):
            group = rows[3 * (pair - 1):3 * pair]
            digest = hashlib.sha256(f"NativeBuild route {edit:08d}".encode()).hexdigest()
            self.assertTrue(all(r["pair"] == pair and r["edit"] == edit and r["response_sha256"] == digest
                                for r in group))
            orders.append(tuple(r["runner"] for r in group))
        self.assertEqual(orders[0], RUNNERS + ("node",))
        self.assertNotEqual(orders[1:7], orders[7:])
        for block in (orders[1:7], orders[7:]):
            self.assertCountEqual(block, permutations(orders[0]))

    def test_seed_rejects_unsupported_modes_before_execution(self):
        self.enable_node()
        self.args.order_seed = 0
        for changes in (dict(include_node=False), dict(warm=True), dict(probe_http=False),
                        dict(order_seed=True), dict(order_seed=-1)):
            with self.subTest(changes=changes), patch.dict(vars(self.args), {"probe_http": True, **changes}), \
                    self.assertRaisesRegex(InvalidTrial, "--order-seed"):
                self.trial()
        self.assertEqual(self.order, [])

    def test_seeded_record_validates_schedule_edit_response_and_source(self):
        self.args.order_seed = 0
        report = self.recording()
        plain = self.history.read_text()

        def reverse_runners(report):
            report["runs"][3:6] = report["runs"][3:6][::-1]

        for mutate in (lambda r: r.pop("order_seed"), lambda r: r.update(order_seed=None),
                       lambda r: r.update(order_seed=False), lambda r: r.update(order_seed=-1),
                       lambda r: r.update(order_seed=1), lambda r: r.update(order_seed="0"),
                       lambda r: r.update(order_seed=0.0), lambda r: r.update(warm=True),
                       lambda r: r["runs"][0].update(edit=False), lambda r: r["runs"][3].pop("edit"),
                       lambda r: r["runs"][3].update(edit=1),
                       reverse_runners, lambda r: r["runs"][0].update(pair=True),
                       lambda r: r["runs"][3].update(response_sha256=r["runs"][6]["response_sha256"]),
                       lambda r: r["runs"][4].update(source_hash=r["runs"][7]["source_hash"])):
            invalid = deepcopy(report)
            mutate(invalid)
            with self.assertRaises(ValueError):
                record_trusted(invalid, "homebrew", self.history)
        self.assertEqual(self.history.read_text(), plain)
        record_trusted(report, "homebrew", self.history)
        self.assertIn("seed 0", self.history.read_text())

    def test_record_saves_private_json_first_then_only_trusted_aggregates_once(self):
        report = self.recording()
        report["runs"][0]["private"] = str(self.root / "secret-project")
        output = self.root / "private.json"
        argv = ["measure_in_place", "--binary", str(self.args.binary), "--disposable", str(self.args.disposable),
                "--verify", "--include-node", "--probe-http", "--npm-compile-cache", "--runs", "7",
                "--output", str(output), "--record", "homebrew"]

        def publish(data, build):
            self.assertEqual(json.loads(output.read_text()), data)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            record_trusted(data, build, self.history)

        with patch.object(sys, "argv", argv), patch("os.path.lexists", return_value=False), patch("builtins.print"), \
                patch("measure_in_place.compare", side_effect=lambda args, work, data: data.update(report)), \
                patch("benchmark_log.record_trusted", side_effect=publish) as append:
            main()
            append.assert_called_once()
        record_trusted(report, "homebrew", self.history)
        log = self.history.read_text()
        self.assertEqual(log.count("### "), 1)
        for expected in ("Earlier results", "2 Vitest workers", "all runners", "First · npm", "6 edited · Direct Node",
                         "24 / 36 | 6", "-290.0 ms against npm", "-390.0 ms against direct Node"):
            self.assertIn(expected, log)
        for private in ("secret-project", str(self.root), report["runs"][0]["source_hash"], "95% CI"):
            self.assertNotIn(private, log)

    def test_record_separates_first_export_from_edited_medians(self):
        report = self.recording()
        for row in report["runs"]:
            if row["runner"] == "nativebuild":
                row["phases_ms"]["publish"] = 42 if row["pair"] == 1 else row["pair"]
        summarize(report, RUNNERS + ("node",))
        record_trusted(report, "homebrew", self.history)
        log = self.history.read_text()
        self.assertIn("| NativeBuild round | Inspect | Prepare | Execute | Publish export | Cleanup |", log)
        self.assertIn("| First | 110.00 | 0.00 | 5.00 | 42.00 | 3.00 |", log)
        self.assertIn("| 6 edited | 110.00 | 0.00 | 5.00 | 4.50 | 3.00 |", log)

    def test_record_separates_vitest_child_checks_and_report(self):
        report = self.recording()
        record_trusted(report, "homebrew", self.history)
        self.assertNotIn("Test stage", self.history.read_text())
        for row in report["runs"]:
            if row["runner"] == "nativebuild":
                # A child clock can exceed the truncated stage time by less than 1 ms.
                child = 3.649999 if row["pair"] == 1 else row["pair"] / 4
                row["vitest_timings_ms"] = dict(vitest=child, recheck=0.25, report=0.1)
        record_trusted(report, "homebrew", self.history)
        log = self.history.read_text()
        self.assertIn("| First · NativeBuild | 3.000 | 3.650 | 0.250 | 0.100 | 0.000 |", log)
        self.assertIn("| 6 edited · NativeBuild | 3.000 | 1.125 | 0.250 | 0.100 | 1.525 |", log)
        self.assertIn("| 6 edited · Direct Node | 100.000 | 100.000 | — | — | — |", log)
        self.assertIn("| 6 edited · npm | 100.000 | — | — | — | — |", log)

    def test_record_rejects_malformed_or_misplaced_vitest_clocks(self):
        report = self.recording()
        clocks = dict(vitest=2, recheck=0.25, report=0.1)
        for row in report["runs"]:
            if row["runner"] == "nativebuild":
                row["vitest_timings_ms"] = clocks
        original = self.history.read_text()
        for bad in (None, [], dict(vitest=1), dict(clocks, unknown=0), dict(clocks, recheck=-1),
                    dict(clocks, vitest=True), dict(clocks, report=float("nan")),
                    dict(vitest=3.5, recheck=0.25, report=0.25), dict(clocks, vitest=4)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                invalid = deepcopy(report)
                invalid["runs"][1]["vitest_timings_ms"] = bad
                record_trusted(invalid, "homebrew", self.history)
        for index in (0, 1, 2):
            invalid = deepcopy(report)
            if index == 1:
                del invalid["runs"][index]["vitest_timings_ms"]
            else:
                invalid["runs"][index]["vitest_timings_ms"] = clocks
            with self.subTest(index=index), self.assertRaises(ValueError):
                record_trusted(invalid, "homebrew", self.history)
        self.assertEqual(self.history.read_text(), original)

    def test_record_rejects_vitest_clocks_on_builds(self):
        build = self.recording(verify=False)
        build["runs"][1]["vitest_timings_ms"] = dict(vitest=2, recheck=0.25, report=0.1)
        with self.assertRaises(ValueError):
            record_trusted(build, "homebrew", self.history)

    def test_record_uses_repeat_positions_and_counts_strict_wins_on_paired_totals(self):
        report = self.recording()
        times = {"nativebuild": [910, 920, 932, 940, 950, 965],
                 "npm": [900, 940, 932, 930, 980, 965],
                 "node": [900, 930, 950, 965, 950, 970]}
        for row in report["runs"][3:]:
            row["total_ms"] = times[row["runner"]][row["pair"] - 2]
            row["wall_ms"] = row["total_ms"] - row["inspect_ms"]
        summarize(report, RUNNERS + ("node",))
        record_trusted(report, "homebrew", self.history)
        log = self.history.read_text()
        self.assertIn("6 edited rounds (2 per position)", log)
        self.assertIn("| npm | 948.5 | 955.0 | 920.0 | 2/6 | 2/6 |", log)
        self.assertIn("| Direct Node | 932.5 | 940.0 | 960.0 | 4/6 | 1/6 |", log)
        self.assertIn("| NativeBuild | 935.0 | 937.5 | 936.0 | — | — |", log)
        self.assertIn("| npm | 2/3 | -20.0 | 0/3 | +0.0 |", log)
        self.assertIn("| Direct Node | 2/3 | -5.0 | 2/3 | -18.0 |", log)

    def test_record_warm_build_keeps_both_confidence_intervals_and_cache_label(self):
        record_trusted(self.recording(verify=False), "standalone", self.history)
        log = self.history.read_text()
        self.assertIn("Trusted build", log)
        self.assertIn("NativeBuild only", log)
        self.assertIn("24 warm · NativeBuild", log)
        self.assertIn("24 warm rounds (8 per position)", log)
        self.assertIn("| 24 warm | 110.00 | 0.00 | 5.00 | 0.00 | 3.00 |", log)
        self.assertIn("| Direct Node | 300.0 | 300.0 | 300.0 | 0/24 | 0/24 |", log)
        self.assertIn("| Direct Node | 0/12 | +10.0 | 0/12 | +10.0 |", log)
        self.assertEqual(log.count("95% CI +10.0 to +10.0 ms"), 2)

    def test_record_rejects_invalid_phase_clocks_even_with_matching_summaries(self):
        report = self.recording()
        original = self.history.read_text()
        for changes in (dict(publish=-1), dict(publish=True), dict(prepare=float("inf")),
                        dict(other=199), dict(unexpected=1)):
            invalid = deepcopy(report)
            for row in invalid["runs"]:
                if row["runner"] == "nativebuild":
                    row["phases_ms"].update(changes)
            summarize(invalid, RUNNERS + ("node",))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                record_trusted(invalid, "homebrew", self.history)
        self.assertEqual(self.history.read_text(), original)

    def test_record_rejects_bad_evidence_before_history_changes(self):
        report = self.recording()
        original = self.history.read_text()
        for mutate in (lambda r: r.update(failure="partial"), lambda r: r.update(npm="private text"),
                       lambda r: r.update(workers=4), lambda r: r.update(npm_compile_cache=False),
                       lambda r: r["runs"].pop(), lambda r: r["runs"].reverse(),
                       lambda r: r["runs"][0].update(http_verified=False),
                       lambda r: r["runs"][1].update(reused=True),
                       lambda r: r["runs"][1].pop("phases_ms"),
                       lambda r: r["runs"][1]["phases_ms"].pop("publish"),
                       lambda r: r["runs"][0].update(phases_ms=r["runs"][1]["phases_ms"]),
                       lambda r: r["summary"]["edited"]["nativebuild"]["phases_ms"]["publish"].update(median=7),
                       lambda r: r["runs"][2].update(isolated_cache=False),
                       lambda r: r["runs"][3].update(workspace_cache_present=False),
                       lambda r: r["runs"][3].update(response_sha256=r["runs"][0]["response_sha256"]),
                       lambda r: r["runs"][1]["result"]["tests"].update(identity_sha256="b" * 64),
                       lambda r: r["runs"][0].update(source_hash="a" * 64),
                       lambda r: r["runs"][0].update(output_sha256="b" * 64),
                       lambda r: r["runs"][1].update(missed_samples=-1),
                       lambda r: r["runs"][0]["samples"][0].update(cpu_pct=float("nan")),
                       lambda r: r["comparisons"]["total_delta_ms"].update(median=-999)):
            invalid = deepcopy(report)
            mutate(invalid)
            with self.assertRaises(ValueError):
                record_trusted(invalid, "homebrew", self.history)
        self.assertEqual(self.history.read_text(), original)

    def test_record_requires_the_direct_reference_and_http_before_execution(self):
        args = ["measure_in_place", "--binary", str(self.args.binary), "--disposable", str(self.args.disposable),
                "--output", str(self.root / "private.json"), "--record", "standalone"]
        for flag in ("--include-node", "--probe-http"):
            with patch.object(sys, "argv", args + [flag]), patch("sys.stderr"), self.assertRaises(SystemExit):
                main()
        self.assertFalse((self.root / "private.json").exists())

    def test_rejects_mismatched_inputs_assets_and_stale_exports(self):
        for failure, reason in (("input", "source trees"), ("asset", "public assets"), ("stale", "response")):
            self.failure = failure
            with self.assertRaisesRegex(InvalidTrial, reason):
                self.trial()

    def test_partial_report_is_private_and_never_overwritten(self):
        output = self.root / "private.json"
        argv = ["measure_in_place", "--binary", str(self.args.binary),
                "--disposable", str(self.args.disposable), "--output", str(output)]
        with patch.object(sys, "argv", argv), patch("os.path.lexists", return_value=False), \
                patch("measure_in_place.compare", side_effect=InvalidTrial("private details")) as run:
            with self.assertRaises(InvalidTrial):
                main()
            with self.assertRaises(FileExistsError):
                main()
            run.assert_called_once()
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(output.read_text()), dict(task=TASK, rounds=25, failure="InvalidTrial"))

    def test_verify_rejects_cached_vitest_transforms_before_either_runner(self):
        self.args.verify = True
        cached = self.args.disposable / "node_modules/.vitest-cache"
        cached.mkdir()
        (cached / "previous.js").touch()
        with self.assertRaisesRegex(RuntimeError, "Vitest"):
            self.trial()
        self.assertEqual(self.order, [])

    def test_verify_rejects_existing_typecheck_state_before_either_runner(self):
        self.args.verify = True
        project = self.args.disposable
        (project / "node_modules/vendor.tsbuildinfo").touch()
        (project / "src/app/tsconfig.tsbuildinfo").touch()
        with self.assertRaisesRegex(RuntimeError, "tsbuildinfo"):
            self.trial()
        self.assertEqual(self.order, [])
        (project / "src/app/tsconfig.tsbuildinfo").unlink()
        self.trial()

    def test_http_probe_checks_both_trusted_exports_and_stops_on_mismatch(self):
        self.args.probe_http = True
        with patch("measure_in_place.probe_export", create=True) as probe:
            report = self.trial()
            self.assertEqual(probe.call_count, 6)
            self.assertTrue(all(r["http_verified"] for r in report["runs"]))
            self.assertEqual([call.args[2] for call in probe.call_args_list],
                             [r["response_sha256"] for r in report["runs"]])
            probe.side_effect = RuntimeError("wrong host")
            with self.assertRaisesRegex(RuntimeError, "wrong host"):
                self.trial()

    def test_rejects_warm_source_or_unverified_event(self):
        (self.args.disposable / ".next").mkdir()
        with self.assertRaisesRegex(InvalidTrial, "fresh disposable"):
            prepare(self.args.disposable, self.root / "test")
        for override in (dict(in_place=False), dict(cache_restored=False), dict(modules_ms=1),
                         dict(workspace_cache_present=True), dict(reused_from_run_id=3)):
            with self.assertRaisesRegex(InvalidTrial, "in-place execution"):
                published({}, *events(0, "source", **override), self.root, "source", False, set())
        for source, seen in (("changed", set()), ("source", {1})):
            with self.assertRaisesRegex(InvalidTrial, "fresh published"):
                published({}, *events(0, "source"), self.root, source, False, seen)
