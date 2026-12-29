import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SEEDS = {
    "docker_cli": ("run.sh", "#!/bin/sh\ndocker-compose up\n"),
    "docker_sdk": ("sdk.mjs", "import Docker from 'dockerode'\n"),
    "docker_host": ("remote.sh", "#!/bin/sh\nexport DOCKER_HOST=tcp://build.example:2375\nnpm test\n"),
    "docker_socket": ("compose.yaml", "services:\n  a:\n    image: example/a:1\n    volumes: ['/var/run/docker.sock:/var/run/docker.sock']\n"),
    "credential_helper": ("login.sh", "#!/bin/sh\ndocker-credential-osxkeychain get\n"),
}


class Migration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.project = self.work / "app"
        self.project.mkdir()
        (self.project / "package.json").write_text('{"name":"app","scripts":{"test":"node test.mjs"}}')

    def report(self, *args):
        result = subprocess.run([sys.executable, "-B", ROOT / "tools/migration_report.py", self.project, *args],
                                capture_output=True, text=True, timeout=60)
        return result.returncode, json.loads(result.stdout) if result.stdout else result.stderr

    def decide(self):
        choices = self.report("--draft")[1]
        for row in choices["decisions"].values():
            row.update(replacement="nativebuild test", evidence="report 1", previous_command="npm test",
                       restore_point="tag before", owner="operator")
        self.save(choices)
        return choices

    def save(self, choices):
        (self.work / "choices.json").write_text(json.dumps(choices))

    def check(self):
        return self.report("--decisions", self.work / "choices.json")

    def test_complete_map_is_not_proof(self):
        self.assertEqual(self.report()[0], 1)
        self.decide()
        code, result = self.check()
        self.assertEqual((code, result["mapped"], result["docker_free"], result["open"]), (0, True, None, []))

    def test_each_docker_dependency_fails(self):
        for reason, (name, text) in SEEDS.items():
            with self.subTest(reason):
                (self.project / name).write_text(text)
                self.decide()
                code, result = self.check()
                self.assertEqual((code, result["docker_free"]), (1, False))
                self.assertTrue(any(reason in item for item in result["open"]), result["open"])
                (self.project / name).unlink()

    def test_buildx_call_fails(self):
        (self.project / "image.sh").write_text("#!/bin/sh\ndocker buildx build .\n")
        self.decide()
        code, result = self.check()
        self.assertEqual((code, result["docker_free"]), (1, False))

    def test_incomplete_or_stale_decisions_fail(self):
        choices = self.decide()
        name = next(iter(choices["decisions"]))
        for field in choices["decisions"][name]:
            with self.subTest(field):
                changed = json.loads(json.dumps(choices))
                changed["decisions"][name][field] = " "
                self.save(changed)
                self.assertIn(f"missing {field}", self.check()[1]["open"][0])
        self.save(dict(choices, decisions=dict(choices["decisions"], other={})))
        self.assertEqual(self.check()[0], 2)
        self.save(choices)
        (self.project / "package.json").write_text('{"name":"app","scripts":{"test":"node other.mjs"}}')
        self.assertIn("project changed", self.check()[1]["open"][0])


if __name__ == "__main__":
    unittest.main()
