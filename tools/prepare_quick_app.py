#!/usr/bin/env python3
"""Prepare a private Next.js template. Copy the printed directory before running commands."""
import argparse
import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "fixtures/quick-app"
STORE = ROOT / "target/quick-app"
NODE_VERSION = "26.12.1"
NODE_CACHE = Path(".next/cache/nativebuild-node")
EXPECTED_TESTS_SHA256 = "093e707b88a5e1515287850b86c88b75fc52de34a607afe963d53a2c3ff255d6"
# Review registry URLs, integrity pins and scripts together before updating these.
PINS = {
    "package.json": "b5aee3e2e8338cb6f4a79348629f05db6b603f4152346aa06cd390f21cba1d9f",
    "package-lock.json": "cfe91baf0f433cf28592aac4fb4d58c41eb8c25bb34e97d262c4cda33097b88f",
}
SOURCES = (
    "package.json", "package-lock.json", ".node-version", "tsconfig.json", "next.config.mjs",
    "eslint.config.mjs", "app/layout.tsx", "app/page.tsx", "app/nb-measure-quick/route.ts",
    "app/nb-measure-quick/version.ts", "src/cart.mjs", "test/cart.test.mjs",
    "test/shipping.test.mjs", "public/example.txt",
)
TOOLS = {"next": "next/dist/bin/next", "vitest": "vitest/vitest.mjs",
         "eslint": "eslint/bin/eslint.js", "tsc": "typescript/bin/tsc"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def regular(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path,
            f"Expected an independent regular file at {path}")
    return path.read_bytes()


def template():
    files = {name: regular(FIXTURE / name) for name in SOURCES}
    for name, pin in PINS.items():
        require(hashlib.sha256(files[name]).hexdigest() == pin, f"Unexpected quick app {name}")
    require(files[".node-version"].decode().strip() == NODE_VERSION, "Unexpected Node version pin")
    return files


def slot(files):
    identity = [platform.system(), platform.machine(), NODE_VERSION,
                [(name, hashlib.sha256(data).hexdigest()) for name, data in files.items()]]
    return STORE / hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]


def executable(name):
    value = shutil.which(name)
    require(value and Path(value).is_absolute(), f"Expected {name} on an absolute PATH")
    path = Path(value).resolve(strict=True)
    require(path.is_file() and not path.is_relative_to(FIXTURE) and not path.is_relative_to(STORE),
            f"Expected a trusted external {name}")
    return path


def node_path():
    node = executable("node")
    version = subprocess.check_output([node, "--version"], env={}, cwd="/", text=True, timeout=10).strip()
    require(version == "v" + NODE_VERSION, f"Use Node {NODE_VERSION} for the quick app")
    return node


def seed_cache(cache, dest, files):
    # npm ci reads locked tarballs by integrity. Give it private copies so even
    # corrupt-cache cleanup and debug logs cannot change the caller's npm cache.
    cache = cache.resolve()
    for package in json.loads(files["package-lock.json"])["packages"].values():
        if "integrity" not in package:
            continue  # the root project
        key = base64.b64decode(package["integrity"].removeprefix("sha512-"), validate=True).hex()
        relative = Path("_cacache/content-v2/sha512") / key[:2] / key[2:4] / key[4:]
        src, dst = cache / relative, dest / relative
        if not src.is_file():
            continue  # optional packages for other platforms may be absent
        require(src.resolve() == src, "Unexpected link in the npm cache")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def install(app, temp, files, offline, cache):
    npm = executable("npm")
    require(npm.name == "npm-cli.js" and json.loads((npm.parents[1] / "package.json").read_bytes())["name"] == "npm",
            "Use the npm CLI shipped with Node")
    node = node_path()
    private = temp / "npm"
    seed_cache(cache, private, files)
    env = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=str(temp), TMPDIR=str(temp), CI="1",
               npm_config_userconfig=str(temp / "user.npmrc"), npm_config_globalconfig=str(temp / "global.npmrc"))
    subprocess.run([node, npm, "ci", "--prefix", app, "--offline" if offline else "--prefer-offline",
                    "--ignore-scripts", "--include=dev", "--include=optional", "--no-audit",
                    "--no-fund", "--no-update-notifier", "--registry=https://registry.npmjs.org/",
                    "--cache", private], cwd=app, env=env, stdin=subprocess.DEVNULL,
                   stdout=sys.stderr, check=True, timeout=600)


def node_cache_files(cache: Path):
    # The pinned Node writes regular files in flat, version-specific directories.
    require(stat.S_ISDIR(cache.lstat().st_mode), "Expected a real Node compile cache")
    count = 0
    for version in cache.iterdir():
        require(stat.S_ISDIR(version.lstat().st_mode), "Unexpected Node compile cache directory")
        with os.scandir(version) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0,
                        "Unexpected Node compile cache file")
                count += 1
    require(count > 0, "Empty Node compile cache")
    return count


