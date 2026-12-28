"""NB-18. Build, inspect, install, update, roll back and remove synthetic packages."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "packaging"))
import build


class Package(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.prefix = self.work / "prefix with space"
        self.link = self.prefix / "bin/nativebuild"

    def unpack(self, version, text=""):
        source = self.work / "main.c"
        source.write_text('#include <stdio.h>\nint main(void){puts("nativebuild %s");return 0;}\n'
                          'const char *extra __attribute__((used)) = "%s";\n' % (version, text))
        binary = self.work / f"cli-{version}"
        subprocess.check_call(["cc", "-arch", "arm64", source, "-o", binary])
        archive = self.work / f"{version}.tar.gz"
        build.assemble(binary, archive, "-")
        with tarfile.open(archive) as tar:
            self.assertEqual({(row.uid, row.uname) for row in tar}, {(0, "")})
            tar.extractall(self.work / version)
        return next((self.work / version).iterdir())

    def script(self, folder, *args, error=None):
        result = subprocess.run([folder / "install.sh", *args, self.prefix], capture_output=True, text=True,
                                env=dict(HOME=str(self.work), PATH="/usr/bin:/bin"))
        self.assertEqual(result.returncode != 0, error is not None, result.stderr)
        self.assertIn(error or "", result.stderr)
        return result.stdout

    def version(self):
        return subprocess.check_output([self.link], text=True).split()[1]

    def test_update_rollback_and_removal(self):
        state = self.work / ".nativebuild"
        state.mkdir()
        (state / "history").write_text("keep")
        one, two = self.unpack("1.0.0"), self.unpack("2.0.0")
        self.script(one, "install")
        self.script(one, "rollback", error="No previous version")
        self.script(one, "install")
        self.assertEqual(self.version(), "1.0.0")
        self.script(two, "install")
        self.assertEqual(self.version(), "2.0.0")
        shutil.rmtree(one)
        shutil.rmtree(two)
        installed = self.prefix / "lib/nativebuild/current"
        for expected in ("1.0.0", "2.0.0", "1.0.0"):
            self.script(installed, "rollback")
            self.assertEqual(self.version(), expected)
        self.assertEqual(list((self.prefix / "lib/nativebuild").glob("*.new.*")), [])
        neighbour = self.prefix / "bin/other"
        neighbour.write_text("keep")
        self.script(installed, "uninstall")
        self.assertEqual([path.name for path in (self.prefix / "bin").iterdir()], ["other"])
        self.assertEqual((state / "history").read_text(), "keep")

    def test_changed_or_foreign_files_stop_the_install(self):
        one = self.unpack("1.0.0")
        self.link.parent.mkdir(parents=True)
        self.link.write_text("foreign")
        self.script(one, "install", error="belongs to another installation")
        self.script(one, "uninstall", error="belongs to another installation")
        self.assertEqual(self.link.read_text(), "foreign")
        self.link.unlink()
        with (one / "INSTALL.md").open("a") as guide:
            guide.write("x")
        self.script(one, "install", error="incomplete or changed")
        self.assertFalse(self.link.exists())

    def test_private_content_is_refused(self):
        for number, text in enumerate(("/Users/" + "someone/project", "ghp_" + "a" * 36, "-----BEGIN " + "PRIVATE KEY-----")):
            with self.subTest(number), self.assertRaisesRegex(ValueError, "Private content in bin/nativebuild"):
                self.unpack(f"3.0.{number}", text)
            self.assertFalse((self.work / f"3.0.{number}.tar.gz").exists())
        one = self.unpack("1.0.0")
        for name in (".env", "timeline.sqlite3", "run.log"):
            (one / name).write_text("x")
            with self.assertRaisesRegex(ValueError, "Unexpected package contents"):
                build.inspect(one)
            (one / name).unlink()
        os.symlink("/etc/hosts", one / "link")
        with self.assertRaisesRegex(ValueError, "Unexpected link"):
            build.inspect(one)


if __name__ == "__main__":
    unittest.main()
