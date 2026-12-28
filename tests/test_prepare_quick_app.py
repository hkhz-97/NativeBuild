import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools import prepare_quick_app as quick


class PrepareQuickApp(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.cache = self.root / "npm-cache"
        self.node = self.root / "bin/node"
        self.npm = self.root / "npm/bin/npm-cli.js"
        for path in (self.node, self.npm):
            path.parent.mkdir(parents=True)
            path.touch(mode=0o700)
        (self.root / "npm/package.json").write_text('{"name":"npm"}')
        stack.enter_context(patch.object(quick, "STORE", self.root / "target/quick-app"))
        stack.enter_context(patch.object(shutil, "which", side_effect={"node": self.node, "npm": self.npm}.get))
        stack.enter_context(patch.object(subprocess, "Popen", side_effect=AssertionError("real execution forbidden")))
        self.version = stack.enter_context(patch.object(subprocess, "check_output",
                                                       return_value="v" + quick.NODE_VERSION))
        self.npm_ci = stack.enter_context(patch.object(subprocess, "run", side_effect=self.install))

    def install(self, command, *, cwd, env, **kwargs):
        self.assertEqual(command[:3], [self.node, self.npm, "ci"])
        self.assertIn("--ignore-scripts", command)
        self.assertTrue(cwd.is_relative_to(quick.STORE))
        for path in (env["HOME"], env["TMPDIR"], command[command.index("--cache") + 1]):
            self.assertTrue(Path(path).is_relative_to(quick.STORE))
        self.assertNotIn("NODE_OPTIONS", env)
        self.assertNotIn("npm_config_registry", env)
        modules = cwd / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        pkg = json.loads((cwd / "package.json").read_bytes())
        for name, version in {**pkg["dependencies"], **pkg["devDependencies"]}.items():
            folder = modules / name
            folder.mkdir(parents=True)
            (folder / "package.json").write_text(json.dumps(dict(name=name, version=version)))
        for name, path in quick.TOOLS.items():
            entry = modules / path
            entry.parent.mkdir(parents=True, exist_ok=True)
            entry.touch(mode=0o755)
            (modules / ".bin" / name).symlink_to("../" + path)
        for group in ("@next/swc-example", "@rolldown/binding-example", "lightningcss-example"):
            addon = modules / group / "index.node"
            addon.parent.mkdir(parents=True)
            addon.write_bytes(b"fixture")

    def test_concurrent_first_call_and_unmodified_copy(self):
        with patch.dict(os.environ, {"NODE_OPTIONS": "untrusted", "npm_config_registry": "untrusted"}), \
                ThreadPoolExecutor(max_workers=2) as pool:
            one, two = pool.map(lambda _: quick.prepare(cache=self.cache), range(2))
        self.assertEqual(one, two)
        self.npm_ci.assert_called_once()
        self.assertIn("--offline", self.npm_ci.call_args.args[0])
        self.assertFalse(any((one / "cache").iterdir()))
        self.assertEqual(quick.STORE.stat().st_mode & 0o077, 0)
        quick.validate(one)
        clone = shutil.copytree(one, self.root / "clone", symlinks=True)
        quick.validate(clone)
        (clone / "node_modules/vitest/vitest.mjs").write_text("wrong")
        with self.assertRaises(ValueError):
            quick.validate(clone)
        (clone / ".env").touch()
        with self.assertRaises(ValueError):
            quick.validate_sources(clone)

    def test_only_explicit_online_mode_and_only_path_on_stdout(self):
        output = io.StringIO()
        with patch.object(sys, "argv", ["prepare_quick_app", "--online", "--cache", str(self.cache)]), \
                redirect_stdout(output):
            quick.main()
        self.assertNotIn("--offline", self.npm_ci.call_args.args[0])
        self.assertEqual(output.getvalue(), str(quick.prepare(cache=self.cache)) + "\n")
        self.npm_ci.assert_called_once()

    def test_changed_installation_is_not_adopted_or_removed(self):
        app = quick.prepare(cache=self.cache)
        data = app / "node_modules/next/dist/bin/next"
        before = data.stat()
        data.write_bytes(b"")
        os.utime(data, ns=(before.st_atime_ns, before.st_mtime_ns))
        replaced = data.with_name("replacement")
        shutil.copy2(data, replaced)
        replaced.replace(data)
        with self.assertRaisesRegex(ValueError, "changed"):
            quick.prepare(cache=self.cache)
        self.assertTrue(data.exists())
        self.npm_ci.assert_called_once()

    def test_existing_content_and_local_seal_format(self):
        modules = self.root / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        (modules / "pkg/lib").mkdir(parents=True)
        (modules / "pkg/lib/app.js").write_bytes(b"x" * 2**20 + b"tail")
        (modules / "pkg/lib/app.js").chmod(0o755)
        (modules / "pkg/空 file").touch()
        (modules / ".bin/app").symlink_to("../pkg/lib/app.js")
        (modules / "README").write_bytes(b"fixture")

        # The previous format records all siblings first, then visits the last
        # directory first. Use an explicit inventory independent of scandir.
        content, local = hashlib.sha256(), hashlib.sha256()
        for name in (".bin", "README", "pkg", "pkg/lib", "pkg/空 file", "pkg/lib/app.js", ".bin/app"):
            path = modules / name
            info = path.lstat()
            label = os.fsencode(path.relative_to(modules)) + b"\0"
            local.update(label + str((info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                      info.st_mtime_ns, info.st_ctime_ns)).encode())
            content.update(label + str((stat.S_IFMT(info.st_mode), info.st_mode & 0o111)).encode())
            if path.is_symlink():
                content.update(b"../pkg/lib/app.js\0")
            elif path.is_file():
                content.update(hashlib.sha256(path.read_bytes()).digest())

        self.assertEqual(quick.modules_digest(modules, content=False), local.hexdigest())
        self.assertEqual(quick.modules_digest(modules, content=True), content.hexdigest())

    def test_both_seals_reject_unsafe_links(self):
        modules = self.root / "node_modules"
        (modules / ".bin").mkdir(parents=True)
        entry = modules / "entry"
        entry.touch()
        for name, target in (("app", "entry"), (".bin/app", entry), (".bin/app", "../../bin/node")):
            path = modules / name
            path.symlink_to(target)
            for content in (False, True):
                with self.subTest(target=target, content=content), self.assertRaisesRegex(ValueError, "npm link"):
                    quick.modules_digest(modules, content=content)
            path.unlink()
        os.link(entry, modules / "alias")
        for content in (False, True):
            with self.assertRaisesRegex(ValueError, "npm file"):
                quick.modules_digest(modules, content=content)

    def test_failed_install_and_missing_optional_compiler_are_not_published(self):
        self.npm_ci.side_effect = subprocess.CalledProcessError(1, "npm")
        with self.assertRaises(subprocess.CalledProcessError):
            quick.prepare(cache=self.cache)
        self.assertFalse(list(quick.STORE.iterdir()))

        def missing(*args, **kwargs):
            self.install(*args, **kwargs)
            shutil.rmtree(kwargs["cwd"] / "node_modules/@next")
        self.npm_ci.side_effect = missing
        with self.assertRaisesRegex(ValueError, "swc"):
            quick.prepare(cache=self.cache)
        self.assertFalse(list(quick.STORE.iterdir()))

    def test_wrong_version_and_linked_target_refuse_before_npm(self):
        self.version.return_value = "v1"
        with self.assertRaisesRegex(ValueError, "Node"):
            quick.prepare(cache=self.cache)
        self.version.return_value = "v" + quick.NODE_VERSION
        quick.STORE.rmdir()
        quick.STORE.symlink_to(self.root)
        with self.assertRaises(ValueError):
            quick.prepare(cache=self.cache)
        self.npm_ci.assert_not_called()

    def test_only_locked_cache_content_is_copied(self):
        content = b"tarball"
        checksum = hashlib.sha512(content).digest()
        key = checksum.hex()
        lock = {"packages": {"node_modules/demo": {"integrity": "sha512-" + base64.b64encode(checksum).decode()}}}
        partial = Path("_cacache/content-v2/sha512") / key[:2] / key[2:4] / key[4:]
        src, dest = self.cache / partial, self.root / "private"
        src.parent.mkdir(parents=True)
        src.write_bytes(content)
        src.with_name("other").touch()
        quick.seed_cache(self.cache, dest, {"package-lock.json": json.dumps(lock)})
        self.assertEqual((dest / partial).read_bytes(), content)
        self.assertFalse((dest / partial).samefile(src))
        self.assertFalse((dest / partial).with_name("other").exists())

    def test_trusted_cases_and_lock(self):
        files = quick.template()
        records = []
        for name, data in files.items():
            if name.endswith(".test.mjs"):
                title = re.search(r'describe\("([^"]+)"', data.decode())[1]
                for case in re.findall(r'it\("([^"]+)"', data.decode()):
                    records.append(json.dumps([name, title + " " + case, "passed"], separators=(",", ":")))
        self.assertEqual(len(set(records)), 6)
        self.assertEqual(hashlib.sha256("\n".join(sorted(records)).encode()).hexdigest(), quick.EXPECTED_TESTS_SHA256)
        other = self.root / "fixture"
        shutil.copytree(quick.FIXTURE, other)
        with patch.object(quick, "FIXTURE", other):
            for name in ("package.json", "package-lock.json"):
                with self.subTest(name=name):
                    (other / name).write_text('{"dependencies":{"example":"file:../other"}}')
                    with self.assertRaises(ValueError):
                        quick.template()
                    (other / name).write_bytes(files[name])


if __name__ == "__main__":
    unittest.main()
