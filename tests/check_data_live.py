#!/usr/bin/env python3
"""Opt-in check of PostgreSQL data and project isolation on Apple Container.

Two disposable projects each run a service named `db` on their own volume and
network. Run this only with permission to use the runtime and its builder. It
starts up to three small Linux VMs, can download packages and removes its guests.
It never starts or stops the host service or builder.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from check_container_run import Failure
from measure_images import CLI, ROOT, TARGET, Worker
from stack_images import prepare

GUEST = r"""
import { execFileSync } from "node:child_process";
import { existsSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { once } from "node:events";

const data = "/data/pgdata";
const root = `${process.cwd()}/node_modules/@embedded-postgres/linux-${process.arch}/native`;
const pg = (command, ...args) => execFileSync(`${root}/bin/${command}`, args, {
  env: { PATH: "/usr/bin:/bin", LD_LIBRARY_PATH: root + "/lib", LC_ALL: "C" }, stdio: "pipe", timeout: 15000,
});
const database = process.env.ROLE !== "peer" && !existsSync("/source/peer");
if (database) {
  if (!existsSync(data + "/PG_VERSION")) {
    pg("initdb", "-D", data, "-U", "fixture", "--locale=C", "--encoding=UTF8", "--auth-local=trust", "--auth-host=reject");
    writeFileSync(data + "/pg_hba.conf", "local all fixture trust\nhost all fixture samenet trust\n");
  }
  pg("pg_ctl", "-D", data, "-l", "/tmp/server.log", "-w", "-t", "12", "-o", "-h 0.0.0.0 -k /tmp -c shared_buffers=8MB", "start");
}
const server = createServer((request, response) => response.writeHead(request.url === "/health" ? 200 : 404).end());
server.listen(8080, "0.0.0.0", () => console.log("fixture ready"));
await once(process, "SIGTERM");
if (database) pg("pg_ctl", "-D", data, "-w", "-t", "2", "-m", "fast", "stop");
server.close();
server.closeAllConnections();
"""

SQL = """const {Client}=require('pg');(async()=>{const c=new Client({host:'/tmp',user:'fixture',database:'postgres'});
await c.connect();try{const r=await c.query(process.argv[1]);const last=Array.isArray(r)?r.at(-1):r;
console.log(JSON.stringify(last.rows))}catch(e){console.log('error '+e.code)}finally{await c.end()}})()"""
MIGRATE = ("BEGIN;CREATE TABLE migrations(name text PRIMARY KEY);CREATE TABLE sales(id int PRIMARY KEY,cents int CHECK(cents>0));"
           "INSERT INTO sales VALUES(1,125),(2,75);INSERT INTO migrations VALUES('001');COMMIT")
BROKEN = ("BEGIN;ALTER TABLE sales ADD COLUMN note text;INSERT INTO migrations VALUES('002');"
          "INSERT INTO sales VALUES(3,-1);COMMIT")
STATE = """SELECT (SELECT json_agg(s ORDER BY id) FROM sales s) AS sales,(SELECT json_agg(name ORDER BY name) FROM migrations) AS migrations,
(SELECT json_agg(column_name||':'||data_type ORDER BY ordinal_position) FROM information_schema.columns WHERE table_name='sales') AS schema"""
EXPECTED = [dict(sales=[dict(id=1, cents=125), dict(id=2, cents=75)], migrations=["001"], schema=["id:integer", "cents:integer"])]
REACH = """const s=require('node:net').connect(5432,process.argv[1]);const end=x=>{console.log(x);process.exit(0)};
s.setTimeout(3000,()=>end('blocked'));s.on('connect',()=>end('open'));s.on('error',()=>end('blocked'))"""
LOOKUP = "require('node:dns').lookup(process.argv[1],(e,a)=>console.log(e?e.code:a))"


def call(args, env):
    result = subprocess.run([CLI, *map(str, args)], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if result.returncode:
        raise Failure(f"{' '.join(map(str, args[:3]))} failed: {result.stderr.strip()[-400:]}")
    return result.stdout.strip()


def require(ok, reason):
    if not ok:
        raise Failure(reason)


def resources():
    rows = json.loads(subprocess.check_output(["container", "list", "--all", "--format", "json"]))
    names = {(row["id"], row["status"]["state"]) for row in rows}
    for kind in ("image", "network"):
        names |= {(kind, name) for name in subprocess.check_output(["container", kind, "list", "--quiet"], text=True).split()}
    return names


class Project:
    def __init__(self, path, image, env):
        self.path, self.image, self.env, self.approvals = path, image, env, {}
        (path / "peer").mkdir(parents=True)
        (path / "peer/peer").touch()

    def cli(self, *args):
        return call(["container", *args], self.env)

    def volume(self, action, *args):
        return json.loads(self.cli("volume", action, self.path, *args))

    def start(self, name, *flags):
        flags = ["--health-port", "8080", "--network", "project", *flags]
        plan = json.loads(self.cli("plan", self.image, "--runtime", "apple", "--project", self.path, "--service", name, *flags))
        row = json.loads(self.cli("start", self.path, name, "--image", self.image, *flags, "--approve", plan["approval"]))
        self.approvals[name] = plan["approval"]
        require(row["state"] == "healthy", f"{name} is not healthy")

    def database(self, volume):
        self.start("db", "--volume", volume, "--data-format", "postgresql-18")

    def restart(self):
        self.cli("restart", self.path, "db", "--approve", self.approvals["db"])

    def run(self, name, script, *args):
        command = ["--", "node", "-e", script, *args]
        plan = json.loads(self.cli("exec-plan", self.path, name, *command))
        return self.cli("exec", self.path, name, "--approve", plan["approval"], *command)

    def sql(self, text):
        out = self.run("db", SQL, text)
        return out if out.startswith("error") else json.loads(out)

    def address(self, name):
        return json.loads(self.cli("resolve", self.path, name))

    def remove(self, name):
        self.cli("stop", self.path, name)
        self.cli("rm", self.path, name, "--approve", self.approvals[name])
        del self.approvals[name]


def check(home):
    state = home / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=dict(
        enabled=True, strategy="static", queue=dict(default_timeout_seconds=60)))))
    (home / "client").mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(state), TMPDIR=str(home))
    before = resources()
    worker, fixture = Worker("apple", None, "warm"), ROOT / "fixtures/postgres-suite"
    source, layout = home / fixture.name, home / "layout"
    prepare(fixture, source, worker.review(fixture, env)["context"]["files"], GUEST)
    digest = call(["build", source, TARGET, layout, *worker.flags, "--approve", worker.review(source, env)["approval"]], env)
    projects = [Project(home / name, f"{layout}@{digest}", env) for name in ("one", "two")]
    one, two = projects
    try:
        # The scheduler makes services with the same volume name wait for each other.
        for project, name in ((one, "records"), (two, "other-records")):
            project.volume("create", name, "--data-format", "postgresql-18")
            project.database(name)
        one.sql(MIGRATE)
        require(one.sql(STATE) == EXPECTED, "The migration did not apply")
        one.restart()
        require(one.sql(STATE) == EXPECTED, "A restart changed the data")
        print("PASS PostgreSQL rows, schema and migration after a restart", flush=True)

        one.start("peer", "--source", "peer")
        first, second = one.address("db"), two.address("db")
        require(first["address"] != second["address"] and first["network"] != second["network"], "Projects share a network")
        require(one.run("peer", REACH, first["address"]) == "open", "A peer cannot reach its own database")
        require(one.run("peer", REACH, second["address"]) == "blocked", "A guest reached another project")
        require(two.sql("SELECT to_regclass('sales') AS t") == [dict(t=None)], "The projects share data")
        print("PASS both projects have their own db and cannot reach each other", flush=True)
        print("INFO system lookup of db:", one.run("peer", LOOKUP, "db"), flush=True)
        one.remove("peer")
        two.remove("db")

        one.remove("db")
        backup = one.volume("backup", "records")["backup"]
        one.volume("restore", backup, "copy", "--data-format", "postgresql-18")
        one.database("copy")
        require(one.sql(STATE) == EXPECTED, "The restored data differs")
        require(one.sql(BROKEN) == "error 23514", "The broken migration did not fail")
        require(one.sql(STATE) == EXPECTED, "The failed migration changed the copy")
        one.sql("DROP TABLE sales")
        one.remove("db")
        one.database("records")
        require(one.sql(STATE) == EXPECTED, "The original data changed")
        one.remove("db")
        print("PASS backup, restore, failed migration and original data", flush=True)
    finally:
        for project in projects:
            for name in list(project.approvals):
                project.remove(name)
    require(not resources() - before, "Left a guest, image or network")
    print("PASS cleanup", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--worker", choices=["apple"], required=True)
    parser.parse_args()
    home = Path(tempfile.mkdtemp(prefix="nb-data-")).resolve()
    try:
        check(home)
    except Failure as error:
        sys.exit(f"{error}. Private state retained in {home}")
    shutil.rmtree(home)


if __name__ == "__main__":
    main()
