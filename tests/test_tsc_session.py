import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


NODE = shutil.which("node")
HOST = Path(__file__).resolve().with_name("tsc_session.cjs")
COMPILER = """
exports.version = "5.9.3";
let calls = 0;
exports.executeCommandLine = (system, done, args) => {
  system.write(JSON.stringify([++calls, system.getCurrentDirectory(), args]));
  done();
  system.exit(calls === 1 ? 2 : 0);
};
"""
CLI = """
process.stdout.write(JSON.stringify(["child", process.cwd(), process.argv.slice(2)]));
process.stderr.write("child diagnostic");
process.exitCode = 1;
"""


@unittest.skipUnless(NODE, "Requires Node.js")
class TypeScriptSessionTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.args = ["--project", str(self.root / "tsconfig.json"), "--noEmit", "--declarationMap", "false",
                     "--emitDeclarationOnly", "false", "--tsBuildInfoFile",
                     str(self.root / ".next/cache/.tsbuildinfo")]

    def replies(self, mode=None, *, project=False):
        dependencies = self.root if mode else self.root / "deps"
        module = dependencies / "node_modules/typescript"
        (module / "bin").mkdir(parents=True)
        (module / "index.js").write_text(COMPILER)
        (module / "bin/tsc").write_text(CLI)
        flags = [mode, *self.args] if mode else []
        first = '{"id":1,"project":true}' if project else '{"id":1}'
        result = subprocess.run([NODE, HOST, *flags], cwd=self.root, env={}, timeout=10, capture_output=True,
                                input=first + '\n{"id":2}\n', text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = result.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.startswith("NB_RESULT ") for line in lines))
        return [json.loads(line.removeprefix("NB_RESULT ")) for line in lines]

    def check_reply(self, reply, index, args, code, *, cwd=None, child=False):
        self.assertEqual(json.loads(reply.pop("stdout")), ["child" if child else index, str(cwd or self.root), args])
        stderr = "child diagnostic" if child else ""
        self.assertEqual(reply, dict(id=index, returncode=code, stderr=stderr, compilations=1))

    def test_snapshot_requests_change_directory(self):
        snapshots = [self.root / f"snapshot-{i}" for i in (1, 2)]
        for directory in snapshots:
            directory.mkdir()
        args = ["--noEmit", "--incremental", "--tsBuildInfoFile", "tsconfig.tsbuildinfo"]
        first, second = self.replies()
        self.check_reply(first, 1, args, 2, cwd=snapshots[0])
        self.check_reply(second, 2, args, 0, cwd=snapshots[1])

    def test_next_requests_keep_the_project_and_compiler_arguments(self):
        first, second = self.replies("--next")
        self.check_reply(first, 1, self.args, 2)
        self.check_reply(second, 2, self.args, 0)

    def after_project(self, mode):
        probe = [NODE, "-p", "typeof require('node:module').flushCompileCache"]
        if subprocess.check_output(probe, env={}, text=True, timeout=10).strip() != "function":
            self.skipTest("Project checks require Node.js compile cache support")
        first, second = self.replies(mode, project=True)
        self.check_reply(first, 1, ["--noEmit", "--incremental", "--tsBuildInfoFile", ".next/cache/.tsbuildinfo"], 2)
        return second

    def test_next_reuses_the_project_compiler(self):
        self.check_reply(self.after_project("--next"), 2, self.args, 0)

    def test_next_fresh_forwards_the_child_output_and_status(self):
        self.check_reply(self.after_project("--next-fresh"), 2, self.args, 1, child=True)
