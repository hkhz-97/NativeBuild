"""Run containers, volumes, a stack and its recovery on Apple Container through a real MCP client.

Run this only with permission to use the runtime and its builder. It starts up to
three small Linux VMs and can download base images and npm packages. Start and
stop the Apple service yourself. Everything it creates belongs to temporary
projects. It removes them and compares the runtime with its first inventory.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))
from check_service import PROBE, SERVICE
from review_host import connected, data, wait

ARM = "linux/arm64"
WRITE = """const {DatabaseSync}=require('node:sqlite');const db=new DatabaseSync('/data/books.sqlite');
db.exec("create table books(id integer primary key,title text);insert into books(title) values('one'),('two');pragma user_version=3");
db.close();try{require('node:fs').writeFileSync('/source/marker','guest');process.exit(4)}catch(e){console.log(e.code)}"""
READ = """const {DatabaseSync}=require('node:sqlite');const db=new DatabaseSync('/data/books.sqlite',{readOnly:true});
console.log(db.prepare('select count(*) n from books').get().n+':'+db.prepare('pragma user_version').get().user_version)"""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def runtime(*args):
    return subprocess.check_output(["container", *args], text=True)


def inventory():
    guests = {(row["id"], row["status"]["state"]) for row in json.loads(runtime("list", "--all", "--format", "json"))}
    return guests, runtime("image", "list", "--quiet"), runtime("network", "list", "--quiet")


class Live:
    def __init__(self, client, host):
        self.client, self.host, self.key = client, host, 0

    def read(self, tool, action, **args):
        return data(self.client.call(tool, action=action, **args))

    def submit(self, tool, action, **args):
        self.key += 1
        return data(self.client.call(tool, action=action, request_key=f"live-{self.key}", **args))

    def change(self, tool, action, status="passed", **args):
        job = self.submit(tool, action, **args)
        require("handle" in job, f"{action} was not submitted: {json.dumps(job)[:900]}")
        self.host.decide(job)
        job = wait(self.client, job, 600)
        require(job["status"] == status, f"{action}: {json.dumps(job)[:1500]}")
        return job["result"]

    def stale(self, tool, action, change, **args):
        job = self.submit(tool, action, **args)
        change()
        self.host.decide(job)
        require(wait(self.client, job)["status"] == "stale", f"{action} ran after its inputs changed")

    def service(self, project, name="web"):
        rows = {row["name"]: row for row in self.read("container", "ps", project=str(project))["services"]}
        return rows.get(name)

    def output(self, project, *command, name="web"):
        return self.change("container", "exec", project=str(project), name=name,
                           command=list(command))["untrusted_output"]["text"].strip()


def build(live, out, source):
    layout = out / source.name
    result = live.change("image", "build", context=str(source), output=str(layout), platform=ARM, mode="auto",
                         worker="apple", target="runtime")
    return layout, f"{layout}@{result['manifest_digest']}"


def lifecycle(connect, live, image, oneshot, project):
    result = live.change("container", "run", image=oneshot, runtime="apple")
    require(result["exit_code"] == 0, "The one-shot guest failed")
    print("PASS one-shot guest", flush=True)

    target = dict(project=str(project), name="web")
    first = live.change("container", "start", image=image, health_port=8080, **target)["service"]
    require(first["state"] == "healthy", "The service is not healthy")
    logs = live.read("container", "logs", tail=20, **target)["untrusted_output"]["text"]
    require("fixture ready" in logs and "synthetic-redaction-marker" not in logs, "Unsafe or missing logs")
    require(live.output(project, "node", "--version").startswith("v26."), "Unexpected version")
    boot = live.output(project, *PROBE)
    failed = live.change("container", "exec", "failed", command=["node", "-e", "process.exit(7)"], **target)
    require(failed["exit_code"] == 7, "Lost the guest exit code")
    with connect() as other:
        require(other.service(project)["instance_id"] == first["instance_id"], "Another client sees another service")
    require(live.output(project, *PROBE) == boot, "A closed client changed the service")
    print("PASS start, logs, exec and a closed client", flush=True)

    live.stale("container", "exec", lambda: subprocess.run(
        ["container", "stop", first["instance_id"]], check=True, stdout=subprocess.DEVNULL), command=PROBE, **target)
    live.change("container", "start", **target)
    require(live.output(project, *PROBE) != boot, "Expected a new guest process")
    live.change("container", "restart", **target)
    live.change("container", "stop", **target)
    require(live.service(project)["state"] == "stopped", "The service still runs")
    live.change("container", "rm", **target)
    require(live.service(project) is None, "The service record remained")
    print("PASS stale exec, restart, stop and removal", flush=True)


def storage(live, image, project, state):
    target, records = dict(project=str(project), name="web"), dict(project=str(project), name="records")
    source = project / "assets"
    source.mkdir()
    marker = source / "marker"
    marker.write_text("host")
    marker.chmod(0o666)
    live.change("container", "volume_create", data_format="sqlite3", **records)
    live.change("container", "start", image=image, health_port=8080, volume="records", data_format="sqlite3",
                source="assets", **target)
    require(live.output(project, "node", "-e", WRITE) in ("EROFS", "EACCES") and marker.read_text() == "host",
            "The guest changed a read-only source")
    live.change("container", "restart", **target)
    require(live.output(project, "node", "-e", READ) == "2:3", "Rows were lost after a restart")
    live.change("container", "volume_backup", "failed", **records)
    live.change("container", "stop", **target)
    live.change("container", "rm", **target)
    backup = live.change("container", "volume_backup", **records)["volume"]["backup"]
    live.change("container", "volume_restore", project=str(project), backup=backup, name="copy", data_format="sqlite3")
    live.change("container", "start", image=image, health_port=8080, volume="copy", data_format="sqlite3", **target)
    require(live.output(project, "node", "-e", READ) == "2:3", "The restored rows differ")
    live.change("container", "stop", **target)
    live.change("container", "rm", **target)
    copy = dict(project=str(project), name="copy")
    original = set(state.rglob("books.sqlite"))
    live.change("container", "volume_restore", project=str(project), backup=backup, name="spare", data_format="sqlite3")
    added, = set(state.rglob("books.sqlite")) - original
    spare = dict(copy, name="spare")
    live.stale("container", "volume_rm", lambda: (added.parent / "later").write_text("new"), **spare)
    require(added.exists(), "A stale approval removed data")
    live.change("container", "volume_rm", **spare)
    require(not added.exists() and all(path.exists() for path in original), "Removed other data")
    live.change("container", "volume_restore", project=str(project), backup=backup, name="spare", data_format="sqlite3")
    for target in (spare, copy):
        live.change("container", "volume_rm", **target)
    live.change("container", "volume_rm", **records)
    print("PASS volume, read-only source, backup, restore and removal", flush=True)


def stack(live, binary, env, oneshot, layouts, project):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def select(web, job=True):
        images = dict(api=layouts[0], web=web, **(dict(migrate=oneshot) if job else {}))
        services = {name: dict(image=f"example/{name}@{ref.rsplit('@', 1)[1]}", pull_policy="never")
                    for name, (_, ref) in images.items()}
        services["web"]["ports"] = [f"127.0.0.1:{port}:8080"]
        if job:
            services["api"]["depends_on"] = dict(migrate=dict(condition="service_completed_successfully"))
        (project / "compose.yaml").write_text(json.dumps(dict(services=services, networks=dict(default=dict(internal=True)))))
        return dict(project=str(project), layouts=[f"{name}={layout}" for name, (layout, _) in images.items()],
                    health=["api=8080", "web=8080"], **(dict(jobs=["migrate"]) if job else {}))

    def reach(message):
        endpoint = live.read("container", "endpoint", project=str(project), name="web", guest_port=8080)
        require(str(port) in json.dumps(endpoint), "The endpoint moved")
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as reply:
            require(json.load(reply)["ok"], message)

    for workers in (1, 2):
        plain = select(layouts[0], job=False)
        start = time.monotonic()
        report = live.change("stack", "up", workers=workers, **plain)["report"]
        seconds = time.monotonic() - start
        require(sorted(report["created"]) == ["api", "web"], "Unexpected services")
        live.change("stack", "down", **plain)
        print(f"PASS two independent services with {workers} slots, {seconds:.1f} s", flush=True)

    old = select(layouts[0])
    require(sorted(live.change("stack", "up", **old)["report"]["created"]) == ["api", "migrate", "web"], "Unexpected stack")
    reach("The first web service is not reachable")
    again = live.change("stack", "up", **old)["report"]
    require(again["created"] == [], f"A repeated start made changes: {again}")
    api, prior = live.service(project, "api"), live.service(project)
    new = select(layouts[1])
    require(live.change("stack", "up", replace="web", **new)["report"]["replaced"] == ["web"], "No replacement")
    current = live.service(project)
    require(current["instance_id"] != prior["instance_id"] and live.service(project, "api") == api, "Wrong service replaced")
    reach("The replacement is not reachable")
    print("PASS stack start, repeat and replacement", flush=True)

    args = select(layouts[0])
    flags = [part for name in ("layouts", "health") for value in args[name]
             for part in ({"layouts": "--layout", "health": "--health-port"}[name], value)] + ["--job", "migrate"]
    command = [binary, "up", project, *flags, "--replace", "web"]
    plan = json.loads(subprocess.check_output(command, env=env))
    known = {row[0] for row in inventory()[0]}
    job = subprocess.Popen([*command, "--approve", plan["approval"]], env=env, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 90
        while not any(state == "running" and name not in known for name, state in inventory()[0]):
            require(job.poll() is None and time.monotonic() < deadline, "Missed the replacement start")
            time.sleep(.05)
        job.kill()
        require(job.wait() == -signal.SIGKILL, "The replacement finished before the interruption")
    finally:
        if job.poll() is None:
            job.terminate()
            job.wait(30)
    (project / "compose.yaml").unlink()
    review = live.submit("compose", "recover", project=str(project), service="web")
    require(review["review"]["plan"]["recovery"] in ("restore", "retire"), "Missing recovery plan")
    live.host.decide(review, False)
    require(wait(live.client, review)["status"] == "refused", "A refused recovery ran")
    live.change("compose", "recover", project=str(project), service="web")
    kept = review["review"]["plan"]["recovery"] == "restore"
    require(live.service(project)["state"] == "healthy" and live.service(project, "api") == api, "Unhealthy recovery")
    reach("The recovered service is not reachable")
    final = select(layouts[1] if kept else layouts[0])
    again = live.change("stack", "up", **final)["report"]
    require(again["created"] == [], f"Recovery repeated the job: {again}")
    live.change("stack", "down", **final)
    require(not live.read("container", "ps", project=str(project))["services"], "Stack services remained")
    print(f"PASS interrupted replacement, {'restore' if kept else 'retire'} and teardown", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--binary", required=True, type=Path)
    binary = parser.parse_args().binary.resolve()
    before = inventory()
    work = Path(tempfile.mkdtemp(prefix="nb-live-")).resolve()
    out = work / "out"
    projects = [work / name for name in ("service-app", "storage-app", "stack-app")]
    for path in (out, *projects):
        path.mkdir()
    state = work / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=dict(enabled=True, strategy="static", max_heavy=2))))
    env = dict(HOME=os.environ["HOME"], NATIVEBUILD_HOME=str(state), TMPDIR=str(work),
               PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")
    sources = []
    for name, script in (("oneshot", None), ("first", SERVICE), ("second", SERVICE + "// Second version\n")):
        sources.append(shutil.copytree(ROOT / "fixtures/sqlite-web", work / name,
                                       ignore=shutil.ignore_patterns("node_modules", ".nativebuild")))
        if script:
            (sources[-1] / "smoke.mjs").write_text(script.replace('"127.0.0.1"', '"0.0.0.0"'))

    @contextmanager
    def connect():
        with connected(binary, [out, *sources, *projects], env, work) as (client, host):
            yield Live(client, host)

    with connect() as live:
        layouts = [build(live, out, source) for source in sources]
        print("PASS image builds", flush=True)
        lifecycle(connect, live, layouts[1][1], layouts[0][1], projects[0])
        storage(live, layouts[1][1], projects[1], state)
        stack(live, binary, env, layouts[0], layouts[1:], projects[2])
    after = inventory()
    require(after[:2] == before[:2], "Left a guest or an image. Private state retained: " + str(work))
    shutil.rmtree(work)
    left = set(after[2].split()) - set(before[2].split())
    print(f"PASS cleanup, networks left {len(left)}", flush=True)


if __name__ == "__main__":
    main()
