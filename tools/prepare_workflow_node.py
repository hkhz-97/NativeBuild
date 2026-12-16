#!/usr/bin/env python3
"""Prepare standalone Node for the macOS arm64 workflow comparison and print its path."""
import argparse
import hashlib
import io
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request


VERSION = "v26.12.1"
DIST = f"node-{VERSION}-darwin-arm64"
URL = f"https://nodejs.org/dist/{VERSION}/{DIST}.tar.gz"
ARCHIVE_SIZE = 58_334_853
NODE_SIZE = 147_346_352
ARCHIVE_SHA256 = "1901d539912c02afa10d1cc126943a8855a7eedebe830119463470db5e6c59e8"
NODE_SHA256 = "06eb3f5762c2b6890e99d03f931bf01d9b20fd341dec1a8c1ef5c1809e66102b"
REQUIREMENT = 'anchor apple generic and certificate leaf[subject.OU] = "HX7739G8FX"'


def read_archive(path):
    with path.open("rb") if path else urllib.request.urlopen(URL, timeout=60) as source:
        data = source.read(ARCHIVE_SIZE + 1)
    if hashlib.sha256(data).hexdigest() != ARCHIVE_SHA256:
        raise ValueError(f"Archive SHA-256 mismatch for {DIST}")
    return data


def verify(node):
    if node.is_symlink() or not node.is_file() or not os.access(node, os.X_OK):
        raise ValueError(f"Expected a regular executable at {node}")
    if node.stat().st_size != NODE_SIZE:
        raise ValueError(f"Unexpected executable size at {node}")
    digest = hashlib.sha256()
    with node.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != NODE_SHA256:
        raise ValueError(f"Executable SHA-256 mismatch at {node}")
    subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R=" + REQUIREMENT, node],
                   env={}, check=True)


def prepare(target, archive):
    root = target / f"workflow-node-{VERSION}"
    node = root / "bin" / "node"
    for folder in (target, root, node.parent):
        if folder.is_symlink():
            raise ValueError(f"Refusing a symbolic link at {folder}")
        folder.mkdir(mode=0o700, exist_ok=True)
    if node.exists() or node.is_symlink():
        verify(node)
        return node

    data = read_archive(archive)
    with tempfile.TemporaryDirectory(dir=node.parent) as temp:
        staged = Path(temp) / "node"
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            member = tar.getmember(f"{DIST}/bin/node")
            if not member.isfile() or member.size != NODE_SIZE:
                raise ValueError("Unexpected Node archive member")
            with tar.extractfile(member) as source, staged.open("xb") as output:
                shutil.copyfileobj(source, output)
        staged.chmod(0o700)
        verify(staged)
        try:
            os.link(staged, node)
        except FileExistsError:
            verify(node)
    return node


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Use the local .tar.gz instead of downloading")
    args = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Darwin", "arm64"):
        parser.error("This runtime requires macOS arm64")
    try:
        print(prepare(Path(__file__).resolve().parents[1] / "target", args.archive))
    except (ValueError, OSError, tarfile.TarError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
