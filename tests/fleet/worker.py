"""Short-lived, stdin-only worker for the bundled NativeBuild workflow."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shutil
import signal
import sys
import tarfile
import tempfile
import time


FILES = (
    "nativebuild", "node", "tests/mach_clock.py", "tests/process_usage.py", "tests/fleet/job.py",
    "fixtures/workflow/package.json", "fixtures/workflow/worker.mjs",
    "fixtures/workflow/workflow.mjs", "fixtures/workflow/notes.test.mjs",
    "fixtures/workflow/photos.test.mjs",
)
TOOLS = ("nativebuild", "node")
EXTRA = ()  # Fixed by the bootstrap, never by a worker request or archive.
DEPENDENCY_CACHE = False
PUBLIC_SHARDS = False
MAX_BYTES = 192 * 1024 * 1024
MAX_JOBS = 12
# Inspection, verification and the queue check allow 30, 30 and 10 seconds.
# Leave room for workspace cleanup between waves. A peer can be idle across
# four consecutive local routes at the boundary between two rounds.
WAVE_SECONDS = 90
IDLE_SECONDS = 4 * (MAX_JOBS * WAVE_SECONDS + 30)


def read_bundle(stream):
    data = bytearray()
    while True:
        header = stream.read(4)
        if len(header) != 4:
            raise ValueError("Missing frame header")
        length = int.from_bytes(header, "big")
        if not length:
            break
        if length > MAX_BYTES - len(data):
            raise ValueError("Oversized bundle")
        frame = stream.read(length)
        if len(frame) != length:
            raise ValueError("Truncated frame")
        data.extend(frame)
    digest = hashlib.sha256(data).hexdigest()
    if not data or stream.read(64) != digest.encode("ascii"):
        raise ValueError("Bundle digest mismatch")
    return bytes(data), digest


def unpack(root, data, restored=()):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        remaining = MAX_BYTES
        pending = set(FILES + EXTRA).difference(restored)
        for member in archive:
            if (member.name not in pending or not member.isfile()
                    or not 0 < member.size <= remaining):
                raise ValueError("Invalid bundle member")
            pending.remove(member.name)
            remaining -= member.size
            path = root / member.name
            path.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as src, path.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            if member.name in TOOLS:
                path.chmod(0o700)
        if pending:
            raise ValueError("Incomplete bundle")


def dispatch(request, run, *, mixed=False):
    if not isinstance(request, dict) or set(request) != {"jobs", "slots", "workload"}:
        raise ValueError("Unexpected job request")
    jobs, slots, workload = request["jobs"], request["slots"], request["workload"]
    allowed = ("tiny", "cpu", "mixed") if mixed else ("tiny", "cpu")
    if (type(slots) is not int or slots not in (1, 2, 3, 6) or workload not in allowed
            or not isinstance(jobs, list) or not 1 <= len(jobs) <= MAX_JOBS
            or slots > len(jobs)
            or any(type(i) is not int or not 0 <= i < MAX_JOBS for i in jobs)
            or len(set(jobs)) != len(jobs)):
        raise ValueError("Invalid lane assignment")
    with ThreadPoolExecutor(max_workers=slots) as pool:
        return list(pool.map(lambda i: run(i, workload), jobs))


def send(reply):
    print(json.dumps(reply, allow_nan=False, separators=(",", ":")), flush=True)


def receive(root, stream, store=None, *, admission=None):
    restored = []
    if admission is not None and store is None:
        raise ValueError("Application admission requires a runtime cache")
    if store is not None:
        line = stream.readline(512)
        if not line.endswith(b"\n"):
            raise ValueError("Invalid manifest boundary")
        expected = json.loads(line)
        if (not isinstance(expected, dict) or set(expected) != set(TOOLS)
                or not all(isinstance(d, str) and re.fullmatch("[a-f0-9]{64}", d)
                           for d in expected.values())):
            raise ValueError("Invalid runtime manifest")
        # HOME is deliberately the disposable job directory.
        cache = store.cache_directory(Path(pwd.getpwuid(os.getuid()).pw_dir))
        restored = [name for name in TOOLS if store.restore(cache, root, name, expected[name])]
        missing = [name for name in TOOLS if name not in restored]
        if admission is None:
            send({"missing": missing})
        else:
            started = time.monotonic()
            state = admission()
            capacity = dict(state, sample_ms=(time.monotonic() - started) * 1000)
            send(dict(missing=missing, capacity=capacity))
            decision = stream.readline(16)
            if decision in (b"", b"quit\n"):
                return None
            if decision != b"start\n" or missing:
                raise ValueError("Expected start with a complete runtime cache")
    data, digest = read_bundle(stream)
    unpack(root, data, restored)
    if store is not None:
        for name in missing:
            store.publish(cache, root, name, expected[name])
    return digest


def requests(root, run_job, sample, monitor):
    while True:
        signal.alarm(IDLE_SECONDS)
        line = sys.stdin.buffer.readline(1025)
        signal.alarm(0)
        if not line or line == b"quit\n":
            break
        if line == b"capacity\n" and sample is not None:
            start = time.monotonic()
            state = sample()
            send(dict(state, sample_ms=(time.monotonic() - start) * 1000))
            continue
        if line == b"latest\n" and monitor is not None:
            send(monitor.read())
            continue
        if len(line) > 1024 or not line.endswith(b"\n"):
            raise ValueError("Invalid message boundary")
        start = time.monotonic()
        rows = dispatch(json.loads(line), lambda i, case: run_job(root, i, case, monitor=monitor),
                        mixed=bool(EXTRA))
        if monitor is None:
            send(rows)
        else:
            # Piggyback on job replies. No unsolicited messages on the SSH pipe.
            service_ms = (time.monotonic() - start) * 1000
            send(dict(rows=rows, service_ms=service_ms, latest=monitor.read()))


def serve(store=None, sample=None, background=None, application=False):
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("Unsupported host")
    admission = sample if application else None
    if PUBLIC_SHARDS and (admission is None or store is None):
        raise ValueError("Public shards require cached application admission")
    if admission is not None and (not DEPENDENCY_CACHE or background is not None or EXTRA):
        raise ValueError("Invalid application admission mode")
    os.umask(0o077)
    # A closed SSH stream must unwind the private workspace, even mid-request.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    with tempfile.TemporaryDirectory(prefix="nb-fleet-", dir="/private/tmp") as tmp:
        root = Path(tmp)
        os.environ.clear()
        os.environ.update(HOME=tmp, TMPDIR=tmp, PATH="/usr/bin:/bin", LC_ALL="C")
        with (background(sample) if background else nullcontext()) as monitor:
            signal.alarm(180)
            digest = receive(root, sys.stdin.buffer, store, admission=admission)
            signal.alarm(0)
            if digest is not None:
                sys.path.insert(0, str(root / "tests/fleet"))
                if not application:
                    from job import run_job
                ready = {"ready": digest}
                if monitor is not None:
                    ready["latest"] = monitor.read()
                send(ready)
                if application:
                    from app_worker import requests as app_requests
                    app_requests(root, sys.stdin.buffer, send, dependency_cache=DEPENDENCY_CACHE,
                                 cache_only=admission is not None, public_shards=PUBLIC_SHARDS)
                else:
                    requests(root, run_job, sample, monitor)
    send({"clean": not root.exists()})


def main(store=None, sample=None, background=None, application=False):
    # Raise through TemporaryDirectory rather than abandoning files on timeout.
    signal.signal(signal.SIGALRM, lambda *_: sys.exit(1))
    try:
        serve(store, sample, background, application)
    except Exception:
        sys.exit("Fixture worker failed")
