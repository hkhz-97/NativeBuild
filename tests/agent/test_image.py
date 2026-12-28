"""NB-57. Offline image plans and one native build. No worker is contacted."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

from mcp_client import Client, tool_list
from review_host import connected, data, wait
from test_mcp import BINARY, ROOT

ARM = "linux/arm64"


class Image(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.work / "state"),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        self.example = shutil.copytree(ROOT / "example", self.work / "example")
        self.linux = shutil.copytree(ROOT / "fixtures/sqlite-web", self.work / "linux",
                                     ignore=shutil.ignore_patterns("node_modules", ".nativebuild", "dist"))
        self.out = self.work / "out"
        self.out.mkdir()
        self.roots = [self.example, self.linux, self.out]
        self.key = 0

    def client(self):
        client = Client(BINARY, self.roots, env=self.env, cwd=self.work)
        self.addCleanup(client.close)
        client.initialize()
        return client

    def read(self, client, action, **args):
        return data(client.call("image", action=action, **args))

    def submit(self, client, name="image", **args):
        self.key += 1
        args = {"context": str(self.example), "platform": ARM, "output": str(self.out / name),
                "request_key": f"key-{self.key}", **args}
        return data(client.call("image", action="build", **args))

    def direct(self, *args, cwd=None):
        return subprocess.run([BINARY, *args], cwd=cwd or self.work, env=self.env, capture_output=True, text=True)

    def test_inventory(self):
        client = self.client()
        plan = self.read(client, "inventory", project=str(self.linux))
        raw = json.loads(self.direct("inspect", ".", "--containers", cwd=self.linux).stdout)
        self.assertEqual({key: plan[key] for key in ("plan_digest", "docker_free", "blockers")},
                         {key: raw[key] for key in ("plan_digest", "docker_free", "blockers")})
        self.assertEqual([(row["kind"], row["name"], row["route"]) for row in plan["tasks"]],
                         [(row["kind"], row["name"], row["route"]) for row in raw["tasks"]])
        self.assertNotIn("worker", plan)
        chosen = self.read(client, "inventory", project=str(self.linux), worker="docker")
        self.assertEqual((chosen["worker"]["provider"], chosen["docker_free"]), ("docker", False))
        self.read(client, "inventory", project=str(self.linux), check_plan=plan["plan_digest"])
        (self.linux / "Dockerfile").write_text("FROM scratch\nCOPY index.html /\n")
        with self.assertRaisesRegex(ValueError, "different from check_plan"):
            self.read(client, "inventory", project=str(self.linux), check_plan=plan["plan_digest"])
        # An inventory digest is not a build approval.
        with self.assertRaises(KeyError):
            self.submit(client, approve=plan["plan_digest"])

    def test_explain(self):
        client = self.client()
        reply = self.read(client, "explain", context=str(self.example), platform=ARM)
        self.assertEqual((reply["blocked"], reply["requires_worker"], reply["plan"]["worker"]), (None, False, "local"))
        self.assertEqual(reply["plan"]["context"]["files"], ["Dockerfile", "index.html"])
        blocked = self.read(client, "explain", context=str(self.linux), platform=ARM)
        self.assertIn("unsupported FROM", blocked["blocked"])
        options = dict(mode="auto", worker="docker", socket=str(self.work / "none.sock"), target="build",
                       pull=True, no_cache=True)
        delegated = self.read(client, "explain", context=str(self.linux), platform=ARM, **options)
        plan = delegated["plan"]
        self.assertEqual((plan["worker"], plan["target"], plan["pull"], plan["no_cache"], plan["socket_found"]),
                         ("docker", "build", True, True, False))
        raw = json.loads(self.direct("explain", ".", ARM, "--mode", "auto", "--worker", "docker", "--socket",
                                     options["socket"], "--target", "build", "--pull", "--no-cache", cwd=self.linux).stdout)
        self.assertEqual(plan["context"]["digest"], raw["context"]["digest"])
        self.assertNotIn(raw["approval"], json.dumps(delegated))
        apple = self.read(client, "explain", context=str(self.linux), platform=ARM, mode="auto", worker="apple")
        self.assertEqual((apple["blocked"], apple["plan"]["worker"]), (None, "apple"))
        for args in (dict(platform="linux/riscv64"), dict(target="--help"), dict(target="missing"),
                     dict(context=str(self.work)), dict(mode="auto", worker="docker", socket="relative"),
                     dict(platform="linux/amd64", mode="auto", worker="apple"), dict(output=str(self.out / "x"))):
            with self.subTest(args=args), self.assertRaises((ValueError, KeyError)):
                self.read(client, "explain", **{"context": str(self.linux), "platform": ARM, **args})
        self.assertFalse((self.work / "state").exists())

    def test_build_and_verify(self):
        with connected(BINARY, self.roots, self.env, self.work) as (client, host):
            job = self.submit(client)
            review = job["review"]
            self.assertEqual((review["output"], review["image"]["worker"], review["pushes_image"]),
                             (str(self.out / "image"), "local", False))
            host.decide(job)
            job = wait(client, job)
            self.assertEqual(job["status"], "passed", job)
            digest = job["result"]["manifest_digest"]
            layout = self.out / "image"
            reply = self.read(client, "verify", input=str(layout), platform=ARM)
            self.assertEqual((reply["verified"], reply["manifest_digest"]), (True, digest))
            result = self.direct("build", ".", ARM, str(self.out / "direct"), cwd=self.example)
            self.assertEqual(result.stdout.strip(), digest)

            archive = self.out / "image.tar"
            with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as tar:
                for path in sorted(layout.rglob("*")):
                    tar.add(path, path.relative_to(layout), recursive=False)
            self.assertEqual(self.read(client, "verify", input=str(archive), platform=ARM)["manifest_digest"], digest)
            with self.assertRaises(ValueError):
                self.read(client, "verify", input=str(archive), platform="linux/amd64")
            blob = max((layout / "blobs/sha256").iterdir(), key=lambda path: path.stat().st_size)
            blob.write_bytes(blob.read_bytes()[:-1] + b"x")
            for path in (layout, self.example / "index.html", self.out / "missing", Path("image")):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    self.read(client, "verify", input=str(path), platform=ARM)
            outside = shutil.copytree(self.out / "direct", self.work / "outside")
            (self.out / "link").symlink_to(outside)
            for path in (outside, self.out / "link"):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "authorized root"):
                    self.read(client, "verify", input=str(path), platform=ARM)

            job = self.submit(client, "refused")
            host.decide(job, False)
            self.assertEqual(wait(client, job)["status"], "refused")
            for name, change in (("edited", lambda: (self.example / "index.html").write_text("changed")),
                                 ("taken", lambda: (self.out / "taken").mkdir())):
                job = self.submit(client, name)
                change()
                host.decide(job)
                self.assertNotEqual(wait(client, job)["status"], "passed", name)
            self.assertFalse((self.out / "refused").exists() or (self.out / "edited").exists())
            self.assertEqual(list((self.out / "taken").iterdir()), [])

    def test_delegated_review(self):
        """The review shows what leaves the host. A missing socket stops the build."""
        with connected(BINARY, self.roots, self.env, self.work) as (client, host):
            options = dict(context=str(self.linux), mode="auto", worker="docker", socket=str(self.work / "none.sock"),
                           target="runtime", pull=True, no_cache=True)
            job = self.submit(client, **options)
            image = job["review"]["image"]
            self.assertIn("send the listed files to the worker", job["review"]["effects"])
            self.assertEqual((image["socket"], image["target"], image["socket_found"]),
                             (options["socket"], "runtime", False))
            self.assertIn("app.js", image["context"]["files"])
            host.decide(job)
            job = wait(client, job)
            self.assertEqual(job["status"], "failed", job)
            self.assertIn("No image was published", job["result"]["message"])
            self.assertEqual(list(self.out.iterdir()), [])

            job = self.submit(client, **options)
            (self.work / "none.sock").touch()
            host.decide(job)
            self.assertEqual(wait(client, job)["status"], "stale")

    def test_contract_detects_drift(self):
        """Shared and implied fields must keep matching the default tool."""
        listing = json.loads(tool_list(BINARY))
        register = ROOT / "tests/agent/routes.json"

        def check(change):
            copy = json.loads(json.dumps(listing))
            image = next(tool for tool in copy["result"]["tools"] if tool["name"] == "nativebuild_image")
            change({branch["properties"]["action"]["const"]: branch for branch in image["inputSchema"]["oneOf"]})
            path = self.work / "tools.json"
            path.write_text(json.dumps(copy))
            return subprocess.run([sys.executable, "-B", ROOT / "tests/agent/coverage.py", "--binary", BINARY,
                                   "--tools", path, "--previous", register], capture_output=True, text=True)

        self.assertEqual(check(lambda actions: None).returncode, 0)
        flag = {"type": "boolean"}
        for change in (lambda a: a["build"]["properties"].update(priority={"type": "string"}),
                       lambda a: a["build"]["properties"].update(in_place=flag, approve={"type": "string"}),
                       lambda a: a["inventory"]["properties"].update(containers=flag),
                       lambda a: a["build"]["required"].remove("platform"),
                       lambda a: a["explain"]["properties"].update(request_key={"type": "string", "maxLength": 80})):
            self.assertNotEqual(check(change).returncode, 0)

    def test_refusals(self):
        client = self.client()
        self.assertEqual(self.submit(client)["status"], "review_only")
        (self.out / "existing").mkdir()
        (self.work / "alias").symlink_to(self.out)
        for args in (dict(output="image"), dict(output=str(self.example / "image")), dict(output=str(self.out / "existing")),
                     dict(output=str(self.work / "alias/image")), dict(output=str(self.out / "missing/image")),
                     dict(context=str(self.linux)), dict(in_place=True), dict(reuse=True), dict(approve="0" * 64),
                     dict(no_wait=True, queue_timeout=1), dict(platform="linux/riscv64")):
            with self.subTest(args=args), self.assertRaises((ValueError, KeyError)):
                self.submit(client, **args)
        self.assertEqual([path.name for path in self.out.iterdir()], ["existing"])


if __name__ == "__main__":
    unittest.main()
