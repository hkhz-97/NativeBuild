"""Private approval peer for disposable tests. Each decision is sent out of band."""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import tempfile
import time

from mcp_client import Client


def data(response):
    result = response["result"]
    if result.get("isError"):
        raise ValueError(result["content"][0]["text"])
    if json.loads(result["content"][0]["text"]) != result["structuredContent"]:
        raise ValueError("Text does not match structured result")
    return result["structuredContent"]


def wait(client, job, timeout=90):
    end = time.monotonic() + timeout
    while not job["done"] and time.monotonic() < end:
        job = data(client.call("request", handle=job["handle"], wait_ms=500))
    if not job["done"]:
        raise ValueError("Missing terminal result")
    return job


class Host:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX)
        self.socket.bind(str(path))
        self.socket.listen(4)
        self.socket.settimeout(8)

    def decide(self, job, allow=True):
        with self.socket.accept()[0] as peer:
            peer.settimeout(5)
            with peer.makefile("rb") as stream:
                raw = stream.readline(16384)
            request = json.loads(raw)
            if request["handle"] != job["handle"] or request["review"] != job["review"]:
                raise ValueError("Unexpected review")
            binding = request["binding"] if allow is True else allow
            peer.sendall(json.dumps({"allow": binding}).encode() + b"\n")


@contextmanager
def connected(binary, roots, env, cwd):
    with tempfile.TemporaryDirectory(dir="/tmp") as work:
        path = Path(work).resolve() / "review"
        host = Host(path)
        try:
            with Client(binary, roots, env=dict(env, NATIVEBUILD_MCP_REVIEW_SOCKET=str(path)), cwd=cwd) as client:
                client.initialize()
                yield client, host
        finally:
            host.socket.close()
