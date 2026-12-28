#!/usr/bin/env python3
"""Cancel live uncached builds of both trusted fixtures on one approved worker.

Requires the release CLI. The selected worker may download dependencies, start
a VM and populate caches. This check never starts or stops worker services.
"""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from measure_images import CLI, ROOT, TARGET, Worker


class Failure(Exception):
    """Public diagnosis without command arguments or worker output."""


def wait_for_build(job, log):
    deadline = time.monotonic() + 60
    while job.poll() is None and time.monotonic() < deadline:
        # Both fixture Dockerfiles run npm ci. A live CLI alone can still
        # be starting up or waiting for the worker to accept the build.
        if re.search(rb"(?m)^#\d+ \[[^\n\]]+\] RUN npm ci\b", os.pread(log.fileno(), 65536, 0)):
            return
        time.sleep(0.02)
    raise Failure("No npm ci build step observed before timeout or exit")


def rehearse(worker, source, home):
    output = home / "output"
    output.mkdir()
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"] if worker.provider == "apple" else str(home),
               DOCKER_CONFIG=str(home / "client"), NATIVEBUILD_HOME=str(home / "state"))
    plan = worker.review(source, env)
    cmd = [CLI, "build", source, TARGET, output / "image", *worker.flags, "--approve", plan["approval"]]
    with tempfile.TemporaryFile() as log, tempfile.TemporaryFile() as result:
        job = subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=result, stderr=log)
        try:
            wait_for_build(job, log)
            if job.poll() is not None:
                raise Failure("Build exited before cancellation")
        finally:
            # The worker is in a separate process group. Let NativeBuild
            # stop it and remove its tag even if observation failed.
            if job.poll() is None:
                job.terminate()
                try:
                    job.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    job.kill()
                    job.wait(timeout=5)
                    raise Failure("Cancellation exceeded the cleanup grace period") from None
        if any(output.iterdir()) or os.fstat(result.fileno()).st_size:
            raise Failure("Published output, staging files or an unexpected result remained")
        log.seek(max(0, log.tell() - 4096))
        tail = log.read().rstrip()
        if b"Apple image cleanup failed" in tail:
            raise Failure("Apple image cleanup failed")
        if job.returncode != 1 or tail.splitlines()[-1:] != [b"Worker cancelled"]:
            raise Failure("Expected worker cancellation and exit code 1")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=("apple", "buildkit"), required=True)
    parser.add_argument("--socket", type=Path, help="Absolute Unix socket for standalone BuildKit")
    args = parser.parse_args()
    name = "worker selection"
    try:
        worker = Worker(args.worker, args.socket, "no-cache")
        for name in ("sqlite-web", "postgres-suite"):
            with tempfile.TemporaryDirectory() as tmp:
                rehearse(worker, ROOT / "fixtures" / name, Path(tmp).resolve())
            print(f"PASS {args.worker} {name} cancelled after npm ci progress without publication or staging residue",
                  flush=True)
    except Failure as error:
        sys.exit(f"{name}: {error}")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"{name}: cancellation check incomplete ({type(error).__name__})")


if __name__ == "__main__":
    main()
