#!/usr/bin/env python3
"""Build and run one image fixture on a native Linux worker, then write a parity report.

The candidate uses NativeBuild with standalone BuildKit and runs the image with
Podman. The reference uses Docker Buildx and Docker. Compare the two reports with
tools/ci_parity.py. Neither route publishes an image.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "target/release/nativebuild"
MACHINES = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64"}
FIXTURES = ("sqlite-web", "postgres-suite")
SHA = re.compile(r"sha256:[0-9a-f]{64}")
ISOLATION = ("--rm", "--network", "none", "--read-only", "--cap-drop", "ALL", "--tmpfs", "/data:mode=1777",
             "--tmpfs", "/tmp:mode=1777")


def execute(*args, **options):
    return subprocess.run([str(arg) for arg in args], check=True, stdout=subprocess.PIPE, text=True,
                          timeout=900, **options).stdout


def candidate(source, target, work, socket):
    flags = ["--mode", "auto", "--target", "runtime", "--worker", "buildkit", "--socket", socket]
    env = dict(os.environ, NATIVEBUILD_HOME=str(work / "state"))
    plan = json.loads(execute(CLI, "explain", source, target, *flags, env=env))
    layout = work / "image"
    execute(CLI, "build", source, target, layout, *flags, "--approve", plan["approval"], env=env)
    digest = json.loads(execute(CLI, "verify-image", layout, target, env=env))["manifest_digest"]
    return digest, ["podman", "run", *ISOLATION], f"oci:{layout}"


def reference(source, target, work, _):
    metadata = work / "metadata.json"
    tag = f"nativebuild-reference:{work.name.lower()}"
    execute("docker", "buildx", "build", "--platform", target, "--target", "runtime", "--provenance=false",
            "--load", "--tag", tag, "--metadata-file", metadata, source)
    return json.loads(metadata.read_text())["containerimage.digest"], ["docker", "run", *ISOLATION], tag


def smoke(run, image, *settings):
    return subprocess.run([*run, *settings, image], stdout=subprocess.DEVNULL, timeout=300).returncode


def report(route, fixture, socket=None):
    architecture = MACHINES[platform.machine()]
    target = f"linux/{architecture}"
    source = ROOT / "fixtures" / fixture
    revision = execute("git", "-C", ROOT, "rev-parse", "HEAD").strip()
    if execute("git", "-C", ROOT, "status", "--porcelain", "--", source).strip():
        raise ValueError("Commit the fixture first. The report names one source revision")
    script = source / ("smoke.mjs" if fixture == "sqlite-web" else "runtime/smoke.mjs")
    identity = hashlib.sha256(script.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix="nb-ci-") as temp:
        work = Path(temp).resolve()
        start = time.monotonic()
        digest, run, image = route(source, target, work, socket)
        try:
            if not SHA.fullmatch(digest):
                raise ValueError("The worker reported no image digest")
            healthy = smoke(run, image) == 0
            seconds = time.monotonic() - start
            # The smoke test must also detect a wrong image.
            detected = smoke(run, image, "--env", "EXPECTED_ARCH=wrong") == 1
        finally:
            if route is reference:
                execute("docker", "image", "rm", "--force", image)
    checks = [dict(name=name, status="passed" if ok else "failed", passed=int(ok), failed=int(not ok), skipped=0,
                   identity=identity, source=revision, image_digest=digest)
              for name, ok in (("smoke", healthy), ("detects-wrong-architecture", detected))]
    return dict(schema_version=1, source=revision, platform=target, worker_architecture=architecture,
                image_digest=digest, seconds=round(seconds, 3), checks=checks,
                artifacts=[dict(name="image", digest=digest, signed=False)])


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("route", choices=("candidate", "reference"))
    parser.add_argument("fixture", choices=FIXTURES)
    parser.add_argument("output", type=Path)
    parser.add_argument("--socket", type=Path, help="Absolute BuildKit socket for the candidate")
    args = parser.parse_args()
    if (args.route == "candidate") != (args.socket is not None):
        parser.error("Only the candidate needs --socket")
    try:
        result = report(globals()[args.route], args.fixture, args.socket)
    except subprocess.CalledProcessError as error:
        print(f"{args.route} {args.fixture}: {Path(error.cmd[0]).name} exited with {error.returncode}", file=sys.stderr)
        return 2
    except (OSError, KeyError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"{args.route} {args.fixture}: {error}", file=sys.stderr)
        return 2
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    return int(any(check["failed"] for check in result["checks"]))


if __name__ == "__main__":
    sys.exit(main())
