#!/usr/bin/env python3
"""Opt-in NB-43 check: push a built image, pull it into an empty folder and boot it.

The registry is disposable and listens on localhost. Run this only with
permission to use Apple Container and its builder. It can download
packages, starts two short Linux VMs and never starts the host service or builder.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from check_container_run import Failure, PROBE, prepare
from measure_images import CLI, ROOT, TARGET, Worker
from registry_fixture import PASSWORD, Registry


def call(args, env, reject=None):
    result = subprocess.run([CLI, *map(str, args)], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                            text=True, timeout=600)
    if PASSWORD in result.stdout + result.stderr:
        raise Failure("The registry password appeared in the output")
    if reject is not None:
        if not result.returncode or reject not in result.stderr:
            raise Failure(f"Expected {args[0]} to fail with: {reject}")
        return None
    if result.returncode:
        raise Failure(f"{args[0]} failed: {result.stderr.strip()[-400:]}")
    return result.stdout.strip()


def approved(args, env, fault=lambda: None, **kwargs):
    review = json.loads(call(args, env))
    fault()
    return call([*args, "--approve", review["approval"]], env, **kwargs)


def boot(layout, digest, env):
    ref = f"{layout}@{digest}"
    plan = json.loads(call(["container", "plan", ref, "--runtime", "apple"], env))
    out = call(["container", "run", ref, "--runtime", "apple", "--approve", plan["approval"]], env)
    return json.loads(out.splitlines()[-1])


def check(worker, home):
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(home / "state"))
    source, built, pulled = home / "sqlite-web", home / "built", home / "pulled"
    review = worker.review(ROOT / "fixtures/sqlite-web", env)
    prepare(ROOT / "fixtures/sqlite-web", source, review["context"]["files"], "")
    digest = call(["build", source, TARGET, built, *worker.flags, "--approve", worker.review(source, env)["approval"]], env)
    print("PASS build", digest[:19])

    registry = Registry("bearer")
    try:
        env.update(NATIVEBUILD_REGISTRY_HOST=registry.host, NATIVEBUILD_REGISTRY_USERNAME="user",
                   NATIVEBUILD_REGISTRY_PASSWORD=PASSWORD)
        name = f"{registry.host}/team/web:v1"
        login = ("--credentials", "env")
        push = ["push", built, TARGET, name, *login]

        call([*push, "--approve", "0" * 64], env, reject="pproval")
        if registry.tags or registry.blobs:
            raise Failure("A rejected approval published data")
        approved(push, env, lambda: registry.faults.update(drop_upload=True), reject="Repeat the command")
        if registry.tags:
            raise Failure("An interrupted upload published a tag")
        done = json.loads(approved(push, env))
        if registry.tags != {"v1": digest}:
            raise Failure("The registry does not serve the built digest")
        print(f"PASS interrupted push, retry sent {done['uploaded_blobs']} blobs and {done['uploaded_bytes']} bytes")

        exact = ["pull", f"{registry.host}/team/web@{digest}", TARGET, pulled, *login]
        changed = lambda data: data[:-1] + bytes([data[-1] ^ 1])
        approved(exact, env, lambda: registry.faults.update(blob=changed), reject="sent an invalid image")
        if pulled.exists():
            raise Failure("A changed layer left an image")
        del registry.faults["blob"]
        approved(exact, env)
        print("PASS changed layer rejected, exact digest pulled")
    finally:
        registry.close()

    shutil.rmtree(source)
    result = boot(pulled, digest, env)
    if boot(built, digest, env) != result:
        raise Failure("The pulled image behaves differently from the built image")
    print("PASS pulled digest booted", json.dumps(result)[:160])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=["apple"], required=True)
    parser.parse_args()
    home = Path(tempfile.mkdtemp(prefix="nb-registry-")).resolve()
    try:
        check(Worker("apple", None, "warm"), home)
    except Failure as error:
        print(f"{error}. Private state retained in {home}", file=sys.stderr)
        return 1
    shutil.rmtree(home)
    print("PASS cleanup")
    return 0


if __name__ == "__main__":
    sys.exit(main())
