"""NB-59. Skill links, named operations and generated options must match the release."""
import json
from pathlib import Path
import re
import subprocess
import sys
import unittest

from coverage import ROUTES, check_skill
from mcp_client import tool_list
from test_mcp import BINARY

ROOT = Path(__file__).resolve().parents[2]
SKILLS = sorted((ROOT / "skills").glob("*/SKILL.md"))
FOCUSED = {"nativebuild-" + name for name in ("test", "build", "verify", "performance", "scheduler", "containers",
                                               "runtime", "compose", "storage", "debug")}
PROMPTS = json.loads(Path(__file__).with_name("prompts.json").read_text())


class Skills(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = {tool["name"]: tool["inputSchema"] for tool in json.loads(tool_list(BINARY))["result"]["tools"]}
        cls.actions = {name: {branch["properties"]["action"]["const"] for branch in schema["oneOf"]}
                       if "oneOf" in schema else set(schema["properties"].get("action", {}).get("enum", []))
                       for name, schema in cls.tools.items()}
        cls.words = set().union(*cls.actions.values())

    def operation(self, name):
        tool, _, action = name.partition(".")
        self.assertIn(tool, self.tools)
        if action or self.actions[tool]:
            self.assertIn(action, self.actions[tool])

    def test_frontmatter(self):
        self.assertEqual({path.parent.name for path in SKILLS}, FOCUSED | {"nativebuild"})
        for path in SKILLS:
            with self.subTest(skill=path.parent.name):
                head = re.fullmatch(r"---\nname: (.+)\ndescription: (.+)\n---\n\n.+", path.read_text(), re.S)
                self.assertEqual(head[1].split("\n")[0], path.parent.name)
                self.assertLess(len(head[2]), 1024)
                self.assertNotIn(": ", head[2].split("\n")[0])

    def test_links(self):
        for path in SKILLS:
            links = re.findall(r"\]\(([^)]+)\)", path.read_text())
            for link in links:
                with self.subTest(skill=path.parent.name, link=link):
                    target, _, heading = link.partition("#")
                    target = (path.parent / target).resolve()
                    self.assertTrue(target.is_file() and target.is_relative_to(ROOT / "skills"))
                    if heading:
                        check_skill(ROOT, f"{target.relative_to(ROOT)}#{heading}")
            if path.parent.name == "nativebuild":
                self.assertEqual({link.split("/")[1] for link in links}, FOCUSED)
            else:
                self.assertIn("../nativebuild/SKILL.md#approve-checks", links)

    def test_operations(self):
        """A skill can name only tools and fields that the server offers."""
        fields = set()
        for schema in self.tools.values():
            for branch in schema.get("oneOf", [schema]):
                fields |= branch["properties"].keys()
        for path in SKILLS:
            text = path.read_text()
            for tool in re.findall(r"nativebuild_[a-z_]+[a-z]", text):
                with self.subTest(skill=path.parent.name, tool=tool):
                    self.assertIn(tool, self.tools)
            for word in re.findall(r"(?:actions?|with|Read|Submit) `([a-z_]+)`", text):
                with self.subTest(skill=path.parent.name, word=word):
                    self.assertIn(word, fields | self.words)

    def test_prompts(self):
        self.assertEqual(PROMPTS["skills"].keys(), FOCUSED | {"nativebuild"})
        rows = [*PROMPTS["skills"].items(), *((row["skill"], row) for row in PROMPTS["boundaries"])]
        self.assertEqual(len(rows), 14)
        for skill, row in rows:
            text = (ROOT / "skills" / skill / "SKILL.md").read_text()
            for name in row["tools"]:
                with self.subTest(skill=skill, tool=name):
                    self.operation(name)
                    if skill != "nativebuild":
                        self.assertTrue(all(part in text for part in name.split(".")))
            for name in row.get("forbidden", []):
                self.operation(name)

    def test_route_owners(self):
        """Every covered tool is explained by at least one skill."""
        text = "".join(path.read_text() for path in SKILLS)
        rows = json.loads(ROUTES.read_text())["routes"].values()
        tools = {row["tool"].partition(".")[0] for row in rows if row["state"] == "covered"}
        self.assertEqual({tool for tool in tools if tool not in text}, set())

    def test_generated_options(self):
        result = subprocess.run([sys.executable, "-B", ROOT / "tools/skill_reference.py", "--binary", BINARY, "--check"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


if __name__ == "__main__":
    unittest.main()
