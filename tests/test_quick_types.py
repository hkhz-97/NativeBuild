"""Offline checks for the focused type check. No real Node, npm or application runs."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quick_types as types


@unittest.skipUnless(sys.platform == "darwin", "macOS type check")
class QuickTypes(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "app"
        probe = self.project / types.PROBE
        probe.parent.mkdir(parents=True)
        probe.write_text('export const version = "nb-quick-v1";\n')
        self.original = probe.stat()
        self.binary, self.node = self.root / "nativebuild", self.root / "bin/node"
        self.npm = self.root / "npm-package/bin/npm-cli.js"
        self.npm.parent.mkdir(parents=True)
        (self.npm.parents[1] / "package.json").write_text('{"name":"npm"}')
        self.fault = None
        self.runs = 0
        self.homes, self.temps = {}, set()

        @contextmanager
        def checkout(binary, source):
            yield self.binary, self.node, self.project, self.root

        direct = dict(typegen=["next", "typegen"], typecheck=["tsc", "--noEmit"])
        for attr, replacement in (("quick_app.checkout", checkout), ("quick_app.clone", shutil.copytree),
                                  ("quick_app.check_launchers", lambda project, names: None),
                                  ("direct_commands", lambda project: (direct, False)),
                                  ("quick_app.fixture.executable", lambda name: self.npm), ("measure", self.command)):
            mock = patch("quick_types." + attr, replacement)
            mock.start()
            self.addCleanup(mock.stop)

    def command(self, args, project, env, **kwargs):
        self.assertNotIn("NODE_COMPILE_CACHE", env)
        self.assertEqual(env["PATH"], f"{self.node.parent}:/usr/bin:/bin")
        self.assertEqual(self.homes.setdefault(project, env["HOME"]), env["HOME"])
        self.temps.add(env["TMPDIR"])
        probe = project / types.PROBE
        self.assertEqual(probe.stat().st_size, self.original.st_size)
        self.assertEqual(probe.stat().st_mtime_ns, self.original.st_mtime_ns)
        data = probe.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        failed = b"false" in data
        code = 2 if failed else 0
        diag = f"{types.PROBE}(1,14): error TS2322: Test error." if failed else ""
        result = dict(returncode=0, stdout="", stderr="", wall_ms=2, samples=[], missed_samples=1)
        if args[0] == self.binary:
            token = "0" * 64 if self.fault == "approval" else digest
            if args[1] == "inspect":
                task = dict(source_hash=digest, approval=token, install=False)
                return dict(result, stdout=json.dumps(dict(tasks=dict(typecheck=task))))
            self.assertEqual(args[1:], ("run", ".", "typecheck", "--approve", token))
            saved = Path(env["NATIVEBUILD_HOME"]) / "incremental/saved.tsbuildinfo"
            restored = saved.exists()
            if not failed or self.fault == "publish":
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_text(json.dumps(dict(fileNames=["./" + str(types.PROBE)], version=digest)))
            self.runs += 1
            start = dict(task="typecheck", source_hash=digest, status="running", run_id=self.runs)
            details = dict(native=self.fault == "compiler", incremental_restored=restored and self.fault != "cache",
                           typegen_ms=1, compiler_ms="private" if self.fault == "timer" else 5)
            status = "failed" if failed and self.fault != "status" else "passed"
            end = dict(start, status=status, exit_code=code, checks=dict(fast=status), details=details)
            return dict(result, returncode=code, stdout=json.dumps(start) + "\n" + json.dumps(end),
                        stderr=diag, samples=[dict(cpu_pct=91, rss_bytes=1024)], wall_ms=8)
        self.assertEqual(args[0], self.node)
        self.assertNotEqual(project, self.project)
        if args[1] == self.npm:
            self.assertEqual(args[2:], ("run", "typecheck"))
            self.assertEqual(env["npm_config_offline"], "true")
            if failed and self.fault == "disagree":
                diag += " Extra text."
        elif args[1] == "next":
            return result
        else:
            self.assertEqual(args[1:], ("tsc", "--noEmit"))
        return dict(result, returncode=code, stdout=diag)

    def test_three_disposable_copies_and_inspection_samples(self):
        report = types.run(self.binary, self.project, compare=True)
        self.assertEqual(self.runs, 3)
        self.assertEqual(len(set(self.homes.values())), 3)
        self.assertEqual(len(self.temps), 9)
        self.assertEqual(list(report["rows"]), ["cold", "error", "fixed"])
        for runners in report["rows"].values():
            row = runners["nativebuild"]
            self.assertEqual([row[k] for k in ("wall_ms", "inspect_ms", "total_ms")], [8, 2, 10])
            self.assertEqual(row["usage"]["cpu_pct"]["median"], 91)
            self.assertEqual((row["missed_samples"], row["unsampled_commands"]), (2, 1))
            self.assertEqual(runners["node"]["total_ms"], 4)
            self.assertEqual(runners["npm"]["total_ms"], 2)
        for private in (str(self.root), "run_id", "source_hash", "Test error", "approval"):
            self.assertNotIn(private, json.dumps(report))

    def test_native_guards(self):
        probe = self.project / types.PROBE
        initial = probe.read_bytes()
        for fault, expected in (("approval", "approval"), ("publish", "replaced successful"),
                                ("compiler", "Unexpected compiler"), ("cache", "incremental state"),
                                ("status", "fresh type check"), ("timer", "timing")):
            with self.subTest(fault=fault):
                self.fault = fault
                with self.assertRaisesRegex(ValueError, expected):
                    types.run(self.binary, self.project)
                for name in ("state", "nativebuild-home"):
                    shutil.rmtree(self.root / name)
                probe.write_bytes(initial)
                self.original = probe.stat()

    def test_rejects_different_diagnostic_text(self):
        self.fault = "disagree"
        with self.assertRaisesRegex(ValueError, "disagreed"):
            types.run(self.binary, self.project, compare=True)

    def test_rejects_missing_extra_or_unrelated_diagnostics(self):
        expected = f"{types.PROBE}(1,14): error TS2322: Test error."
        for text in ("", expected + "\nerror TS2300: duplicate", expected.replace("version", "route")):
            with self.assertRaises(ValueError):
                types.outcome([dict(stdout=text, stderr="", returncode=2)], "error")
