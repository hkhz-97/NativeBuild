"""Exercise the public shard wire with synthetic files and no external processes."""
import io
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import app_bundle
import app_worker
import measure
import worker


RUNNERS = (
    "tests/fleet/project_runner.py", "tests/fleet/project_evidence.py",
    "tests/fleet/project_selection.py", "tests/fleet/project_public.py", "tools/quick_tests.py",
)


def peer():
    session = measure.Session(None)
    session.application = session.dependency_cache = session.admission_probe = True
    session.public_shards = True
    return session


class ShardWireTests(unittest.TestCase):
    def test_only_explicit_cached_admission_uses_the_shard_bootstrap(self):
        options = dict(application=True, runtime_cache=True, dependency_cache=True, admission_probe=True)
        default = measure.command(None, **options)[-1]
        self.assertFalse(measure.Session(None).public_shards)
        self.assertNotIn("PUBLIC_SHARDS = True", default)
        for name in RUNNERS:
            self.assertNotIn(name, default)
        with patch.object(measure.subprocess, "Popen") as start:
            peer().launch(True)
        boot = start.call_args.args[0][-1]
        compile(boot, "<worker>", "exec")
        self.assertIn("PUBLIC_SHARDS = True", boot)
        self.assertIn(f"FILES = {worker.TOOLS + app_worker.modules(True) + RUNNERS!r}", boot)
        for key in (*options, "mixed", "adaptive", "background"):
            changed = dict(options)
            changed[key] = not options.get(key, False)
            with self.subTest(key=key), self.assertRaises(ValueError):
                measure.command(None, public_shards=True, **changed)

    def test_provision_sends_only_fixed_runners_and_reviewed_public_fixture(self):
        session = peer()
        session.start = Mock(return_value=1)
        names = app_worker.modules(True) + RUNNERS
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            for name in (*names, ".env", "tests/private.test.ts", "tests/fleet/unrelated.py"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"disk")
            sources = {n: b"reviewed" for n in app_bundle.fixture.SOURCES}
            sources[".env"] = b"ignored"
            tools = {n: root / n for n in worker.TOOLS}
            with patch.object(measure, "ROOT", root), \
                    patch.object(measure, "tool_paths", return_value=tools), \
                    patch.object(app_bundle, "reviewed_sources", return_value=sources):
                measure.provision([session], missing=())
        stream = session.start.call_args.args[0]
        data = io.BytesIO()
        while True:
            frame = stream.get_nowait()
            if isinstance(frame, str):
                data.write(bytes(4) + frame.encode("ascii"))
                break
            data.write(frame)
        data.seek(0)
        compressed, _ = worker.read_bundle(data)
        with tarfile.open(fileobj=io.BytesIO(compressed), mode="r:gz") as archive:
            self.assertEqual(archive.getnames(), list(names))
            for name in names:
                expected = b"reviewed" if name.startswith(app_worker.SOURCE_PREFIX) else b"disk"
                self.assertEqual(archive.extractfile(name).read(), expected)

    def test_incompatible_modes_stop_before_transfer(self):
        with self.assertRaises(ValueError):
            app_worker.modules(False, public_shards=True)
        options = dict(application=True, dependency_cache=True, public_shards=True, missing=())
        for change in (dict(application=False), dict(dependency_cache=False), dict(mixed=True),
                       dict(missing=None), dict(missing=("node",))):
            output = io.BytesIO()
            with self.subTest(change=change), self.assertRaises(ValueError):
                measure.package(output, **dict(options, **change))
            self.assertEqual(output.getvalue(), b"")
        for attr in ("application", "dependency_cache", "admission_probe", "public_shards", "mixed"):
            first, second = peer(), peer()
            setattr(second, attr, not getattr(second, attr))
            first.start = second.start = Mock()
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                measure.provision([first, second], missing=())
            first.start.assert_not_called()

    def test_worker_passes_only_the_bootstrap_mode_to_the_application(self):
        stream = io.BytesIO()
        with patch.object(worker, "DEPENDENCY_CACHE", True), patch.object(worker, "PUBLIC_SHARDS", True), \
                patch.object(worker.platform, "system", return_value="Darwin"), \
                patch.object(worker.platform, "machine", return_value="arm64"), \
                patch.object(sys, "stdin", Mock(buffer=stream)), patch.object(sys, "path", sys.path.copy()), \
                patch.object(os, "umask"), patch.dict(os.environ), patch.object(worker, "signal"), \
                patch.object(tempfile, "TemporaryDirectory") as directory, \
                patch.object(worker, "receive", return_value="digest"), patch.object(worker, "send") as send, \
                patch.object(app_worker, "requests") as requests:
            for options in (dict(store=Mock(), sample=Mock()), dict(application=True, sample=Mock()),
                            dict(application=True, store=Mock())):
                with self.assertRaises(ValueError):
                    worker.serve(**options)
            directory.assert_not_called()
            directory.return_value.__enter__.return_value = "worker"
            worker.serve(store=Mock(), sample=Mock(), application=True)
            requests.assert_called_once_with(Path("worker"), stream, send, dependency_cache=True,
                                             cache_only=True, public_shards=True)

    def test_only_cache_hits_dispatch_to_public_handler(self):
        root, send, public = Path("worker"), Mock(), Mock()
        with patch.dict(sys.modules, project_public=public), patch.dict(os.environ), \
                patch.object(tempfile, "tempdir", None), patch.object(app_worker.signal, "alarm"), \
                patch.object(app_worker, "cached_source") as cached, \
                patch.object(app_worker, "run_batches") as batches:
            for dependencies, cache_only in ((False, False), (True, False), (False, True)):
                with self.assertRaises(ValueError):
                    app_worker.requests(root, io.BytesIO(), send, dependency_cache=dependencies,
                                        cache_only=cache_only, public_shards=True)
            options = dict(dependency_cache=True, cache_only=True, public_shards=True)
            with self.assertRaises(ValueError):
                app_worker.requests(root, io.BytesIO(b"app 1\n"), send, **options)
            cached.assert_not_called()
            cached.return_value = None
            app_worker.requests(root, io.BytesIO(b"dependencies\nquit\n"), send, **options)
            public.serve.assert_not_called()
            stream = io.BytesIO(b"dependencies\nrequest\n")
            cached.return_value = root / "source"
            app_worker.requests(root, stream, send, **options)
            cached.assert_called_with(root, stream, send, cache_only=True)
            public.serve.assert_called_once_with(root, stream, send, root / "source")
            self.assertEqual(stream.read(), b"request\n")
            batches.assert_not_called()
