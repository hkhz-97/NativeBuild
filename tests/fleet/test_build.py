"""Compile the fleet cart in disposable projects with the locally prepared tools."""
from pathlib import Path
import subprocess
import tempfile
import unittest

import job
import measure


class BuildTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = job.ROOT / "target" / f"workflow-node-{measure.VERSION}" / "bin/node"
        if cls.node.resolve() != cls.node:
            raise unittest.SkipTest("Verified workflow Node is unavailable")
        try:
            measure.verify(cls.node)
            cls.files = {Path(name).name: job.read_mixed(job.ROOT, name, prepared=True)
                         for name in job.BUILD if name.startswith("typescript/")}
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            raise unittest.SkipTest("Verified workflow Node or quick-app TypeScript is unavailable") from error
        cls.files["typescript.cjs"] = cls.files.pop("typescript.js")
        cls.source = job.read_mixed(job.ROOT, "fixtures/fleet/build.mjs", prepared=True)

    def compile_cart(self, source):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            files = {**self.files, "build.mjs": source}
            for name, data in files.items():
                (project / name).write_bytes(data)
            result = subprocess.run(
                [self.node, "--input-type=module", "-e",
                 "import { evidence } from './build.mjs'; process.stdout.write(evidence);"],
                cwd=project, env=dict(HOME=directory, TMPDIR=directory, PATH="/usr/bin:/bin"),
                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            self.assertEqual({p.name for p in project.iterdir()}, set(files))
            for name, data in files.items():
                self.assertEqual((project / name).read_bytes(), data)
            return result

    def test_artifacts_match_across_fresh_projects(self):
        for _ in range(2):
            result = self.compile_cart(self.source)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, job.EVIDENCE["build"])

    def test_strict_null_check_blocks_emit(self):
        broken = self.source.replace(b"threshold: number = 4", b"threshold: number = null")
        result = self.compile_cart(broken)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"TS2322", result.stderr)
        self.assertEqual(result.stdout, b"")

    def test_incorrect_discount_blocks_evidence(self):
        broken = self.source.replace(b"? 90 : 100", b"? 80 : 100")
        result = self.compile_cart(broken)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"ERR_ASSERTION", result.stderr)
        self.assertEqual(result.stdout, b"")
