import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import unittest


NODE = shutil.which("node")
PRELOAD = Path(__file__).resolve().parents[1] / "src/node/next_compiler.cjs"
CONFIG = {"compilerOptions": {"incremental": True}, "files": ["./index.ts"]}
STOCK_CONFIG = {"stock": "--showConfig"}
LAUNCHER = """
async function runTypeScriptCli({args}) { return { stock: args[0] }; }
exports.runTypeScriptCli = runTypeScriptCli;
exports.getTypeScriptConfigurationCli = () => runTypeScriptCli({args: ["--showConfig"]});
"""
CALLER = """
const { runTypeScriptCli, getTypeScriptConfigurationCli } = require("./runTypeScriptCli");
module.exports = async function() {
  const cwd = process.cwd();
  const tscPath = cwd + "/node_modules/typescript/bin/tsc";
  const args = ["--project", cwd + "/tsconfig.json", "--noEmit", "--declarationMap", "false",
                "--emitDeclarationOnly", "false", "--tsBuildInfoFile", cwd + "/.next/cache/.tsbuildinfo"];
  let diagnostics = 0;
  const options = { cwd, tscPath, args, onFirstOutput: () => diagnostics++, ...JSON.parse(process.env.CHANGE) };
  const configOptions = { baseDir: cwd, tsConfigPath: cwd + "/tsconfig.json", tscPath };
  const config = process.env.CONFIG === "skip" ? undefined :
    await getTypeScriptConfigurationCli({...configOptions, ...JSON.parse(process.env.CONFIG)});
  if (process.env.ONLY_CONFIG) {
    console.log(JSON.stringify({config}));
    return;
  }
  const extra = config && await getTypeScriptConfigurationCli(configOptions);
  const result = await runTypeScriptCli(options);
  const repeat = await runTypeScriptCli(options);
  const late = await getTypeScriptConfigurationCli(configOptions);
  console.log(JSON.stringify({config, extra, result, repeat, late, diagnostics}));
};
"""
NEXT = """
if (process.env.NATIVEBUILD_NEXT_COMPILER_FD || process.execArgv.length) throw Error("Leaked preload");
require("../lib/typescript/runTypeCheckCli")().catch(e => { console.error(e.message); process.exitCode = 1; });
"""


