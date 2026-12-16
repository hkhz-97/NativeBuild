"""Build and boot the trusted synthetic fixtures on an explicitly selected local Docker worker."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

from image_reference import CLI, ROOT, PLATFORM


def invoke(argv, env, failure=None):
    result = subprocess.run(argv, env=env, text=True, capture_output=True, timeout=300)
    if failure:
        if result.returncode == 0 or failure not in result.stderr:
            raise RuntimeError(f"Expected failure containing {failure!r}\n{result.stderr[-1000:]}")
    elif result.returncode:
        raise RuntimeError(result.stderr[-1500:])
    return result.stdout.strip()


def build(source, home, flags, env, docker):
    plan = json.loads(invoke([CLI, "explain", source, PLATFORM, *flags], env))
    if plan["reachable_stages"] != ["build", "runtime"] or plan["worker"] != "docker":
        raise RuntimeError("Unexpected route")
    layout = home / "layout"
    digest = invoke([CLI, "build", source, PLATFORM, layout, *flags, "--approve", plan["approval"]], env)
    verified = json.loads(invoke([CLI, "verify-image", layout, PLATFORM], env))
    if verified["manifest_digest"] != digest or verified["root_digest"] != digest:
        raise RuntimeError("Expected a single verified image manifest")
    invoke([CLI, "verify-image", layout, "linux/amd64"], env, "platform mismatch")

    # Load only the tested descriptors without assigning a tag or touching existing tags.
    index = json.loads((layout / "index.json").read_bytes())
    descriptor, = index["manifests"]
    descriptor.pop("annotations", None)
    (layout / "index.json").write_text(json.dumps(index))
    archive = home / "image.tar"
    with tarfile.open(archive, "w", format=tarfile.USTAR_FORMAT) as out:
        for member in ("blobs", "oci-layout", "index.json"):
            out.add(layout / member, arcname=member)
    inspected = json.loads(invoke([CLI, "verify-image", archive, PLATFORM], env))
    if inspected["manifest_digest"] != digest:
        raise RuntimeError("Digest changed before import")
    invoke(docker + ["image", "load", "--input", archive], env)
    image_id = invoke(docker + ["image", "inspect", digest, "--format", "{{.Id}}"], env)
    if image_id != digest:
        raise RuntimeError("Docker image ID does not match the verified manifest")
    return digest, plan


def check(name, socket, home, fresh):
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "DOCKER_CONFIG": str(home / "client"),
           "NATIVEBUILD_HOME": str(home / "state")}
    docker = ["docker", "--host", f"unix://{socket}"]
    source = ROOT / "fixtures" / name
    flags = ["--mode", "auto", "--worker", "docker", "--socket", socket, "--target", "runtime"]
    if fresh:
        flags += ["--pull", "--no-cache"]
    digest, plan = build(source, home, flags, env, docker)
    command = docker + ["run", "--rm", "--pull=never", "--network", "none", "--read-only",
                        "--tmpfs", "/tmp:rw,mode=1777", "--tmpfs", "/data:rw,mode=1777",
                        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                        "--platform", PLATFORM]
    smoke = json.loads(invoke(command + [digest], env).splitlines()[-1])
    expected = {"fixture": name, "version": "1.0.0", "arch": "arm64", "ok": True}
    if name == "sqlite-web":
        expected.update(routes=6, published=1)
        remove = "cover.svg"
        missing = "no such file or directory, open '/app/cover.svg'"
        version_error = "Unexpected app version"
    else:
        expected.update(migrations=1, tests=2)
        remove = "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"
        missing = "Missing invoice font"
        version_error = "wrong"
    if smoke != expected:
        raise RuntimeError(f"Unexpected smoke report {smoke}")
    for edit, error in (("APP_VERSION=wrong", version_error),
                        ("EXPECTED_ARCH=x64", "Unexpected architecture")):
        invoke(command + ["--env", edit, digest], env, error)
    # Delete the real asset in a disposable image and require a relevant failure.
    broken = home / "broken"
    variant = broken / "source"
    for filename in plan["context"]["files"]:
        target = variant / filename
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy(source / filename, target)
    recipe = variant / "Dockerfile"
    recipe.write_text(recipe.read_text().replace("USER 1000:1000", f"RUN rm {remove}\nUSER 1000:1000"))
    damaged, _ = build(variant, broken, flags, env, docker)
    if damaged == digest:
        raise RuntimeError("Asset removal must change the digest")
    invoke(command + [damaged], env, missing)
    print(json.dumps(dict(**smoke, manifest_digest=digest, context_digest=plan["context"]["digest"],
                          platform=PLATFORM, target=plan["target"], fresh=fresh, rejections=4)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", required=True, type=Path)
    parser.add_argument("--fresh", action="store_true", help="Request --pull and --no-cache")
    args = parser.parse_args()
    if not args.socket.is_absolute() or not args.socket.is_socket():
        parser.error("Expected an absolute Docker Unix socket")
    for fixture in ("sqlite-web", "postgres-suite"):
        with tempfile.TemporaryDirectory() as work:
            check(fixture, args.socket, Path(work).resolve(), args.fresh)
