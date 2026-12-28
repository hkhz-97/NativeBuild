"""Opt-in live comparisons. Use only disposable copies of the bundled public fixtures."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time

from review_host import connected, data, wait

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def check_direct(binary, root, env, task, options=(), expected=0):
    plan = json.loads(subprocess.check_output([binary, "inspect", root], env=env))
    digest = plan["tasks"][task]["approval"]
    proc = subprocess.run([binary, "run", root, task, "--approve", digest, *options],
                          capture_output=True, timeout=300, env=env)
    if proc.returncode != expected:
        raise ValueError(f"{task} direct exit {proc.returncode}: {proc.stderr[-320:]!r}")
    return json.loads(proc.stdout.splitlines()[-1])


def compare(binary, client, host, project, env, task, tool="run_task", options=(), expected=0, request_id=None, **flags):
    reference = check_direct(binary, project, env, task, options, expected)
    flags["context" if tool == "build" else "project"] = str(project)
    if tool == "run_task":
        flags["task"] = task
    job = data(client.call(tool, request_key=request_id or task, **flags))
    host.decide(job)
    job = wait(client, job, 300)
    result = job["result"]
    require(job["status"] == reference["status"] and result.get("exit_code") == expected,
            f"{task} CLI and MCP disagree: {reference['status']} {job['status']}")
    if expected == 0:
        require(job["status"] == "passed", f"{task} did not pass")
    tests = reference["details"].get("tests", {})
    if isinstance(tests, dict) and "identity_sha256" in tests:
        for key in ["identity_sha256", "total", "failed", "skipped", "passed"]:
            require(tests[key] == result["tests"][key], f"Different {task} test identity or counts")
    for key, value in reference["checks"].items():
        if key in result["checks"]:
            require(value == result["checks"][key], "Different check result")
    with sqlite3.connect(f"file:{env['MCP_STATE']}/timeline.sqlite3?mode=ro", uri=True) as db:
        row = db.execute("SELECT details FROM runs WHERE run_id=?", (result["run_id"],)).fetchone()
        recorded = json.loads(row[0])
    db.close()
    if "tests" in reference["details"]:
        require(recorded["tests"] == reference["details"]["tests"], "Different recorded test identities")
    require(result["cache_hit"] == ("reused_from_run_id" in reference["details"]), "Cache result differs")
    if task in ("test-files", "preflight-in-place"):
        require(result["checks"]["build"] == "pending", "Production build must stay pending")
    if task == "build-reuse":
        require(result["cache_hit"] == (request_id != "seed"), "Unexpected build reuse")
    if task in ("build", "build-reuse") or (task == "verify" and "artifact" in reference):
        for state, artifact in [(env["NATIVEBUILD_HOME"], reference.get("artifact")),
                                (env["MCP_STATE"], result.get("artifact"))]:
            require(artifact and (Path(state) / artifact).is_dir(), "Missing production output")
    print("PASS", task, job["status"], "tests", result.get("tests", {}).get("total"),
          "cached" if result.get("cache_hit") else "", flush=True)


def ready(port):
    for _ in range(120):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            connection.request("GET", "/")
            response = connection.getresponse()
            return response.status, hashlib.sha256(response.read()).hexdigest()
        except OSError:
            time.sleep(.05)
        finally:
            connection.close()
    raise ValueError("Missing SQLite preview")


def closed(port):
    with socket.socket() as sock:
        require(sock.connect_ex(("127.0.0.1", port)) != 0, "Surviving preview")


def preview(binary, client, host, project, env):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    plan = json.loads(subprocess.check_output([binary, "inspect", project], env=env))
    digest = plan["tasks"]["preview"]["approval"]
    with subprocess.Popen([binary, "run", project, "preview", "--port", str(port),
                           "--approve", digest], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            response = ready(port)
        finally:
            proc.send_signal(signal.SIGTERM)
            proc.communicate(timeout=20)
        require(proc.returncode == 130, "Direct preview remained active")
    closed(port)
    job = data(client.call("run_task", project=str(project), task="preview", port=port, request_key="preview"))
    host.decide(job)
    require(ready(port) == response and response[0] == 200, "Preview differs")
    cancel = data(client.call("request", handle=job["handle"], cancel=True))
    require(wait(client, cancel)["status"] == "cancelled", "Preview still running")
    closed(port)
    print("PASS preview HTTP response, cancellation and closed port", flush=True)


def live(binary, prepared, postgres, scope):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        state = root / "state"
        env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root),
                   NATIVEBUILD_HOME=str(root / "direct"), MCP_STATE=str(state))
        if postgres:
            env.update(PATH=f"{postgres}:" + env["PATH"], NATIVEBUILD_MCP_POSTGRES_BIN=str(postgres))
        project = root / "project"
        if scope in ("sqlite-web", "workflow"):
            shutil.copytree(ROOT / "fixtures" / scope, project,
                            ignore=shutil.ignore_patterns("node_modules", ".nativebuild", "dist"))
        else:
            require(prepared and (prepared / "node_modules").is_dir(), "Prepare quick-app first")
            require((prepared / "package.json").read_bytes() == (ROOT / "fixtures/quick-app/package.json").read_bytes(),
                    "Expected the public quick-app fixture")
            subprocess.run(["cp", "-cR", prepared, project], check=True)
            if scope == "database":
                from measure_database_verify import prepare
                require(postgres, "PostgreSQL 18 required")
                prepare(project, root)
        with connected(binary, [project], dict(env, NATIVEBUILD_HOME=str(state)), root) as (client, host):
            def check(*args, **kwargs):
                compare(binary, client, host, project, env, *args, **kwargs)

            if scope == "sqlite-web":
                preview(binary, client, host, project, env)
                check("journey")
                check("verify", "verify")
                source = project / "app.js"
                good = source.read_text()
                source.write_text("function (")
                check("check", expected=1)
                source.write_text(good)
                # A repair has its own request key.
                check("check", request_id="repaired")
                check("test", "test")
            elif scope == "workflow":
                runner = project / "workflow.mjs"
                runner.write_text(runner.read_text().replace("tests: passed,", "tests: passed.slice(1),"))
                check("verify", "verify", expected=1)
            elif scope == "database":
                check("integration", "test", integration=True)
            else:
                files = ["test/cart.test.mjs", "test/shipping.test.mjs"]
                check("test-files", "test", [item for path in files for item in ("--file", path)], file=files)
                check("preflight-in-place")
                check("build", "build")
                check("build-reuse", "build", reuse=True, request_id="seed")
                check("build-reuse", "build", reuse=True)
                check("verify", "verify")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--prepared", type=Path)
    parser.add_argument("--postgres-bin", type=Path)
    parser.add_argument("--scope", choices=["sqlite-web", "workflow", "database", "app"], required=True)
    args = parser.parse_args()
    live(args.binary.resolve(), args.prepared and args.prepared.resolve(),
         args.postgres_bin and args.postgres_bin.resolve(), args.scope)
