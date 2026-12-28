"""Own one network-disabled PostgreSQL container for a local comparison."""
from contextlib import contextmanager
import json
import re
import secrets
import subprocess
from time import perf_counter

from docker_pg_usage import PostgresUsage


_ID = r"[0-9a-f]{64}"
_OWNER = "nativebuild.nb48"
_DATA = "/var/lib/postgresql/nb"
_OPTIONS = "-h '' -p 5432 -k /tmp/nb -c unix_socket_permissions=0700 -c log_min_messages=fatal"


def _run(command, env):
    try:
        result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise RuntimeError("Docker comparison command unavailable or timed out") from None
    if result.returncode:
        raise RuntimeError("Docker comparison command failed")
    return result.stdout.strip()


def _owned(docker, env, cid, token):
    if not re.fullmatch(_ID, cid):
        raise RuntimeError("Expected one full container ID")
    try:
        info, = json.loads(_run(docker + ["container", "inspect", cid], env))
        if info["Id"] == cid and info["Config"]["Labels"][_OWNER] == token:
            return info
    except (KeyError, TypeError, ValueError):
        pass
    raise RuntimeError("Cannot verify ownership of comparison container")


def _isolated(info, image):
    config = info["HostConfig"]
    mounts = info["Mounts"]
    if (info["Image"] != image or config["NetworkMode"] != "none" or config.get("PortBindings")
            or info["Config"]["User"] != "postgres" or len(mounts) != 1
            or mounts[0]["Type"] != "volume" or mounts[0]["Destination"] != "/var/lib/postgresql"
            or not mounts[0]["RW"] or not re.fullmatch(_ID, mounts[0]["Name"])):
        raise RuntimeError("Unexpected comparison container isolation or storage")


def _remove(docker, env, info, token):
    listing = docker + ["container", "ls", "--all", "--quiet", "--no-trunc", "--filter"]
    if info is None:
        # A timed-out create can leave an owned container without returning its ID.
        cid = _run(listing + [f"label={_OWNER}={token}"], env)
        if not cid:
            return
        info = _owned(docker, env, cid, token)
    cid = info["Id"]
    _run(docker + ["rm", "-f", "-v", cid], env)
    if _run(listing + ["id=" + cid], env):
        raise RuntimeError("Comparison container survived cleanup")
    for mount in info["Mounts"]:
        if mount["Type"] == "volume" and re.fullmatch(_ID, mount["Name"]):
            if _run(docker + ["volume", "ls", "--quiet", "--filter", "name=" + mount["Name"]], env):
                raise RuntimeError("Comparison volume survived cleanup")


@contextmanager
def docker_cluster(docker, image, env):
    """Yield the exec prefix, timings, restart function and in-container sampler."""
    if not re.fullmatch("sha256:" + _ID, image):
        raise ValueError("Expected a pinned local image ID")
    token = secrets.token_hex(16)
    timings = dict(teardown_verified=False)
    info = None
    running = stopped = False
    try:
        start = perf_counter()
        cid = _run(docker + ["create", "--pull=never", "--network", "none", "--user", "postgres",
                             "--init", "--entrypoint", "sleep", "--label", f"{_OWNER}={token}",
                             image, "infinity"], env)
        info = _owned(docker, env, cid, token)
        _isolated(info, image)
        _run(docker + ["start", cid], env)
        timings["container_ms"] = (perf_counter() - start) * 1000
        command = docker + ["exec", "-i", cid]
        start = perf_counter()
        _run(command + ["mkdir", "-m", "0700", "/tmp/nb"], env)
        _run(command + ["initdb", "-D", _DATA, "-U", "nativebuild", "-E", "UTF8", "--no-locale",
                        "--auth-local=trust", "--auth-host=reject", "--no-sync"], env)
        timings["init_ms"] = (perf_counter() - start) * 1000
        control = command + ["pg_ctl", "-w", "-t", "20", "-D", _DATA]

        def launch():
            nonlocal running
            _run(control + ["-l", "/tmp/pg.log", "-o", _OPTIONS, "start"], env)
            running = True

        def stop():
            nonlocal running
            _run(control + ["-m", "fast", "stop"], env)
            running = False
            _run(command + ["sh", "-ec", f"test ! -e {_DATA}/postmaster.pid && test ! -e /tmp/nb/.s.PGSQL.5432"], env)

        def restart():
            stop()
            launch()

        with PostgresUsage(command, env) as server:
            start = perf_counter()
            launch()
            timings["start_ms"] = (perf_counter() - start) * 1000
            try:
                yield command, timings, restart, server
            finally:
                if running:
                    start = perf_counter()
                    stop()
                    timings["stop_ms"] = (perf_counter() - start) * 1000
                    stopped = True
    finally:
        start = perf_counter()
        _remove(docker, env, info, token)
        timings["cleanup_ms"] = (perf_counter() - start) * 1000
        timings["teardown_verified"] = stopped
