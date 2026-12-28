"""Optional local host. Keep stdio for MCP and prompt only on the controlling terminal."""
import argparse
import json
from pathlib import Path
import os
import select
import socket
import subprocess
import tempfile
import time


def decide(peer, tty, display, child):
    peer.settimeout(4)
    with peer.makefile("rb") as stream:
        request = json.loads(stream.readline(16384))
    # ASCII JSON quotes controls and escapes Unicode direction overrides.
    message = json.dumps(request["review"], ensure_ascii=True, indent=2)
    purpose = ("change shared work" if "control" in request["review"]
               else "change a local container, service or volume" if "container" in request["review"]
               else "change a local stack" if "stack" in request["review"]
               else "build a local image" if "image" in request["review"] else "run unsandboxed code")
    display.write(f"\nNativeBuild requests permission to {purpose}.\n{message}\n")
    phrase = "allow " + request["binding"][:8]
    display.write(f"Type {phrase} to authorize this request only. Anything else refuses.\n")
    display.flush()
    until = time.monotonic() + 90
    while child.poll() is None and time.monotonic() < until:
        if select.select([tty, peer], [], [], .25)[0]:
            if peer in select.select([peer], [], [], 0)[0]:
                return
            allowed = tty.readline().strip() == phrase
            decision = {"allow": request["binding"]} if allowed else {"refuse": True}
            peer.sendall(json.dumps(decision).encode() + b"\n")
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--root", required=True, type=Path, action="append")
    args = parser.parse_args()
    if not args.binary.is_absolute() or os.isatty(0):
        parser.error("Use a trusted absolute binary and a separate stdio client.")
    command = [args.binary, "mcp", *[arg for path in args.root for arg in ("--root", path)]]
    with tempfile.TemporaryDirectory(dir="/tmp") as work, socket.socket(socket.AF_UNIX) as listener:
        path = Path(work).resolve() / "review"
        listener.bind(str(path))
        listener.listen(4)
        listener.settimeout(.2)
        with open("/dev/tty", encoding="utf-8") as tty, open("/dev/tty", "w", encoding="utf-8") as display:
            with subprocess.Popen(command, env=dict(os.environ, NATIVEBUILD_MCP_REVIEW_SOCKET=str(path))) as child:
                while child.poll() is None:
                    try:
                        with listener.accept()[0] as peer:
                            decide(peer, tty, display, child)
                    except (OSError, ValueError, KeyError, TypeError):
                        continue
                return child.returncode


if __name__ == "__main__":
    raise SystemExit(main())