def validate_sources(root: Path, *, node_compile_cache=False):
    root = Path(root).absolute()
    files = {root / name: data for name, data in template().items()}
    folders = {p.parent for p in files} | {root / "cache"}
    modules = root / "node_modules"
    entries = set(files) | {modules}
    if node_compile_cache:
        folders.update((root / ".next", root / ".next/cache"))
        entries.add(root / NODE_CACHE)
    entries.update(folders - {root})
    for folder in folders:
        require(folder.resolve(strict=True) == folder and set(folder.iterdir()) == {p for p in entries if p.parent == folder},
                f"Unexpected layout in {folder}")
    require(modules.is_dir() and not modules.is_symlink(), "Expected a real node_modules directory")
    for path, data in files.items():
        require(regular(path) == data, f"Changed quick app source: {path.name}")
    return node_cache_files(root / NODE_CACHE) if node_compile_cache else 0


def check_install(app):
    modules = app / "node_modules"
    manifest = json.loads(regular(app / "package.json"))
    for name, pin in {**manifest["dependencies"], **manifest["devDependencies"]}.items():
        package = json.loads(regular(modules / name / "package.json"))
        require((package["name"], package["version"]) == (name, pin), f"Incorrect {name} installation")
    require(not os.path.lexists(modules / ".bin/node"), "Unexpected local Node override")
    for name, entry in TOOLS.items():
        launcher = modules / ".bin" / name
        require(launcher.resolve(strict=True) == modules / entry and os.access(launcher, os.X_OK),
                f"Unexpected {name} launcher")
    # npm may omit unavailable platform packages even when ci exits zero.
    for package in ("@next/swc-*", "@rolldown/binding-*", "lightningcss-*"):
        require(any(p.is_file() and p.stat().st_size for p in modules.glob(package + "/*.node")),
                f"Missing native {package} package. Provide a complete cache or run once with --online.")


def modules_digest(root, *, content):
    """Check all bytes for a copy. The original also has a cheaper local inode/change-time seal."""
    result = hashlib.sha256()
    if content:
        buffer = memoryview(bytearray(1024 * 1024))
    # Preserve the seal's sorted siblings and LIFO subdirectories. Carry the
    # encoded prefix so only npm links need Path construction and resolution.
    pending = [(os.fspath(root), b"")]
    while pending:
        folder, prefix = pending.pop()
        with os.scandir(folder) as entries:
            for entry in sorted(entries, key=lambda e: e.name):
                info = entry.stat(follow_symlinks=False)
                relative = prefix + os.fsencode(entry.name)
                if stat.S_ISDIR(info.st_mode):
                    pending.append((entry.path, relative + b"/"))
                elif stat.S_ISLNK(info.st_mode):
                    target = os.readlink(entry.path)
                    require(os.path.basename(folder) == ".bin" and not os.path.isabs(target)
                            and Path(entry.path).resolve(strict=True).is_relative_to(root), "Unexpected npm link")
                else:
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "Unexpected npm file")
                result.update(relative + b"\0")
                if content:
                    result.update(str((stat.S_IFMT(info.st_mode), info.st_mode & 0o111)).encode())
                    if stat.S_ISREG(info.st_mode):
                        digest = hashlib.sha256()
                        with open(entry.path, "rb", buffering=0) as stream:
                            while size := stream.readinto(buffer):
                                digest.update(buffer[:size])
                        result.update(digest.digest())
                    elif stat.S_ISLNK(info.st_mode):
                        result.update(os.fsencode(target) + b"\0")
                else:
                    result.update(str((info.st_dev, info.st_ino, info.st_mode, info.st_size,
                                       info.st_mtime_ns, info.st_ctime_ns)).encode())
    return result.hexdigest()


def validate(source: Path):
    source = Path(source).absolute()
    bundle = slot(template())
    seal = json.loads(regular(bundle / "seal.json"))
    validate_sources(source)
    check_install(source)
    copied = source != bundle / "app"
    require(modules_digest(source / "node_modules", content=copied) == seal["content" if copied else "local"],
            f"Quick app installation changed. Move the altered copy aside before retrying: {source}")


def prepare(*, offline=True, cache=None) -> Path:
    files = template()
    final = slot(files)
    for folder, mask in ((STORE.parent, 0o022), (STORE, 0o077)):
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & mask,
                f"Unsafe quick app cache parent: {folder}")
    fd = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if os.path.lexists(final):
            validate(final / "app")
            return final / "app"
        with tempfile.TemporaryDirectory(dir=STORE) as work:
            temp = Path(work)
            bundle = temp / "bundle"
            app = bundle / "app"
            app.mkdir(parents=True)
            # Next can create this otherwise empty input directory during a build.
            (app / "cache").mkdir()
            for name, data in files.items():
                target = app / name
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(data)
            install(app, temp, files, offline, Path(cache) if cache else Path.home() / ".npm")
            validate_sources(app)
            check_install(app)
            modules = app / "node_modules"
            seal = dict(content=modules_digest(modules, content=True), local=modules_digest(modules, content=False))
            with (bundle / "seal.json").open("x") as receipt:
                json.dump(seal, receipt)
            require(not os.path.lexists(final), "Refusing to overwrite an existing quick app")
            bundle.rename(final)
        return final / "app"
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    network = parser.add_mutually_exclusive_group()
    network.add_argument("--offline", action="store_true", help="Use only locally cached tarballs (default)")
    network.add_argument("--online", action="store_true", help="Allow npm to fetch missing locked packages")
    parser.add_argument("--cache", type=Path, help="Read locked tarballs from this npm cache (default ~/.npm)")
    args = parser.parse_args()
    try:
        print(prepare(offline=not args.online, cache=args.cache))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
