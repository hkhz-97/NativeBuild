"""One private, non-executable archive slot for the reviewed quick app."""
from contextlib import contextmanager, ExitStack
import ctypes
import errno
import hashlib
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile

import runtime_store


SLOT = "quick-app.tar"
CHUNK = 1024 * 1024
_fclonefileat = None
if sys.platform == "darwin":
    _fclonefileat = getattr(ctypes.CDLL(None, use_errno=True), "fclonefileat", None)
    if _fclonefileat is not None:
        _fclonefileat.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)


def cache_directory(home: Path) -> Path:
    """Keep the archive separate from both runtime slots."""
    path = home
    for child in ("Library", "Caches", "NativeBuildFleetDeps-v1"):
        with runtime_store._directory(path, private=False) as parent:
            try:
                os.mkdir(child, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
        path /= child
    with runtime_store._directory(path):
        return path


def _validate(expected, maximum):
    if (not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected)
            or type(maximum) is not int or maximum <= 0):
        raise ValueError("Invalid archive digest or size limit")


def _copy(source, target, expected, maximum, *, publish):
    """Bound the read even if the source grows. Always hash the private copy."""
    size = source.seek(0, os.SEEK_END)
    source.seek(0)
    if not 0 < size <= maximum:
        return False
    original = hashlib.sha256() if publish else None
    remaining = size
    while remaining:
        block = source.read(min(remaining, CHUNK))
        if not block or target.write(block) != len(block):
            return False
        if original is not None:
            original.update(block)
        remaining -= len(block)
    if source.read(1) or (original is not None and original.hexdigest() != expected):
        return False
    return _verified(target, size, expected)


def _verified(target, size, expected):
    target.seek(0)
    actual = hashlib.sha256()
    remaining = size
    while remaining:
        block = target.read(min(remaining, CHUNK))
        if not block:
            return False
        actual.update(block)
        remaining -= len(block)
    return not target.read(1) and actual.hexdigest() == expected


@contextmanager
def _source(cache, maximum):
    with ExitStack() as stack:
        try:
            folder = stack.enter_context(runtime_store._directory(cache))
            if not runtime_store._slot(folder, SLOT, 0o600):
                raise FileNotFoundError
            fd = os.open(SLOT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            yield None
            return
        stack.callback(os.close, fd)
        source = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
        info = os.fstat(fd)
        runtime_store._regular(info, 0o600)
        yield source if 0 < info.st_size <= maximum else None


def _restore(source, target, expected, maximum):
    verified = False
    try:
        verified = source is not None and _copy(source, target, expected, maximum, publish=False)
        return verified
    finally:
        target.seek(0)
        if not verified:
            target.truncate()


def restore(cache: Path, target, expected: str, maximum: int) -> bool:
    """Leave an empty file on a miss, or a verified, rewound copy on a hit."""
    _validate(expected, maximum)
    if target.tell() != 0 or target.seek(0, os.SEEK_END) != 0:
        raise ValueError("Expected an empty archive target")
    with _source(cache, maximum) as source:
        return _restore(source, target, expected, maximum)


def _clone(stack, source, root):
    """Clone from a checked descriptor. Remove the name before exposing the copy."""
    if _fclonefileat is None or source is None:
        return None
    with tempfile.TemporaryDirectory(dir=root) as tmp, runtime_store._directory(Path(tmp)) as folder:
        if _fclonefileat(source.fileno(), folder, os.fsencode(SLOT), 0):
            error = ctypes.get_errno()
            if error in (errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS):
                return None
            raise OSError(error, os.strerror(error))
        fd = os.open(SLOT, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        stack.callback(os.close, fd)
        payload = stack.enter_context(os.fdopen(fd, "r+b", closefd=False))
        runtime_store._regular(os.fstat(fd), 0o600)
        os.unlink(SLOT, dir_fd=folder)
        return payload


@contextmanager
def snapshot(cache: Path, root: Path, expected: str, maximum: int):
    """Yield a verified private archive or an empty writable file on a miss."""
    _validate(expected, maximum)
    with ExitStack() as stack:
        with runtime_store._directory(root), _source(cache, maximum) as source:
            payload = _clone(stack, source, root)
            if payload is None:
                payload = stack.enter_context(tempfile.TemporaryFile(dir=root))
                hit = _restore(source, payload, expected, maximum)
            else:
                size = os.fstat(payload.fileno()).st_size
                hit = 0 < size <= maximum and _verified(payload, size, expected)
                payload.seek(0)
                if not hit:
                    payload.truncate()
        yield payload, hit


def _same_stage(folder, stage, info):
    try:
        return os.path.samestat(info, os.stat(stage, dir_fd=folder, follow_symlinks=False))
    except FileNotFoundError:
        return False


def publish(cache: Path, source, expected: str, maximum: int) -> None:
    """Verify the source and staged bytes before atomically replacing the slot."""
    _validate(expected, maximum)
    with runtime_store._directory(cache) as folder, ExitStack() as stack:
        runtime_store._slot(folder, SLOT, 0o600)
        stage = "." + secrets.token_hex(16)
        fd = os.open(stage, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600, dir_fd=folder)
        stack.callback(os.close, fd)
        installed = False
        try:
            with os.fdopen(fd, "w+b", closefd=False) as target:
                if not _copy(source, target, expected, maximum, publish=True):
                    raise ValueError("Invalid dependency archive")
            info = os.fstat(fd)
            runtime_store._regular(info, 0o600)
            if not _same_stage(folder, stage, info):
                raise ValueError("Dependency archive staging file changed")
            runtime_store._slot(folder, SLOT, 0o600)
            os.replace(stage, SLOT, src_dir_fd=folder, dst_dir_fd=folder)
            installed = True
        finally:
            if not installed and _same_stage(folder, stage, os.fstat(fd)):
                os.unlink(stage, dir_fd=folder)
            source.seek(0)
