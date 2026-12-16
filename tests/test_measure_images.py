"""Offline image benchmark checks. No external worker required."""
import gzip
import hashlib
import io
import json
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import measure_images as bench
from image_fixture import inspect_fixture


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def write_layout(layout, source, *, user="1000:1000", stale=False, extra=None,
                 app_mode=0o755, data_link="/data"):
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True)
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')

    def blob(data, kind):
        if not isinstance(data, bytes):
            data = json.dumps(data).encode()
        key = digest(data)
        (blobs / key[7:]).write_bytes(data)
        return dict(mediaType="application/vnd.oci.image." + kind, digest=key, size=len(data))

    postgres = (source / "integration.mjs").exists()
    if postgres:
        files = {f"app/{name}": (source / name).read_bytes() for name in (
            "pricing/price.mjs", "pricing/invoice.mjs", "migrations/001_sales.sql",
            "shared.mjs", "total.mjs", "stage.mjs", "integration.mjs")}
        files["app/smoke.mjs"] = (source / "runtime/smoke.mjs").read_bytes()
        files["app/node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"] = bytes.fromhex("00010000")
        for exe in ("postgres", "initdb", "pg_ctl"):
            files["app/node_modules/@embedded-postgres/linux-arm64/native/bin/" + exe] = (
                bytes.fromhex("7f454c460201") + bytes(12) + bytes.fromhex("b700"))
    else:
        files = {f"app/{name}": (source / name).read_bytes()
                 for name in ("app.js", "web.mjs", "smoke.mjs", "cover.svg")}
        if stale:
            files["app/app.js"] = b"old"
        files["app/shelf.js"] = b"addEventListener('click',show)"
        url = f"/assets/shelf.{digest(files['app/shelf.js'])[7:19]}.js"
        files["app/index.html"] = (source / "index.html").read_bytes().replace(b"{{bundle}}", url.encode())
    if extra:
        files.update(extra)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        app = tarfile.TarInfo("app")
        app.type = tarfile.DIRTYPE
        app.mode = app_mode
        archive.addfile(app)
        if postgres and data_link is not None:
            link = tarfile.TarInfo("app/.nativebuild")
            link.type = tarfile.SYMTYPE
            link.linkname = data_link
            archive.addfile(link)
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            if "/native/bin/" in name:
                entry.mode = 0o755
            archive.addfile(entry, io.BytesIO(data))
    layer = blob(gzip.compress(stream.getvalue()), "layer.v1.tar+gzip")
    runtime = dict(Cmd=["node", "smoke.mjs"], Entrypoint=["docker-entrypoint.sh"],
                   WorkingDir="/app", User=user, Env=["APP_VERSION=1.0.0", "EXPECTED_ARCH=arm64"])
    if postgres:
        runtime["Env"].append("DISABLE_SYSTEM_FONTS_LOAD=1")
    config = blob(dict(os="linux", architecture="arm64", config=runtime,
                       rootfs=dict(type="layers", diff_ids=[digest(stream.getvalue())])), "config.v1+json")
    manifest = blob(dict(schemaVersion=2, layers=[layer], config=config), "manifest.v1+json")
    (layout / "index.json").write_text(json.dumps(dict(schemaVersion=2, manifests=[manifest])))
    return manifest["digest"]


