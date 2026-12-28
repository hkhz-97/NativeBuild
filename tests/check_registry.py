"""NB-43. Pull and push against a disposable local registry, without a worker or VM."""
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest

from registry_fixture import PASSWORD, Registry

ROOT = Path(__file__).resolve().parents[1]
BINARY = str(Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve() / "release/nativebuild")
ARM = "linux/arm64"


class Transfers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.work / "state"), TMPDIR=str(self.work),
                        PATH="/usr/bin:/bin")
        self.out = self.work / "image"
        self.run_cli("build", ROOT / "example", ARM, self.out)
        self.manifest = json.loads((self.out / "index.json").read_text())["manifests"][0]["digest"]

    def registry(self, auth=None):
        registry = Registry(auth)
        self.addCleanup(registry.close)
        if auth:
            self.env.update(NATIVEBUILD_REGISTRY_HOST=registry.host, NATIVEBUILD_REGISTRY_USERNAME="user",
                            NATIVEBUILD_REGISTRY_PASSWORD=PASSWORD)
        return registry

    def run_cli(self, *args, error=None):
        result = subprocess.run([BINARY, *map(str, args)], cwd=self.work, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotIn(PASSWORD, result.stdout + result.stderr)
        self.assertNotIn("token-", result.stdout + result.stderr)
        if error:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout) if result.stdout.startswith("{") else result.stdout

    def approved(self, *args, error=None):
        review = self.run_cli(*args)
        return self.run_cli(*args, "--approve", review["approval"], error=error)

    def push(self, registry, *extra, tag="v1", **kwargs):
        return self.approved("push", self.out, ARM, f"{registry.host}/team/app:{tag}", *extra, **kwargs)

    def pull(self, registry, *extra, name="copy", wanted=":v1", **kwargs):
        return self.approved("pull", f"{registry.host}/team/app{wanted}", ARM, self.work / name, *extra, **kwargs)

    def test_round_trip(self):
        registry = self.registry()
        review = self.run_cli("push", self.out, ARM, f"{registry.host}/team/app:v1")
        self.assertEqual((review["manifest_digest"], review["replaces"]), (self.manifest, None))
        self.assertEqual({name for name, _ in registry.log}, {"GET"})
        done = self.push(registry)
        self.assertEqual((done["changed"], done["uploaded_blobs"], done["reused_blobs"]), (True, 2, 0))
        self.assertEqual(registry.sent, done["uploaded_bytes"])

        # A second tag sends no blob again. An unchanged tag sends nothing at all.
        self.assertEqual(self.push(registry, tag="v2")["reused_blobs"], 2)
        self.assertEqual(registry.sent, done["uploaded_bytes"])
        writes = len(registry.calls("PUT"))
        self.assertFalse(self.push(registry)["changed"])
        self.assertEqual(len(registry.calls("PUT")), writes)

        image = self.pull(registry)["image"]
        self.assertEqual(image["manifest_digest"], self.manifest)
        self.run_cli("verify-image", self.work / "copy", ARM)
        self.pull(registry, name="exact", wanted="@" + self.manifest)
        self.run_cli("pull", f"{registry.host}/team/app:v1", ARM, self.work / "copy", error="new output directory")
        self.run_cli("pull", f"{registry.host}/team/app:v9", ARM, self.work / "none", error="no such image")

    def test_index_selects_one_platform(self):
        registry = self.registry()
        self.push(registry)
        size = len(registry.manifests[self.manifest])
        entry = dict(mediaType="application/vnd.oci.image.manifest.v1+json", digest=self.manifest, size=size,
                     platform=dict(os="linux", architecture="arm64"))
        index = dict(schemaVersion=2, mediaType="application/vnd.oci.image.index.v1+json", manifests=[entry])
        root = registry.put("many", index)
        source = f"{registry.host}/team/app:many"
        review = self.run_cli("pull", source, ARM, self.work / "copy")
        self.assertEqual((review["root_digest"], review["manifest_digest"]), (root, self.manifest))
        self.pull(registry, wanted=":many")
        self.run_cli("pull", source, "linux/amd64", self.work / "amd", error="exactly one image")
        registry.put("many", dict(index, manifests=[entry, entry]))
        self.run_cli("pull", source, ARM, self.work / "two", error="exactly one image")

    def test_credentials(self):
        for auth in ("basic", "bearer"):
            with self.subTest(auth=auth):
                registry = self.registry(auth)
                target = f"{registry.host}/team/app:v1"
                self.run_cli("push", self.out, ARM, target, error="credentials")
                if auth == "bearer":
                    registry.uses = 3
                self.assertTrue(self.push(registry, "--credentials", "env")["changed"])
                self.pull(registry, "--credentials", "env", name=f"copy-{auth}")
        self.assertGreater(len([path for path in registry.calls("GET") if path.startswith("/token")]), 4)
        with self.subTest("expired login"):
            self.env["NATIVEBUILD_REGISTRY_PASSWORD"] = "expired-value"
            self.run_cli("pull", target, ARM, self.work / "no", "--credentials", "env", error="rejected these credentials")
        with self.subTest("another registry"):
            other, before = Registry("basic"), len(registry.log)
            self.addCleanup(other.close)
            self.run_cli("pull", f"{other.host}/team/app:v1", ARM, self.work / "no", "--credentials", "env", error="names another registry")
            self.assertEqual((other.log, len(registry.log)), ([], before))
        with self.subTest("foreign login service"):
            thief = Registry("bearer")
            self.addCleanup(thief.close)
            registry.faults["realm"] = f"http://{thief.host}/token"
            self.run_cli("pull", target, ARM, self.work / "no", "--credentials", "env", error="No credentials were sent")
            self.assertEqual(thief.log, [])
        leftovers = [path for path in self.work.rglob("*") if path.is_file() and PASSWORD.encode() in path.read_bytes()]
        self.assertEqual(leftovers, [])

    def test_redirect_drops_credentials(self):
        registry = self.registry("bearer")
        self.push(registry, "--credentials", "env")
        store = Registry()
        self.addCleanup(store.close)
        store.cdn = registry
        registry.cdn = store
        store.host = store.host.replace("localhost", "127.0.0.1")
        self.pull(registry, "--credentials", "env")
        self.assertEqual(store.leaks, [None, None])

    def test_reviewed_destination(self):
        registry = self.registry()
        target = f"{registry.host}/team/app:v1"
        review = self.run_cli("push", self.out, ARM, target)
        for wrong in ("0" * 64, review["approval"].upper()):
            self.run_cli("push", self.out, ARM, target, "--approve", wrong, error="stale transfer approval")
        self.run_cli("push", self.out, ARM, f"{registry.host}/team/app:v2", "--approve", review["approval"], error="stale")
        registry.put("v1", dict(schemaVersion=2, other=True))
        self.run_cli("push", self.out, ARM, target, "--approve", review["approval"], error="stale transfer approval")
        self.assertEqual(registry.calls("POST") + registry.calls("PUT"), [])

        # The tag moves while blobs upload. The other image stays published.
        moved = {}
        registry.before["POST", "uploads"] = lambda: moved.update(tag=registry.put("v1", dict(schemaVersion=2, moved=True)))
        self.push(registry, error="Nothing was tagged")
        self.assertEqual(registry.tags["v1"], moved["tag"])
        registry.denied.add("team")
        self.run_cli("push", self.out, ARM, target, error="denied access")
        for bad in ("app:v1", f"{registry.host}/team/app", f"{registry.host}/team/app@{self.manifest}",
                    f"{registry.host}/team/../app:v1", f"{registry.host}/team/app:v1\"\nurl=x", "user:pw@host.example/app:v1"):
            with self.subTest(bad=bad):
                self.run_cli("push", self.out, ARM, bad, error="Use HOST" if "@" not in bad or "pw" in bad else "exactly one")

    def test_interrupted_upload(self):
        registry = self.registry()
        blobs = json.loads((self.out / "blobs/sha256" / self.manifest[7:]).read_text())
        first = min(blobs["config"]["digest"], blobs["layers"][0]["digest"])
        registry.faults["drop_upload"] = True
        self.push(registry, error="Repeat the command")
        self.assertEqual((registry.tags, registry.blobs), ({}, {}))
        registry.blobs[first] = (self.out / "blobs/sha256" / first[7:]).read_bytes()
        done = self.push(registry)
        self.assertEqual((done["uploaded_blobs"], done["reused_blobs"]), (1, 1))
        registry.tags.clear()
        registry.blobs.clear()
        registry.faults["upload"] = "http://127.0.0.1:9"
        self.push(registry, error="redirected the upload")
        self.assertEqual(registry.tags, {})

    def test_changed_downloads(self):
        registry = self.registry()
        self.push(registry)
        for name, fault, error in (
                ("altered", dict(blob=lambda data: data[:-1] + b"x"), "sent an invalid image"),
                ("short", dict(blob=lambda data: data[:-1]), "blob with another size"),
                ("long", dict(blob=lambda data: data + b"x"), "more data than expected"),
                ("manifest", dict(manifest=lambda data: data + b" "), "manifest with another digest")):
            with self.subTest(name):
                source = f"{registry.host}/team/app:v1"
                registry.faults = {}
                approval = self.run_cli("pull", source, ARM, self.work / "bad")["approval"]
                registry.faults = fault
                self.run_cli("pull", source, ARM, self.work / "bad", "--approve", approval, error=error)
        registry.faults = {}
        registry.before["GET", "blobs"] = lambda: registry.put("v1", dict(schemaVersion=2, manifests=[]))
        self.pull(registry, name="bad", error="exactly one image")
        self.assertEqual({path.name for path in self.work.iterdir()} & {"bad"}, set())
        self.assertEqual([path for path in self.work.iterdir() if path.name.startswith(".tmp")], [])

    def test_local_changes(self):
        registry = self.registry()
        target = f"{registry.host}/team/app:v1"
        approval = self.run_cli("push", self.out, ARM, target)["approval"]
        store = self.out / "blobs/sha256"
        blob = store / json.loads((store / self.manifest[7:]).read_text())["layers"][0]["digest"][7:]
        data = bytearray(blob.read_bytes())
        data[512] ^= 1
        blob.write_bytes(data)
        self.run_cli("push", self.out, ARM, target, "--approve", approval, error="OCI layer digest")
        self.assertEqual(registry.calls("POST"), [])

    def test_cancellation(self):
        registry = self.registry()
        target = f"{registry.host}/team/app:v1"
        approval = self.run_cli("push", self.out, ARM, target)["approval"]
        reached = []
        registry.before["POST", "uploads"] = lambda: (reached.append(True), time.sleep(3))
        process = subprocess.Popen([BINARY, "push", self.out, ARM, target, "--approve", approval], cwd=self.work,
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.monotonic() + 10
        while not reached and time.monotonic() < deadline:
            time.sleep(.01)
        process.send_signal(signal.SIGINT)
        _, error = process.communicate(timeout=2.5)
        self.assertNotEqual(process.returncode, 0)
        self.assertIn("cancelled", error)
        self.assertEqual(registry.tags, {})


if __name__ == "__main__":
    unittest.main()
