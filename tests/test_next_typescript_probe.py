import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import next_typescript_probe as probe


SPAWN = b"        const child = (0, _crossspawn.default)(process.execPath, [\n"
CLOSE = b"        child.on('close', (code, signal)=>{\n"
LAUNCHER = SPAWN + b"            tscPath, ...args\n        ]);\n" + CLOSE + b"            finish();\n        });\n"


class TypeScriptProbeTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="nativebuild-quick-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.project = self.root / "app"
        self.launcher = self.project / "node_modules/next/dist/lib/typescript/runTypeScriptCli.js"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_bytes(LAUNCHER)

    def install(self):
        with patch.object(probe, "LAUNCHER_SHA256", hashlib.sha256(LAUNCHER).hexdigest()):
            probe.install_typescript_probe(self.project, self.root)

    def test_only_the_disposable_launcher_changes_and_only_once(self):
        self.install()
        source = self.launcher.read_bytes()
        self.assertEqual(source.count(b"process.hrtime.bigint()"), 2)
        _, middle, stop = source.split(b"process.hrtime.bigint()")
        self.assertIn(SPAWN, middle)
        self.assertIn(CLOSE, middle)
        self.assertIn(b"nativebuildTsc", stop)
        self.assertIn(b"finish();", stop)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(self.launcher.read_bytes(), source)

    def test_refuse_an_unknown_launcher_or_ambiguous_patch(self):
        with self.assertRaises(ValueError):
            probe.install_typescript_probe(self.project, self.root)
        for raw in (SPAWN, CLOSE, CLOSE + SPAWN, SPAWN + LAUNCHER, LAUNCHER + CLOSE):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                probe.instrument(raw)
        self.assertEqual(self.launcher.read_bytes(), LAUNCHER)

    def test_refuse_other_checkouts_and_linked_launchers(self):
        with patch.object(probe, "LAUNCHER_SHA256", hashlib.sha256(LAUNCHER).hexdigest()):
            with self.assertRaises(ValueError):
                probe.install_typescript_probe(self.project, self.root.parent)
            alias = self.root / "nativebuild-quick-alias"
            alias.symlink_to(self.root)
            with self.assertRaises(ValueError):
                probe.install_typescript_probe(alias / "app", alias)
        original = self.launcher.rename(self.root / "original")
        self.launcher.symlink_to(original)
        with self.assertRaises(ValueError):
            self.install()
        self.launcher.unlink()
        os.link(original, self.launcher)
        with self.assertRaises(ValueError):
            self.install()
        self.assertEqual(original.read_bytes(), LAUNCHER)
