"""Transfer only the reviewed, installed quick app between disposable Mac workers."""
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import sys
import tarfile
import tempfile
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import prepare_quick_app as fixture
from prepare_quick_app import require


MAX_COMPRESSED = 180 * 2**20
MAX_EXPANDED = 512 * 2**20
CHUNK = 1024 * 1024
SOURCES_SHA256 = "825cfd9ad1bd9d84c28b114aea6c5deea7b372fa3d980ab5006c9eb25a20ca1d"
MODULES_SHA256 = "82fa40a15ae82505c3d9de61dd98530a121f4209cc12ab832b57ce0dea7fb4c2"
# Bind the complete inventory, including directory entries, modes and link targets.
# Different gzip encoders can carry the same deterministic, metadata-free USTAR bytes.
PAYLOAD_SHA256 = "6143945df891ddf82d7e247e5f185209840b82d85c8148212ef709c2421be2e4"
DEPENDENCIES_SHA256 = "258e22546a2826519d0ebaf81e29c568b0f7353faadbb6245665defa723e8fa5"


def _check_sources(files):
    digest = hashlib.sha256()
    for name, data in sorted(files.items()):
        digest.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    require(digest.hexdigest() == SOURCES_SHA256, "Unreviewed application sources")


def reviewed_sources():
    files = fixture.template()
    _check_sources(files)
    return files


def _link(name, target):
    require(Path(name).parent == Path("node_modules/.bin") and target.startswith("../")
            and all(part not in ("", ".", "..") for part in target.split("/")[1:]),
            "Invalid npm launcher")


def _archive(archive, files, modules):
    for name, data in files.items():
        member = tarfile.TarInfo(name)
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    for path in sorted(modules.rglob("*"), key=lambda p: p.as_posix()):
        name = path.relative_to(modules.parent).as_posix()
        member = tarfile.TarInfo(name)
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            member.type = tarfile.DIRTYPE
        elif stat.S_ISLNK(info.st_mode):
            member.type = tarfile.SYMTYPE
            member.linkname = os.readlink(path)
            _link(name, member.linkname)
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Invalid dependency file")
            member.size = info.st_size
            member.mode = 0o755 if info.st_mode & 0o111 else 0o644
            with path.open("rb") as source:
                archive.addfile(member, source)
            continue
        archive.addfile(member)


class _Encoder:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0
        self.gzip = zlib.compressobj(1, wbits=31)

    def write(self, data):
        self.size += len(data)
        require(self.size <= MAX_EXPANDED, "Oversized application payload")
        self.digest.update(data)
        self.stream.write(self.gzip.compress(data))
        require(self.stream.tell() <= MAX_COMPRESSED, "Oversized application bundle")
        return len(data)


def write(stream):
    """Finish and verify a private staging file before its bytes can be sent."""
    _write(stream, dependencies_only=False)


def write_dependencies(stream):
    """Pack only the reviewed installation's node_modules for reuse across runs."""
    _write(stream, dependencies_only=True)


def _write(stream, *, dependencies_only):
    require(stream.tell() == 0 and stream.seek(0, os.SEEK_END) == 0, "Expected empty staging file")
    files = reviewed_sources()
    source = fixture.slot(files) / "app"
    fixture.validate(source)
    modules = source / "node_modules"
    require(fixture.modules_digest(modules, content=True) == MODULES_SHA256, "Unreviewed dependencies")
    encoder = _Encoder(stream)
    try:
        with tarfile.open(fileobj=encoder, mode="w|", format=tarfile.USTAR_FORMAT, bufsize=CHUNK) as archive:
            _archive(archive, {} if dependencies_only else files, modules)
        stream.write(encoder.gzip.flush())
        require(stream.tell() <= MAX_COMPRESSED, "Oversized application bundle")
        expected = DEPENDENCIES_SHA256 if dependencies_only else PAYLOAD_SHA256
        require(encoder.digest.hexdigest() == expected, "Application payload changed")
    except BaseException:
        stream.seek(0)
        stream.truncate()
        raise


def decode_dependencies(stream, payload):
    """Decode one bounded gzip member and rewind its verified dependency archive."""
    _decode(stream, payload, DEPENDENCIES_SHA256)


def _decode(stream, payload, expected):
    require(payload.tell() == 0 and payload.seek(0, os.SEEK_END) == 0, "Expected empty payload file")
    require(stream.tell() == 0 and 0 < stream.seek(0, os.SEEK_END) <= MAX_COMPRESSED,
            "Invalid compressed application size")
    stream.seek(0)
    decoder = zlib.decompressobj(31)
    digest = hashlib.sha256()
    try:
        while not decoder.eof:
            data = decoder.unconsumed_tail or stream.read(CHUNK)
            require(data, "Truncated application bundle")
            chunk = decoder.decompress(data, CHUNK)
            require(payload.tell() + len(chunk) <= MAX_EXPANDED, "Oversized application payload")
            digest.update(chunk)
            payload.write(chunk)
    except zlib.error as exc:
        raise ValueError("Invalid gzip member") from exc
    require(not decoder.unused_data and not stream.read(1), "Trailing application data")
    require(digest.hexdigest() == expected, "Application payload mismatch")
    payload.seek(0)


