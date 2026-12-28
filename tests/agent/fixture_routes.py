"""Discover route IDs without installing packages or executing fixture code."""
import json
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
import time


def app_metadata(project, database):
    # Match the package layout used by tests/app.rs. All entry points are inert.
    manifest = json.loads((project / "package.json").read_text())
    lock = json.loads((project / "package-lock.json").read_text())
    manifest["scripts"]["knip"] = "knip"
    manifest["devDependencies"]["knip"] = "5.0.0"
    lock["packages"]["node_modules/knip"] = {"name": "knip", "version": "5.0.0"}
    (project / "knip.json").write_text("{}")
    if database:
        manifest["scripts"]["db:migrate"] = "node scripts/migrate.mjs"
        (project / "scripts").mkdir()
        (project / "scripts/migrate.mjs").touch()
        (project / "migrations").mkdir()
    lock["packages"][""] = manifest
    (project / "package.json").write_text(json.dumps(manifest))
    (project / "package-lock.json").write_text(json.dumps(lock))
    modules = project / "node_modules"
    for package, entry in {
        "next": "dist/bin/next", "vitest": "vitest.mjs", "typescript": "bin/tsc",
        "eslint": "bin/eslint.js", "knip": "bin/knip.js",
        "@next/swc-darwin-arm64": "next-swc.darwin-arm64.node",
    }.items():
        version = lock["packages"]["node_modules/" + package]["version"]
        file = modules / package / entry
        file.parent.mkdir(parents=True)
        file.write_text("fixture")
        (modules / package / "package.json").write_text(json.dumps(dict(name=package, version=version)))


def compiler_metadata(tools, version, probe):
    # The CLI normally searches relative to its own executable. Pin an outside
    # tools folder so neither CI nor a developer's existing install can leak in.
    system = platform.system().lower()
    arch = {"aarch64": "arm64", "x86_64": "x64"}.get(platform.machine(), platform.machine())
    name = f"@typescript/typescript-{system}-{arch}"
    pkg = tools / "node_modules" / name
    (pkg / "lib").mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps(dict(name=name, version=version)))
    shutil.copy(probe, pkg / "lib/tsc")


def discover(binary, fixtures, read_json, deadline):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        for folder in ("home", "tmp", "bin"):
            (root / folder).mkdir()
        # Discovery can locate these names but must never launch a tool.
        for tool in ("node", "npm", "tsc", "postgres", "docker", "container"):
            script = root / "bin" / tool
            script.write_text('#!/bin/sh\n: > "$HOME/probe"\nexit 1\n')
            script.chmod(0o700)
        env = dict(PATH=str(root / "bin"), HOME=str(root / "home"), TMPDIR=str(root / "tmp"),
                   NATIVEBUILD_HOME=str(root / "state"), NATIVEBUILD_TYPESCRIPT_ROOT=str(root / "tools"))

        def call(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("coverage exceeded its time budget")
            result = subprocess.run([binary, *args], env=env, cwd=root, stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=remaining)
            if result.returncode or result.stderr or (root / "home/probe").exists():
                raise ValueError(f"unexpected CLI failure or tool invocation in {' '.join(args)}")
            return read_json(result.stdout)

        catalog = call("capabilities", "--json")
        profiles = {}
        for profile in ("sqlite-web", "postgres-suite", "workflow", "quick-app", "app", "database"):
            prepared = profile in ("app", "database")
            src = fixtures / ("quick-app" if prepared else profile)
            project = root / profile
            shutil.copytree(src, project, symlinks=True, ignore=shutil.ignore_patterns(
                ".git", "node_modules", ".nativebuild", ".next", "dist", ".env*"))
            if any(path.is_symlink() for path in project.rglob("*")):
                raise ValueError(f"{profile} requires regular fixture files")
            if prepared:
                app_metadata(project, profile == "database")
            if profile == "app":
                missing = call("inspect", profile)
                if "typecheck-fast" in missing["tasks"] or not missing.get("typecheck_fast_unavailable"):
                    raise ValueError("fast compiler must be unavailable before its metadata exists")
                tools = fixtures.parent / "tools/typescript/package.json"
                version = read_json(tools.read_bytes())["dependencies"]["typescript"]
                compiler_metadata(root / "tools", version, root / "bin/tsc")
            plan = call("inspect", profile)
            profiles[profile] = sorted(plan["tasks"])
            if profile == "quick-app" and (profiles[profile] or "local npm installation" not in
                                            plan.get("next_unavailable", "")):
                raise ValueError("unprepared quick-app must report its missing installation")
        return catalog, profiles
