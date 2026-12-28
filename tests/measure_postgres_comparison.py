"""Alternate a native PostgreSQL 18 instance and a local offline Docker image on Apple Silicon."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import select
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time

from handoff_cluster import restartable_cluster
from comparison_native import compile_owner, native_cluster
from measure_postgres_handoff import prepare
from measure_scheduler import distribution

if sys.platform == "darwin":
    from docker_vm_usage import VMUsage
    from handoff_usage import ServerUsage
    from process_usage import measure, usage


SCRIPT = Path(__file__).resolve()
CLIENT = SCRIPT.with_name("postgres_transport.mjs")
INTERVAL = 0.02
ROUTES = ("native", "docker")
PHASES = ("container", "init", "start", "migration", "template", "restart", "copies",
          "tests", "validation", "teardown", "stop", "cleanup")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def resolve_image(docker, label):
    output = sp.check_output([*docker, "image", "inspect", "--format",
                              "{{.Os}} {{.Architecture}} {{.Id}}", label],
                             timeout=10, env={"PATH": os.environ["PATH"]}, text=True)
    require(re.fullmatch(r"linux arm64 sha256:[0-9a-f]{64}", output.strip()),
            "Use a cached native ARM64 Linux image")
    return output.split()[-1]


def run_client(env, restart, command=()):
    def report_server():
        if not command:
            print("server", env["NATIVEBUILD_PGPID"], flush=True)

    report_server()
    with sp.Popen(["node", CLIENT, *command], stdin=sp.PIPE, stdout=sp.PIPE, env=env) as process:
        try:
            require(select.select([process.stdout], [], [], 40)[0]
                    and process.stdout.readline() == b"restart\n", "Missing restart request")
            start = time.perf_counter()
            restart()
            restart_server_ms = (time.perf_counter() - start) * 1000
            report_server()
            data, _ = process.communicate(b"ready\n", timeout=60)
            require(process.returncode == 0, "PostgreSQL workload failed")
            return dict(json.loads(data), restart_server_ms=restart_server_ms)
        except BaseException:
            process.kill()
            process.wait()
            raise


def batch(route, socket, image, owner):
    def interrupted(*_):
        raise InterruptedError("Interrupted comparison")

    signal.signal(signal.SIGTERM, interrupted)
    if route == "native":
        context = native_cluster(owner) if owner else restartable_cluster()
        with context as (env, timings, restart):
            row = run_client(env, restart)
        timings["container_ms"] = 0
    else:
        from comparison_container import docker_cluster

        require(Path(socket).is_socket() and re.fullmatch("sha256:[0-9a-f]{64}", image),
                "Expected a local socket and a pinned image")
        docker = [shutil.which("docker"), "--host", "unix://" + socket]
        env = dict(PATH=os.environ["PATH"], HOME=str(Path.cwd()), TMPDIR=str(Path.cwd()))
        with docker_cluster(docker, image, env) as (command, timings, restart, server):
            row = run_client(dict(env, PGHOST="/tmp/nb", NATIVEBUILD_PGDATA="/var/lib/postgresql/nb"),
                             restart, command)
        row.update(guest_samples=server.samples, server_unavailable=server.unavailable,
                   server_missed=server.missed_samples)
    print(json.dumps({**row, **timings}, allow_nan=False))


def validate(row, expected):
    require(row["restart_verified"] is True and row["isolation_verified"] is True
            and row["teardown_verified"] is True and row["coverage"] == 11 and row["workers"] == 4,
            "Incomplete comparison")
    require(expected is None or expected == row["metadata"], "Database settings differ between trials")
    phases = [row[name + "_ms"] for name in PHASES]
    require(all(t > 0 for t in phases[1:]) and 0 <= phases[0] and sum(phases) <= row["wall_ms"]
            and (phases[0] > 0) == (row["route"] == "docker")
            and 0 < row["restart_server_ms"] <= row["restart_ms"]
            and len(row["connections_ms"]) == 13 and all(t > 0 for t in row["connections_ms"]),
            "Unexpected stage timing")


class NativeUsage:
    """Follow both generations of the server across the required restart."""
    def __init__(self):
        self.servers = []
        self.pending = bytearray()

    def observe(self, stream, chunk, _):
        if stream != "stdout":
            return
        self.pending.extend(chunk)
        while b"\n" in self.pending:
            line, _, self.pending = self.pending.partition(b"\n")
            if line.startswith(b"server "):
                server = ServerUsage()
                server.pid = int(line.split()[1])
                self.servers.append(server)

    def observe_tree(self, states, ticks):
        if self.servers:
            self.servers[-1].observe_tree(states, ticks)


def trial(work, route, socket, image, expected, owner):
    native = NativeUsage()
    child = [sys.executable, "-B", SCRIPT, "--trial", route, "--socket", str(socket), "--image", image]
    if owner:
        child.extend(["--owner", owner])
    env = dict(PATH=os.environ["PATH"], HOME=str(work), TMPDIR=str(work))
    with VMUsage(INTERVAL) as vm:
        result = measure(child, work, env, timeout=180, interval=INTERVAL, stdin=sp.DEVNULL, owner_grace=90,
                         observe=native.observe if route == "native" else None,
                         observe_tree=native.observe_tree if route == "native" else None)
    if result["returncode"]:
        raise RuntimeError(f"{route} comparison failed. " + result["stderr"][-1400:])
    row = json.loads(result["stdout"].splitlines()[-1])
    if route == "native":
        require(len(native.servers) == 2, "Missing server generation")
        database = [s for server in native.servers for s in server.samples]
        row.update(server_missed=sum(server.missed_samples for server in native.servers),
                   server_unavailable=None if all(s.samples for s in native.servers) else "missing_generation")
    else:
        database = row.pop("guest_samples")
    samples = dict(command=result["samples"], server=database, vm=vm.samples)
    row.update(route=route, wall_ms=result["wall_ms"], command_missed=result["missed_samples"],
               vm_missed=vm.missed_samples, vm_unavailable=vm.unavailable)
    for name, values in samples.items():
        row[name + "_samples"] = len(values)
        row[name + "_usage"] = usage(values)
    validate(row, expected)
    return row, samples


def compare(work, socket, image, pairs, owner):
    expected = None
    rows = {route: [] for route in ROUTES}
    pooled = {route: {"command": [], "server": [], "vm": []} for route in ROUTES}
    for i in range(pairs):
        for route in (ROUTES if i % 2 == 0 else ROUTES[::-1]):
            row, samples = trial(work, route, socket, image, expected, owner)
            expected = row["metadata"]
            rows[route].append(row)
            for name, values in samples.items():
                pooled[route][name].extend(values)
            print(json.dumps(dict(pair=i + 1, interval_ms=INTERVAL * 1000,
                                  native_owner="rust" if owner else "python", **row)), flush=True)
    summary = {}
    for route, data in rows.items():
        clocks = {key: distribution([row[key] for row in data])
                  for key in ["wall_ms", *[name + "_ms" for name in PHASES]]}
        summary[route] = dict(clocks=clocks, **{name: usage(values) for name, values in pooled[route].items()})
    delta = [a["wall_ms"] - b["wall_ms"] for a, b in zip(rows["native"], rows["docker"])]
    print(json.dumps(dict(summary=summary, native_minus_docker_ms=distribution(delta),
                          native_wins=sum(d < 0 for d in delta))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=6)
    parser.add_argument("--image", default="postgres:18", help="Trusted local Debian PostgreSQL 18 image")
    parser.add_argument("--socket", type=Path, default=Path.home() / ".docker/run/docker.sock")
    parser.add_argument("--trial", choices=ROUTES, help=argparse.SUPPRESS)
    parser.add_argument("--owner", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--direct-native", action="store_true", help="Control using direct PostgreSQL processes")
    args = parser.parse_args()
    if any(k.startswith("PG") or k in ("DATABASE_URL", "MIGRATION_DATABASE_URL", "NATIVEBUILD_PGDATA")
           for k in os.environ):
        parser.error("Unset ambient database settings")
    if args.trial:
        batch(args.trial, str(args.socket), args.image, args.owner)
        return
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    if sys.platform != "darwin" or platform.machine() != "arm64" or args.pairs < 2 or args.pairs % 2:
        parser.error("Use an Apple Silicon Mac and an even number of pairs of at least two")
    if not args.socket.is_socket():
        parser.error("An already running local Docker engine is required")
    for tool in ("node", "npm", "initdb", "postgres", "docker"):
        if not shutil.which(tool):
            parser.error(f"Missing {tool} on PATH")
    socket = args.socket.resolve()
    docker = [shutil.which("docker"), "--host", "unix://" + str(socket)]
    image = resolve_image(docker, args.image)
    owner = None if args.direct_native else compile_owner()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        prepare(work)
        compare(work, socket, image, args.pairs, owner)


if __name__ == "__main__":
    main()
