import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, call

ROOT = Path(__file__).resolve().parents[2]

from test_mcp import BINARY

SPEC = importlib.util.spec_from_file_location("planner", ROOT / "skills/nativebuild/scripts/plan.py")
planner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(planner)


def catalog(version="0.1.0", schema=1):
    data = {"schema_version": schema, "binary_version": version, "project_eligibility": "inspect",
            "commands": [{"id": name} for name in ("test", "index", "inspect")]}
    data["fingerprint"] = hashlib.sha256(json.dumps(
        data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return data


class Planning(unittest.TestCase):
    def setUp(self):
        self.binary, self.project = "/opt/bin/nb", "/work/tree"
        self.changed = ["src/cart.mjs"]
        self.tasks = {name: {"source_hash": letter * 64, "approval": "d" * 64,
                             "database": False, "install": False}
                      for name, letter in (("test", "a"), ("test-files", "b"))}
        self.plan = {"source_hash": "e" * 64, "tasks": self.tasks}
        self.hint = {"selection": "files", "tests": ["test/cart.mjs", "test/shipping.mjs"],
                     "source_hash": "b" * 64, "status": "ready", "advisory": True,
                     "changed": self.changed}
        self.expected = [self.binary, "test", self.project, "--approve", "<reviewed-digest>"]

    def propose(self, hint):
        read = Mock(side_effect=[catalog(), self.plan, hint, catalog()])
        result = planner.propose(self.binary, self.project, self.changed, read)
        self.assertEqual(read.call_args_list, [
            call(self.binary, "capabilities", "--json"), call(self.binary, "inspect", self.project),
            call(self.binary, "index", self.project, "--changed", "src/cart.mjs"),
            call(self.binary, "capabilities", "--json")])
        self.assertNotIn("d" * 64, json.dumps(result))
        return result

    def test_accepts_this_release_line(self):
        installed = json.loads(subprocess.check_output([BINARY, "capabilities", "--json"]))
        self.assertTrue(planner.compatible(installed))
        self.assertTrue(planner.compatible(catalog("0.1.12")))
        for version in ("0.2.0", "0.1", "0.1.1-beta", None):
            self.assertFalse(planner.compatible(catalog(version)))

    def test_scoped(self):
        result = self.propose(self.hint)
        self.assertEqual(result["task"], "test-files")
        self.assertIn("unsandboxed", result["writes"])
        self.assertIn("full suite", result["pending"])
        self.assertEqual(result["argv"], self.expected + [
            "--file", "test/cart.mjs", "--file", "test/shipping.mjs"])

    def test_fallback(self):
        for change in ({"source_hash": "e" * 64}, {"selection": "full"}, {"selection": "none"},
                       {"status": "unavailable"}, {"changed": []}, {"advisory": False},
                       {"tests": []}, {"tests": ["../outside"]}, {"tests": ["--watch"]},
                       {"tests": ["a", "a"]}, {"tests": ["/tmp/test"]}):
            with self.subTest(change=change):
                result = self.propose(dict(self.hint, **change))
                self.assertEqual(result["task"], "test")
                self.assertEqual(result["source_hash"], "a" * 64)
                self.assertEqual(result["argv"], self.expected)
        self.assertEqual(self.propose(subprocess.CalledProcessError(1, ["index"]))["argv"],
                         self.expected)
        for key in ("install", "database", "cache_only", "in_place", "native_imports"):
            with self.subTest(key=key):
                self.tasks["test-files"][key] = True
                self.assertEqual(self.propose(self.hint)["argv"], self.expected)
                self.tasks["test-files"][key] = False

    def test_explicit_suite(self):
        for changed in ([], ["../escape"]):
            read = Mock(side_effect=[catalog(), self.plan, catalog()])
            self.assertEqual(planner.propose(self.binary, self.project, changed, read)["argv"],
                             self.expected)
            self.assertEqual(read.call_count, 3)

    def test_unavailable(self):
        self.tasks.clear()
        self.plan["next_unavailable"] = "Next checks require an existing local npm installation"
        result = self.propose(self.hint)
        self.assertIn("dependencies", result["unavailable"])
        self.assertNotIn("argv", result)

    def test_missing_stale_or_changed_catalog(self):
        for data in ({}, catalog(schema=2), catalog(schema=True), catalog(version="1.0.0"),
                     dict(catalog(), fingerprint="0" * 64)):
            read = Mock(return_value=data)
            self.assertIn("unavailable", planner.propose(self.binary, self.project, [], read))
            read.assert_called_once_with(self.binary, "capabilities", "--json")
        read = Mock(side_effect=[catalog(), self.plan, catalog(version="2.0.0")])
        self.assertIn("unavailable", planner.propose(self.binary, self.project, [], read))