def _write_member(payload, member, parent, leaf):
    """Copy the regular file's contiguous USTAR data without a second tar reader."""
    remaining = member.size
    require(0 <= remaining <= MAX_EXPANDED, "Invalid dependency file size")
    payload.seek(member.offset_data)
    fd = os.open(leaf, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        while remaining:
            data = payload.read(min(remaining, CHUNK))
            require(data and os.write(fd, data) == len(data), "Incomplete application file")
            remaining -= len(data)
        if member.mode & 0o111:
            os.fchmod(fd, 0o755)
    finally:
        os.close(fd)


def _unpack(payload, archive, app, dependencies_only):
    # Keep one descriptor per active directory. Adjacent siblings share the
    # checked parent, and every descent refuses links, including npm launchers.
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    parents = []
    handles = [os.open(app, flags)]
    try:
        for member in archive:
            name = member.name
            source = not dependencies_only and name in fixture.SOURCES
            parts = name.split("/")
            require((source or name.startswith("node_modules/"))
                    and all(part not in ("", ".", "..") for part in parts),
                    "Invalid application member")
            leaf = parts.pop()
            while parents != parts[:len(parents)]:
                parents.pop()
                os.close(handles.pop())
            for part in parts[len(parents):]:
                if source:
                    try:
                        os.mkdir(part, 0o700, dir_fd=handles[-1])
                    except FileExistsError:
                        pass
                handles.append(os.open(part, flags, dir_fd=handles[-1]))
                parents.append(part)
            parent = handles[-1]
            if member.type == tarfile.REGTYPE and member.sparse is None:
                _write_member(payload, member, parent, leaf)
            elif not source and member.isdir():
                os.mkdir(leaf, 0o700, dir_fd=parent)
                os.chmod(leaf, 0o755, dir_fd=parent, follow_symlinks=False)
            elif not source and member.issym():
                _link(name, member.linkname)
                os.symlink(member.linkname, leaf, dir_fd=parent)
                os.chmod(leaf, 0o755, dir_fd=parent, follow_symlinks=False)
            else:
                raise ValueError("Unsupported application member")
    finally:
        for fd in reversed(handles):
            os.close(fd)


def _extract(payload, app, *, dependencies_only=False):
    modules = app / "node_modules"
    modules.mkdir(mode=0o700)
    with tarfile.open(fileobj=payload, mode="r:") as archive:
        _unpack(payload, archive, app, dependencies_only)
    files = {name: fixture.regular(app / name) for name in fixture.SOURCES}
    _check_sources(files)
    require(fixture.modules_digest(modules, content=True) == MODULES_SHA256, "Dependency mismatch")
    fixture.check_install(app)
    return files


def _require_new(path):
    require(path.parent.resolve() == path.parent and not os.path.lexists(path),
            "Application destination already exists or is linked")


def _write_sources(root, files):
    root.mkdir(mode=0o700, parents=True)
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as out:
            out.write(data)


def _seal(app, files):
    (app / "cache").mkdir()
    fixture.STORE.mkdir(mode=0o700, parents=True)
    bundle = fixture.slot(files)
    bundle.mkdir(mode=0o700)
    source = bundle / "app"
    app.rename(source)
    seal = dict(content=MODULES_SHA256, local=fixture.modules_digest(source / "node_modules", content=False))
    with (bundle / "seal.json").open("x") as receipt:
        json.dump(seal, receipt)
    fixture.validate(source)
    return source


def restore(stream):
    """Materialize a checked archive only inside a fresh, disposable runner root."""
    _require_new(fixture.FIXTURE)
    _require_new(fixture.STORE)
    with tempfile.TemporaryDirectory(dir=fixture.ROOT) as temp:
        app = Path(temp) / "app"
        app.mkdir(mode=0o700)
        # Parse only after checking the exact uncompressed byte stream.
        with tempfile.TemporaryFile(dir=temp) as payload:
            _decode(stream, payload, PAYLOAD_SHA256)
            files = _extract(payload, app)
        _write_sources(fixture.FIXTURE, files)
        return _seal(app, files)


def restore_dependencies(payload):
    """Combine the runner's reviewed sources with a private raw dependency archive."""
    _require_new(fixture.STORE)
    files = reviewed_sources()
    # This entry point also accepts a previously decoded file. Check it before parsing.
    require(0 < payload.seek(0, os.SEEK_END) <= MAX_EXPANDED, "Invalid dependency payload size")
    payload.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: payload.read(CHUNK), b""):
        digest.update(chunk)
    require(digest.hexdigest() == DEPENDENCIES_SHA256, "Dependency payload mismatch")
    payload.seek(0)
    with tempfile.TemporaryDirectory(dir=fixture.ROOT) as temp:
        app = Path(temp) / "app"
        _write_sources(app, files)
        _extract(payload, app, dependencies_only=True)
        return _seal(app, files)
