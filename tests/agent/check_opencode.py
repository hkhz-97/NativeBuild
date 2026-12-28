#!/usr/bin/env python3
"""Opt-in NB-61 check of the installed profile in a real OpenCode client.

Pass a trusted `opencode` executable. The check uses a throwaway home folder and
never calls a model. OpenCode starts the NativeBuild server itself.
"""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--opencode", type=Path, required=True)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    args = parser.parse_args()
    client = args.opencode.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="nb-opencode-") as tmp:
        work = Path(tmp).resolve()
        home, project, binary = work / "home", work / "project", work / "bin/nativebuild"
        config = home / ".config/opencode"
        config.mkdir(parents=True)
        binary.parent.mkdir()
        shutil.copy2(args.binary, binary)
        shutil.copytree(ROOT / "example", project)
        env = dict(HOME=str(home), PATH="/usr/bin:/bin", NATIVEBUILD_HOME=str(work / "state"),
                   OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_DISABLE_MODELS_FETCH="1")

        def run(program, *argv):
            result = subprocess.run([program, *map(str, argv)], cwd=project, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=90)
            if result.returncode:
                raise SystemExit(f"{program.name} {argv[0]} failed: {result.stderr[-300:]}")
            return ANSI.sub("", result.stdout + (result.stderr if program == client else ""))

        def apply(action, *extra):
            review = json.loads(run(binary, "agent", action, "opencode", *extra))
            return json.loads(run(binary, "agent", action, "opencode", *extra, "--approve", review["approval"]))

        def skills():
            text = run(client, "debug", "skill")
            return {name for name in re.findall(r'"name": "([^"]+)"', text) if name.startswith("nativebuild")}

        def server():
            return next((line for line in run(client, "mcp", "list").splitlines() if "nativebuild" in line), "")

        original = '{\n  "$schema": "https://opencode.ai/config.json",\n  "share": "disabled"\n}\n'
        (config / "opencode.json").write_text(original)
        print("OpenCode", run(client, "--version").strip())
        assert not skills() and not server(), "The clean profile already has NativeBuild"
        for _ in range(2):
            apply("install", "--root", project)
        expected = {path.name for path in (ROOT / "skills").iterdir() if (path / "SKILL.md").is_file()}
        assert skills() == expected, f"Different skills: {skills() ^ expected}"
        assert "connected" in server(), f"The client did not connect: {server()}"
        entries = json.loads(run(client, "debug", "config"))["mcp"]
        assert len(entries) == 1, "Expected one MCP entry"
        print("PASS", len(expected), "skills and one connected server after two installs")
        apply("uninstall")
        assert not skills() and not server(), "The client still finds NativeBuild"
        assert (config / "opencode.json").read_text() == original, "The earlier configuration changed"
        run(binary, "--help")
        print("PASS uninstall restored the profile")


if __name__ == "__main__":
    main()
