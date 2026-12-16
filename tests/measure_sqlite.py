"""Compare the release CLI with the same SQLite profile in fresh local copies."""
import json
import re
import shutil
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"
PROFILE = ROOT / "fixtures/sqlite-web"
RUNNER = (ROOT / "src/node/sqlite.mjs").read_text()


def execute(mode, digest, direct, state):
    started = time.monotonic()
    if direct:
        with tempfile.TemporaryDirectory() as tmp:
            work = shutil.copytree(PROFILE, Path(tmp) / "copy")
            command = ["node", "--input-type=module", "--eval", RUNNER, mode, "0"]
            result = subprocess.run(command, cwd=work, capture_output=True, check=True)
    else:
        command = [CLI, "run", PROFILE, mode, "--approve", digest]
        result = subprocess.run(command, capture_output=True, check=True, env=state)
    elapsed = (time.monotonic() - started) * 1000
    lines = result.stderr.decode().splitlines()
    report = json.loads(lines[-1])
    if report != {"result": {"books": 1, "published": 1},
                  "routes": 6 if mode == "verify" else 0, "posts": 3}:
        raise ValueError(f"Unexpected result: {report}")
    return elapsed, [re.sub(r" \([0-9.]+ ms\)$", "", line) for line in lines]


def compare(mode, digest, state):
    samples = {"direct": [], "cli": []}
    reference = None
    for i in range(22):
        for name in list(samples)[::1 if i % 2 else -1]:
            elapsed, responses = execute(mode, digest, name == "direct", state)
            if reference is None:
                reference = responses
            if responses != reference:
                raise ValueError("HTTP responses differ")
            if i >= 2:
                samples[name].append(elapsed)
    for name, times in samples.items():
        print(f"{mode} {name} n={len(times)} median={statistics.median(times):.2f} ms "
              f"range={min(times):.2f}–{max(times):.2f} ms")


if __name__ == "__main__":
    import os
    with tempfile.TemporaryDirectory() as home:
        env = dict(os.environ, NATIVEBUILD_HOME=home)
        tasks = json.loads(subprocess.check_output([CLI, "inspect", PROFILE]))["tasks"]
        for task in ("journey", "verify"):
            compare(task, tasks[task]["approval"], env)
