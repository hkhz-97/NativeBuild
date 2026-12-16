import hashlib
import io
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from tools import prepare_workflow_node as runtime


class PrepareNodeTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.target = Path(work.name) / "target"
        self.node = self.target / f"workflow-node-{runtime.VERSION}" / "bin" / "node"
        self.archive = Path(work.name) / "node.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            for name in ("other", f"{runtime.DIST}/bin/node"):
                member = tarfile.TarInfo(name)
                member.size = 4
                tar.addfile(member, io.BytesIO(b"node"))

    def test_untrusted_archive_and_existing_conflicts(self):
        with self.assertRaisesRegex(ValueError, "Archive SHA-256"):
            runtime.prepare(self.target, self.archive)
        self.assertFalse(self.node.exists())
        self.node.write_bytes(b"keep")
        with self.assertRaises(ValueError):
            runtime.prepare(self.target, self.archive)
        self.assertEqual(self.node.read_bytes(), b"keep")
        self.node.unlink()
        self.node.symlink_to(self.archive)
        with self.assertRaises(ValueError):
            runtime.prepare(self.target, self.archive)
        self.assertTrue(self.node.is_symlink())

    @patch.object(runtime.subprocess, "run")
    def test_only_publish_a_verified_executable(self, codesign):
        with patch.multiple(runtime, NODE_SIZE=4, NODE_SHA256=hashlib.sha256(b"node").hexdigest(),
                            ARCHIVE_SHA256=hashlib.sha256(self.archive.read_bytes()).hexdigest()):
            codesign.side_effect = subprocess.CalledProcessError(1, "codesign")
            with self.assertRaises(subprocess.CalledProcessError):
                runtime.prepare(self.target, self.archive)
            self.assertEqual(list(self.node.parent.iterdir()), [])
            codesign.side_effect = None
            self.assertEqual(runtime.prepare(self.target, self.archive), self.node)
            self.assertEqual(self.node.read_bytes(), b"node")
            self.assertEqual(self.node.stat().st_mode & 0o777, 0o700)
            self.archive.unlink()
            self.assertEqual(runtime.prepare(self.target, self.archive), self.node)
            self.node.write_bytes(b"edit")
            with self.assertRaisesRegex(ValueError, "Executable SHA-256"):
                runtime.prepare(self.target, self.archive)
