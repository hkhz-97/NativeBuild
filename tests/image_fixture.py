"""Read the two known fixture images after verify-image, without extracting Linux files."""
import hashlib
import json
import re
import tarfile
from contextlib import ExitStack
from pathlib import PurePosixPath

MIB = 1 << 20
PG = "node_modules/@embedded-postgres/linux-arm64/native/bin/"
FONT = "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"
POSTGRES = ("pricing/price.mjs", "pricing/invoice.mjs", "migrations/001_sales.sql",
            "shared.mjs", "total.mjs", "stage.mjs", "integration.mjs", "smoke.mjs")
WEB = ("app.js", "web.mjs", "smoke.mjs", "cover.svg")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def assets(stream, files, remaining):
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
            name = "/".join(path.parts[1:])
            bits = member.mode >> (6 if member.uid == 1000 else 3 if member.gid == 1000 else 0)
            if name == ".nativebuild" and name in files:
                if not member.issym() or member.linkname != "/data":
                    raise ValueError("Expected /app/.nativebuild to link to /data")
                files[name] = b"/data"
            elif name in files:
                if not member.isfile() or not 0 < member.size <= 32 * MIB:
                    raise ValueError(f"Expected regular fixture asset {name}")
                required = 5 if name.startswith(PG) else 4
                if bits & required != required:
                    raise ValueError(f"Fixture user cannot access {name}")
                files[name] = archive.extractfile(member).read()
            elif not name or any(k.startswith(name + "/") for k in files):
                if not member.isdir() or not bits & 1:
                    raise ValueError("Expected a searchable fixture directory")
        return remaining - archive.offset


def inspect_fixture(layout, source, expected_digest):
    """Match the active OCI manifest, launch settings and selected runtime file bytes."""
    web = source.name == "sqlite-web"
    if not web and source.name != "postgres-suite":
        raise ValueError("Unknown image fixture")
    copied = WEB if web else POSTGRES
    generated = ("shelf.js", "index.html") if web else (FONT, PG + "postgres", PG + "initdb", PG + "pg_ctl")
    files = dict.fromkeys(copied + generated)
    if not web:
        files[".nativebuild"] = None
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
                remaining = assets(stream, files, remaining)
    if not all(files.values()):
        raise ValueError("Missing fixture assets")
    for name in copied:
        path = "runtime/smoke.mjs" if not web and name == "smoke.mjs" else name
        if files[name] != (source / path).read_bytes():
            raise ValueError(f"Stale fixture output {name}")
    if web:
        url = f"/assets/shelf.{sha(files['shelf.js'])[:12]}.js".encode()
        if (b"addEventListener" not in files["shelf.js"]
                or files["index.html"] != (source / "index.html").read_bytes().replace(b"{{bundle}}", url)):
            raise ValueError("Incorrect SQLite web bundle")
    else:
        for name in generated[1:]:
            if files[name][:6] != b"\x7fELF\x02\x01" or files[name][18:20] != b"\xb7\x00":
                raise ValueError("Expected an ARM64 Postgres executable")
        if not files[FONT].startswith(b"\x00\x01\x00\x00") or env.get("DISABLE_SYSTEM_FONTS_LOAD") != "1":
            raise ValueError("Incorrect invoice font setup")
    return sha(json.dumps([runtime, {k: sha(v) for k, v in files.items()}], sort_keys=True).encode())