@unittest.skipUnless(NODE, "Requires Node.js")
class NextCompilerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        dist = self.root / "node_modules/next/dist"
        self.next = dist / "bin/next"
        self.next.parent.mkdir(parents=True)
        self.next.write_text(NEXT)
        self.preload = self.root / "preload.cjs"
        self.output = self.root / ".nativebuild/next-show-config.json"
        self.output.parent.mkdir()
        script = PRELOAD.read_text()
        self.modules = dist / "lib/typescript"
        self.modules.mkdir(parents=True)
        for name, source, digest in [
            ("runTypeScriptCli.js", LAUNCHER, "9462f0a83eb0c24e7cd1c33d22abade44e63664ff2897a74ddb88b70abe3c16a"),
            ("runTypeCheckCli.js", CALLER, "ebec45a6082332d8bb4938ee2d382c63eeee46f95323e6d7e8d2d41d60252682"),
        ]:
            (self.modules / name).write_text(source)
            script = script.replace(digest, hashlib.sha256(source.encode()).hexdigest())
        self.preload.write_text(script)

    def invoke(self, reply=None, *, failed=None, config_reply=None, config_change=None,
               output=json.dumps(CONFIG), only_config=False, **change):
        server, child = socket.socketpair()
        with server, child:
            server.settimeout(10)
            with_config = config_reply is not None or config_change is not None
            env = dict(NATIVEBUILD_NEXT_COMPILER_FD=str(child.fileno()), CHANGE=json.dumps(change),
                       CONFIG=json.dumps(config_change or {}) if with_config else "skip",
                       ONLY_CONFIG="1" if only_config else "")
            args = [NODE, "--require", self.preload, self.next, "build", "--turbopack"]
            with subprocess.Popen(args, cwd=self.root, env=env, pass_fds=(child.fileno(),),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as process:
                child.close()
                try:
                    if config_reply is not None:
                        self.assertEqual(server.recv(2), b"\x02")
                        if callable(output):
                            output(self.output)
                        elif output is not None:
                            self.output.write_text(output)
                        if config_reply:
                            server.sendall(config_reply)
                        else:
                            server.shutdown(socket.SHUT_WR)
                    self.assertEqual(server.recv(2), b"" if reply is None else b"\x01")
                    if reply is not None:
                        server.sendall(reply)
                        server.shutdown(socket.SHUT_WR)
                    output, errors = process.communicate(timeout=10)
                finally:
                    if process.poll() is None:
                        process.kill()
                if failed:
                    self.assertEqual(process.returncode, 1)
                    self.assertIn(failed, errors)
                    self.assertEqual(output, "")
                    return
                self.assertEqual(process.returncode, 0, errors)
                data = json.loads(output)
                if only_config:
                    return data
                if with_config:
                    self.assertEqual(data["extra"], STOCK_CONFIG)
                self.assertEqual(data["late"], STOCK_CONFIG)
                self.assertEqual(data["repeat"], {"stock": change.get("args", ["--project"])[0]})
                return data

    def test_only_the_first_check_uses_the_channel(self):
        for code in (0, 1, 2):
            with self.subTest(code=code):
                result = self.invoke(bytes([code]))
                self.assertEqual(result["result"], dict(exitCode=code, signal=None, stdout="", stderr=""))
                self.assertEqual(result["diagnostics"], int(code != 0))

    def test_no_retry_after_dispatch(self):
        for reply, error in ((b"", "Compiler channel closed"), (b"\x03", "Invalid compiler reply"),
                             (b"\0\0", "Invalid compiler reply")):
            with self.subTest(reply=reply):
                self.invoke(reply, failed=error)
                self.invoke(config_reply=reply, output=None, failed=error)

    def test_config_then_check_once_per_command(self):
        for code in (0, 1, 2):
            with self.subTest(code=code):
                result = self.invoke(bytes([code]), config_reply=b"\0")
                self.assertEqual(result["config"], CONFIG)
                self.assertEqual(result["result"], dict(exitCode=code, signal=None, stdout="", stderr=""))
                self.assertEqual(result["diagnostics"], int(code != 0))
                self.assertFalse(self.output.exists())

    def test_config_only_does_not_keep_node_alive(self):
        self.assertEqual(self.invoke(config_reply=b"\0", only_config=True), {"config": CONFIG})
        self.assertFalse(self.output.exists())

    def test_config_diagnostics_and_parse_failure_consume_output(self):
        for status, output, error in [
            (1, "  error TS5083: Cannot read file.\n", "error TS5083: Cannot read file.\n"),
            (2, "error TS5023: Unknown option.", "error TS5023: Unknown option."),
            (0, '{"compilerOptions":{}} trailing', "Could not parse output from TypeScript's --showConfig."),
        ]:
            with self.subTest(status=status):
                self.invoke(config_reply=bytes([status]), output=output, failed=error)
                self.assertFalse(self.output.exists())

    def test_unknown_configuration_preserves_both_stock_calls(self):
        for change in (dict(baseDir="elsewhere"), dict(tsConfigPath="other"), dict(tscPath="other")):
            with self.subTest(change=change):
                result = self.invoke(config_change=change)
                self.assertEqual(result["config"], STOCK_CONFIG)
                self.assertEqual(result["result"], {"stock": "--project"})

    def test_config_does_not_authorize_an_unexpected_check(self):
        result = self.invoke(config_reply=b"\0", captureOutput=True)
        self.assertEqual(result["config"], CONFIG)
        self.assertEqual(result["result"], {"stock": "--project"})

    def test_stale_config_rejected_before_dispatch(self):
        self.output.write_text("{}")
        self.invoke(config_change={}, failed="Expected fresh compiler configuration output")
        self.assertEqual(self.output.read_text(), "{}")

    def test_missing_nonregular_and_linked_config_rejected(self):
        self.invoke(config_reply=b"\0", output=None, failed="Invalid compiler configuration output")
        self.invoke(config_reply=b"\0", output=Path.mkdir, failed="Invalid compiler configuration output")
        self.output.rmdir()
        other = self.root / "other.json"
        other.write_text("{}")
        for link in (os.symlink, os.link):
            with self.subTest(link=link):
                self.invoke(config_reply=b"\0", output=lambda path: link(other, path),
                            failed="Invalid compiler configuration output")
                self.assertEqual(other.read_text(), "{}")
                self.output.unlink()

    def test_replaced_directory_rejected(self):
        def replace(path):
            path.parent.rename(self.root / "before")
            path.parent.mkdir()
            path.write_text("{}")

        self.invoke(config_reply=b"\0", output=replace, failed="Invalid compiler configuration output")
        self.assertEqual(self.output.read_text(), "{}")

    def test_oversized_config_rejected(self):
        def oversize(path):
            with path.open("wb") as stream:
                stream.truncate(16 * 1024 * 1024 + 1)

        self.invoke(config_reply=b"\0", output=oversize, failed="Oversized compiler configuration output")
        self.assertFalse(self.output.exists())

    def test_unexpected_arguments_keep_original_command(self):
        for change in (dict(cwd="elsewhere"), dict(tscPath="other"), dict(args=["--project"]), dict(captureOutput=True)):
            with self.subTest(change=change):
                self.assertEqual(self.invoke(**change)["result"], {"stock": "--project"})

    def test_either_pin_changing_disables_the_preload(self):
        for path in self.modules.iterdir():
            with self.subTest(name=path.name):
                content = path.read_bytes()
                path.write_bytes(content + b"\n")
                result = self.invoke(config_change={})
                self.assertEqual(result["config"], STOCK_CONFIG)
                self.assertEqual(result["result"], {"stock": "--project"})
                path.write_bytes(content)
