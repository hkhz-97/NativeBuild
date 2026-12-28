"""Check an edited GET route over loopback on a disposable copy of a trusted export."""
import ctypes
import errno
import hashlib
from http.client import HTTPConnection
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
import time

from process_usage import _stop


_clonefile = ctypes.CDLL(None, use_errno=True).clonefile
_clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32)


def clone(source, target):
    """Clone a trusted tree in one APFS operation into a fresh private directory."""
    if not source.is_dir() or source.resolve() != source or target.parent.resolve(strict=True) != target.parent:
        raise ValueError("Expected real source and destination directories")
    if target.is_relative_to(source):
        raise ValueError("Keep the copy outside the source tree")
    if os.path.lexists(target):
        raise FileExistsError(target)
    if _clonefile(os.fsencode(source), os.fsencode(target), 0):
        error = ctypes.get_errno()
        if error not in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
            raise OSError(error, os.strerror(error), target)
        # copytree preserves internal links and refuses any partial destination.
        shutil.copytree(source, target, symlinks=True)
    if not target.is_dir() or target.resolve() != target or target.samefile(source):
        raise RuntimeError("Expected an independent directory copy")


def read_route(process, port, route, expected):
    address = "127.0.0.1"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Standalone server exited before the route was verified")
        with socket.socket() as check:
            check.settimeout(0.2)
            if check.connect_ex((address, port)):
                time.sleep(0.05)
                continue
        # A port chosen just before launch could have been claimed by another listener.
        listeners = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", "-p", str(process.pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-Fn"],
            capture_output=True, timeout=5, text=True)
        if listeners.returncode or f"n{address}:{port}" not in listeners.stdout.splitlines():
            raise RuntimeError("Expected the standalone process to own the loopback listener")
        http = HTTPConnection(address, port, timeout=10)
        try:
            http.request("GET", "/" + route)
            response = http.getresponse()
            if (response.status != 200 or hashlib.sha256(response.read(1024)).hexdigest() != expected
                    or response.length):  # Bounded reads allow EOF before Content-Length.
                raise RuntimeError("Standalone HTTP response differs from the current edit")
            return
        finally:
            http.close()
    raise RuntimeError("Timed out waiting for the standalone server")


def probe_export(standalone, route, expected, scratch, path, prefix=()):
    if not re.fullmatch(r"nb-measure-[a-zA-Z0-9_-]+", route):
        raise ValueError("Expected the generated measurement route")
    server = standalone / "server.js"
    if not server.is_file() or server.resolve() != server:
        raise RuntimeError("Expected a regular standalone entry point in a private export")
    # Keep runtime cache writes out of both the measured build and its fingerprints.
    with tempfile.TemporaryDirectory(dir=scratch) as home:
        runtime = Path(home).resolve() / "runtime"
        clone(standalone, runtime)
        entry = runtime / "server.js"
        if not entry.is_file() or entry.resolve() != entry or entry.samefile(server):
            raise RuntimeError("Expected an independent standalone entry point")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = dict(HOME=home, TMPDIR=home + "/", PATH=path, HOSTNAME="127.0.0.1", PORT=str(port),
                   NODE_ENV="production", NEXT_TELEMETRY_DISABLED="1")
        proc = subprocess.Popen([*prefix, "node", "server.js"], cwd=runtime, env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            read_route(proc, port, route, expected)
        finally:
            if proc.poll() is None:
                _stop(proc, {})
