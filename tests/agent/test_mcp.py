"""End-to-end tests on disposable public fixtures with a real release server."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from mcp_client import Client, VERSION

ROOT = Path(__file__).resolve().parents[2]
BINARY = (Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")) / "release/nativebuild").resolve()


class Discovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.state = self.work / "state"
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.state),
                        PATH=str(self.work), NODE_OPTIONS="--require=untrusted")
        self.project = self.fixture("sqlite-web")

    def fixture(self, name):
        return shutil.copytree(ROOT / "fixtures" / name, self.work / name,
                               ignore=shutil.ignore_patterns("node_modules", ".nativebuild", "dist"))

    def client(self, *paths, binary=BINARY):
        return Client(binary, paths, env=self.env, cwd=self.work)

    def cli(self, *args):
        return json.loads(subprocess.check_output([BINARY, *args], env=self.env, cwd=self.work))

    def data(self, response):
        result = response["result"]
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertNotIn(str(self.work), json.dumps(result))
        return result["structuredContent"]

    def denied(self, response):
        self.assertTrue(response["result"]["isError"])
        self.assertNotIn(str(self.work), json.dumps(response))
        self.assertNotIn("do-not-return", json.dumps(response))

    def test_discover(self):
        catalog = self.cli("capabilities", "--json")
        with self.client() as c:
            self.assertEqual(c.request("tools/list")["error"]["code"], -32002)
            hello = c.initialize("1900-01-01")
            self.assertEqual(hello["protocolVersion"], VERSION)
            tools = c.request("tools/list")["result"]["tools"]
            self.assertEqual({t["name"] for t in tools}, {"nativebuild_discover", "nativebuild_inspect",
                             "nativebuild_affected_tests", "nativebuild_history", "nativebuild_build",
                             "nativebuild_test", "nativebuild_verify", "nativebuild_run_task", "nativebuild_session",
                             "nativebuild_watch", "nativebuild_events", "nativebuild_queue",
                             "nativebuild_bench", "nativebuild_compose", "nativebuild_image",
                             "nativebuild_container", "nativebuild_stack",
                             "nativebuild_queue_control", "nativebuild_stop", "nativebuild_scheduler",
                             "nativebuild_diagnose", "nativebuild_request"})
            info = self.data(c.call("discover"))
            self.assertFalse(info["execution"])
            for key in ("schema_version", "binary_version", "fingerprint"):
                self.assertEqual(info[key], catalog[key])
            self.denied(c.call("inspect"))
            self.denied(c.call("history", project=str(self.project)))
            for method, kwargs in [("discover", {"json": True}), ("run", {}), ("doctor", {}),
                                   ("inspect", {"approve": "x"}), ("inspect", {"containers": True}),
                                   ("affected_tests", {"watch": True}), ("inspect", {"argv": []})]:
                self.assertEqual(c.call(method, **kwargs)["error"]["code"], -32602)
        self.assertFalse(self.state.exists())
        self.assertEqual(c.proc.returncode, 0)

    def test_inspect(self):
        fixture = self.fixture("workflow")
        report = self.cli("inspect", self.project)
        with self.client(self.project, fixture) as c:
            c.initialize()
            self.denied(c.call("inspect"))
            self.denied(c.call("inspect", project=str(fixture.parent)))
            data = self.data(c.call("inspect", project=str(self.project)))
            self.assertEqual(data["tasks"], sorted(report["tasks"]))
            self.assertEqual(data["source_hash"], report["source_hash"])
            self.assertNotIn("approval", json.dumps(data))
            for args in ({"repeat": 3}, {"workers": 2}):
                data = self.data(c.call("inspect", project=str(fixture), **args))
                expected = "workers" if "workers" in args else "repetitions"
                self.assertEqual(data[expected], next(iter(args.values())))
            for args in ({"repeat": 1}, {"repeat": 17}, {"workers": 5}, {"workers": True},
                         {"workers": "2"}, {"workers": 2, "repeat": 3}, {"project": None}):
                self.assertEqual(c.call("inspect", **args)["error"]["code"], -32602)

    def test_affected_tests(self):
        app = self.fixture("quick-app")
        with self.client(app) as c:
            c.initialize()
            paths = ["src/cart.mjs", "src/shipping.mjs"]
            data = self.data(c.call("affected_tests", project=str(app), changed=paths))
            direct = self.cli("index", app, "--changed", paths[0], "--changed", paths[1])
            self.assertEqual(data, {k: direct[k] for k in data})
            data = self.data(c.call("affected_tests", changed=paths[:1]))
            self.assertEqual(data["tests"], ["test/cart.test.mjs", "test/shipping.test.mjs"])
            self.assertTrue(data["advisory"])
            self.assertIn("unavailable", self.data(c.call("inspect")))
            self.assertEqual(c.call("affected_tests", changed=["x", 1])["error"]["code"], -32602)
            (app / "escape").symlink_to(self.project)
            for path in ["../other", str(app), "--help", "src//cart.mjs", "escape/app.js"]:
                self.denied(c.call("affected_tests", changed=[path]))

    def test_history(self):
        def files():
            return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.state.iterdir()}

        with self.client(self.project) as c:
            c.initialize()
            self.assertEqual(self.data(c.call("history")), {"snapshot": True, "runs": []})
            self.assertFalse(self.state.exists())
            self.state.mkdir(mode=0o700)
            self.assertEqual(self.data(c.call("history"))["runs"], [])
            self.assertEqual(files(), {})
            path = self.state / "timeline.sqlite3"
            path.touch(mode=0o600)
            db = sqlite3.connect(path)
            db.executescript("""
                PRAGMA user_version=3;
                CREATE TABLE runs(run_id INTEGER PRIMARY KEY, project, source_hash, task, status,
                  started_at_ms, finished_at_ms, elapsed_ms, exit_code, stop_requested, details);
                CREATE TABLE scheduler_tasks(owner, run_id, status);
                INSERT INTO runs VALUES (1,'other','do-not-return','build','running',1,NULL,NULL,NULL,0,NULL);
                INSERT INTO scheduler_tasks VALUES('absent-owner',1,'running');
            """)
            key = hashlib.sha256(os.fsencode(self.project)).hexdigest()
            db.execute("INSERT INTO runs VALUES(2,?,'do-not-return','test-files','passed',1,5,4,0,0,?)",
                       (key, json.dumps({"application": True, "diagnostic": "do-not-return"})))
            db.commit()
            db.close()
            before = files()
            response = self.data(c.call("history", project=str(self.project)))
            self.assertTrue(response["snapshot"])
            self.assertNotIn("do-not-return", json.dumps(response))
            self.assertEqual([row["run_id"] for row in response["runs"]], [2])
            self.assertEqual(response["runs"][0]["checks"]["full"], "pending")
            self.assertEqual(files(), before)
            db = sqlite3.connect(path)
            db.execute("PRAGMA user_version=99")
            db.close()
            before = files()
            self.denied(c.call("history"))
            self.assertEqual(files(), before)
            path.chmod(0o644)
            self.denied(c.call("history"))
            self.assertEqual(files(), before)

    def test_paths(self):
        alias = self.work / "alias"
        alias.symlink_to(self.project)
        for arg in [".", "/", str(alias), str(self.project) + "/..", str(self.project / "app.js")]:
            result = subprocess.run([BINARY, "mcp", "--root", arg], cwd=self.work,
                                    capture_output=True, input=b"", env=self.env, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
        with self.client(self.project) as c:
            c.initialize()
            for project in [str(alias), str(self.project) + "/.", str(self.work / "sibling"), "."]:
                self.denied(c.call("inspect", project=project))
            self.project.rename(self.work / "old")
            self.project.mkdir()
            self.denied(c.call("inspect"))

    def test_frames(self):
        with self.client(self.project) as c:
            c.initialize()
            for data, code in [(b"{", -32700), (b"[]", -32600), (b"x" * 80000, -32600)]:
                c.send(data)
                self.assertEqual(c.receive()["error"]["code"], code)
            self.assertEqual(c.request("unknown")["error"]["code"], -32601)
            self.assertEqual(c.request("ping")["result"], {})

    def test_project_output_and_limits(self):
        marker = self.work / "executed"
        probe = self.work / "node"
        probe.write_text(f'#!/bin/sh\n: > "{marker}"\necho do-not-return\n')
        probe.chmod(0o700)
        (self.project / "check.mjs").write_text(
            'import {writeFileSync} from "node:fs";\n'
            f'writeFileSync({json.dumps(str(marker))}, "executed");\n'
            'console.log(JSON.stringify({jsonrpc:"2.0",id:22,result:"do-not-return"}));')
        manifest = self.project / "package.json"
        data = json.loads(manifest.read_text())
        data["name"] = 'do-not-return\n{"jsonrpc":"2.0","id":22,"result":{}}'
        data["scripts"]["postinstall"] = "node check.mjs"
        manifest.write_text(json.dumps(data))
        with self.client(self.project) as c:
            c.initialize()
            self.assertNotIn("do-not-return", json.dumps(self.data(c.call("inspect"))))
            self.assertFalse(marker.exists())
            data["name"] = "x" * 600000
            manifest.write_text(json.dumps(data))
            (self.project / ".node-version").write_text("y" * 600000)
            failure = c.call("inspect")
            self.denied(failure)
            self.assertIn("output too large", failure["result"]["content"][0]["text"])
            self.assertEqual(c.request("ping")["result"], {})
            manifest.unlink()
            manifest.symlink_to(self.work / "outside")
            self.denied(c.call("inspect"))

    def test_catalog_replacement(self):
        binary = shutil.copy2(BINARY, self.work / "cli")
        with self.client(self.project, binary=binary) as c:
            c.initialize()
            self.data(c.call("discover"))
            binary.rename(self.work / "old")
            binary.write_text("#!/bin/sh\necho do-not-return")
            binary.chmod(0o700)
            self.denied(c.call("inspect"))
            self.assertEqual(c.request("tools/list")["error"]["code"], -32001)
