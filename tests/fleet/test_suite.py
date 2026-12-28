"""Check deterministic cart evidence and reject incomplete or failed Node test runs."""
from pathlib import Path
import subprocess
import tempfile
import unittest

import job
import measure


class CartSuiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.node = job.ROOT / "target" / f"workflow-node-{measure.VERSION}" / "bin/node"
        if cls.node.resolve() != cls.node:
            raise unittest.SkipTest("Verified workflow Node is unavailable")
        try:
            measure.verify(cls.node)
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            raise unittest.SkipTest("Verified workflow Node is unavailable") from error

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name)
        self.suite = self.project / "suite.mjs"
        self.cart = self.project / "cart.mjs"
        for name in job.SUITE:
            data = job.read_mixed(job.ROOT, name, prepared=True)
            (self.project / Path(name).name).write_bytes(data)
        (self.project / "notes.test.mjs").write_text('throw new Error("Unrelated test discovered");')
        (self.project / "entry.mjs").write_text(
            'import { evidence } from "./suite.mjs";\nprocess.stdout.write(evidence);\n')

    def invoke(self):
        before = set(self.project.iterdir())
        result = subprocess.run([self.node, "entry.mjs"], cwd=self.project, env={},
                                capture_output=True, timeout=10)
        self.assertEqual(set(self.project.iterdir()), before)
        return result

    def test_identical_evidence_on_separate_launches(self):
        for _ in range(2):
            result = self.invoke()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, b"")
            self.assertEqual(result.stdout, job.EVIDENCE["suite"])

    def assert_rejected(self):
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"AssertionError", result.stderr)

    def test_rejects_broken_cart_or_shipping_and_failed_child(self):
        source = self.cart.read_text()
        for fault in [source.replace(">= 5000", "> 5000"),
                      source.replace("price * quantity", "price"),
                      source + "\nprocess.exitCode = 7;"]:
            self.assertNotEqual(source, fault)
            self.cart.write_text(fault)
            self.assert_rejected()

    def test_rejects_skipped_missing_duplicate_or_unexpected_results(self):
        source = self.suite.read_text()
        for mutation in ['test.skip(name,', 'if (name !== "empty cart") test(name,',
                         'test("duplicate",', 'test(name + " changed",']:
            with self.subTest(mutation=mutation):
                modified = source.replace("test(name,", mutation)
                self.assertNotEqual(source, modified)
                self.suite.write_text(modified)
                self.assert_rejected()


if __name__ == "__main__":
    unittest.main()
