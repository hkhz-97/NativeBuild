"""Two private, non-executable tool slots shared by disposable workers on one Mac."""
from contextlib import contextmanager, ExitStack
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat


MAX_TOOL_BYTES = 192 * 1024 * 1024


@contextmanager
def _directory(path, private=True):
    """Keep the directory open and reject symlinks in every component."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Expected an absolute directory")
    with ExitStack() as stack:
        fd = None
        for part in path.parts:
            fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            stack.callback(os.close, fd)
        info = os.fstat(fd)
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != os.getuid() or mode & 0o022 or (private and mode != 0o700):
            raise ValueError("Unsafe runtime directory")
        yield fd


def cache_directory(home: Path) -> Path:
    """Validate the account's cache path without changing existing permissions."""
    path = home
    for child in ("Library", "Caches", "NativeBuildFleet-v1"):
        with _directory(path, private=False) as parent:
            try:
                os.mkdir(child, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        path /= child
    with _directory(path):
        return path


def _validate(name, digest):
    if name not in ("node", "nativebuild") or not isinstance(digest, str) or not re.fullmatch(
            "[a-f0-9]{64}", digest):
        raise ValueError("Invalid runtime identity")


def _regular(info, mode):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink > 1 or stat.S_IMODE(info.st_mode) != mode):
        raise ValueError("Unsafe runtime file")


def _slot(folder, name, mode):
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return False
    _regular(info, mode)
    return True


def _copy(source, dest, name, digest, publish):
    """Hash the staged bytes. Only verified copies may become executable or visible in cache."""
    mode = 0o700 if publish else 0o600
    if not _slot(source, name, mode):
        return False
    src = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=source)
    with os.fdopen(src, "rb") as reader:
        info = os.fstat(src)
        _regular(info, mode)
        if not 0 < info.st_size <= MAX_TOOL_BYTES:
            return False
        target = "." + secrets.token_hex(16) if publish else name
        dst = os.open(target, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=dest)
        installed = False
        try:
            with os.fdopen(dst, "w+b") as writer:
                remaining = info.st_size
                while remaining:
                    data = reader.read(min(remaining, 1024 * 1024))
                    if not data:
                        return False
                    writer.write(data)
                    remaining -= len(data)
                if reader.read(1):
                    return False
                writer.seek(0)
                actual = hashlib.sha256()
                for block in iter(lambda: writer.read(1024 * 1024), b""):
                    actual.update(block)
                if actual.hexdigest() != digest:
                    return False
                if not publish:
                    os.fchmod(dst, 0o700)
            if publish:
                _slot(dest, name, 0o600)
                os.replace(target, name, src_dir_fd=dest, dst_dir_fd=dest)
            installed = True
            return True
        finally:
            if not installed:
                os.unlink(target, dir_fd=dest)


def restore(cache: Path, root: Path, name: str, digest: str) -> bool:
    """Return False on missing or stale content. Reject unsafe paths outright."""
    _validate(name, digest)
    with _directory(cache) as source, _directory(root) as dest:
        return _copy(source, dest, name, digest, publish=False)


def publish(cache: Path, root: Path, name: str, digest: str) -> None:
    """Atomically replace only the requested slot after checking the tool bytes."""
    _validate(name, digest)
    with _directory(root) as source, _directory(cache) as dest:
        if not _copy(source, dest, name, digest, publish=True):
            raise ValueError("Missing or invalid executable")
