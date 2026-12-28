"""Verify offline quick-app transfer boundaries with a tiny synthetic installation."""
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import app_bundle as bundle
from app_bundle import fixture


@contextmanager
def worker(root):
    with patch.multiple(fixture, ROOT=root, FIXTURE=root / "fixtures/quick-app",
                        STORE=root / "target/quick-app"):
        yield


def archive(entries):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tar:
        for name, kind, target in entries:
            member = tarfile.TarInfo(name)
            member.type = kind
            member.linkname = target
            tar.addfile(member)
    payload.seek(0)
    return payload


class BundleTests(unittest.TestCase):
    def setUp(self):
        area = tempfile.TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name).resolve()

    @contextmanager
    def installation(self):
        controller = self.root / "controller"
        files = {".node-version": fixture.NODE_VERSION.encode()}
        source_hash = hashlib.sha256(b".node-version\0" + hashlib.sha256(files[".node-version"]).digest())
        with worker(controller), patch.multiple(fixture, SOURCES=tuple(files), PINS={}), \
                patch.object(fixture, "check_install"), patch.object(bundle, "SOURCES_SHA256", source_hash.hexdigest()):
            fixture.FIXTURE.mkdir(parents=True)
            (fixture.FIXTURE / ".node-version").write_bytes(files[".node-version"])
            slot = fixture.slot(files)
            app = slot / "app"
            modules = app / "node_modules"
            modules.mkdir(parents=True)
            (app / "cache").mkdir()
            (app / ".node-version").write_bytes(files[".node-version"])
            dependency = modules / "entry.js"
            dependency.write_bytes(b"fixture")
            dependency.chmod(0o755)
            seal = dict(content=fixture.modules_digest(modules, content=True),
                        local=fixture.modules_digest(modules, content=False))
            (slot / "seal.json").write_text(json.dumps(seal))
            with patch.object(bundle, "MODULES_SHA256", seal["content"]):
                yield files, modules, seal

    def test_round_trip_seals_a_new_installation_without_copying_host_metadata(self):
        remote = self.root / "worker"
        remote.mkdir()
        with self.installation() as (files, modules, seal):
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
                bundle._archive(tar, files, modules)
            payload_hash = hashlib.sha256(raw.getvalue()).hexdigest()
            out = io.BytesIO()
            with patch.object(bundle, "PAYLOAD_SHA256", payload_hash):
                with patch.object(bundle, "PAYLOAD_SHA256", "0" * 64), self.assertRaises(ValueError):
                    bundle.write(out)
                self.assertEqual(out.getvalue(), b"")
                bundle.write(out)
                self.assertEqual(gzip.decompress(out.getvalue()), raw.getvalue())
                self.assertNotIn(os.fsencode(self.root), raw.getvalue())
                self.assertNotIn(seal["local"].encode(), raw.getvalue())
                with worker(remote):
                    out.seek(0)
                    copy = bundle.restore(out)
                    fixture.validate(copy)
                    self.assertEqual(copy, fixture.slot(files) / "app")
                    self.assertEqual((copy / "node_modules/entry.js").read_bytes(), b"fixture")
                    self.assertNotEqual(json.loads((copy.parent / "seal.json").read_text())["local"], seal["local"])
                    out.seek(0)
                    with self.assertRaises(ValueError):
                        bundle.restore(out)
                    fixture.validate(copy)
                (modules / "entry.js").write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    bundle.write(io.BytesIO())

    def test_dependencies_only_archive_and_independent_worker_installations(self):
        with self.installation() as (files, modules, seal):
            expected = io.BytesIO()
            with tarfile.open(fileobj=expected, mode="w", format=tarfile.USTAR_FORMAT) as tar:
                bundle._archive(tar, {}, modules)
            digest = hashlib.sha256(expected.getvalue()).hexdigest()
            packed, raw = io.BytesIO(), io.BytesIO()
            with patch.object(bundle, "DEPENDENCIES_SHA256", "0" * 64), self.assertRaises(ValueError):
                bundle.write_dependencies(packed)
            self.assertEqual(packed.getvalue(), b"")
            with patch.object(bundle, "DEPENDENCIES_SHA256", digest):
                bundle.write_dependencies(packed)
                packed.seek(0)
                bundle.decode_dependencies(packed, raw)
                self.assertEqual(raw.tell(), 0)
                self.assertEqual(raw.getvalue(), expected.getvalue())
                with tarfile.open(fileobj=raw, mode="r:") as tar:
                    self.assertEqual(tar.getnames(), ["node_modules/entry.js"])
                self.assertNotIn(files[".node-version"], raw.getvalue())
                self.assertNotIn(seal["local"].encode(), raw.getvalue())
                for worker_id in ("first", "second"):
                    with worker(self.root / worker_id), patch.object(bundle, "_archive", side_effect=AssertionError):
                        fixture.FIXTURE.mkdir(parents=True)
                        original = fixture.FIXTURE / ".node-version"
                        original.write_bytes(files[".node-version"])
                        before = original.stat()
                        source = bundle.restore_dependencies(raw)
                        fixture.validate(source)
                        self.assertEqual(bundle.reviewed_sources(), files)
                        self.assertEqual(original.stat().st_ctime_ns, before.st_ctime_ns)
                        self.assertFalse(original.samefile(source / ".node-version"))
                        self.assertFalse((source / "node_modules/entry.js").samefile(modules / "entry.js"))
                        self.assertNotEqual(json.loads((source.parent / "seal.json").read_text())["local"],
                                            seal["local"])
                        with self.assertRaisesRegex(ValueError, "destination"):
                            bundle.restore_dependencies(raw)
                        fixture.validate(source)
                        (source / "node_modules/entry.js").write_bytes(b"worker edit")
                        (source / ".node-version").write_bytes(b"worker edit")
                        self.assertEqual(bundle.reviewed_sources(), files)
                        self.assertEqual(raw.getvalue(), expected.getvalue())
            fixture.validate(modules.parent)

    def test_dependency_decode_requires_empty_output_and_one_bounded_pinned_member(self):
        data = b"reviewed bytes"
        packed = gzip.compress(data)
        with patch.object(bundle, "DEPENDENCIES_SHA256", hashlib.sha256(data).hexdigest()):
            target = io.BytesIO(b"keep")
            with self.assertRaisesRegex(ValueError, "empty"):
                bundle.decode_dependencies(io.BytesIO(packed), target)
            self.assertEqual(target.getvalue(), b"keep")
            for bad in (b"", b"bad", packed[:-1], packed + b"\0", packed + packed, gzip.compress(b"changed")):
                with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                    bundle.decode_dependencies(io.BytesIO(bad), io.BytesIO())
            for limit in ("MAX_COMPRESSED", "MAX_EXPANDED"):
                with patch.object(bundle, limit, 5), self.assertRaises(ValueError):
                    bundle.decode_dependencies(io.BytesIO(packed), io.BytesIO())

    def test_edited_payload_or_unreviewed_staged_source_fails_before_tar_parsing(self):
        with self.installation() as (files, _, _), worker(self.root / "worker"), \
                patch.object(tarfile, "open", side_effect=AssertionError):
            fixture.FIXTURE.mkdir(parents=True)
            original = fixture.FIXTURE / ".node-version"
            original.write_bytes(files[".node-version"])
            with self.assertRaisesRegex(ValueError, "payload mismatch"):
                bundle.restore_dependencies(io.BytesIO(b"changed"))
            with patch.object(bundle, "MAX_EXPANDED", 1), self.assertRaisesRegex(ValueError, "size"):
                bundle.restore_dependencies(io.BytesIO(b"large"))
            original.write_bytes(files[".node-version"] + b"\n")
            with self.assertRaisesRegex(ValueError, "Unreviewed application sources"):
                bundle.restore_dependencies(io.BytesIO(b"changed"))
            self.assertFalse(fixture.STORE.exists())
            self.assertEqual(original.read_bytes(), files[".node-version"] + b"\n")

    def test_dependency_archive_cannot_supply_sources_even_with_a_matching_pin(self):
        raw = archive([(".node-version", tarfile.REGTYPE, "")])
        pin = hashlib.sha256(raw.getvalue()).hexdigest()
        with self.installation() as (files, _, _), worker(self.root / "worker"), \
                patch.object(bundle, "DEPENDENCIES_SHA256", pin):
            fixture.FIXTURE.mkdir(parents=True)
            (fixture.FIXTURE / ".node-version").write_bytes(files[".node-version"])
            with self.assertRaisesRegex(ValueError, "Invalid application member"):
                bundle.restore_dependencies(raw)
            self.assertEqual(bundle.reviewed_sources(), files)
            self.assertFalse(fixture.STORE.exists())

    def test_only_one_complete_size_limited_gzip_member_with_the_pinned_digest(self):
        data = b"valid stream"
        packed = gzip.compress(data)
        with worker(self.root), patch.object(bundle, "PAYLOAD_SHA256", hashlib.sha256(data).hexdigest()):
            for bad in (b"", b"bad", packed[:-1], packed + b"\0", packed + packed, gzip.compress(b"changed")):
                with self.subTest(length=len(bad)), self.assertRaises(ValueError):
                    bundle.restore(io.BytesIO(bad))
            for name in ("MAX_COMPRESSED", "MAX_EXPANDED"):
                with patch.object(bundle, name, 5), self.assertRaises(ValueError):
                    bundle.restore(io.BytesIO(packed))
            self.assertEqual(list(self.root.iterdir()), [])

    def test_unsafe_duplicate_and_unexpected_archive_members(self):
        regular = ("node_modules/file", tarfile.REGTYPE, "")
        directory = ("node_modules/.bin", tarfile.DIRTYPE, "")
        for entries in [[regular, regular], [("node_modules/../outside", tarfile.REGTYPE, "")],
                        [("/outside", tarfile.REGTYPE, "")], [("other", tarfile.REGTYPE, "")],
                        [regular, ("node_modules/alias", tarfile.LNKTYPE, regular[0])],
                        [("node_modules/alias", tarfile.SYMTYPE, "../file")],
                        [directory, ("node_modules/.bin/bad", tarfile.SYMTYPE, "../../outside")],
                        [directory, ("node_modules/.bin/bad", tarfile.SYMTYPE, "/outside")]]:
            with self.subTest(entries=entries), tempfile.TemporaryDirectory(dir=self.root) as app:
                with self.assertRaises((ValueError, FileExistsError)):
                    bundle._extract(archive(entries), Path(app))

    def test_sibling_switch_and_multiblock_copy_preserve_contents_and_modes(self):
        source = self.root / "source/node_modules"
        app = self.root / "app"
        app.mkdir()
        data = b"head" + bytes(range(256)) * 4096 + b"tail"
        for name, value in (("a/dir/large", data), ("a/dir/empty", b""),
                            ("a/plain", b"plain"), ("b/dir/plain", b"sibling")):
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        (source / "a/dir/large").chmod(0o755)
        (source / ".bin").mkdir()
        (source / ".bin/run").symlink_to("../a/dir/large")
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            bundle._archive(tar, {}, source)
        raw.seek(0)
        modules = app / "node_modules"
        modules.mkdir()
        with tarfile.open(fileobj=raw, mode="r:") as tar:
            bundle._unpack(raw, tar, app, True)
        self.assertEqual((modules / "a/dir/large").read_bytes(), data)
        self.assertEqual((modules / "a/dir/large").stat().st_mode & 0o777, 0o755)
        self.assertEqual((modules / "a/dir/empty").read_bytes(), b"")
        self.assertEqual((modules / "a/plain").stat().st_mode & 0o777, 0o600)
        self.assertEqual((modules / "a/plain").read_bytes(), b"plain")
        self.assertEqual((modules / "b/dir/plain").read_bytes(), b"sibling")
        self.assertEqual(os.readlink(modules / ".bin/run"), "../a/dir/large")

    def test_launcher_cannot_be_used_as_a_parent(self):
        app = self.root / "app"
        app.mkdir()
        raw = archive([("node_modules/pkg", tarfile.DIRTYPE, ""),
                       ("node_modules/.bin", tarfile.DIRTYPE, ""),
                       ("node_modules/.bin/link", tarfile.SYMTYPE, "../pkg"),
                       ("node_modules/.bin/link/escape", tarfile.REGTYPE, "")])
        with self.assertRaises(OSError):
            bundle._extract(raw, app, dependencies_only=True)
        self.assertEqual(list((app / "node_modules/pkg").iterdir()), [])

    def test_file_truncation_or_short_write_aborts_the_restore(self):
        member = tarfile.TarInfo("node_modules/file")
        member.size = 4
        directory = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY)
        self.addCleanup(os.close, directory)
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            bundle._write_member(io.BytesIO(b"abc"), member, directory, "short")
        with patch.object(os, "write", return_value=2), self.assertRaisesRegex(ValueError, "Incomplete"):
            bundle._write_member(io.BytesIO(b"abcd"), member, directory, "write")

    def test_refuse_an_existing_or_linked_destination_before_reading(self):
        with worker(self.root):
            external = self.root / "external"
            external.mkdir()
            fixture.FIXTURE.parent.symlink_to(external)
            with self.assertRaisesRegex(ValueError, "destination"):
                bundle.restore(io.BytesIO())
            fixture.FIXTURE.parent.unlink()
            fixture.STORE.mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "destination"):
                bundle.restore(io.BytesIO())
            self.assertEqual(list(external.iterdir()), [])
