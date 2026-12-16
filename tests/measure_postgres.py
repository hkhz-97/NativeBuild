"""Warm integration comparison on macOS/APFS. Run from a trusted checkout.

Put Node, npm and PostgreSQL 18 (initdb and postgres together) on absolute PATH
entries. Unset DATABASE_URL, PG* and NATIVEBUILD_PGDATA. Run cargo build
--release --locked, then python3 tests/measure_postgres.py --runs 20.
The two unmeasured installs require access to registry.npmjs.org. Each timed
run includes copying the project and dependencies, a new cluster, and cleanup.
"""
import argparse
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess as sp
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/postgres-suite"
PORT = "5432"


def prepare(home, fixture):
    source = shutil.copytree(fixture, home / "source",
                             ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    installed = shutil.copytree(source, home / "installed")
    sp.run(["npm", "ci", "--ignore-scripts", "--no-bin-links", "--no-audit", "--no-fund",
            "--no-update-notifier", "--include=dev", "--registry=https://registry.npmjs.org"],
           cwd=installed, env={"PATH": os.environ["PATH"], "HOME": str(home)},
           capture_output=True, check=True, timeout=180)
    return source, installed


def ready(server, host, data):
    deadline = time.monotonic() + 30
    while server.poll() is None and time.monotonic() < deadline:
        pid = data / "postmaster.pid"
        lines = pid.read_text().splitlines() if pid.exists() else []
        if (len(lines) >= 8 and lines[0] == str(server.pid) and lines[1] == str(data)
                and lines[3:6] == [PORT, str(host), ""] and lines[7].strip() == "ready"
                and (host / f".s.PGSQL.{PORT}").is_socket()):
            return
        time.sleep(0.005)
    raise RuntimeError("Owned PostgreSQL server did not become ready")


def direct(installed):
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory(dir="/tmp") as pg:
        work = Path(tmp) / "copy"
        sp.run(["/bin/cp", "-cR", installed, work], check=True)
        host = Path(pg).resolve()
        data = host / "data"
        pg_env = dict(HOME=str(host), TMPDIR=str(host), LC_ALL="C", PATH="/usr/bin:/bin")
        tools = [Path(shutil.which(name)).resolve() for name in ("initdb", "postgres")]
        if tools[0].parent != tools[1].parent:
            raise RuntimeError("Use a single PostgreSQL 18 installation")
        for tool in tools:
            version = sp.check_output([tool, "--version"], cwd=host, env=pg_env, text=True)
            if not version.startswith(f"{tool.name} (PostgreSQL) 18."):
                raise RuntimeError("Expected PostgreSQL 18")
        sp.run([tools[0], "-D", data, "-U", "nativebuild", "-E", "UTF8", "--no-locale",
                "--auth-local=trust", "--auth-host=reject", "--no-sync"],
               cwd=host, env=pg_env, stdout=sp.DEVNULL, check=True, timeout=30)
        server = sp.Popen([tools[1], "-D", data, "-h", "", "-p", PORT, "-k", host,
                           "-c", "unix_socket_permissions=0700", "-c", "log_min_messages=fatal"],
                          cwd=host, env=pg_env, start_new_session=True, stdout=sp.DEVNULL)
        try:
            ready(server, host, data)
            node = Path(shutil.which("node")).resolve()
            env = dict(PATH=str(node.parent), HOME=str(work), TMPDIR=str(work), CI="1",
                       PGHOST=str(host), PGPORT=PORT, PGUSER="nativebuild", PGDATABASE="postgres",
                       NATIVEBUILD_PGDATA=str(data))
            out = sp.check_output([node, "integration.mjs"], env=env, cwd=work, timeout=30)
            result = json.loads((work / ".nativebuild/integration.json").read_text())
            if not result.pop("startTime", None) or result != {"passed": True, "migrations": 1, "tests": 2}:
                raise RuntimeError("Unexpected integration result")
            return out
        finally:
            server.send_signal(signal.SIGINT)
            try:
                status = server.wait(timeout=3)
            except sp.TimeoutExpired:
                server.kill()
                server.wait()
                raise
            if status:
                raise RuntimeError("PostgreSQL exited abnormally")


def cli(command, env, warmup=False):
    out = sp.run(command, env=env, capture_output=True, check=True, timeout=180)
    end = json.loads(out.stdout.splitlines()[-1])
    if end["status"] != "passed" or end["checks"]["database"] != "passed":
        raise RuntimeError("CLI integration did not pass")
    if not warmup and b"npm dependencies: cache hit" not in out.stderr:
        raise RuntimeError("Expected warm dependencies")
    return out.stderr


def compare(home, binary, runs):
    source, installed = prepare(home, FIXTURE)
    env = dict(os.environ, NATIVEBUILD_HOME=str(home / "state"))
    task = json.loads(sp.check_output([binary, "inspect", source], env=env))["tasks"]["integration"]
    command = [binary, "run", source, "integration", "--approve", task["approval"]]
    direct(installed)
    cli(command, env, warmup=True)
    samples = {"direct": [], "cli": []}
    phases = {key: [] for key in ["startup", "connect", "migration", "tests", "shutdown"]}
    for i in range(runs):
        for name in list(samples)[::-1 if i % 2 else 1]:
            start = time.monotonic()
            output = direct(installed) if name == "direct" else cli(command, env)
            samples[name].append((time.monotonic() - start) * 1000)
            stages = [json.loads(line) for line in output.splitlines() if line.startswith(b'{"stage":')]
            if [s["stage"] for s in stages] != ["connect", "migration", "tests"]:
                raise RuntimeError(f"Unexpected {name} integration stages")
            if name == "cli":
                for stage in stages:
                    phases[stage["stage"]].append(stage["elapsed_ms"])
                for phase, ms in re.findall(rb"PostgreSQL (startup|shutdown): (\d+) ms", output):
                    phases[phase.decode()].append(int(ms))
    for name, times in samples.items():
        tail = sorted(times)[math.ceil(.95 * runs) - 1]
        print(f"{name} n={runs} median={statistics.median(times):.1f} ms p95={tail:.1f} ms")
    ratio = statistics.median(samples["cli"]) / statistics.median(samples["direct"])
    print(f"Median overhead: {(ratio - 1) * 100:+.1f}%")
    if any(len(values) != runs for values in phases.values()):
        raise RuntimeError("Missing or repeated PostgreSQL stage")
    print("CLI median ms", {phase: statistics.median(values) for phase, values in phases.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--cli", type=Path, default=ROOT / "target/release/nativebuild")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if any(k.startswith("PG") or k in ("DATABASE_URL", "NATIVEBUILD_PGDATA") for k in os.environ):
        parser.error("Unset ambient database settings")
    with tempfile.TemporaryDirectory() as directory:
        compare(Path(directory), args.cli.resolve(), args.runs)
