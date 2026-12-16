"""Opt-in Phase B acceptance run. Cold npm installs require public registry access."""
import hashlib
import json
import os
import re
import select
import shutil
import statistics
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import urlopen

from measure_sqlite import CLI, PROFILE


def report(label, times):
    tail = f" p95={sorted(times)[18]:.1f}" if len(times) == 20 else ""
    print(f"{label} n={len(times)} median={statistics.median(times):.1f}{tail} "
          f"range={min(times):.1f}–{max(times):.1f} ms", flush=True)


def approved(project, task, action="run"):
    # Only use this helper with the disposable copy of the bundled fixture.
    inspection = json.loads(subprocess.check_output([CLI, "inspect", project]))
    return [CLI, action, project, task, "--approve", inspection["tasks"][task]["approval"]]


@contextmanager
def running(command, env):
    proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, bufsize=0)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=8)
        proc.stdout.close()
        proc.stderr.close()


def line(pipe):
    if not select.select([pipe], [], [], 10)[0]:
        raise TimeoutError("Timed out waiting for the CLI")
    data = pipe.readline()
    if not data:
        raise RuntimeError("CLI exited before emitting the expected event")
    return data.decode().strip()


def check_preview(origin):
    def get(path):
        with urlopen(origin + path, timeout=3) as response:
            assert response.geturl() == origin + path
            return response.read()

    html = get("")
    script = re.search(rb'<script src="/(assets/shelf\.([a-f0-9]{12})\.js)"', html)
    assert script and b"Low Water" in html
    bundle = get(script[1].decode())
    assert hashlib.sha256(bundle).hexdigest()[:12] == script[2].decode()
    assert b"<svg" in get("cover.svg")
    return bundle


def measure_saves(project, env):
    times = []
    app = project / "app.js"
    original = app.read_text()
    pending = project.parent / "edit.js"
    command = approved(project, "typecheck", "watch") + ["--incremental"]
    with running(command, env) as watcher:
        def result(expected):
            start = json.loads(line(watcher.stdout))
            end = json.loads(line(watcher.stdout))
            assert start["status"] == "running" and end["status"] == expected, end
            assert end["run_id"] == start["run_id"]
            return end["source_hash"]

        hashes = {result("passed")}
        for i in range(22):
            broken = i % 2 == 0
            value = f'"error{i}"' if broken else str(i)
            pending.write_text(original + f"\n/** @type {{number}} */ const score = {value};\n")
            started = time.monotonic()
            pending.replace(app)
            digest = result("failed" if broken else "passed")
            elapsed = (time.monotonic() - started) * 1000
            assert digest not in hashes
            hashes.add(digest)
            if i >= 2:
                times.append(elapsed)
        watcher.terminate()
        assert watcher.wait(timeout=8) == 130
        errors = watcher.stderr.read()
        assert errors.count(b"TS2322") == 11, errors
    report("save to typecheck", times)
    assert statistics.median(times) <= 5000
    check = subprocess.run(approved(project, "verify"), env=env, capture_output=True, timeout=15)
    assert check.returncode == 0, check.stderr
    event = json.loads(check.stdout.splitlines()[-1])
    assert event["source_hash"] == digest and event["checks"]["full"] == "passed"


def build(project, home, hit):
    env = dict(os.environ, NATIVEBUILD_HOME=str(home))
    command = approved(project, "build")
    started = time.monotonic()
    with running(command, env) as proc:
        stdout, stderr = proc.communicate(timeout=120)
        elapsed = (time.monotonic() - started) * 1000
        assert proc.returncode == 0, stderr
    expected = b"cache hit" if hit else b"installed"
    assert b"npm dependencies: " + expected in stderr, stderr
    event = json.loads(stdout.splitlines()[-1])
    assert event["checks"]["build"] == "passed"
    dest = home / event["artifact"]
    files = {f.relative_to(dest).as_posix(): f.read_bytes()
             for f in dest.rglob("*") if f.is_file()}
    assert len(files) == 3 and files["cover.svg"] == (project / "cover.svg").read_bytes()
    script = re.search(rb'<script src="/(assets/shelf\.([a-f0-9]{12})\.js)"', files["index.html"])
    assert script and hashlib.sha256(files[script[1].decode()]).hexdigest()[:12] == script[2].decode()
    assert not (project / "dist").exists() and not (project / "node_modules").exists()
    return elapsed, files


def measure_builds(project, origin, baseline):
    cold, warm = [], []
    reference = None
    for i in range(5):
        home = project.parent / f"batch-{i}"
        for j in range(5):
            elapsed, files = build(project, home, hit=j > 0)
            (warm if j else cold).append(elapsed)
            if reference is None:
                reference = files
            assert files == reference
            assert check_preview(origin) == baseline
    report("cold production build", cold)
    report("warm production build", warm)
    script = project / "shelf.js"
    script.write_text(script.read_text().replace("Close passage", "Close the book"))
    _, edited = build(project, home, hit=True)
    assert edited["index.html"] != reference["index.html"]
    lock = project / "package-lock.json"
    lock.write_text(lock.read_text() + "\n")
    assert build(project, home, hit=False)[1] == edited
    assert build(project, home, hit=True)[1] == edited
    assert check_preview(origin) == baseline


def main():
    if not __debug__:
        raise RuntimeError("Run without -O so acceptance checks are enabled")
    with tempfile.TemporaryDirectory() as tmp:
        project = shutil.copytree(PROFILE, Path(tmp) / "web",
                                  ignore=shutil.ignore_patterns("node_modules", "dist"))
        env = dict(os.environ, NATIVEBUILD_HOME=str(Path(tmp) / "local"))
        with running(approved(project, "preview"), env) as preview:
            run = json.loads(line(preview.stdout))
            ready = line(preview.stderr)
            match = re.fullmatch(r"Preview ready at (http://127\.0\.0\.1:\d+/)", ready)
            assert match, ready
            origin = match[1]
            baseline = check_preview(origin)
            measure_saves(project, env)
            measure_builds(project, origin, baseline)
            subprocess.check_output([CLI, "stop", str(run["run_id"])], env=env, timeout=5)
            assert preview.wait(timeout=8) == 130
    print("OK: watched errors and fixes, full verification, stable preview, "
          "identical outputs, source reuse and lockfile invalidation")


if __name__ == "__main__":
    main()
