"""Use disposable homes only. No runtime, external account or SSH session is needed."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import runtime_store as store


def digest(data):
    return hashlib.sha256(data).hexdigest()


class RuntimeStoreTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name).resolve()
        self.cache = store.cache_directory(self.home)
        self.src = self.workspace()
        self.dst = self.workspace()

    def workspace(self):
        return Path(tempfile.mkdtemp(dir=self.home))

    def put(self, data, name="node"):
        tool = self.src / name
        tool.write_bytes(data)
        tool.chmod(0o700)
        store.publish(self.cache, self.src, name, digest(data))

    def get(self, data, name="node"):
        return store.restore(self.cache, self.dst, name, digest(data))

    def test_only_two_private_slots_and_independent_executable_copies(self):
        self.assertEqual(self.cache, self.home / "Library/Caches/NativeBuildFleet-v1")
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o700)
        for name in ("node", "nativebuild"):
            self.assertFalse(self.get(b"fresh", name))
            self.put(b"stale", name)
            self.assertFalse(self.get(b"fresh", name))
            self.assertFalse((self.dst / name).exists())
            self.put(b"fresh", name)
            self.assertTrue(self.get(b"fresh", name))
            copy, slot = self.dst / name, self.cache / name
            self.assertEqual(copy.read_bytes(), b"fresh")
            self.assertEqual(stat.S_IMODE(copy.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(slot.stat().st_mode), 0o600)
            copy.write_bytes(b"edited")
            self.assertEqual(slot.read_bytes(), b"fresh")
            with self.assertRaises(FileExistsError):
                self.get(b"fresh", name)
            self.assertEqual(copy.read_bytes(), b"edited")
        self.assertEqual({p.name for p in self.cache.iterdir()}, {"node", "nativebuild"})

    def test_corruption_and_size_limit_leave_no_partial_executable(self):
        self.put(b"expected")
        slot = self.cache / "node"
        with patch.object(store, "MAX_TOOL_BYTES", 8):
            for contents in (b"tampered", b"", b"expected!"):
                slot.write_bytes(contents)
                self.assertFalse(self.get(b"expected"))
                self.assertFalse((self.dst / "node").exists())
            with self.assertRaises(ValueError):
                self.put(b"too large")
        self.put(b"repaired")
        self.assertTrue(self.get(b"repaired"))

    def test_failed_publication_preserves_previous_slot_and_removes_staging(self):
        self.put(b"old")
        (self.src / "node").write_bytes(b"new")
        with self.assertRaises(ValueError):
            store.publish(self.cache, self.src, "node", digest(b"other"))
        with patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.put(b"new")
        self.assertTrue(self.get(b"old"))
        self.assertEqual(list(self.cache.iterdir()), [self.cache / "node"])

    def test_invalid_identity_is_rejected_before_use(self):
        for name, value in (("../node", digest(b"x")), ("worker.py", digest(b"x")),
                            ("node", "0" * 63), ("node", "F" * 64), ("node", None)):
            for operation in (store.restore, store.publish):
                with self.assertRaises(ValueError):
                    operation(self.cache, self.src, name, value)

    def test_no_links_special_files_or_unsafe_permissions(self):
        self.put(b"original")
        slot = self.cache / "node"
        victim = self.home / "victim"
        victim.write_bytes(b"original")
        victim.chmod(0o600)
        for create in (lambda: slot.symlink_to(victim), lambda: os.link(victim, slot),
                       lambda: os.mkfifo(slot, mode=0o600), lambda: slot.touch(mode=0o644)):
            slot.unlink()
            create()
            if slot.is_file() and not slot.samefile(victim):
                slot.chmod(0o644)
            with self.assertRaises(ValueError):
                self.get(b"original")
            with self.assertRaises(ValueError):
                self.put(b"replacement")
            self.assertEqual(victim.read_bytes(), b"original")
        slot.unlink()
        tool = self.src / "node"
        tool.unlink()
        tool.symlink_to(victim)
        with self.assertRaises(ValueError):
            store.publish(self.cache, self.src, "node", digest(b"original"))

    def test_reject_unsafe_directories_and_changed_owner(self):
        self.cache.chmod(0o755)
        with self.assertRaises(ValueError):
            store.cache_directory(self.home)
        self.cache.chmod(0o700)
        with patch.object(os, "getuid", return_value=os.getuid() + 1), self.assertRaises(ValueError):
            self.get(b"original")
        self.cache.parent.chmod(0o777)
        with self.assertRaises(ValueError):
            store.cache_directory(self.home)
        self.cache.parent.chmod(0o755)
        self.assertEqual(store.cache_directory(self.home), self.cache)
        library = self.home / "Library"
        moved = self.home / "Moved"
        library.rename(moved)
        library.symlink_to(moved)
        with self.assertRaises(OSError):
            store.cache_directory(self.home)
        with self.assertRaises(OSError):
            self.get(b"original")

    def test_concurrent_replacements_and_readers_never_mix_versions(self):
        def run(index):
            root = self.workspace()
            tool = root / "node"
            data = bytes([index]) * 4096
            tool.write_bytes(data)
            tool.chmod(0o700)
            cache = store.cache_directory(self.home)
            store.publish(cache, root, "node", digest(data))
            tool.unlink()
            if store.restore(cache, root, "node", digest(data)):
                self.assertEqual(tool.read_bytes(), data)
            else:
                self.assertFalse(tool.exists())

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(run, range(16)))
        self.assertEqual(list(self.cache.iterdir()), [self.cache / "node"])
        self.assertIn((self.cache / "node").read_bytes(), [bytes([i]) * 4096 for i in range(16)])
