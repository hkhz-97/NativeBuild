"""Simulate failed verification of the offline fixture without launching the tools."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from measure_scheduler import TRACE, PHASES
import verify_type_failure as failure


class FailureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        scripts = dict(lint="eslint --max-warnings=0", typecheck="next typegen && tsc --noEmit",
                       test="vitest run", build="next build")
        (self.project / "package.json").write_text(json.dumps(dict(scripts=scripts)))
        for file in ("next-env.d.ts", ".next/types/routes.d.ts"):
            path = self.project / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("export {}")
        self.commands = []
        self.seen = set()
        self.plan = dict(source_hash="hash", approval="grant")
        self.start = dict(task="verify-in-place", source_hash="hash", status="running", run_id=7)
        self.end = dict(self.start, status="failed", exit_code=2, artifact=None,
                        checks=dict(lint="passed", typecheck="failed", test="pending", build="pending"),
                        details=dict(application=True, in_place=True, workspace_cache_present=True,
                                     typecheck_cache_restored=True, stage="typecheck", completed=dict(lint=True),
                                     durations_ms=dict(lint=1, typecheck=2)))
        self.code = 2
        self.error = ("app/nb-measure-quick/version.ts(1,14): error TS2322: "
                      "Type 'number' is not assignable to type 'string'.\n")
        self.children = 3
        self.wait = 0

    def measure(self, command, cwd, env, *, timeout, interval, observe=None):
        self.commands.append([str(arg) for arg in command])
        native = command[0] == "cli"
        failed = native or command[-1] in ("typecheck", "--noEmit")
        stdout, stderr = "", ""
        if native:
            self.assertEqual(env["NATIVEBUILD_MEASURE_SCHEDULER"], "1")
            data = dict.fromkeys(PHASES, 0)
            data["wait_ns"] = self.wait
            stdout = json.dumps(self.start) + "\n" + json.dumps(self.end)
            stderr = self.error + TRACE + json.dumps(dict(data, total_ns=self.wait, children=self.children))
        elif failed:
            stdout = self.error
        if failed:
            stream = "stderr" if native else "stdout"
            observe("stdout" if native else "stderr", self.error.encode(), 1)
            observe(stream, self.error[:-2].encode(), 2)
            observe(stream, self.error[-2:].encode(), 3)
        return dict(stdout=stdout, stderr=stderr, wall_ms=5, returncode=self.code if failed else 0,
                    samples=[] if failed else [dict(elapsed_ms=2)], missed_samples=1)

    def invoke(self, name):
        with patch.object(failure.in_place, "measure", self.measure):
            return failure.run_failure("cli", "node", "npm", self.project, {}, 2, name, self.plan, self.seen, 60)

    def test_failed_verification_stops_before_tests_and_times_the_complete_diagnostic(self):
        for name, count in (("nativebuild", 1), ("npm", 2), ("node", 3)):
            with self.subTest(name=name):
                self.commands.clear()
                row = self.invoke(name)
                self.assertEqual(len(self.commands), count)
                self.assertEqual(row["wall_ms"], count * 5)
                self.assertEqual(row["first_error_ms"], count * 5 - 2)
                self.assertEqual(row["diagnostic"], self.error.strip())
                self.assertEqual(row["returncode"], 2)
                self.assertEqual(row["missed_samples"], count)
                self.assertEqual(len(row["unsampled"]), 1)
                self.assertEqual([s["elapsed_ms"] for s in row["samples"]], [2, 7][:count - 1])
                self.assertEqual(row["stages_ms"], dict(lint=1, typecheck=2) if name == "nativebuild"
                                 else dict(lint=5, typecheck=5 * (count - 1)))
                if name == "nativebuild":
                    self.assertEqual(self.commands[0], ["cli", "run", ".", "verify-in-place", "--approve",
                                                        "grant", "--workers", "2"])
                elif name == "npm":
                    self.assertEqual(self.commands, [["node", "npm", "run", s] for s in ("lint", "typecheck")])
                else:
                    self.assertEqual([c[-1] for c in self.commands], ["--max-warnings=0", "typegen", "--noEmit"])
        self.assertEqual(self.seen, {7})
        with self.assertRaises(ValueError):
            self.invoke("nativebuild")

    def test_reject_early_exit_wrong_type_duplicate_and_extra_diagnostics(self):
        original = self.error
        for error in ("", original.replace("number", "boolean"), original * 2, original + "error TS1234: extra\n"):
            self.error = error
            with self.subTest(error=error), self.assertRaises(ValueError):
                self.invoke("node")
        self.error = original
        for self.code in (0, 1, 3):
            with self.subTest(code=self.code), self.assertRaises(ValueError):
                self.invoke("npm")

    def test_reject_lock_wait_without_a_queue_field(self):
        self.wait = 123
        with self.assertRaisesRegex(ValueError, "scheduler wait"):
            self.invoke("nativebuild")

    def test_reject_unrelated_native_failures_artifacts_and_later_stages(self):
        for field, key, value in ((self.end, "source_hash", "stale"), (self.end, "artifact", "builds/7"),
                                  (self.end, "exit_code", 1), (self.end["checks"], "test", "passed"),
                                  (self.end["details"], "typecheck_cache_restored", False),
                                  (self.end["details"], "completed", dict(lint=True, test=True)),
                                  (self.end["details"], "durations_ms", dict(lint=1, typecheck=2, build=1))):
            with self.subTest(key=key), patch.dict(field, {key: value}), self.assertRaises(ValueError):
                self.invoke("nativebuild")
            self.assertFalse(self.seen)
        self.children = 4
        with self.assertRaises(ValueError):
            self.invoke("nativebuild")
