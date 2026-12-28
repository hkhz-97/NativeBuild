"""NB-67. Offline Compose previews of the public fixture."""
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from mcp_client import Client
from review_host import data
from test_mcp import BINARY, ROOT


class Compose(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.project = shutil.copytree(ROOT / "fixtures/compose", self.work / "stack")
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.work / "state"), PATH=str(self.work / "no-tools"))
        self.client = Client(BINARY, [self.project], env=self.env, cwd=self.work)
        self.addCleanup(self.client.close)
        self.client.initialize()

    def plan(self, **args):
        return data(self.client.call("compose", action="plan", **args))

    def direct(self, *args):
        result = subprocess.run([BINARY, "compose", "plan", ".", *args], cwd=self.project, env=self.env,
                                capture_output=True)
        return json.loads(result.stdout), result.returncode

    def test_fixture(self):
        before = {path: path.read_bytes() for path in self.project.rglob("*") if path.is_file()}
        plan = self.plan()
        expected, code = self.direct()
        self.assertEqual((plan["order"], plan["compatible"], code), (["db", "migrate", "web"], True, 0))
        self.assertIs(plan["executable"], False)
        self.assertNotIn("services", plan)
        self.assertEqual({key: plan[key] for key in plan}, {key: expected[key] for key in plan})
        self.assertLess(len(json.dumps(plan)), 1500)

        selected = self.plan(services=["migrate"])
        self.assertEqual(selected["order"], ["db", "migrate"])
        self.assertEqual(selected["services"], {"migrate": expected["services"]["migrate"]})

        blocked = self.plan(files=["compose.yaml", "blocked.yaml"])
        expected, code = self.direct("--file", "compose.yaml", "--file", "blocked.yaml")
        self.assertEqual((blocked["compatible"], blocked["executable"], code), (False, False, 1))
        self.assertEqual(blocked["blockers"], expected["blockers"])
        self.assertIn("privileged", {row["field"] for row in blocked["blockers"]})
        self.assertEqual(before, {path: path.read_bytes() for path in self.project.rglob("*") if path.is_file()})
        self.assertFalse((self.work / "state").exists())

    def test_options(self):
        cases = [(dict(profiles=["*"]), ["--profile", "*"]),
                 (dict(files=["compose.yaml", "local.yaml"], env_files=["preview.env"]),
                  ["--file", "compose.yaml", "--file", "local.yaml", "--env-file", "preview.env"])]
        for args, argv in cases:
            with self.subTest(args=args):
                expected, code = self.direct(*argv)
                plan = self.plan(project=str(self.project), **args)
                self.assertEqual({key: plan[key] for key in plan}, {key: expected[key] for key in plan})
        self.assertIn("diagnostics", self.plan(profiles=["*"])["order"])
        for args in (dict(files=["../stack/compose.yaml"]), dict(files=[str(self.project / "compose.yaml")]),
                     dict(files=[]), dict(project=str(self.work)), dict(approve="x"), dict(recover=True)):
            with self.subTest(args=args), self.assertRaises((ValueError, KeyError)):
                self.plan(**args)

        for args, code in ((dict(services=["--help"]), "unknown_service"), (dict(services=["missing"]), "unknown_service"),
                           (dict(files=["missing.yaml"]), "missing_file")):
            with self.subTest(args=args):
                plan = self.plan(**args)
                self.assertEqual((plan["compatible"], plan["order"]), (False, []))
                self.assertEqual([row["code"] for row in plan["blockers"]], [code])

    def test_confidential_values(self):
        secret = "fixture-value-never-print"
        (self.project / "compose.yaml").write_text(f"""
services:
  web:
    image: example/web:1
    command: ["serve", "--token", "{secret}"]
    environment: {{TOKEN: "{secret}"}}
    healthcheck: {{test: ["CMD", "probe", "{secret}"]}}
    depends_on: [web2]
  web2:
    image: example/web:1
    depends_on: [web]
""")
        (self.project / "compose.override.yaml").unlink()
        plan = self.plan(services=["web"])
        self.assertNotIn(secret, json.dumps(plan))
        self.assertFalse(plan["compatible"], "A cycle must block the preview")


if __name__ == "__main__":
    unittest.main()
