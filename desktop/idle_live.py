"""Check "Stop when idle" and measured guest memory against one real service.

Run this only with permission to use Apple Container and its builder. It starts
one Linux VM, publishes one loopback port and removes the service afterwards.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from check_service import SERVICE

FLAGS = ["--mode", "auto", "--worker", "apple", "--target", "runtime"]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--idle", type=int, default=20, help="Idle seconds before the stop. The app uses 600")
    args = parser.parse_args()
    if args.idle < 10:
        parser.error("Use at least 10 seconds")
    binary = args.binary.resolve()
    work = Path(tempfile.mkdtemp(prefix="nb-idle-")).resolve()
    project, state = work / "app", work / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=dict(enabled=True, strategy="static"))))
    shutil.copytree(ROOT / "fixtures/sqlite-web", project, ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    (project / "smoke.mjs").write_text(SERVICE.replace('"127.0.0.1"', '"0.0.0.0"') + "server.headersTimeout = server.requestTimeout = 0;\n")
    env = dict(os.environ, NATIVEBUILD_HOME=str(state), TMPDIR=str(work))

    def cli(*command):
        return subprocess.check_output([binary, *command], env=env, text=True).strip()

    def approval(*command):
        return json.loads(cli(*command))["approval"]

    digest = cli("build", project, "linux/arm64", work / "image", *FLAGS,
                 "--approve", approval("explain", project, "linux/arm64", *FLAGS))
    image = f"{work / 'image'}@{digest}"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    flags = ["--health-port", "8080", "--network", "project", "--publish", f"{port}:8080"]
    approve = approval("container", "plan", image, "--runtime", "apple", "--project", project, "--service", "web", *flags)
    try:
        cli("container", "start", project, "web", "--image", image, *flags, "--approve", approve)
        live = dict(env, TMPDIR=os.environ["TMPDIR"], DESKTOP_TEST_CLI=str(binary), DESKTOP_LIVE_PROJECT=str(project),
                    DESKTOP_LIVE_IDLE=str(args.idle))
        subprocess.run(["swift", "test", "--package-path", ROOT / "desktop", "--filter", "realServiceStops"],
                       env=live, check=True)
        row, = json.loads(cli("container", "ps", project))
        if row["state"] != "stopped":
            raise SystemExit("The service still runs")
    finally:
        cli("container", "stop", project, "web")
        cli("container", "rm", project, "web", "--approve", approve)
    shutil.rmtree(work)
    print("PASS idle stop and measured guest memory")


if __name__ == "__main__":
    main()
