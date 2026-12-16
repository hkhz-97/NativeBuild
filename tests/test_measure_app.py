import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from measure_app import check_vitest_results, measure_pairs, vitest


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


class VerificationComparison(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        for package in ("next", "vitest"):
            directory = self.root / "node_modules" / package
            directory.mkdir(parents=True)
            (directory / "package.json").write_text('{"version":"1.0.0"}')
        self.args = SimpleNamespace(task="verify-threads", workers=3, runs=1, profile=None,
                                    binary=self.root / "cli", edit_asset=False, edit_route=False)
        self.args.binary.touch()
        self.plan = dict(approval="ok", application=True, database=False)
        self.commands = []
        self.overrides = {}
        self.stale = False
        self.status = dict.fromkeys(("lint", "typecheck", "test", "build"), "passed")

    def measure(self, argv, project, env, **kwargs):
        self.commands.append((argv, env))
        stdout = ""
        if argv[1] == "inspect":
            stdout = json.dumps({"tasks": {self.args.task: self.plan}})
        elif argv[0] == "npm":
            if argv[2] == "test":
                start = time.time_ns() // 10**6
                file = dict(name=str(project / "a.test.ts"), status="passed",
                            assertionResults=[dict(status="passed", fullName="private title")])
                output = Path(next(a.split("=", 1)[1] for a in argv if a.startswith("--outputFile.json=")))
                output.write_text(json.dumps(dict(startTime=start, success=True, numFailedTestSuites=0,
                                                  numTotalTests=1, numPassedTests=1, numFailedTests=0,
                                                  numPendingTests=0, numTodoTests=0, numPendingTestSuites=0,
                                                  testResults=[file])))
                self.counts = vitest(output, start, project)
            if argv[2] == "build":
                (project / ".next").mkdir(exist_ok=True)
                marker = project / ".next/BUILD_ID"
                marker.write_text("current")
                if self.stale:
                    os.utime(marker, (1, 1))
        else:
            details = dict(tests={**self.counts, **self.overrides}, prepare_ms=10, workers=3,
                           pool="threads" if self.args.task == "verify-threads" else "forks",
                           durations_ms=dict.fromkeys(self.status, 20), completed=dict.fromkeys(self.status, True))
            stdout = json.dumps(dict(status="passed", task=self.args.task, run_id=1, artifact="builds/1",
                                     elapsed_ms=120, details=details, checks=self.status))
        return dict(stdout=stdout, stderr="", wall_ms=150, returncode=0,
                    samples=[dict(elapsed_ms=100, cpu_pct=50, rss_bytes=2048)])

    def run_pair(self, *outputs):
        with patch("measure_app.measure", self.measure), patch("measure_app.subprocess.check_output", return_value="v1"), \
                patch("measure_app.build", side_effect=outputs or [dict(routes={"a": "x"}, public={})] * 2), \
                patch("builtins.print"):
            return measure_pairs(self.args, self.root, self.root)

    def test_refuses_custom_or_database_verify_before_any_run(self):
        for plan in [dict(application=False, database=False), dict(application=True, database=True), {}]:
            self.plan = dict(plan, approval="ok")
            with self.assertRaisesRegex(RuntimeError, "non-database"):
                self.run_pair()
        self.assertEqual([cmd[1] for cmd, _ in self.commands], ["inspect"] * 3)

    def test_threaded_workflow_times_each_command_and_keeps_test_flags_local(self):
        result = self.run_pair()
        npm = [(cmd, env) for cmd, env in self.commands if cmd[0] == "npm"]
        self.assertEqual([cmd[2] for cmd, _ in npm], ["lint", "typecheck", "test", "build"])
        self.assertEqual([i for i, (_, env) in enumerate(npm) if "NODE_COMPILE_CACHE" in env], [2])
        self.assertTrue({"--isolate", "--pool=threads", "--maxWorkers=3"}.issubset(npm[2][0]))
        self.assertEqual(self.commands[-2][0][-2:], ["--workers", "3"])
        direct, native = result["runs"]
        self.assertEqual(direct["wall_ms"], 600)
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


if __name__ == "__main__":
    unittest.main()
