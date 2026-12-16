"""Opt-in scratch and COPY parity checks. Only --socket enables Docker builds."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import statistics
import subprocess
import time
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"
PLATFORM = "linux/arm64"
CONTROLS = {"Dockerfile", ".dockerignore", "Dockerfile.dockerignore"}


def buildx(home, socket):
    config = home / "docker"
    config.mkdir()
    plugin = Path("/Applications/Docker.app/Contents/Resources/cli-plugins/docker-buildx")
    if plugin.is_file():
        plugins = config / "cli-plugins"
        plugins.mkdir()
        (plugins / "docker-buildx").symlink_to(plugin)
    env = {"HOME": str(home), "DOCKER_CONFIG": str(config), "PATH": os.environ["PATH"]}

    def export(context, output):
        subprocess.run(["docker", "--host", f"unix://{socket}", "buildx", "build",
                        "--builder", "default", "--provenance=false", "--platform", PLATFORM,
                        "--output", output, context], env=env, cwd=home, check=True, timeout=180)

    return export


def check_contexts(home, export):
    context = home / "context"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")
    for name in ["assets/logo.svg", "assets/other.svg", "index.html", "top.tmp",
                 "sub/info.txt", "sub/a.tmp", "sub/deeper/b.tmp"]:
        path = context / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(name)
    cases = [
        (".dockerignore", "assets/*\n!assets/logo.svg\n**/*.tmp\n",
         {"assets/logo.svg", "index.html", "sub/info.txt"}),
        ("Dockerfile.dockerignore", "**\n!assets/other.svg\n!sub/\nsub/**/*.tmp\n",
         {"assets/other.svg", "sub/info.txt"}),
    ]
    for name, rules, expected in cases:
        # Keep the root rules present for the override case. Explicitly exclude
        # frontend inputs from COPY even though they travel with the context.
        (context / name).write_text(rules + "\n".join(sorted(CONTROLS)) + "\n")
        plan = json.loads(subprocess.check_output(
            [CLI, "explain", context, PLATFORM, "--mode", "auto"], cwd=home))
        files = set(plan["context"]["files"])
        if not {"Dockerfile", name} <= files or files - CONTROLS != expected:
            raise ValueError(f"{name} unexpected plan: {sorted(files)}")
        if export:
            dest = home / f"copy-{name}"
            export(context, f"type=local,dest={dest}")
            actual = {f.relative_to(dest).as_posix() for f in dest.rglob("*") if f.is_file()}
            if actual != files - CONTROLS:
                raise ValueError(f"{name} BuildKit {sorted(actual)} vs plan {sorted(files - CONTROLS)}")
        print(f"PASS {name} payload {sorted(expected)} (frontend control files excluded)")


def check_fixture_contexts(home, export):
    for name in ("sqlite-web", "postgres-suite"):
        fixture = ROOT / "fixtures" / name
        plan = json.loads(subprocess.check_output(
            [CLI, "explain", fixture, PLATFORM, "--mode", "auto", "--target", "runtime"]))
        # Reproduce the tree with synthetic placeholder contents. The frontend only
        # needs the actual ignore file and a COPY instruction to compare names.
        context = home / name
        context.mkdir()
        for source in fixture.rglob("*"):
            relative = source.relative_to(fixture)
            if source.is_file() and "node_modules" not in relative.parts:
                dest = context / relative
                dest.parent.mkdir(exist_ok=True, parents=True)
                dest.write_text("placeholder")
        (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")
        shutil.copy(fixture / ".dockerignore", context / ".dockerignore")
        dest = home / f"{name}-files"
        export(context, f"type=local,dest={dest}")
        files = {f.relative_to(dest).as_posix() for f in dest.rglob("*") if f.is_file()}
        expected = set(plan["context"]["files"]) - CONTROLS
        if files - CONTROLS != expected:
            raise ValueError(f"{name} frontend payload mismatch: {sorted((files - CONTROLS) ^ expected)}")
        print(f"PASS {name} BuildKit payload, {len(expected)} application files")


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def members(stream):
    # Both archives contain only the small synthetic example. Never extract to disk.
    with tarfile.open(fileobj=stream, mode="r:*") as archive:
        seen = set()
        for item in archive:
            path = PurePosixPath(item.name)
            if path.is_absolute() or ".." in path.parts or path in seen:
                raise ValueError(f"Unexpected tar path {path}")
            seen.add(path)
            if item.isdir():
                continue
            if not item.isfile():
                raise ValueError(f"Unexpected tar member {path}")
            yield str(path), item, archive.extractfile(item).read()


def image(path):
    if path.is_dir():
        files = {f.relative_to(path).as_posix(): f.read_bytes() for f in path.rglob("*") if f.is_file()}
    else:
        with path.open("rb") as stream:
            files = {name: data for name, _, data in members(stream)}

    def blob(desc):
        data = files["blobs/" + desc["digest"].replace(":", "/")]
        if digest(data) != desc["digest"] or len(data) != desc["size"]:
            raise ValueError(f"Invalid OCI descriptor {desc}")
        return data

    if json.loads(files["oci-layout"])["imageLayoutVersion"] != "1.0.0":
        raise ValueError("Expected OCI image layout 1.0.0")
    manifest = json.loads(files["index.json"])
    for _ in range(3):
        if "manifests" not in manifest:
            break
        descriptor, = manifest["manifests"]
        manifest = json.loads(blob(descriptor))
    config = json.loads(blob(manifest["config"]))
    if f'{config["os"]}/{config["architecture"]}' != PLATFORM:
        raise ValueError("Incorrect scratch platform")
    layer, = manifest["layers"]
    data = blob(layer)
    if layer["mediaType"].endswith("+gzip"):
        data = gzip.decompress(data)
    if config["rootfs"] != {"type": "layers", "diff_ids": [digest(data)]}:
        raise ValueError("Incorrect uncompressed layer digest")
    payload = {name: (digest(content), item.uid, item.gid, item.mode & 0o7777)
               for name, item, content in members(io.BytesIO(data))}
    # History, created timestamps and compression do not affect runtime config.
    return payload, config["config"]


def check_same_timestamp(home, socket):
    context = home / "edited"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM scratch AS runtime\nCOPY value /value\n")
    flags = ["--mode", "auto", "--target", "runtime", "--worker", "docker", "--socket", socket]
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "NATIVEBUILD_HOME": str(home / "state")}
    for number, content in enumerate((b"abc", b"xyz", b"xyz")):
        asset = context / "value"
        asset.write_bytes(content)
        os.utime(asset, (1000000000, 1000000000))
        out = home / f"changed-{number}"
        plan = json.loads(subprocess.check_output([CLI, "explain", context, PLATFORM, *flags], env=env))
        subprocess.run([CLI, "build", context, PLATFORM, out, *flags, "--approve", plan["approval"]],
                       env=env, check=True, timeout=90)
        if image(out)[0]["value"][0] != digest(content):
            raise ValueError("The worker reused old bytes after a same-size, same-timestamp edit")
    print("PASS equal-size edits with identical timestamps and an unchanged rebuild")


def check_scratch(home, export):
    context = home / "example"
    context.mkdir()
    for name in ["Dockerfile", "index.html"]:
        shutil.copy(ROOT / "example" / name, context / name)
    native = home / "native"
    subprocess.run([CLI, "build", context, PLATFORM, native], cwd=home, check=True)
    files, config = image(native)
    asset = context / "index.html"
    expected = {"index.html": (digest(asset.read_bytes()), 0, 0, asset.stat().st_mode & 0o777)}
    if files != expected or config.get("User") != "1000" or config.get("Labels") != {"app": "demo"} \
            or "MODE=production" not in config.get("Env", []):
        raise ValueError(f"Unexpected scratch output: {files} {config}")
    if export:
        archive = home / "reference.tar"
        export(context, f"type=oci,compression=gzip,dest={archive}")
        reference, runtime = image(archive)
        if reference != files or runtime != config:
            raise ValueError(f"BuildKit {reference} {runtime} vs NativeBuild {files} {config}")
    print(f"PASS {PLATFORM} scratch payload, uid/gid, modes and runtime config {config}")


def container_inventory(home, context, command, env):
    args = [*command, CLI, "inspect", context, "--containers"]
    raw = subprocess.check_output(args, env=env, timeout=15)
    report = json.loads(raw)
    if (report.get("offline") is not True or report["schema_version"] != 1
            or report["docker_free"] is True or "approval" in report):
        raise ValueError("Offline inventory cannot approve execution or migration")
    return report


def offline(home):
    # Fail if the platform cannot enforce the network restriction.
    sandbox = ["/usr/bin/sandbox-exec", "-p",
               "(version 1)(allow default)(deny network*)(deny process-fork)"]
    command = [*sandbox, CLI, "explain"]
    tools = home / "tools"
    tools.mkdir()
    env = dict(HOME=str(home), NATIVEBUILD_HOME=str(home / "state"), PATH=str(tools))
    for name in ("docker", "container", "buildctl", "docker-credential-osxkeychain", "node"):
        path = tools / name
        path.write_text('#!/bin/sh\necho called > "$HOME/started"\nexit 1\n')
        path.chmod(0o700)
    for profile in ("sqlite-web", "postgres-suite"):
        report = json.loads(subprocess.check_output(
            command + [ROOT / "fixtures" / profile, PLATFORM, "--mode", "auto", "--target", "runtime"]))
        if report["reachable_stages"] != ["build", "runtime"] or report["approval"]:
            raise ValueError(f"Unexpected offline route for {profile}")
        print(f"PASS {profile} offline plan, {report['context']['bytes']} bytes")
        inventory = container_inventory(home, ROOT / "fixtures" / profile, sandbox, env)
        if not any(t["kind"] == "dockerfile" and "runtime" in t["targets"]
                   for t in inventory["tasks"]):
            raise ValueError(f"{profile} missing runtime target")
    dependent = home / "dependent"
    dependent.mkdir()
    (dependent / "package.json").write_text(json.dumps({
        "scripts": {"test": "docker compose run api --token ${PRIVATE_TOKEN}"}}))
    report = container_inventory(home, dependent, sandbox, env)
    if (report["docker_free"] is not False or "docker_cli" not in report["blockers"]
            or "PRIVATE_TOKEN" in json.dumps(report)
            or (home / "state").exists() or (home / "started").exists()):
        raise ValueError("Expected a redacted Docker blocker with no state or child process")
    print("PASS offline inventories and Docker-dependent script with network and forks denied")

    context = home / "many"
    context.mkdir()
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n")
    (context / ".dockerignore").write_text("**/*.tmp\n")
    for number in range(10_000):
        (context / f"file-{number}").write_bytes(b"x" * 128)
    timings = []
    for _ in range(5):
        start = time.monotonic()
        result = subprocess.check_output(command + [context, PLATFORM, "--mode", "auto"])
        timings.append(round((time.monotonic() - start) * 1000, 1))
        if len(json.loads(result)["context"]["files"]) != 10_002:
            raise ValueError("Incomplete offline inventory")
    print(f"10,000 files, network denied, median {statistics.median(timings)} ms, runs {timings}")

    elapsed = []
    for _ in range(5):
        start = time.monotonic()
        result = container_inventory(home, context, sandbox, env)
        elapsed.append(round((time.monotonic() - start) * 1000, 1))
        if result["scanned_files"] != 10_002:
            raise ValueError("Incomplete container inventory")
    print(f"10,000 files, offline dependencies, median {statistics.median(elapsed)} ms, runs {elapsed}")
    if statistics.median(elapsed) > 2000:
        raise ValueError("Offline dependency inventory over budget")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", type=Path, help="Absolute path of the approved Docker Unix socket")
    parser.add_argument("--offline-bench", action="store_true", help="Time offline planning on macOS with network denied")
    args = parser.parse_args()
    if args.offline_bench and args.socket:
        parser.error("Use --offline-bench separately from --socket")
    if args.socket and not (args.socket.is_absolute() and args.socket.is_socket()):
        parser.error("--socket requires an absolute Unix socket path")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        if args.offline_bench:
            offline(home)
        export = buildx(home, args.socket) if args.socket else None
        check_contexts(home, export)
        if export:
            check_fixture_contexts(home, export)
            check_same_timestamp(home, args.socket)
        check_scratch(home, export)
        print("PASS BuildKit comparison" if export else "SKIP BuildKit comparison (no --socket)")
