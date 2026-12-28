"""Build the public Linux fixtures with a local image worker through a real MCP client.

Run this only with permission to use the worker. It can start a Linux VM and
download base images and npm packages. Start and stop the service yourself.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from image_fixture import inspect_fixture
from measure_mcp import workflow_pair
from review_host import connected, data, wait

ARM = "linux/arm64"


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def live(binary, pairs, worker, socket):
    options = dict(platform=ARM, mode="auto", worker=worker, target="runtime", **(dict(socket=socket) if socket else {}))
    listing = dict(apple=["container", "image", "list", "--quiet"],
                   docker=["docker", "--host", f"unix://{socket}", "image", "list", "--all", "--quiet"],
                   buildkit=["true"])[worker]

    def tags():
        return sorted(subprocess.check_output(listing, text=True).split())

    before = tags()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        out = work / "out"
        out.mkdir()
        projects = [shutil.copytree(ROOT / "fixtures" / name, work / name,
                                    ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
                    for name in ("sqlite-web", "postgres-suite")]
        env = dict(HOME=os.environ["HOME"], NATIVEBUILD_HOME=str(work / "state"), TMPDIR=str(work),
                   PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
        with connected(binary, [*projects, out], env, work) as (client, host):
            count = 0

            def submit(project, name, **extra):
                nonlocal count
                count += 1
                return data(client.call("image", action="build", context=str(project), output=str(out / name),
                                        request_key=str(count), **{**options, **extra}))

            def direct(project, name):
                flags = ["--mode", "auto", "--worker", worker, "--target", "runtime", *(["--socket", socket] if socket else [])]
                plan = json.loads(subprocess.check_output([binary, "explain", project, ARM, *flags], env=env))
                result = subprocess.run([binary, "build", project, ARM, out / name, *flags, "--approve", plan["approval"]],
                                        env=env, capture_output=True, text=True)
                require(result.returncode == 0, "Direct build failed")
                return result.stdout.strip()

            def build(project, name, **extra):
                job = submit(project, name, **extra)
                host.decide(job)
                job = wait(client, job, 600)
                require(job["status"] == "passed", f"{name}: {job['status']}")
                return job["result"]["manifest_digest"]

            job = submit(projects[0], "refused")
            require(worker != "apple" or "may start a Linux VM" in job["review"]["effects"], "The review must mention the VM")
            host.decide(job, False)
            require(wait(client, job)["status"] == "refused" and not list(out.iterdir()), "Refusal was ignored")
            print("PASS refusal", flush=True)

            for project in projects:
                start = time.monotonic()
                digest = build(project, project.name)
                first = 1000 * (time.monotonic() - start)
                layout = out / project.name
                report = data(client.call("image", action="verify", input=str(layout), platform=ARM))
                require(report["manifest_digest"] == digest, "Verification disagrees with the build")
                inspect_fixture(layout, project, digest)
                require(direct(project, project.name + "-direct") == digest, "The direct CLI built another image")
                print(f"PASS {project.name}, first build {first:.0f} ms", flush=True)

            source = projects[0] / "app.js"
            text = source.read_text()
            job = submit(projects[0], "stale")
            source.write_text(text + "// Changed during review\n")
            host.decide(job)
            require(wait(client, job)["status"] == "stale" and not (out / "stale").exists(), "Built a stale plan")
            edited = build(projects[0], "edited")
            source.write_text(text)
            require(edited != report["manifest_digest"] and build(projects[0], "restored") != edited, "Reused stale input")
            print("PASS stale plan, edit and restore", flush=True)

            job = submit(projects[0], "cancelled", no_cache=True)
            host.decide(job)
            time.sleep(1)
            data(client.call("request", handle=job["handle"], cancel=True))
            job = wait(client, job, 60)
            require(job["status"] == "cancelled" and not (out / "cancelled").exists(), f"Cancellation: {job['status']}")
            require(tags() == before, "Left an image tag")
            print("PASS cancellation and tag cleanup", flush=True)

            if pairs:
                print(json.dumps(workflow_pair(
                    pairs, client, lambda i: build(projects[0], f"m{i}"), lambda i: direct(projects[0], f"d{i}"))))
        require(tags() == before, "Left an image tag")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--worker", choices=["apple", "docker", "buildkit"], default="apple")
    parser.add_argument("--socket", help="Absolute worker socket. Required for docker and buildkit")
    parser.add_argument("--pairs", type=int, default=0, help="Matched cached builds to time. Use at least 20")
    args = parser.parse_args()
    if args.pairs % 2 or 0 < args.pairs < 20:
        parser.error("Use an even number of at least 20 pairs")
    if (args.worker != "apple") != bool(args.socket):
        parser.error("Use --socket with the docker and buildkit workers only")
    live(args.binary.resolve(), args.pairs, args.worker, args.socket)
