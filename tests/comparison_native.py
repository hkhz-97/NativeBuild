"""Control NativeBuild's real database owner over private pipes in a release-mode test."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import subprocess as sp
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
TEST = "services::postgres::tests::comparison_server"


def compile_owner():
    records = sp.check_output(["cargo", "test", "--offline", "--locked", "--release", "--no-run",
                               "--bin", "nativebuild", "--message-format", "json"], cwd=ROOT, timeout=300)
    binaries = [item["executable"] for item in map(json.loads, records.splitlines())
                if item["reason"] == "compiler-artifact" and item["target"]["name"] == "nativebuild"
                and item["profile"]["test"] and item.get("executable")]
    if len(binaries) != 1:
        raise RuntimeError("Missing PostgreSQL comparison owner")
    return Path(binaries[0]).resolve(strict=True)


def receive(owner):
    deadline = monotonic() + 40
    while select.select([owner.stdout], [], [], max(0, deadline - monotonic()))[0]:
        line = owner.stdout.readline()
        if not line:
            break
        if line.startswith(b"NB48 "):
            return json.loads(line[5:])
    raise RuntimeError("Database owner did not report readiness or cleanup")


@contextmanager
def native_cluster(binary):
    # Closing stdin also tells the test to drop its owned server on a client error.
    command = [binary, "--ignored", "--exact", TEST, "--nocapture"]
    with sp.Popen(command, env=dict(os.environ, NATIVEBUILD_COMPARE_DATABASE="1"),
                  stdin=sp.PIPE, stdout=sp.PIPE, bufsize=0) as owner:
        try:
            row = receive(owner)
            host = Path(row["host"])
            env = dict(os.environ, PGHOST=str(host), NATIVEBUILD_PGDATA=str(host / "data"),
                       NATIVEBUILD_PGPID=str(row["pid"]))
            timings = dict(container_ms=0, init_ms=row["init_ms"], start_ms=row["start_ms"])

            def restart():
                owner.stdin.write(b"restart\n")
                env["NATIVEBUILD_PGPID"] = str(receive(owner)["pid"])

            yield env, timings, restart
            owner.stdin.write(b"stop\n")
            timings.update(receive(owner))
            if owner.wait(timeout=10) or host.exists():
                raise RuntimeError("Native database survived cleanup")
            timings["teardown_verified"] = True
        finally:
            owner.stdin.close()
            try:
                owner.wait(timeout=40)
            except sp.TimeoutExpired:
                owner.kill()
                owner.wait()
                raise
