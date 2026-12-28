"""Offline image benchmark checks. No external worker required."""
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

import measure_images as bench
from image_fixture import inspect_fixture


# Output of fixtures/sqlite-web/build.mjs with the locked esbuild 0.28.2.
BUNDLE = (b'(()=>{var t=document.querySelector("button"),e=document.querySelector("#note");'
          b't.addEventListener("click",()=>{e.hidden=!e.hidden,t.setAttribute("aria-expanded",'
          b'String(!e.hidden)),t.textContent=e.hidden?"Read a passage":"Close passage"});})();\n')


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def write_layout(layout, source, *, user="1000:1000", stale=False, extra=None,
                 metadata=None, data_link="/data", bundle=BUNDLE):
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
        files["app/shelf.js"] = bundle
        url = f"/assets/shelf.{digest(files['app/shelf.js'])[7:19]}.js"
        files["app/index.html"] = (source / "index.html").read_bytes().replace(b"{{bundle}}", url.encode())
    if extra:
        files.update(extra)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        def add(entry, stream=None):
            for key, value in (metadata or {}).get(entry.name, {}).items():
                setattr(entry, key, value)
            archive.addfile(entry, stream)

        for directory in sorted({str(d) for path in files for d in Path(path).parents if d.parts}):
            entry = tarfile.TarInfo(directory)
            entry.type = tarfile.DIRTYPE
            entry.mode = 0o755
            add(entry)
        if postgres and data_link is not None:
            link = tarfile.TarInfo("app/.nativebuild")
            link.type = tarfile.SYMTYPE
            link.linkname = data_link
            add(link)
        for name, data in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            if "/native/bin/" in name:
                entry.mode = 0o755
            add(entry, io.BytesIO(data))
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
                    args = job.direct(Path("/tools") / exe, self.source, work, approval="a" * 64)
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
                        self.assertNotIn("--output", args)
                        self.assertRegex(args[args.index("--tag") + 1], r"^localhost/nativebuild:[0-9a-f]{32}$")
                        self.assertEqual(args[1], "build")
                    else:
                        self.assertEqual(args[1:3], ["--host" if worker == "docker" else "--addr",
                                                    f"unix://{self.endpoint}"])
                    if worker == "buildkit":
                        self.assertIn("platform=linux/arm64", args)
                        self.assertIn("target=runtime", args)
                        policy = json.loads(args[args.index("--source-policy-file") + 1].read_bytes())
                        for name in ("context", "dockerfile"):
                            key = f"direct-{name}-{'a' * 32}"
                            self.assertIn(f"{key}={self.source}", args)
                            self.assertNotIn(f"{name}={self.source}", args)
                            self.assertIn(dict(action="CONVERT", selector=dict(identifier=f"local://{name}"),
                                               updates=dict(identifier=f"local://{key}")), policy["rules"])
                    else:
                        self.assertEqual(args[args.index("--target") + 1], "runtime")
                        self.assertEqual(args[args.index("--platform") + 1], "linux/arm64")
                        self.assertEqual(args[-1], self.source)

    def test_direct_apple_export_cleans_its_own_tag_even_after_failure(self):
        worker = bench.Worker("apple", None, "warm")
        for failure, calls in (("build", 2), ("save", 3), ("delete", 3), (None, 3)):
            cmd = worker.direct("container", self.source, self.root)
            commands = []

            def execute(phase, argv, env):
                commands.append(argv)
                if failure in argv:
                    raise RuntimeError(failure)
                return "", "", 7

            with self.subTest(failure=failure):
                if failure:
                    with self.assertRaises(RuntimeError):
                        bench.apple_export(cmd, self.root / "image.tar", {}, execute)
                else:
                    self.assertEqual(bench.apple_export(cmd, self.root / "image.tar", {}, execute)[2], 21)
                tag = cmd[cmd.index("--tag") + 1]
                self.assertEqual(len(commands), calls)
                if calls == 3:
                    self.assertEqual(commands[1], ["container", "image", "save", "--platform",
                                                   "linux/arm64", "--output", self.root / "image.tar", tag])
                self.assertEqual(commands[-1], ["container", "image", "delete", "--force", tag])

    def test_buildkit_requires_advertised_target_on_the_selected_socket(self):
        for output in ("", "linux/amd64", "linux/arm64v8", "linux/amd64\nlinux/arm64"):
            with self.subTest(output=output), patch.object(bench, "run", return_value=(output, "", 1)) as probe:
                if "linux/arm64" in output.splitlines():
                    self.assertEqual(bench.buildkit_platforms("buildctl", self.endpoint, {}),
                                     ["linux/amd64", "linux/arm64"])
                else:
                    with self.assertRaises(ValueError):
                        bench.buildkit_platforms("buildctl", self.endpoint, {})
                self.assertEqual(probe.call_args.args[0][:5],
                                 ["buildctl", "--addr", f"unix://{self.endpoint}", "debug", "workers"])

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
        for index, change in enumerate([{"user": "0"}, {"metadata": {"app": {"mode": 0o700}}}, {"stale": True},
                                        {"extra": {"app/.wh.cover.svg": b""}},
                                        {"extra": {"app/shelf.js": b"stale"}}]):
            with self.subTest(change=change):
                layout = self.root / str(index)
                manifest = write_layout(layout, self.source, **change)
                with self.assertRaises(ValueError):
                    inspect_fixture(layout, self.source, manifest)

    def test_self_consistent_stale_bundle_and_page_are_rejected(self):
        layout = self.root / "stale"
        manifest = write_layout(layout, self.source, bundle=BUNDLE.replace(b"Read a passage", b"Old text"))
        with self.assertRaisesRegex(ValueError, "bundle"):
            inspect_fixture(layout, self.source, manifest)

    def test_changed_bundle_inputs_need_a_new_reference(self):
        layout = self.root / "layout"
        manifest = write_layout(layout, self.source)
        source = self.root / "sqlite-web"
        source.mkdir()
        for name in ("app.js", "web.mjs", "smoke.mjs", "cover.svg", "index.html", "shelf.js", "package-lock.json"):
            shutil.copyfile(self.source / name, source / name)
        for name in ("shelf.js", "package-lock.json"):
            path = source / name
            original = path.read_bytes()
            path.write_bytes(original + b"\n")
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "bundle"):
                inspect_fixture(layout, source, manifest)
            path.write_bytes(original)

    def test_metadata_changes_affect_the_fixture_digest_even_when_accessible(self):
        source = bench.ROOT / "fixtures/postgres-suite"
        layout = self.root / "original"
        expected = inspect_fixture(layout, source, write_layout(layout, source))
        for index, (name, change) in enumerate((
                ("app/total.mjs", dict(mode=0o666)), ("app/total.mjs", dict(uid=1000)),
                ("app/total.mjs", dict(gid=1000)), ("app", dict(mode=0o775)),
                ("app/pricing", dict(uid=1000)), ("app/.nativebuild", dict(gid=1000)))):
            with self.subTest(name=name, change=change):
                layout = self.root / str(index)
                manifest = write_layout(layout, source, metadata={name: change})
                self.assertNotEqual(inspect_fixture(layout, source, manifest), expected)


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
        if args[2:4] == ["debug", "workers"]:
            print("linux/arm64")
            return
        rules = json.loads(Path(args[args.index("--source-policy-file") + 1]).read_bytes())["rules"]

        def local(name):
            key, = [rule["updates"]["identifier"].removeprefix("local://") for rule in rules
                    if rule["action"] == "CONVERT" and rule["selector"]["identifier"] == f"local://{name}"]
            value, = [arg.split("=", 1)[1] for arg in args if arg.startswith(key + "=")]
            return Path(value)

        source = local("context")
        if source != local("dockerfile"):
            raise ValueError("Unmatched input directories")
    elif args[0] in ("build", "image"):
        tag = args[args.index("--tag") + 1] if args[0] == "build" else args[-1]
        if not re.fullmatch(r"localhost/nativebuild:[0-9a-f]{32}", tag):
            raise ValueError("Unexpected temporary image name")
        entry = Path(os.environ["HOME"]) / tag.split(":")[1]
        if args[0] == "build":
            with entry.open("x") as stream:
                stream.write(str(Path(args[-1]).resolve()))
            return
        if args[1:3] == ["delete", "--force"]:
            entry.unlink()
            return
        if args[1:5] != ["save", "--platform", "linux/arm64", "--output"]:
            raise ValueError("Unexpected save command")
        source = Path(entry.read_text())
    else:
        source = Path(args[-1])
    output = Path(args[args.index("--output") + 1].split("dest=")[-1])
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
                                   ("apple", "no-cache"), ("docker", "edited"),
                                   ("apple", "preserved"), ("buildkit", "preserved")):
            flags = [] if provider == "docker" else ["--worker", provider]
            if provider != "apple":
                flags.extend(["--socket", endpoint])
            cmd = [sys.executable, "-B", bench.__file__, *flags, "--seed", "42", "--runs", "1",
                   "--scenario", scenario]
            raw = subprocess.check_output(cmd, env=dict(PATH=str(home), HOME=str(home)), text=True, timeout=60)
            header, web, suite = map(json.loads, raw.splitlines())
            if provider == "buildkit" and header["worker_platforms"] != ["linux/arm64"]:
                raise RuntimeError("Missing worker capability probe")
            if any(re.fullmatch(r"[a-f0-9]{32}", file.name) for file in home.iterdir()):
                raise RuntimeError("Temporary Apple tag left behind")
            if header["worker"] != provider or (web["fixture"], suite["fixture"]) != ("sqlite-web", "postgres-suite"):
                raise RuntimeError("Unexpected benchmark route or fixture")
            for report in (web, suite):
                row, = report["samples"]
                if row["direct"]["fixture_digest"] != row["native"]["fixture_digest"]:
                    raise RuntimeError("Fixture outputs differ")
                edited = scenario in ("edited", "preserved")
                if (row["source_digest"] != report["initial_pair"]["source_digest"]) != edited:
                    raise RuntimeError("Unexpected benchmark edit")
            print("PASS simulated", provider, scenario, "on both fixtures", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["--release-smoke"]:
        release_smoke()
    else:
        unittest.main()