class ImageBench(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = bench.ROOT / "fixtures/sqlite-web"
        self.endpoint = self.root / "worker.sock"
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(self.endpoint))

    def test_worker_commands_share_endpoint_target_and_cache_policy(self):
        work = self.root
        for worker, exe in (("apple", "container"), ("docker", "docker"), ("buildkit", "buildctl")):
            endpoint = None if worker == "apple" else self.endpoint
            for scenario in ("warm", "edited", "pull", "no-cache"):
                with self.subTest(worker=worker, scenario=scenario):
                    job = bench.Worker(worker, endpoint, scenario)
                    args = job.direct(Path("/tools") / exe, self.source, work)
                    self.assertEqual(args[0], Path("/tools") / exe)
                    self.assertEqual(job.flags[job.flags.index("--worker") + 1], worker)
                    self.assertEqual("--pull" in job.flags, scenario == "pull")
                    self.assertEqual("--no-cache" in job.flags, scenario == "no-cache")
                    self.assertEqual("--no-cache" in args, scenario == "no-cache")
                    pull = "image-resolve-mode=pull" if worker == "buildkit" else "--pull"
                    self.assertEqual(pull in args, scenario == "pull")
                    if worker == "apple":
                        self.assertNotIn("--socket", job.flags)
                        self.assertNotIn("--metadata-file", args)
                        self.assertEqual(args[1], "build")
                    else:
                        self.assertEqual(args[1:3], ["--host" if worker == "docker" else "--addr",
                                                    f"unix://{self.endpoint}"])
                    if worker == "buildkit":
                        self.assertIn("platform=linux/arm64", args)
                        self.assertIn("target=runtime", args)
                        self.assertIn(f"context={self.source}", args)
                        self.assertIn(f"dockerfile={self.source}", args)
                    else:
                        self.assertEqual(args[args.index("--target") + 1], "runtime")
                        self.assertEqual(args[args.index("--platform") + 1], "linux/arm64")
                        self.assertEqual(args[-1], self.source)

    def test_unavailable_or_ambiguous_endpoint(self):
        for kind, path in (("apple", self.endpoint), ("docker", None), ("buildkit", Path("worker.sock")),
                           ("buildkit", self.root / "missing"), ("other", self.endpoint)):
            with self.subTest(kind=kind, path=path), self.assertRaises(ValueError):
                bench.Worker(kind, path, "warm")

    def test_tar_and_layout_match(self):
        layout = self.root / "layout"
        manifest = write_layout(layout, self.source)
        archive = self.root / "image.tar"
        with tarfile.open(archive, "w") as out:
            for path in layout.iterdir():
                out.add(path, path.name)
        expected = inspect_fixture(layout, self.source, manifest)
        self.assertRegex(expected, r"^[0-9a-f]{64}$")
        self.assertEqual(inspect_fixture(archive, self.source, manifest), expected)
        with self.assertRaises(ValueError):
            inspect_fixture(archive, self.source, "sha256:" + "0" * 64)

    def test_postgres_image_and_native_architecture(self):
        postgres = bench.ROOT / "fixtures/postgres-suite"
        layout = self.root / "good"
        manifest = write_layout(layout, postgres)
        self.assertRegex(inspect_fixture(layout, postgres, manifest), r"^[0-9a-f]{64}$")
        for name in ("migrations/001_sales.sql", "node_modules/@embedded-postgres/linux-arm64/native/bin/postgres",
                     "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"):
            with self.subTest(name=name):
                output = self.root / Path(name).name
                manifest = write_layout(output, postgres, extra={"app/" + name: b"damaged"})
                with self.assertRaises(ValueError):
                    inspect_fixture(output, postgres, manifest)

    def test_postgres_requires_data_mount_link(self):
        source = bench.ROOT / "fixtures/postgres-suite"
        for index, link in enumerate((None, "/tmp")):
            with self.subTest(link=link):
                layout = self.root / str(index)
                manifest = write_layout(layout, source, data_link=link)
                with self.assertRaises(ValueError):
                    inspect_fixture(layout, source, manifest)

    def test_percentiles_require_twenty_pairs(self):
        rows = [{"direct": {"verified_ms": x}} for x in range(1, 21)]
        self.assertIsNone(bench.distribution(rows[:1], "direct")["p95"])
        self.assertEqual(bench.distribution(rows, "direct")["p95"], 19)

    def test_semantically_incorrect_but_well_formed_image_rejected(self):
        for index, change in enumerate([{"user": "0"}, {"app_mode": 0o700}, {"stale": True},
                                        {"extra": {"app/.wh.cover.svg": b""}},
                                        {"extra": {"app/shelf.js": b"stale"}}]):
            with self.subTest(change=change):
                layout = self.root / str(index)
                manifest = write_layout(layout, self.source, **change)
                with self.assertRaises(ValueError):
                    inspect_fixture(layout, self.source, manifest)


def simulated_export(args):
    if args == ["--version"]:
        print("offline fixture worker")
        return
    if args[0] == "--host":
        args = args[2:]
        if args[0] == "info":
            print(1024)
            return
        if args[0] == "version":
            print("linux/arm64")
            return
        if args == ["buildx", "version"]:
            print("offline fixture worker")
            return
    if args[0] == "--addr":
        source = Path(next(arg[8:] for arg in args if arg.startswith("context=")))
    else:
        source = Path(args[-1])
    output = Path(args[args.index("--output") + 1].split("dest=")[1])
    layout = output.parent / "stub-layout"
    manifest = write_layout(layout, source)
    if "--metadata-file" in args:
        metadata = Path(args[args.index("--metadata-file") + 1])
        metadata.write_text(json.dumps({"containerimage.digest": manifest}))
    with tarfile.open(output, "w", format=tarfile.USTAR_FORMAT) as out:
        for path in layout.iterdir():
            out.add(path, path.name)


def release_smoke():
    """Drive the release CLI with isolated stand-ins and real, small OCI archives."""
    with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
        home = Path(tmp).resolve()
        endpoint = home / "worker.sock"
        listener.bind(str(endpoint))
        for tool in ("container", "buildctl", "docker"):
            stub = home / tool
            stub.write_text(f"""#!{sys.executable} -B
import sys
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from test_measure_images import simulated_export
simulated_export(sys.argv[1:])
""")
            stub.chmod(0o755)
        for provider, scenario in (("apple", "edited"), ("buildkit", "warm"), ("buildkit", "pull"),
                                   ("apple", "no-cache"), ("docker", "edited")):
            flags = [] if provider == "docker" else ["--worker", provider]
            if provider != "apple":
                flags.extend(["--socket", endpoint])
            cmd = [sys.executable, "-B", bench.__file__, *flags, "--seed", "42", "--runs", "1",
                   "--scenario", scenario]
            raw = subprocess.check_output(cmd, env=dict(PATH=str(home), HOME=str(home)), text=True, timeout=60)
            header, web, suite = map(json.loads, raw.splitlines())
            if header["worker"] != provider or (web["fixture"], suite["fixture"]) != ("sqlite-web", "postgres-suite"):
                raise RuntimeError("Unexpected benchmark route or fixture")
            for report in (web, suite):
                row, = report["samples"]
                if row["direct"]["fixture_digest"] != row["native"]["fixture_digest"]:
                    raise RuntimeError("Fixture outputs differ")
                if (row["source_digest"] != report["initial_pair"]["source_digest"]) != (scenario == "edited"):
                    raise RuntimeError("Unexpected benchmark edit")
            print("PASS simulated", provider, scenario, "on both fixtures", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--release-smoke"]:
        release_smoke()
    else:
        unittest.main()
