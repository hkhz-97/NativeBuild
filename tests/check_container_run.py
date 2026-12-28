#!/usr/bin/env python3
"""Opt-in NB-36 smoke tests for the two trusted fixture images on Apple Container.

Select an approved builder explicitly. The check builds four disposable variants
per fixture, can fetch dependencies and starts Linux VMs. It requires the release
CLI and an approved Apple runtime, including when using a BuildKit builder.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from image_fixture import inspect_fixture
from measure_images import CLI, ROOT, TARGET, Worker


FIXTURES = ("sqlite-web", "postgres-suite")
PROBE_OK = "nativebuild-isolation-ok"
# Run inside each disposable guest before the original NB-14 smoke checks.
# Inspect the guest's interfaces locally, without contacting any external host.
PROBE = r"""
import probeAssert from "node:assert/strict";
import * as probeFs from "node:fs";
{
  probeAssert.equal(process.getuid(), 1000);
  probeAssert.equal(process.getgid(), 1000);
  const mounts = probeFs.readFileSync("/proc/self/mountinfo", "utf8").trim()
    .split("\n").map(line => line.split(" "));
  const roots = mounts.filter(fields => fields[4] === "/");
  probeAssert(roots.length && roots.every(fields => fields[5].split(",").includes("ro")),
              "Expected a read-only root");
  for (const dir of ["/tmp", "/data"]) {
    const file = dir + "/.nativebuild-probe";
    probeFs.writeFileSync(file, "probe", { flag: "wx" });
    probeAssert.equal(probeFs.readFileSync(file, "utf8"), "probe");
    probeFs.unlinkSync(file);
  }
  const devices = probeFs.readFileSync("/proc/net/dev", "utf8").trim().split("\n").slice(2);
  probeAssert.deepEqual(devices.map(line => line.split(":")[0].trim()), ["lo"]);
  console.log("nativebuild-isolation-ok");
}
"""


class Failure(Exception):
    """Public diagnosis without private paths or process output."""


def invoke(args, env, *, reject=None):
    # Give the CLI time to remove its own image and instance on interruption.
    with subprocess.Popen([CLI, *args], env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as job:
        try:
            out, err = job.communicate(timeout=300)
        finally:
            if job.poll() is None:
                job.terminate()
                try:
                    job.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.communicate(timeout=5)
        if reject:
            if job.returncode != 1 or reject.lower() not in (err + "\n" + out).lower():
                raise Failure(f"Expected rejection for {reject}")
        elif job.returncode:
            raise Failure(f"{args[0]} failed with exit code {job.returncode}")
        return out.strip()


def variants(name):
    web = name == "sqlite-web"
    asset = "cover.svg" if web else "node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf"
    yield "healthy", "", None
    yield "version", "ENV APP_VERSION=wrong", "Unexpected app version" if web else "version: 'wrong'"
    yield "architecture", "ENV EXPECTED_ARCH=x64", "Unexpected architecture"
    yield "asset", f"RUN rm {asset}", ("no such file or directory, open '/app/cover.svg'"
                                      if web else "Missing invoice font")


def prepare(fixture, source, files, change):
    for filename in files:
        relative = Path(filename)
        if relative.is_absolute() or ".." in relative.parts:
            raise Failure("Unexpected fixture path")
        dest = source / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(fixture / relative, dest)
    test = source / ("smoke.mjs" if source.name == "sqlite-web" else "runtime/smoke.mjs")
    test.write_text(PROBE + test.read_text())
    if change:
        recipe = source / "Dockerfile"
        original = recipe.read_text()
        marker = "USER 1000:1000\n"
        if original.count(marker) != 1:
            raise Failure("Unexpected fixture recipe")
        recipe.write_text(original.replace(marker, change + "\n" + marker))


def run_guest(layout, digest, env, reject):
    ref = f"{layout}@{digest}"
    flags = ["--runtime", "apple"]
    if reject is None:
        wrong = digest[:-1] + ("0" if digest[-1] != "0" else "1")
        invoke(["container", "plan", f"{layout}@{wrong}", *flags], env, reject="manifest digest mismatch")
        invoke(["container", "plan", ref, *flags, "--platform", "linux/amd64"], env, reject="platform mismatch")
    plan = json.loads(invoke(["container", "plan", ref, *flags], env))
    if (plan["runtime"] != "apple" or plan["platform"] != TARGET or plan["manifest_digest"] != digest
            or not re.fullmatch("[0-9a-f]{64}", plan["approval"] or "")):
        raise Failure("Runtime plan does not match the reviewed manifest")
    out = invoke(["container", "run", ref, *flags, "--approve", plan["approval"]], env, reject=reject)
    # A missing SQLite cover fails during static import, before the probe runs.
    if reject is None:
        lines = out.splitlines()
        if lines.count(PROBE_OK) != 1:
            raise Failure("Expected successful in-guest isolation checks")
        return json.loads(lines[-1])


def builds(name, worker, home):
    if name not in FIXTURES or worker.provider not in ("apple", "buildkit"):
        raise Failure("Unexpected fixture or worker")
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(home / "state"))
    fixture = ROOT / "fixtures" / name
    review = worker.review(fixture, env)
    digests = set()
    for case, edit, error in variants(name):
        source, layout = home / case / name, home / case / "layout"
        prepare(fixture, source, review["context"]["files"], edit)
        plan = worker.review(source, env)
        if (plan["worker_identity"] != review["worker_identity"]
                or plan["context"]["files"] != review["context"]["files"]):
            raise Failure("Fixture inputs or builder changed")
        digest = invoke(["build", source, TARGET, layout, *worker.flags, "--approve", plan["approval"]], env)
        if not re.fullmatch("sha256:[0-9a-f]{64}", digest) or digest in digests:
            raise Failure("Expected a distinct manifest for each fixture variant")
        digests.add(digest)
        verified = json.loads(invoke(["verify-image", layout, TARGET], env))
        if verified["manifest_digest"] != digest:
            raise Failure("Export and verification digests differ")
        if error is None:
            inspect_fixture(layout, source, digest)
        yield case, layout, digest, env, error


def expected_report(name):
    expected = dict(fixture=name, version="1.0.0", arch="arm64", ok=True)
    expected.update(dict(routes=6, published=1) if name == "sqlite-web" else dict(migrations=1, tests=2))
    return expected


def check(name, worker, home):
    for case, layout, digest, env, error in builds(name, worker, home):
        smoke = run_guest(layout, digest, env, error)
        if error is None and smoke != expected_report(name):
            raise Failure("Unexpected smoke report")
        print(f"PASS {worker.provider} build, Apple runtime, {name} {case}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=("apple", "buildkit"), required=True)
    parser.add_argument("--socket", type=Path, help="Absolute Unix socket for the BuildKit builder")
    args = parser.parse_args()
    try:
        worker = Worker(args.worker, args.socket, "warm")
        for name in FIXTURES:
            with tempfile.TemporaryDirectory() as tmp:
                check(name, worker, Path(tmp).resolve())
    except Failure as error:
        sys.exit(str(error))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Runtime smoke check incomplete ({type(error).__name__})")


if __name__ == "__main__":
    main()
