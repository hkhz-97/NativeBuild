"""Build one inspected pilot package. Nothing is uploaded, notarized or installed."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FILES = {"bin/nativebuild", "install.sh", "INSTALL.md", "SHA256SUMS", "package.json"}
APP = "NativeBuild Preview.app"
APP_FILES = {f"{APP}/Contents/{name}" for name in
             ("Info.plist", "MacOS/NativeBuild", "Helpers/nativebuild", "_CodeSignature/CodeResources")}
# Personal paths, private keys and common token formats. Synthetic examples contain none of these.
PRIVATE = re.compile(rb"/Users/[A-Za-z0-9._-]+|/home/[a-z][a-z0-9_-]+/|/private/var/folders/|-----BEGIN [A-Z ]*PRIVATE KEY-----"
                     rb"|\bgh[pousr]_[A-Za-z0-9]{36}\b|\bgithub_pat_[A-Za-z0-9_]{60,}|\bAKIA[0-9A-Z]{16}\b|\bsk-ant-[A-Za-z0-9_-]{20,}")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inspect(folder):
    """Refuse unexpected files, links and private content. Return the relative names."""
    names = set()
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"Unexpected link or special file: {name}")
        if path.is_file():
            names.add(name)
            if found := PRIVATE.search(path.read_bytes()):
                raise ValueError(f"Private content in {name} at byte {found.start()}")
    app = {name for name in names if name.startswith(APP + "/")}
    if names - app != FILES or (app and app != APP_FILES):
        raise ValueError(f"Unexpected package contents: {sorted(names ^ (FILES | (APP_FILES if app else set())))}")
    listed = dict(line.split("  ", 1)[::-1] for line in (folder / "SHA256SUMS").read_text().splitlines())
    if listed != {name: sha(folder / name) for name in names - {"SHA256SUMS"}}:
        raise ValueError("SHA256SUMS does not match the package")
    return names


def assemble(binary, output, identity, app=None):
    version = subprocess.check_output([binary, "--version"], text=True, env={"PATH": "/usr/bin:/bin"}).split()[1]
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        folder = Path(temp) / f"nativebuild-{version}-arm64"
        (folder / "bin").mkdir(parents=True)
        shutil.copy(binary, folder / "bin/nativebuild")
        shutil.copy(ROOT / "packaging/install.sh", folder)
        shutil.copy(ROOT / "docs/installation.md", folder / "INSTALL.md")
        signed = [folder / "bin/nativebuild"]
        if app:
            shutil.copytree(app, folder / APP, symlinks=True)
            signed += [folder / APP / "Contents/Helpers/nativebuild", folder / APP]
        for path in signed:
            options = [] if identity == "-" else ["--options", "runtime", "--timestamp"]
            subprocess.run(["codesign", "--force", "--sign", identity, *options, path], check=True, capture_output=True)
            subprocess.run(["codesign", "--verify", "--strict", path], check=True, capture_output=True)
        meta = dict(schema_version=1, version=version, architecture="arm64", signature="ad-hoc" if identity == "-" else "identity",
                    binary_sha256=sha(folder / "bin/nativebuild"))
        (folder / "package.json").write_text(json.dumps(meta, indent=2) + "\n")
        names = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())
        (folder / "SHA256SUMS").write_text("".join(f"{sha(folder / name)}  {name}\n" for name in names))
        inspect(folder)
        partial = Path(temp) / "package.tar.gz"

        def anonymous(info):
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            return info

        with tarfile.open(partial, "w:gz") as archive:
            archive.add(folder, folder.name, filter=anonymous)
        os.link(partial, output)
    return dict(package=str(output), sha256=sha(output), **meta)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path, help="New .tar.gz path")
    parser.add_argument("--identity", default="-", help="Developer ID Application identity. The default signs for local testing only")
    parser.add_argument("--app", action="store_true", help="Include the desktop preview")
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("Choose a new output path")
    target = ROOT / "target/package"
    cargo = Path(os.environ.get("CARGO_HOME", Path.home() / ".cargo")).resolve()
    # Dependencies otherwise embed the builder's home directory in panic messages.
    flags = [f"--remap-path-prefix={cargo}=/cargo", f"--remap-path-prefix={ROOT}=/nativebuild"]
    env = dict(os.environ, CARGO_ENCODED_RUSTFLAGS="\x1f".join(flags), CARGO_TARGET_DIR=str(target))
    subprocess.run(["cargo", "build", "--release", "--locked"], cwd=ROOT, env=env, check=True)
    binary, app = target / "release/nativebuild", None
    if args.app:
        app = target / APP
        subprocess.run([ROOT / "desktop/bundle.sh", binary, app], check=True, stdout=subprocess.DEVNULL)
    result = assemble(binary, output, args.identity, app)
    # The one-line installer checks this file.
    Path(f"{output}.sha256").write_text(f"{result['sha256']}  {output.name}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    sys.exit(main())
