"""Run install.sh with a finished binary in disposable homes."""
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest

from test_install import CLIENTS, JSON, PLACES, ROOT, TOML
from test_mcp import BINARY

PROFILES = {"claude-code": ".claude", "codex": ".codex", "cursor": ".cursor", "opencode": ".config/opencode"}


class InstallScript(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name).resolve()
        self.home = self.base / "home with space"
        self.home.mkdir()
        self.env = dict(HOME=str(self.home), PATH="/usr/bin:/bin")
        self.command = self.home / ".local/bin/nativebuild"

    def checkout(self, name):
        path = self.base / name
        path.mkdir()
        subprocess.run(["git", "init", "--quiet", path], check=True, env=self.env)
        return path

    def run_script(self, *args, cwd=None, code=0):
        # The documented command pipes the script into Bash.
        done = subprocess.run(["/bin/bash", "-s", "--", *map(str, args)], input=(ROOT / "install.sh").read_text(),
                              env=self.env, cwd=cwd or self.base, capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout + done.stderr

    def install(self, *args, **kwargs):
        return self.run_script("--binary", BINARY, *args, **kwargs)

    def clients(self):
        out = subprocess.check_output([self.command, "agent", "status"], env=self.env, text=True)
        return {row["client"]: row for row in json.loads(out)["clients"]}

    def test_connects_only_detected_clients(self):
        (self.home / ".codex").mkdir()
        (self.home / ".codex/config.toml").write_text(TOML)
        project = self.checkout("project one")
        (project / "src").mkdir()
        out = self.install(cwd=project / "src")
        self.assertIn("Connected codex", out)
        rows = self.clients()
        self.assertEqual({name: row["state"] for name, row in rows.items()},
                         {name: "installed" if name == "codex" else "absent" for name in CLIENTS})
        self.assertEqual(rows["codex"]["roots"], [str(project)])
        self.assertEqual(rows["codex"]["binary"], str(self.command))
        self.assertTrue((self.home / ".codex/config.toml").read_text().startswith(TOML))

    def test_adds_projects_and_restores_everything(self):
        for folder in PROFILES.values():
            (self.home / folder).mkdir(parents=True)
        (self.home / ".codex/config.toml").write_text(TOML)
        (self.home / ".config/opencode/opencode.json").write_text(JSON)
        one, two = self.checkout("one"), self.checkout("two")
        self.install(cwd=one)
        self.install(cwd=two)
        self.install()
        for name, row in self.clients().items():
            self.assertEqual((name, row["state"], row["roots"]), (name, "installed", [str(one), str(two)]))
        two.rename(self.base / "moved")
        self.install("--project", one)
        self.assertEqual(self.clients()["codex"]["roots"], [str(one)])
        self.run_script("--uninstall")
        self.assertFalse(self.command.exists())
        self.assertFalse(any((self.home / place).exists() for place in PLACES.values()))
        self.assertEqual((self.home / ".codex/config.toml").read_text(), TOML)
        self.assertEqual((self.home / ".config/opencode/opencode.json").read_text(), JSON)
        self.assertEqual(list(self.command.parent.iterdir()), [])

    def test_keeps_a_server_added_by_hand(self):
        for client in ("claude-code", "codex"):
            (self.home / PROFILES[client]).mkdir()
        config = self.home / ".codex/config.toml"
        config.write_text('[mcp_servers.nativebuild]\ncommand = "mine"\n')
        out = self.install(code=1)
        self.assertIn("Skipped codex", out)
        self.assertIn("Connected claude-code", out)
        self.assertEqual(config.read_text(), '[mcp_servers.nativebuild]\ncommand = "mine"\n')

    def test_command_only(self):
        (self.home / ".claude").mkdir()
        self.install("--no-agents")
        self.assertEqual(self.clients()["claude-code"]["state"], "absent")
        (self.home / ".claude").rmdir()
        self.assertIn("Found no Claude Code", self.install())

    def test_leaves_other_installations_alone(self):
        self.command.parent.mkdir(parents=True)
        self.command.symlink_to("/usr/bin/true")
        self.assertIn("another installation", self.install(code=1))
        self.assertIn("No NativeBuild from this script", self.run_script("--uninstall", code=1))
        self.assertTrue(self.command.is_symlink())

    def test_never_offers_a_checkout_around_the_command(self):
        (self.home / ".codex").mkdir()
        subprocess.run(["git", "init", "--quiet", self.home], check=True, env=self.env)
        self.assertIn("No project added", self.install(cwd=self.home))
        self.assertEqual(self.clients()["codex"]["roots"], [])

    def test_download(self):
        release = self.base / "release"
        release.mkdir()
        package = release / "nativebuild-arm64.tar.gz"
        with tarfile.open(package, "w:gz") as archive:
            archive.add(BINARY, "nativebuild-test/bin/nativebuild")
        checksum = release / "nativebuild-arm64.tar.gz.sha256"
        checksum.write_text(f"{hashlib.sha256(package.read_bytes()).hexdigest()}  {package.name}\n")
        self.env["NATIVEBUILD_DOWNLOADS"] = release.as_uri()
        self.assertIn("Installed nativebuild", self.run_script())
        installed = self.command.read_bytes()
        self.assertEqual(set(self.clients()), set(CLIENTS))
        package.write_bytes(package.read_bytes() + b"x")
        self.assertIn("damaged", self.run_script(code=1))
        checksum.unlink()
        self.assertIn("checksum is missing", self.run_script(code=1))
        self.assertEqual(self.command.read_bytes(), installed)
        self.assertEqual(list(self.command.parent.iterdir()), [self.command])

    def test_failures_change_nothing(self):
        broken = self.base / "broken"
        broken.write_text("#!/bin/sh\nexit 1\n")
        self.assertIn("does not start", self.run_script("--binary", broken, code=1))
        self.assertIn("No such directory", self.install("--project", self.base / "missing", code=1))
        self.env["NATIVEBUILD_DOWNLOADS"] = (self.base / "missing").as_uri()
        self.assertIn("Install Rust first", self.run_script(code=1))
        self.run_script("--unknown", code=2)
        self.assertFalse(self.command.exists())


if __name__ == "__main__":
    unittest.main()
