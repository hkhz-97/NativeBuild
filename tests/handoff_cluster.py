"""Own one private, socket-only PostgreSQL 18 instance for a handoff trial."""
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import subprocess as sp
import tempfile
from time import perf_counter

from measure_postgres import PORT, ready


def _tool(name):
    path = shutil.which(name)
    if not path or not Path(path).is_absolute():
        raise RuntimeError(f"Put {name} on an absolute PATH entry")
    return Path(path).resolve(strict=True)


def _version(tool, host, env):
    line = sp.check_output([tool, "--version"], env=env, cwd=host, text=True, timeout=5)
    if not line.startswith(f"{tool.name} (PostgreSQL) 18."):
        raise RuntimeError("Expected PostgreSQL 18")
    return line.split()[2]


def _stop(server, host, data):
    # Never signal a PID read from a file, even inside the private cluster.
    if server.poll() is not None:
        raise RuntimeError("PostgreSQL exited before shutdown")
    server.send_signal(signal.SIGINT)
    try:
        status = server.wait(timeout=3)
    except sp.TimeoutExpired:
        server.send_signal(signal.SIGQUIT)
        try:
            server.wait(timeout=3)
        except sp.TimeoutExpired:
            server.kill()
            server.wait()
        raise
    if status or (data / "postmaster.pid").exists() or (host / f".s.PGSQL.{PORT}").exists():
        raise RuntimeError("PostgreSQL did not shut down cleanly")


@contextmanager
def cluster():
    """Yield the Node environment and a timings dict completed on context exit."""
    with restartable_cluster() as (env, timings, _):
        yield env, timings


@contextmanager
def restartable_cluster():
    """Restart only the postmaster this context started, retaining its data directory."""
    if any(key.startswith("PG") or key in ("DATABASE_URL", "MIGRATION_DATABASE_URL", "NATIVEBUILD_PGDATA")
           for key in os.environ):
        raise RuntimeError("Unset ambient database settings")
    initdb, postgres, node = map(_tool, ("initdb", "postgres", "node"))
    if initdb.parent != postgres.parent:
        raise RuntimeError("Use a single PostgreSQL 18 installation")

    timings = dict(teardown_verified=False)
    stopped = False
    directory = tempfile.TemporaryDirectory(dir="/tmp", prefix="nb-handoff-")
    host = Path(directory.name).resolve()
    try:
        host.chmod(0o700)
        data = host / "data"
        pg_env = dict(HOME=str(host), TMPDIR=str(host), LC_ALL="C", PATH="/usr/bin:/bin")
        version = _version(postgres, host, pg_env)
        if _version(initdb, host, pg_env) != version:
            raise RuntimeError("PostgreSQL and initdb versions differ")
        timings["postgres_version"] = version
        start = perf_counter()
        sp.run([initdb, "-D", data, "-U", "nativebuild", "-E", "UTF8", "--no-locale",
                "--auth-local=trust", "--auth-host=reject", "--no-sync"],
               cwd=host, env=pg_env, stdout=sp.DEVNULL, check=True, timeout=30)
        timings["init_ms"] = (perf_counter() - start) * 1000
        server = None
        env = dict(PATH=str(node.parent), HOME=str(host), TMPDIR=str(host), CI="1",
                   PGHOST=str(host), PGPORT=PORT, PGUSER="nativebuild", PGDATABASE="postgres",
                   NATIVEBUILD_PGDATA=str(data))

        def launch():
            nonlocal server
            server = sp.Popen([postgres, "-D", data, "-h", "", "-p", PORT, "-k", host,
                               "-c", "unix_socket_permissions=0700", "-c", "log_min_messages=fatal"],
                              cwd=host, env=pg_env, start_new_session=True, stdout=sp.DEVNULL)
            ready(server, host, data)
            env["NATIVEBUILD_PGPID"] = str(server.pid)

        def restart():
            nonlocal server
            _stop(server, host, data)
            server = None
            launch()

        try:
            start = perf_counter()
            launch()
            timings["start_ms"] = (perf_counter() - start) * 1000
            yield env, timings, restart
        finally:
            if server is not None:
                start = perf_counter()
                _stop(server, host, data)
                timings["stop_ms"] = (perf_counter() - start) * 1000
                stopped = True
    finally:
        start = perf_counter()
        directory.cleanup()
        timings["cleanup_ms"] = (perf_counter() - start) * 1000
        if host.exists():
            raise RuntimeError("PostgreSQL temporary directory survived cleanup")
        timings["teardown_verified"] = stopped
