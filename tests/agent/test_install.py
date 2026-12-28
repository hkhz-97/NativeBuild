"""NB-60 and NB-61. Install, upgrade and remove client profiles in disposable homes."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from test_mcp import BINARY

ROOT = Path(__file__).resolve().parents[2]
CLIENTS = ("claude-code", "codex", "cursor", "opencode")
PLACES = {"claude-code": ".claude/skills/nativebuild", "codex": ".codex/skills/nativebuild",
          "cursor": ".cursor/plugins/local/nativebuild", "opencode": ".config/opencode/skills/nativebuild"}
TOML = '''# My settings
model = "example"

[mcp_servers.other]   # keep
command = "/bin/echo"
env = { TOKEN = "private-value" }
'''
JSON = '{\n  "theme": "dark",\n  "mcp": {\n    "other": {"type": "local", "command": ["/bin/echo", "}{"]}\n  }\n}\n'


class Install(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.binary = self.home / "bin/nativebuild"
        self.binary.parent.mkdir()
        shutil.copy2(BINARY, self.binary)
        for name in (".claude", ".codex", ".cursor", ".config/opencode"):
            (self.home / name).mkdir(parents=True)
        self.env = dict(HOME=str(self.home), PATH="/usr/bin:/bin")
        self.configs = {"codex": self.home / ".codex/config.toml", "opencode": self.home / ".config/opencode/opencode.json"}

    def cli(self, *args, code=0, binary=None):
        result = subprocess.run([binary or self.binary, "agent", *args], env=self.env, cwd=self.home,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout) if code == 0 else result.stderr

    def snapshot(self):
        """Every client file. NativeBuild's own state is excluded."""
        return {str(path.relative_to(self.home)): (path.read_bytes(), path.stat().st_mode)
                for path in self.home.rglob("*") if path.is_file() and ".nativebuild" not in path.parts}

    def apply(self, action, client, *args, **kwargs):
        before = self.snapshot()
        review = self.cli(action, client, *args, **kwargs)
        self.assertEqual(self.snapshot(), before, "a dry run changed a file")
        return self.cli(action, client, *args, "--approve", review["approval"], **kwargs)

    def install(self, client):
        return self.apply("install", client, "--root", str(self.project))

    def state(self, client):
        return next(row["state"] for row in self.cli("status")["clients"] if row["client"] == client)

    def test_round_trip(self):
        self.configs["codex"].write_text(TOML)
        self.configs["codex"].chmod(0o600)
        self.configs["opencode"].write_text(JSON)
        original = self.snapshot()
        for client in CLIENTS:
            with self.subTest(client=client):
                self.assertEqual(self.state(client), "absent")
                self.assertTrue(self.install(client)["changed"])
                self.assertEqual(self.state(client), "installed")
                installed = self.snapshot()
                self.assertFalse(self.install(client)["changed"])
                self.assertFalse(self.apply("upgrade", client)["changed"])
                self.assertEqual(self.snapshot(), installed)
                self.assertTrue(self.apply("uninstall", client)["changed"])
                self.assertEqual(self.snapshot(), original)
                self.assertEqual(self.state(client), "absent")
                self.assertIn("Not installed", self.cli("uninstall", client, code=1))
        # Nothing copies a secret from a shared configuration into our state.
        for path in (self.home / ".nativebuild").rglob("*"):
            self.assertFalse(path.is_file() and b"private-value" in path.read_bytes())

    def test_new_configuration(self):
        original = self.snapshot()
        for client in CLIENTS:
            with self.subTest(client=client):
                self.install(client)
                self.apply("uninstall", client)
                self.assertEqual(self.snapshot(), original)

    def test_entries(self):
        self.configs["codex"].write_text(TOML.rstrip("\n"))
        for text, find in ((JSON, lambda value: value["mcp"]),
                           ('{"mcp": {"servers": {}}}', lambda value: value["mcp"]["servers"]),
                           ('{"mcp": {}, "a": "\\"mcp\\": {"}', lambda value: value["mcp"]),
                           ('{"a": {"mcp": {"x": 1}}}', lambda value: value["mcp"])):
            with self.subTest(text=text):
                self.configs["opencode"].write_text(text)
                self.install("opencode")
                value = json.loads(self.configs["opencode"].read_text())
                command = [str(self.binary), "mcp", "--root", str(self.project)]
                self.assertEqual(find(value)["nativebuild"], dict(type="local", command=command))
                self.apply("uninstall", "opencode")
                self.assertEqual(self.configs["opencode"].read_text(), text)
        self.install("codex")
        text = self.configs["codex"].read_text()
        self.assertTrue(text.startswith(TOML))
        self.assertEqual(text.count("[mcp_servers.nativebuild]"), 1)
        for client, name in (("claude-code", ".mcp.json"), ("cursor", "mcp.json")):
            self.install(client)
            server = json.loads((self.home / PLACES[client] / name).read_text())["mcpServers"]["nativebuild"]
            self.assertEqual((server["command"], server["args"]), (str(self.binary), command[1:]))

    def test_package_matches_the_skill_tree(self):
        source = {str(path.relative_to(ROOT / "skills")): path.read_bytes() for path in (ROOT / "skills").rglob("*")
                  if path.is_file() and "__pycache__" not in path.parts}
        for client in CLIENTS:
            with self.subTest(client=client):
                self.install(client)
                tree = self.home / PLACES[client]
                skills = tree / "skills" if client in ("claude-code", "cursor") else tree
                self.assertEqual({str(path.relative_to(skills)): path.read_bytes() for path in skills.rglob("*")
                                  if path.is_file()}, source)

    def test_grants_nothing(self):
        review = self.cli("install", "codex", "--root", str(self.project))
        self.assertIn("review-only", review["grants"])
        self.assertNotIn("REVIEW_SOCKET", json.dumps(review))
        for root in ("project", str(self.home / "missing"), str(self.home / "project/../project")):
            with self.subTest(root=root):
                self.assertIn("--root", self.cli("install", "codex", "--root", root, code=1))
        self.assertIn("outside the authorized", self.cli("install", "codex", "--root", str(self.home), code=1))
        shutil.rmtree(self.home / ".cursor")
        self.assertIn("Start the client once", self.cli("install", "cursor", code=1))

    def test_stale_review(self):
        review = self.cli("install", "codex")
        self.configs["codex"].write_text("model = 'new'")
        before = self.snapshot()
        self.assertIn("review changed", self.cli("install", "codex", "--approve", review["approval"], code=1))
        self.assertEqual(self.snapshot(), before)

    def test_foreign_content(self):
        for text in ('[mcp_servers.nativebuild]\ncommand = "x"\n', '[mcp_servers]\nnativebuild = { command = "x" }\n',
                     'mcp_servers.nativebuild.command = "x"\n', '[mcp_servers."nativebuild"]\ncommand = "x"\n',
                     'mcp_servers = { other = { command = "x" } }\n'):
            with self.subTest(text=text):
                self.configs["codex"].write_text(text)
                self.cli("install", "codex", code=1)
        for text in ('{"mcp": {"nativebuild": {}}}', '{"mcp": {"servers": {"nativebuild": {}}}}', '{"mcp": 1}', "[]",
                     '{} // comment', '{"a": 1,}'):
            with self.subTest(text=text):
                self.configs["opencode"].write_text(text)
                self.cli("install", "opencode", code=1)
        tree = self.home / PLACES["claude-code"]
        tree.mkdir(parents=True)
        (tree / "mine.md").write_text("mine")
        self.assertIn("was not installed here", self.cli("install", "claude-code", code=1))
        shutil.rmtree(tree)
        tree.symlink_to(self.project)
        self.assertIn("not a directory", self.cli("install", "claude-code", code=1))

    def test_manual_edits_are_never_removed(self):
        for client in CLIENTS:
            with self.subTest(client=client):
                self.install(client)
                skill = next((self.home / PLACES[client]).rglob("nativebuild-test/SKILL.md"))
                text = skill.read_text()
                skill.write_text(text + "mine")
                self.assertEqual(self.state(client), "edited")
                for action in ("upgrade", "uninstall"):
                    self.assertIn("nativebuild-test/SKILL.md", self.cli(action, client, code=1))
                skill.write_text(text)
                self.assertEqual(self.state(client), "installed")
        for client, change in (("codex", ("tool_timeout_sec = 600", "tool_timeout_sec = 9")),
                               ("opencode", ('"local"', '"local","enabled":false'))):
            with self.subTest(client=client):
                config = self.configs[client]
                before = config.read_text()
                config.write_text(before.replace(*change))
                self.assertEqual(self.state(client), "edited")
                self.assertIn("by hand", self.cli("uninstall", client, code=1))
                config.write_text(before)
        # Codex stores a remembered tool approval in its own table.
        with self.configs["codex"].open("a") as config:
            config.write('[mcp_servers.nativebuild.tools.nativebuild_inspect]\napproval_mode = "approve"\n')
        self.assertIn("by hand", self.cli("uninstall", "codex", code=1))

    def test_unrelated_edits_survive(self):
        self.install("codex")
        self.install("opencode")
        with self.configs["codex"].open("a") as config:
            config.write('[mcp_servers.later]\ncommand = "/bin/echo"\n')
        self.apply("uninstall", "codex")
        self.assertEqual(self.configs["codex"].read_text(), '[mcp_servers.later]\ncommand = "/bin/echo"\n')
        config = self.configs["opencode"]
        value = json.loads(config.read_text())
        first, server = dict(value, theme="dark"), value["mcp"]["nativebuild"]
        other = dict(type="local", command=["/bin/echo"])
        for edited in (first, dict(theme="dark", **value), dict(mcp=dict(nativebuild=server, other=other)),
                       dict(mcp=dict(other=other, nativebuild=server))):
            edited = json.loads(json.dumps(edited))
            with self.subTest(edited=edited):
                # The entry keeps its exact text. Everything around it is reformatted.
                text = json.dumps(edited).replace(json.dumps(server), json.dumps(server, separators=(",", ":")))
                config.write_text(text)
                self.assertEqual(self.state("opencode"), "installed")
                self.apply("uninstall", "opencode")
                del edited["mcp"]["nativebuild"]
                self.assertEqual(json.loads(config.read_text()), edited)
                config.unlink()
                self.install("opencode")
                value = json.loads(config.read_text())

    def older(self):
        """A stand-in for an earlier release with another catalog."""
        script = self.home / "bin/old"
        script.write_text('#!/bin/sh\necho \'{"fingerprint":"' + "0" * 64 + '"}\'\n')
        script.chmod(0o755)
        record = self.home / ".nativebuild/agent/codex.json"
        value = json.loads(record.read_text())
        config = self.configs["codex"]
        old = value["current"]["entry"]["text"].replace(str(self.binary), str(script))
        config.write_text(config.read_text().replace(value["current"]["entry"]["text"], old))
        value["current"].update(binary=str(script), fingerprint="0" * 64)
        value["current"]["entry"]["text"] = old
        record.write_text(json.dumps(value))
        return script

    def test_upgrade(self):
        self.configs["codex"].write_text(TOML)
        self.install("codex")
        script = self.older()
        self.assertEqual(self.state("codex"), "other_version")
        self.assertTrue(self.apply("upgrade", "codex")["changed"])
        self.assertEqual(self.state("codex"), "installed")
        self.assertNotIn(str(script), self.configs["codex"].read_text())
        self.apply("uninstall", "codex")
        self.assertEqual(self.configs["codex"].read_text(), TOML)

    def test_missing_or_replaced_binary(self):
        self.install("codex")
        script = self.older()
        script.write_text(script.read_text().replace("0" * 64, "1" * 64))
        self.assertEqual(self.state("codex"), "changed_binary")
        script.unlink()
        self.assertEqual(self.state("codex"), "missing_binary")
        self.apply("uninstall", "codex")
        self.assertFalse((self.home / PLACES["codex"]).exists())

    def test_failed_upgrade_restores_the_prior_installation(self):
        self.configs["codex"].write_text(TOML)
        self.install("codex")
        self.older()
        before = self.snapshot()
        review = self.cli("upgrade", "codex")
        # The directory can still be read, but no new configuration can be staged in it.
        self.configs["codex"].parent.chmod(0o500)
        try:
            self.cli("upgrade", "codex", "--approve", review["approval"], code=1)
        finally:
            self.configs["codex"].parent.chmod(0o755)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.state("codex"), "other_version")

    def test_interrupted_change(self):
        """A crash leaves a record of both sides. Any later request converges."""
        self.configs["codex"].write_text(TOML)
        self.install("codex")
        done = self.snapshot()
        path = self.home / ".nativebuild/agent/codex.json"
        record = json.loads(path.read_text())
        tree = self.home / PLACES["codex"]
        for step in ("recorded", "tree", "removed"):
            for action in ("install", "uninstall"):
                with self.subTest(step=step, action=action):
                    path.write_text(json.dumps(dict(version=1, current=None, next=record["current"])))
                    if step != "tree":
                        self.configs["codex"].write_text(TOML)
                    if step != "recorded":
                        shutil.rmtree(tree, ignore_errors=True)
                    self.assertEqual(self.state("codex"), "incomplete")
                    if action == "install":
                        self.install("codex")
                        self.assertEqual(self.snapshot(), done)
                    else:
                        self.apply("uninstall", "codex")
                        self.assertEqual((self.configs["codex"].read_text(), tree.exists()), (TOML, False))
                        self.install("codex")

    def test_configuration_symlink(self):
        real = self.home / "dotfiles.toml"
        real.write_text(TOML)
        self.configs["codex"].symlink_to(real)
        self.install("codex")
        self.assertTrue(self.configs["codex"].is_symlink())
        self.assertIn("nativebuild", real.read_text())
        self.apply("uninstall", "codex")
        self.assertEqual(real.read_text(), TOML)

    def test_duplicate_discovery(self):
        self.install("claude-code")
        self.assertNotIn("duplicate_skills", self.cli("install", "codex"))
        self.assertIn(".claude/skills/nativebuild", json.dumps(self.cli("install", "opencode")["duplicate_skills"]))


if __name__ == "__main__":
    unittest.main()
