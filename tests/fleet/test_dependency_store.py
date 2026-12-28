"""Exercise the dependency slot using synthetic bytes and disposable homes."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import hashlib
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

import dependency_store as store
import runtime_store


def digest(data):
    return hashlib.sha256(data).hexdigest()


class DependencyStoreTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.home = Path(area.name).resolve()
        self.cache = store.cache_directory(self.home)
        self.slot = self.cache / "quick-app.tar"

    def put(self, data):
        with tempfile.TemporaryFile(dir=self.home) as source:
            source.write(data)
            store.publish(self.cache, source, digest(data), len(data))
            self.assertEqual(source.tell(), 0)

    def get(self, data):
        with tempfile.TemporaryFile(dir=self.home) as target:
            hit = store.restore(self.cache, target, digest(data), len(data))
            self.assertEqual(target.tell(), 0)
            self.assertEqual(target.read(), data if hit else b"")
            return hit

    def test_single_private_slot_separate_from_runtime_and_working_copy(self):
        self.assertEqual(self.cache, self.home / "Library/Caches/NativeBuildFleetDeps-v1")
        self.assertEqual(stat.S_IMODE(self.cache.stat().st_mode), 0o700)
        self.assertEqual(list(self.cache.parent.iterdir()), [self.cache])
        runtime = runtime_store.cache_directory(self.home)
        (runtime / "node").write_bytes(b"untouched")
        data = b"x" * store.CHUNK + b"end"
        self.assertFalse(self.get(data))
        self.put(data)
        self.assertEqual(stat.S_IMODE(self.slot.stat().st_mode), 0o600)
        self.assertEqual(list(self.cache.iterdir()), [self.slot])
        self.assertEqual(list(runtime.iterdir()), [runtime / "node"])
        self.assertEqual((runtime / "node").read_bytes(), b"untouched")
        with tempfile.TemporaryFile(dir=self.home) as target:
            self.assertTrue(store.restore(self.cache, target, digest(data), len(data)))
            target.write(b"changed")
            self.assertTrue(self.get(data))
            self.put(b"replacement")
            target.seek(0)
            self.assertEqual(target.read(), b"changed" + data[7:])

    def test_stale_empty_and_oversized_content_leave_empty_target(self):
        self.put(b"correct")
        for data in (b"corrupt", b"", b"correct!"):
            self.slot.write_bytes(data)
            self.assertFalse(self.get(b"correct"))
            self.assertEqual(self.slot.read_bytes(), data)
        self.put(b"correct")
        self.assertTrue(self.get(b"correct"))

    def test_removed_directory_is_a_miss(self):
        self.cache.rmdir()
        self.assertFalse(self.get(b"archive"))
        self.assertFalse(self.cache.exists())

    def test_snapshot_releases_descriptor_if_stream_creation_fails(self):
        self.put(b"archive")
        fdopen = os.fdopen
        for failing_mode in ("rb", "r+b"):
            failed = []

            def open_stream(fd, mode, **kwargs):
                if mode == failing_mode:
                    failed.append(fd)
                    raise OSError("interrupted")
                return fdopen(fd, mode, **kwargs)

            def clone(source, folder, name, flags):
                fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
                os.close(fd)
                return 0

            with self.subTest(mode=failing_mode), patch.object(os, "fdopen", open_stream), \
                    patch.object(store, "_fclonefileat", clone), self.assertRaisesRegex(OSError, "interrupted"):
                with store.snapshot(self.cache, self.home, digest(b"archive"), 7):
                    self.fail("Opened invalid snapshot")
            self.assertEqual(len(failed), 1)
            with self.assertRaises(OSError) as exc:
                os.fstat(failed[0])
            self.assertEqual(exc.exception.errno, errno.EBADF)
            self.assertTrue(self.get(b"archive"))

    @unittest.skipIf(store._fclonefileat is None, "fclonefileat unavailable")
    def test_native_snapshot_is_unlinked_private_and_independent(self):
        data = b"x" * store.CHUNK + b"end"
        self.put(data)
        with patch.object(store, "_copy", wraps=store._copy) as copy:
            with store.snapshot(self.cache, self.home, digest(data), len(data)) as (payload, hit):
                if copy.called:
                    self.skipTest("Temporary filesystem does not support clones")
                self.assertTrue(hit)
                self.assertEqual(payload.read(), data)
                info = os.fstat(payload.fileno())
                self.assertEqual(info.st_nlink, 0)
                self.assertEqual(stat.S_IMODE(info.st_mode), 0o600)
                payload.seek(0)
                payload.write(b"changed")
                payload.flush()
                self.assertEqual(self.slot.read_bytes(), data)
            self.assertTrue(payload.closed)
        self.assertEqual(list(self.home.iterdir()), [self.home / "Library"])

    def test_snapshot_misses_are_empty_writable_and_skip_oversized_clones(self):
        with patch.object(store, "_fclonefileat") as clone:
            for content in (None, b"", b"large"):
                if content is not None:
                    self.slot.write_bytes(content)
                    self.slot.chmod(0o600)
                with store.snapshot(self.cache, self.home, digest(b"good"), 4) as (payload, hit):
                    self.assertFalse(hit)
                    self.assertEqual(payload.read(), b"")
                    payload.write(b"good")
            clone.assert_not_called()
        self.put(b"stale")
        with store.snapshot(self.cache, self.home, digest(b"fresh"), 5) as (payload, hit):
            self.assertFalse(hit)
            self.assertEqual(payload.tell(), 0)
            self.assertEqual(payload.read(), b"")
        self.assertEqual(self.slot.read_bytes(), b"stale")

    def test_snapshot_verifies_clone_before_use_and_refuses_unsafe_modes(self):
        self.put(b"good")

        def clone(src, dest, name, flags):
            self.assertTrue(os.path.samestat(os.fstat(src), self.slot.stat()))
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode, dir_fd=dest)
            with os.fdopen(fd, "wb") as target:
                target.write(contents)
            return 0

        mode = 0o600
        with patch.object(store, "_fclonefileat", clone):
            for contents in (b"fake", b"large"):
                with store.snapshot(self.cache, self.home, digest(b"good"), 4) as (payload, hit):
                    self.assertFalse(hit)
                    self.assertEqual(payload.read(), b"")
            mode = 0o700
            with self.assertRaises(ValueError), store.snapshot(self.cache, self.home, digest(b"good"), 4):
                self.fail("Unsafe clone was accepted")
        self.assertEqual(list(self.home.iterdir()), [self.home / "Library"])

    def test_snapshot_falls_back_only_for_unsupported_clones(self):
        self.put(b"good")
        for error in (errno.ENOTSUP, errno.EXDEV, errno.ENOSYS):
            with patch.object(store, "_fclonefileat", return_value=-1), \
                    patch.object(ctypes, "get_errno", return_value=error):
                with store.snapshot(self.cache, self.home, digest(b"good"), 4) as (payload, hit):
                    self.assertTrue(hit)
                    self.assertEqual(payload.read(), b"good")
        with patch.object(store, "_fclonefileat", return_value=-1), \
                patch.object(ctypes, "get_errno", return_value=errno.EIO), \
                self.assertRaises(OSError), store.snapshot(self.cache, self.home, digest(b"good"), 4):
            self.fail("Unexpected clone failure was ignored")
        self.assertEqual(list(self.home.iterdir()), [self.home / "Library"])

    def test_snapshot_closes_payload_on_consumer_error_and_rejects_unsafe_paths(self):
        self.put(b"good")
        with self.assertRaises(RuntimeError):
            with store.snapshot(self.cache, self.home, digest(b"good"), 4) as (payload, hit):
                self.assertTrue(hit)
                raise RuntimeError("Interrupted")
        self.assertTrue(payload.closed)
        self.assertEqual(list(self.home.iterdir()), [self.home / "Library"])
        self.slot.chmod(0o700)
        with self.assertRaises(ValueError), store.snapshot(self.cache, self.home, digest(b"good"), 4):
            self.fail("Unsafe source was accepted")
        self.slot.chmod(0o600)
        self.home.chmod(0o755)
        with self.assertRaises(ValueError), store.snapshot(self.cache, self.home, digest(b"good"), 4):
            self.fail("Unsafe workspace was accepted")

    def test_hash_private_copy_and_clear_after_interrupted_write(self):
        self.put(b"good")

        class Damaged(io.BytesIO):
            def write(self, block):
                return super().write(b"x" * len(block))

        class Interrupted(io.BytesIO):
            def write(self, block):
                super().write(block[:1])
                raise OSError("Interrupted")

        damaged = Damaged()
        self.assertFalse(store.restore(self.cache, damaged, digest(b"good"), 4))
        self.assertEqual(damaged.getvalue(), b"")
        interrupted = Interrupted()
        with self.assertRaises(OSError):
            store.restore(self.cache, interrupted, digest(b"good"), 4)
        self.assertEqual(interrupted.getvalue(), b"")

    def test_invalid_publication_keeps_previous_slot_and_cleans_up_staging(self):
        self.put(b"old")
        for data, expected, limit in ((b"abc", digest(b"def"), 3), (b"", digest(b""), 1),
                                      (b"abc", digest(b"abc"), 2)):
            with self.assertRaises(ValueError):
                store.publish(self.cache, io.BytesIO(data), expected, limit)
        for operation in ("fdopen", "replace"):
            with patch.object(os, operation, side_effect=OSError), self.assertRaises(OSError):
                self.put(b"new")
        self.assertTrue(self.get(b"old"))
        self.assertEqual(list(self.cache.iterdir()), [self.slot])

    def test_publish_checks_bytes_read_back_from_staging(self):
        self.put(b"old")
        fdopen = os.fdopen

        def damaged(fd, mode, **kwargs):
            target = fdopen(fd, mode, **kwargs)
            write = target.write
            target.write = lambda data: write(b"x" * len(data))
            return target

        with patch.object(os, "fdopen", damaged), self.assertRaises(ValueError):
            self.put(b"new")
        self.assertTrue(self.get(b"old"))
        self.assertEqual(list(self.cache.iterdir()), [self.slot])

    def test_publish_never_installs_or_removes_a_replaced_temporary_file(self):
        self.put(b"old")
        stage = self.cache / ".staged"

        class Swapped(io.BytesIO):
            def read(self, size):
                if self.tell() == 0:
                    stage.unlink()
                    stage.write_bytes(b"other")
                return super().read(size)

        with patch.object(store.secrets, "token_hex", return_value="staged"):
            with self.assertRaises(ValueError):
                store.publish(self.cache, Swapped(b"new"), digest(b"new"), 3)
        self.assertEqual(stage.read_bytes(), b"other")
        self.assertTrue(self.get(b"old"))

    def test_invalid_digest_limit_and_nonempty_target(self):
        for expected, limit in ((None, 1), ("f" * 63, 1), ("F" * 64, 1),
                                (digest(b"x"), 0), (digest(b"x"), True), (digest(b"x"), 1.0)):
            for operation in (store.restore, store.publish):
                with self.assertRaises(ValueError):
                    operation(self.cache, io.BytesIO(), expected, limit)
        self.put(b"good")
        target = io.BytesIO(b"existing")
        with self.assertRaises(ValueError):
            store.restore(self.cache, target, digest(b"good"), 4)
        self.assertEqual(target.getvalue(), b"existing")

    def test_unsafe_slots_rejected_on_read_and_write(self):
        victim = self.home / "victim"
        victim.write_bytes(b"archive")
        victim.chmod(0o600)
        for create in (lambda: self.slot.symlink_to(victim), lambda: os.link(victim, self.slot),
                       lambda: os.mkfifo(self.slot, 0o600), lambda: self.slot.touch(mode=0o700)):
            create()
            with self.assertRaises(ValueError):
                self.get(b"archive")
            with self.assertRaises(ValueError):
                self.put(b"replacement")
            self.slot.unlink()
            self.assertEqual(victim.read_bytes(), b"archive")
        self.put(b"archive")
        self.slot.chmod(0o644)
        with self.assertRaises(ValueError):
            self.get(b"archive")
        with self.assertRaises(ValueError):
            self.put(b"replacement")

    def test_reject_unsafe_directories_owner_and_links(self):
        self.cache.chmod(0o755)
        with self.assertRaises(ValueError):
            store.cache_directory(self.home)
        with self.assertRaises(ValueError):
            self.put(b"archive")
        self.cache.chmod(0o700)
        self.put(b"archive")
        with patch.object(os, "getuid", side_effect=[os.getuid(), os.getuid() + 1]):
            with self.assertRaises(ValueError):
                self.get(b"archive")
        self.cache.parent.chmod(0o777)
        with self.assertRaises(ValueError):
            store.cache_directory(self.home)
        self.cache.parent.chmod(0o755)
        library = self.home / "Library"
        library.rename(self.home / "other")
        library.symlink_to(self.home / "other")
        with self.assertRaises(OSError):
            store.cache_directory(self.home)
        with self.assertRaises(OSError):
            self.get(b"archive")
        with self.assertRaises(OSError):
            self.put(b"replacement")

    def test_concurrent_publish_and_restore_do_not_mix_versions(self):
        versions = [bytes([index]) * 4096 for index in range(16)]

        def run(data):
            self.put(data)
            self.get(data)
            with store.snapshot(self.cache, self.home, digest(data), len(data)) as (payload, hit):
                self.assertEqual(payload.read(), data if hit else b"")

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(run, versions))
        self.assertEqual(list(self.cache.iterdir()), [self.slot])
        self.assertIn(self.slot.read_bytes(), versions)
