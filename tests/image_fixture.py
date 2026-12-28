"""Read the two known fixture images after verify-image, without extracting Linux files."""
import hashlib
import json
import re
import tarfile
from contextlib import ExitStack
from pathlib import PurePosixPath
from typing import NamedTuple

MIB = 1 << 20
PG = "node_modules/@embedded-postgres/linux-arm64/native/bin/"
FONT = "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"
POSTGRES = ("pricing/price.mjs", "pricing/invoice.mjs", "migrations/001_sales.sql",
            "shared.mjs", "total.mjs", "stage.mjs", "integration.mjs", "smoke.mjs")
WEB = ("app.js", "web.mjs", "smoke.mjs", "cover.svg")
# Regenerate with a clean npm ci and node build.mjs in fixtures/sqlite-web.
BUNDLE_INPUTS = {
    "shelf.js": "2ac232acba5816fb5d0555d40d9bff33dd6185fd02b6251ba9428064e6cd2515",
    "package-lock.json": "d246a51db4d2e8e73b55a07d009852cd0dc12b636e196cd360ec40d0f65c5c0a",
}
BUNDLE_SHA256 = "e2c3610fd77264b2da086b84c05026ea15017753a391311813a60f1d6c462008"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Asset(NamedTuple):
    uid: int
    gid: int
    mode: int
    data: bytes

    def fingerprint(self):
        return self.uid, self.gid, self.mode, sha(self.data)


def assets(stream, files, directories, entries, remaining):
    # A fixture has no deletions under /app. Do not silently accept an obscured asset.
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for i, member in enumerate(archive):
            if i >= 150_000 or member.size < 0 or member.offset_data + member.size > remaining:
                raise ValueError("Oversized fixture layer")
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("Unsafe fixture layer path")
            if path.name.startswith(".wh.") and (
                    str(path) in (".wh..wh..opq", ".wh.app") or path.parts[0] == "app"):
                raise ValueError("Unsupported fixture asset removal")
            if not path.parts or path.parts[0] != "app":
                continue
            name = str(path.relative_to("app"))
            bits = member.mode >> (6 if member.uid == 1000 else 3 if member.gid == 1000 else 0)
            if name == ".nativebuild" and name in files:
                if not member.issym() or member.linkname != "/data":
                    raise ValueError("Expected /app/.nativebuild to link to /data")
                data = b"/data"
            elif name in files:
                if not member.isfile() or not 0 < member.size <= 32 * MIB:
                    raise ValueError(f"Expected regular fixture asset {name}")
                required = 5 if name.startswith(PG) else 4
                if bits & required != required:
                    raise ValueError(f"Fixture user cannot access {name}")
                data = archive.extractfile(member).read()
            elif name in directories:
                if not member.isdir() or not bits & 1:
                    raise ValueError("Expected a searchable fixture directory")
                data = b""
            else:
                continue
            entries[name] = Asset(member.uid, member.gid, member.mode, data)
        return remaining - archive.offset


def inspect_fixture(layout, source, expected_digest):
    """Match the active OCI manifest, launch settings, file bytes and access metadata."""
    web = source.name == "sqlite-web"
    if not web and source.name != "postgres-suite":
        raise ValueError("Unknown image fixture")
    copied = WEB if web else POSTGRES
    generated = ("shelf.js", "index.html") if web else (FONT, PG + "postgres", PG + "initdb", PG + "pg_ctl")
    files = set(copied + generated)
    if not web:
        files.add(".nativebuild")
    directories = {str(parent) for name in files for parent in PurePosixPath(name).parents}
    entries = {}
    with ExitStack() as stack:
        outer = None if layout.is_dir() else stack.enter_context(tarfile.open(layout, "r:"))

        def read(name):
            if not outer:
                return (layout / name).open("rb")
            try:
                entry = outer.getmember(name)
            except KeyError:
                entry = outer.getmember("./" + name)
            if not entry.isfile():
                raise ValueError("Expected regular OCI archive entry")
            return outer.extractfile(entry)

        def blob(desc):
            if not re.fullmatch("sha256:[0-9a-f]{64}", desc["digest"]):
                raise ValueError("Invalid OCI descriptor")
            return read("blobs/sha256/" + desc["digest"][7:])

        def document(desc):
            with blob(desc) if desc else read("index.json") as stream:
                raw = stream.read(8 * MIB + 1)
            if len(raw) > 8 * MIB or (desc and (
                    len(raw) != desc["size"] or "sha256:" + sha(raw) != desc["digest"])):
                raise ValueError("Invalid OCI document")
            return json.loads(raw)

        doc = document(None)
        for _ in range(5):
            descriptor, = doc["manifests"]
            doc = document(descriptor)
            if "layers" in doc:
                break
        if descriptor["digest"] != expected_digest or not 1 <= len(doc["layers"]) <= 64:
            raise ValueError("Unexpected OCI fixture manifest")
        config = document(doc["config"])
        runtime = config["config"]
        env = dict(item.split("=", 1) for item in runtime["Env"])
        if (config["os"] != "linux" or config["architecture"] != "arm64"
                or runtime["Cmd"] != ["node", "smoke.mjs"] or runtime["User"] != "1000:1000"
                or runtime["Entrypoint"] != ["docker-entrypoint.sh"] or runtime["WorkingDir"] != "/app"
                or env.get("EXPECTED_ARCH") != "arm64" or env.get("APP_VERSION") != "1.0.0"):
            raise ValueError("Unexpected fixture runtime configuration")

        # Rust verified all layer hashes and DiffIDs before this independent file check.
        remaining = 1024 * MIB
        for layer in doc["layers"]:
            with blob(layer) as stream:
                remaining = assets(stream, files, directories, entries, remaining)
    if entries.keys() != files | directories:
        raise ValueError("Missing fixture assets or directory metadata")
    for name in copied:
        path = "runtime/smoke.mjs" if not web and name == "smoke.mjs" else name
        if entries[name].data != (source / path).read_bytes():
            raise ValueError(f"Stale fixture output {name}")
    if web:
        if any(sha((source / name).read_bytes()) != expected for name, expected in BUNDLE_INPUTS.items()):
            raise ValueError("SQLite web bundle inputs changed. Refresh the independent reference.")
        url = f"/assets/shelf.{BUNDLE_SHA256[:12]}.js".encode()
        if (sha(entries["shelf.js"].data) != BUNDLE_SHA256
                or entries["index.html"].data != (source / "index.html").read_bytes().replace(b"{{bundle}}", url)):
            raise ValueError("Incorrect SQLite web bundle")
    else:
        for name in generated[1:]:
            data = entries[name].data
            if data[:6] != b"\x7fELF\x02\x01" or data[18:20] != b"\xb7\x00":
                raise ValueError("Expected an ARM64 Postgres executable")
        if not entries[FONT].data.startswith(b"\x00\x01\x00\x00") or env.get("DISABLE_SYSTEM_FONTS_LOAD") != "1":
            raise ValueError("Incorrect invoice font setup")
    return sha(json.dumps([runtime, {k: v.fingerprint() for k, v in entries.items()}], sort_keys=True).encode())
