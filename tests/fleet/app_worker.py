"""Run only the pinned Next.js verification and imported-route edit in an ephemeral worker."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import pwd
import re
import signal
import sys
import tempfile
import time


# Imports of tools.quick_app.run. The shared measurement helpers read the
# SQLite runner at import time, even though no SQLite workflow is requested.
MODULES = (
    "tests/fleet/app_worker.py", "tests/fleet/app_bundle.py", "tests/fleet/app_result.py",
    "tools/prepare_quick_app.py", "tools/quick_app.py",
    "tests/benchmark_log.py", "tests/mach_clock.py", "tests/process_usage.py",
    "tests/measure_scheduler.py", "tests/measure_mixed.py", "tests/fair_queue.py",
    "tests/measure_sqlite.py", "tests/measure_phase_b.py", "tests/workflow_queue.py",
    "tests/measure_workflow.py", "tests/measure_pilot.py", "tests/measure_speed.py",
    "tests/standalone_probe.py", "tests/measure_app.py", "tests/measure_in_place.py",
    "src/node/sqlite.mjs",
)
PUBLIC_MODULES = (
    "tests/fleet/project_runner.py", "tests/fleet/project_evidence.py",
    "tests/fleet/project_selection.py", "tests/fleet/project_public.py", "tools/quick_tests.py",
)
TRANSFER_SECONDS = 600
TRIAL_SECONDS = 480
COMMANDS = {b"one\n": 1, b"three\n": 3}
SOURCE_PREFIX = "fixtures/quick-app/"


def modules(dependency_cache, public_shards=False):
    if not dependency_cache:
        if public_shards:
            raise ValueError("Public shards require cached dependencies")
        return MODULES
    import app_bundle
    cached = MODULES + ("tests/fleet/dependency_store.py", "tests/fleet/runtime_store.py") + tuple(
        SOURCE_PREFIX + name for name in app_bundle.fixture.SOURCES)
    return cached + PUBLIC_MODULES if public_shards else cached


def receive_payload(stream, target, header, maximum):
    if not re.fullmatch(rb"app [1-9][0-9]{0,8}\n", header):
        raise ValueError("Invalid app header")
    remaining = int(header[4:])
    if remaining > maximum:
        raise ValueError("Application exceeds transfer limit")
    digest = hashlib.sha256()
    while remaining:
        chunk = stream.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("Incomplete application")
        target.write(chunk)
        remaining -= len(chunk)
        digest.update(chunk)
    if stream.read(64) != digest.hexdigest().encode("ascii"):
        raise ValueError("Application transfer mismatch")
    target.seek(0)
    return digest.hexdigest()


def batch(command, run):
    if command not in COMMANDS:
        raise ValueError("Unknown application request")
    count = COMMANDS[command]
    with ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(run) for _ in range(count)]
        return [f.result() for f in futures]


def cached_source(root, stream, send, *, cache_only):
    import app_bundle
    import dependency_store

    expected = app_bundle.DEPENDENCIES_SHA256
    limit = app_bundle.MAX_EXPANDED
    started = time.monotonic()
    # HOME points to the disposable job. Only this fixed archive persists.
    cache = dependency_store.cache_directory(Path(pwd.getpwuid(os.getuid()).pw_dir))
    with dependency_store.snapshot(cache, root, expected, limit) as (payload, hit):
        cache_ms = (time.monotonic() - started) * 1000
        if hit:
            started = time.monotonic()
            source = app_bundle.restore_dependencies(payload)
            send(dict(dependencies=expected, hit=True, cache_ms=cache_ms,
                      restore_ms=(time.monotonic() - started) * 1000))
            return source

        send(dict(dependencies=expected, hit=False, cache_ms=cache_ms, restore_ms=0))
        # Other workers may still be probing before the controller starts packing.
        signal.alarm(2 * TRANSFER_SECONDS)
        header = stream.readline(32)
        if header in (b"", b"quit\n"):
            return None
        if cache_only:
            raise ValueError("Standalone workers cannot receive dependencies")
        signal.alarm(TRANSFER_SECONDS)
        with tempfile.TemporaryFile(dir=root) as staged:
            digest = receive_payload(stream, staged, header, app_bundle.MAX_COMPRESSED)
            started = time.monotonic()
            app_bundle.decode_dependencies(staged, payload)
        source = app_bundle.restore_dependencies(payload)
        payload.seek(0)
        dependency_store.publish(cache, payload, expected, limit)
    send(dict(payload=digest, restore_ms=(time.monotonic() - started) * 1000))
    return source


def requests(root, stream, send, *, dependency_cache=False, cache_only=False, public_shards=False):
    import app_bundle

    if public_shards and not cache_only:
        raise ValueError("Public shards require cache-only setup")
    if cache_only and not dependency_cache:
        raise ValueError("Expected standalone dependency cache")
    # Keep APFS clones, npm state, HTTP probes and CLI state inside the private root.
    tempfile.tempdir = str(root)
    os.environ.update(PATH=f"{root}:/usr/bin:/bin", NEXT_TELEMETRY_DISABLED="1",
                      npm_config_offline="true")
    signal.alarm(TRANSFER_SECONDS)
    header = stream.readline(32)
    if header in (b"", b"quit\n"):
        signal.alarm(0)
        return
    if dependency_cache:
        if header != b"dependencies\n":
            raise ValueError("Expected dependency inventory request")
        signal.alarm(TRANSFER_SECONDS)
        source = cached_source(root, stream, send, cache_only=cache_only)
    else:
        with tempfile.TemporaryFile(dir=root) as staged:
            digest = receive_payload(stream, staged, header, app_bundle.MAX_COMPRESSED)
            started = time.monotonic()
            source = app_bundle.restore(staged)
        send(dict(payload=digest, restore_ms=(time.monotonic() - started) * 1000))
    signal.alarm(0)
    if source is None:
        return
    if public_shards:
        import project_public
        return project_public.serve(root, stream, send, source)
    run_batches(root, stream, send, source, waiting_for_peers=dependency_cache)


def verify_batch(session, command):
    """Validate all responses before recording either local or remote work."""
    import app_result

    count = COMMANDS[command]
    session.pending = True
    reply = session.exchange(command, TRIAL_SECONDS)
    session.pending = False
    if not isinstance(reply, list) or len(reply) != count:
        raise ValueError("Missing or extra application results")
    return [app_result.validate(r) for r in reply]


def run_batches(root, stream, send, source, *, binary=None, waiting_for_peers=False):
    import app_result
    import quick_app

    if binary is None:
        binary = root / "nativebuild"

    def verify():
        return app_result.validate(quick_app.run(binary, source))

    remaining = {b"one\n": 2, b"three\n": 2}
    # A hit can wait for peers to finish probing, packing and uploading.
    idle = 3 * TRANSFER_SECONDS if waiting_for_peers else TRANSFER_SECONDS
    while True:
        signal.alarm(idle)
        command = stream.readline(32)
        signal.alarm(0)
        idle = TRANSFER_SECONDS
        if command in (b"", b"quit\n"):
            return
        if not remaining.get(command):
            raise ValueError("Invalid application batch")
        remaining[command] -= 1
        send(batch(command, verify))
