"""Use the prepared quick app directly in an isolated controller process."""
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    # Isolated Python omits the script directory from sys.path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import app_bundle
import app_worker
import measure
import worker


START_SECONDS = 180


class LocalAppSession(measure.Session):
    def __init__(self):
        super().__init__(None)

    def start(self):
        if self.process is not None:
            raise ValueError("Local application worker already started")
        started = time.monotonic()
        self.process = subprocess.Popen(
            [measure.PYTHON, "-I", "-B", "-u", str(Path(__file__).resolve())],
            env=dict(PATH="/usr/bin:/bin", LC_ALL="C"), cwd="/", bufsize=0,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True)
        if self.exchange(b"prepare\n", START_SECONDS) != {"ready": app_bundle.MODULES_SHA256}:
            raise ValueError("Local application worker failed validation")
        self.ready = True
        return measure.elapsed(started)

    def verify(self, command):
        if not self.ready or command not in app_worker.COMMANDS:
            raise ValueError("Invalid local application request")
        return app_worker.verify_batch(self, command)


def serve(stream, send):
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        raise ValueError("Unsupported host")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="nb-fleet-", dir="/private/tmp") as tmp:
        root = Path(tmp).resolve(strict=True)
        tempfile.tempdir = str(root)
        signal.alarm(START_SECONDS)
        if stream.readline(32) != b"prepare\n":
            raise ValueError("Expected local application preparation")
        tools = measure.tool_paths(measure.ROOT)
        os.environ.clear()
        os.environ.update(HOME=str(root), TMPDIR=str(root), LC_ALL="C",
                          PATH=f"{tools['node'].parent}:/usr/bin:/bin",
                          NEXT_TELEMETRY_DISABLED="1", npm_config_offline="true")
        measure.verify(tools["node"])
        # Check the full digest once. Each job rechecks the local seal before cloning.
        fixture = app_bundle.fixture
        source = fixture.slot(app_bundle.reviewed_sources()) / "app"
        fixture.validate(source)
        if fixture.modules_digest(source / "node_modules", content=True) != app_bundle.MODULES_SHA256:
            raise ValueError("Unreviewed dependencies")
        signal.alarm(0)
        send({"ready": app_bundle.MODULES_SHA256})
        app_worker.run_batches(root, stream, send, source, binary=tools["nativebuild"])
    send({"clean": not root.exists()})


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))
    signal.signal(signal.SIGALRM, lambda *_: sys.exit(1))
    try:
        serve(sys.stdin.buffer, worker.send)
    except Exception:
        sys.exit("Local application worker failed")
