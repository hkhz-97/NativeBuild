"""Time real isolated Next verification with a private PostgreSQL 18 cluster on macOS."""
import argparse
from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys

from measure_preflight import ROOT, quick_app as app, quick_types, require

EXPECTED_TESTS = "1061a4bbe52f319ba40508b9d556c90f4d09604102d1b0928b40ea2cd41cb09a"
INTERVAL_MS = 20
STAGES = ("lint", "typecheck", "integration", "build")
DB_CLOCKS = ("database_start_ms", "migration_ms", "migration_verify_ms", "vitest_ms", "database_stop_ms")

CLIENT = r"""
import { Client } from "pg";
import { env } from "node:process";
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";

export async function connect(url) {
  const socket = env.PGHOST;
  assert.match(socket, /^\/(?:private\/)?tmp\/nativebuild-pg-[\w.-]+$/);
  assert.equal(env.NATIVEBUILD_PGDATA, socket + "/data");
  assert.equal(env.DATABASE_URL, env.MIGRATION_DATABASE_URL);
  const db = new Client({ connectionString: url, connectionTimeoutMillis: 5000 });
  assert.equal(db.host, socket);
  assert.equal(db.user, "nativebuild");
  assert.equal(db.database, "postgres");
  await db.connect();
  try {
    const { rows: [info] } = await db.query(
      "SELECT pg_backend_pid() AS pid, inet_server_addr() AS addr, " +
      "current_setting('data_directory') AS dir, current_setting('server_version_num') AS version"
    );
    assert.equal(info.addr, null);
    assert.equal(info.pid, db.processID);
    assert.equal(info.dir, env.NATIVEBUILD_PGDATA);
    assert.equal(Math.floor(Number(info.version) / 10000), 18);
    const pid = Number(readFileSync(info.dir + "/postmaster.pid", "utf8").split("\n")[0]);
    return { db, socket, pid, version: info.version };
  } catch (error) {
    await db.end();
    throw error;
  }
}
"""

MIGRATE = r"""
import { readFileSync } from "node:fs";
import { env } from "node:process";
import { connect } from "./client.mjs";
const { db, socket, pid, version } = await connect(env.MIGRATION_DATABASE_URL);
try {
  const source = readFileSync("app/nb-measure-quick/version.ts", "utf8");
  const value = source.match(/^export const version = "(nb-quick-v[12])";\s*$/)[1];
  await db.query("BEGIN");
  for (const name of ["001_schema.sql", "002_value.sql"]) {
    const sql = readFileSync("migrations/" + name, "utf8");
    await db.query(sql, name === "002_value.sql" ? [value] : []);
    await db.query("INSERT INTO schema_migrations(name) VALUES ($1)", [name]);
  }
  await db.query("COMMIT");
  console.error("NB_DB_PROOF " + JSON.stringify({ socket, pid, version, value }));
} finally {
  await db.end();
}
"""

DB_TEST = r"""
import { env } from "node:process";
import { describe, it, expect } from "vitest";
import { connect } from "../scripts/client.mjs";
import { version } from "../app/nb-measure-quick/version.ts";

describe("database", () => {
  it("reads the migrated route version", async () => {
    const { db } = await connect(env.DATABASE_URL);
    try {
      expect((await db.query("SELECT name FROM schema_migrations ORDER BY name")).rows)
        .toEqual([{ name: "001_schema.sql" }, { name: "002_value.sql" }]);
      expect((await db.query("SELECT value FROM proof")).rows).toEqual([{ value: version }]);
    } finally {
      await db.end();
    }
  });
});
"""


def install_pg(project, root):
    """Only copy the locked pg dependency tree. Never run package scripts."""
    fixture = ROOT / "fixtures/postgres-suite"
    locked = json.loads((fixture / "package-lock.json").read_bytes())["packages"]
    packages, pending = {}, ["pg"]
    while pending:
        key = "node_modules/" + pending.pop()
        if key in packages:
            continue
        meta = packages[key] = locked[key]
        pending.extend(meta.get("dependencies", {}))
        pending.extend(meta.get("optionalDependencies", {}))
    version = packages["node_modules/pg"]["version"]
    require(version == "8.23.1", "Expected the fixture's pg version")
    installed = root / "pg-driver"
    installed.mkdir()
    pkg = dict(name="db-probe", version="1.0.0", private=True, devDependencies={"pg": version})
    lock = dict(name=pkg["name"], version=pkg["version"], lockfileVersion=3, requires=True,
                packages={"": pkg, **packages})
    (installed / "package.json").write_text(json.dumps(pkg))
    (installed / "package-lock.json").write_text(json.dumps(lock))
    app.fixture.install(installed, root, {"package-lock.json": json.dumps(lock)}, True, Path.home() / ".npm")
    for key, meta in packages.items():
        src = installed / key
        require(src.resolve() == src and json.loads((src / "package.json").read_bytes())["version"] == meta["version"],
                "Unexpected pg dependency")
        src.rename(project / key)
    path = project / "package.json"
    manifest = json.loads(path.read_bytes())
    manifest["scripts"]["db:migrate"] = "node scripts/migrate.mjs"
    manifest["devDependencies"]["pg"] = version
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    for path in (project / "package-lock.json", project / "node_modules/.package-lock.json"):
        lock = json.loads(path.read_bytes())
        if "" in lock["packages"]:
            lock["packages"][""]["devDependencies"]["pg"] = version
        require(not packages.keys() & lock["packages"].keys(), "Overlapping pg dependencies")
        lock["packages"].update(packages)
        path.write_text(json.dumps(lock, indent=2) + "\n")


def prepare(project, root):
    install_pg(project, root)
    files = {
        "scripts/client.mjs": CLIENT,
        "scripts/migrate.mjs": MIGRATE,
        "migrations/001_schema.sql": "CREATE TABLE schema_migrations(name text PRIMARY KEY);\n"
                                     "CREATE TABLE proof(value text NOT NULL);\n",
        "migrations/002_value.sql": "INSERT INTO proof(value) VALUES ($1);\n",
        "test/database.test.mjs": DB_TEST,
    }
    for name, content in files.items():
        path = project / name
        path.parent.mkdir(exist_ok=True)
        with path.open("x") as stream:
            stream.write(content)
    return dict(total=7, passed=7, skipped=0, failed=0, todo=0, files=3, pending_suites=0,
                skipped_files=0, identity_sha256=EXPECTED_TESTS)


def check_teardown(stderr, version, sockets):
    marker = "NB_DB_PROOF "
    proof, = [json.loads(line[len(marker):]) for line in stderr.splitlines() if line.startswith(marker)]
    socket = Path(proof["socket"])
    require(socket.parent == Path("/tmp").resolve() and re.fullmatch(r"nativebuild-pg-[\w.-]+", socket.name)
            and socket not in sockets and not os.path.lexists(socket), "Expected removal of a fresh cluster")
    sockets.add(socket)
    require(proof["value"] == version and type(proof["pid"]) is int and proof["pid"] > 1
            and 180000 <= int(proof["version"]) < 190000, "Invalid migration proof")
    try:
        os.kill(proof["pid"], 0)
    except ProcessLookupError:
        return int(proof["version"])
    raise RuntimeError("The Postgres server is still alive")


def failed_event(stdout, stderr, source, seen):
    start, end = map(json.loads, stdout.splitlines())
    run_id, checks, details = end["run_id"], end["checks"], end["details"]
    require(type(run_id) is int and run_id > 0 and run_id not in seen and start["run_id"] == run_id
            and all(e["task"] == "verify-threads" and e["source_hash"] == source for e in (start, end))
            and start["status"] == "running" and end["status"] == "failed"
            and end["exit_code"] == 2 and end.get("artifact") is None,
            "Expected a new failed verification of the approved edit without publication")
    require(checks["lint"] == "passed" and checks["typecheck"] == "failed"
            and all(checks[s] == "pending" for s in ("database", "test", "build", "full"))
            and details["stage"] == "typecheck" and details["completed"] == {"lint": True}
            and set(details["durations_ms"]) == {"lint", "typecheck"}
            and all(type(t) is int and t >= 0 for t in details["durations_ms"].values())
            and not details.keys() & {*DB_CLOCKS, "tests", "migration_files", "verified_migrations"}
            and "NB_DB_PROOF " not in stderr, "Unexpected work after the compiler failure")
    seen.add(run_id)
    return end


def saved_output(state):
    from measure_verify_recovery import BODY, private_info

    export, = (state / "builds").iterdir()
    files = (private_info(state), export / "server.js", export / ".next/BUILD_ID", export / BODY)
    return {path: (path.stat().st_ino, path.stat().st_mtime_ns, hashlib.sha256(app.fixture.regular(path)).digest())
            for path in files}


def run(binary, project, root, env, phase, version, expected, seen, sockets, prior):
    from measure_verify_recovery import check_probe, private_info
    from process_usage import measure, usage
    from verify_type_failure import DIAGNOSTIC

    task = "verify-threads"
    interval = INTERVAL_MS / 1000
    state = Path(env["NATIVEBUILD_HOME"])
    failing = phase == "error"
    if failing:
        saved = saved_output(state)
    review = measure([binary, "inspect", "."], project, env, interval=interval, timeout=30)
    require(review["returncode"] == 0, "Inspection failed: " + review["stderr"][-800:])
    tasks = json.loads(review["stdout"])["tasks"]
    require(not tasks.keys() & {"verify-in-place", "preflight-in-place"},
            "Unexpected live verification of a database application")
    plan = tasks[task]
    require(plan["application"] is True and plan["database"] is True and plan["install"] is False
            and not plan.get("in_place") and "SQL marker verification" in plan["command"],
            "Expected isolated application verification with the owned database adapter")
    if prior:
        require(all(plan[key] != prior[key] for key in ("approval", "source_hash")), "Stale edit approval")
    observed, tail, first_error = {}, b"", None

    def observe(stream, chunk, elapsed_ms):
        nonlocal tail, first_error
        if stream == "stderr":
            *lines, tail = (tail + chunk).split(b"\n")
            for line in lines:
                if line == DIAGNOSTIC.encode() and first_error is None:
                    first_error = elapsed_ms
                for stage in STAGES:
                    if line == f"Running {stage}".encode():
                        require(stage not in observed, "Repeated stage dispatch")
                        observed[stage] = elapsed_ms

    result = measure([binary, "run", ".", task, "--approve", plan["approval"], "--workers", "2"],
                     project, dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1"), timeout=180, interval=interval,
                     observe=observe)
    stderr = result["stderr"]
    trace = app.trace(stderr)
    require(trace["wait_ns"] == 0, "Unexpected scheduler queue wait")
    require(result["samples"], "Missing process-tree samples")
    require(not os.path.lexists(project / ".next"), "The isolated build wrote into the source")
    row = dict(phase=phase, task=task, interval_ms=INTERVAL_MS, inspect_ms=review["wall_ms"],
               wall_ms=result["wall_ms"], total_ms=review["wall_ms"] + result["wall_ms"],
               usage=usage(result["samples"]), sample_count=len(result["samples"]),
               missed_samples=result["missed_samples"], inspect_samples=len(review["samples"]),
               inspect_missed_samples=review["missed_samples"],
               usage_total=usage(review["samples"] + result["samples"]))
    if failing:
        code, lines = quick_types.outcome([result], phase)
        require(code == 2 and lines == (DIAGNOSTIC,) and trace["children"] == 3
                and tuple(observed) == STAGES[:2] and first_error is not None
                and 0 < observed["typecheck"] <= first_error <= result["wall_ms"],
                "Expected only lint, type generation and a failing compiler")
        event = failed_event(result["stdout"], stderr, plan["source_hash"], seen)
        details = event["details"]
        require(details["application"] is True and not details.get("in_place") and "reused_from_run_id" not in details
                and details["typecheck_cache_restored"] is True and saved_output(state) == saved,
                "Expected isolated type failure with intact prior compiler and published build")
        row.update(first_error_ms=first_error, first_error_with_review_ms=review["wall_ms"] + first_error,
                   stages_ms=details["durations_ms"], exit_code=code, integration_start_ms=None,
                   integration_start_with_review_ms=None, typecheck_cache_restored=True,
                   prior_output_verified=True)
        return row, plan
    if result["returncode"] or first_error is not None:
        raise RuntimeError("Isolated verify-threads failed before publication")
    event = app.verify_event(result.pop("stdout"), task, plan["source_hash"], seen)
    require(event["exit_code"] == 0 and event["artifact"] == f"builds/{event['run_id']}", "Missing fresh build")
    details = event["details"]
    require(details["application"] is True and not details.get("in_place") and "reused_from_run_id" not in details
            and details["workers"] == 2 and details.get("pool", "forks") == "threads",
            "Unexpected verification mode")
    require(tuple(observed) == STAGES and 0 < observed["integration"] <= result["wall_ms"]
            and set(details["durations_ms"]) == set(STAGES) and all(details["completed"][s] is True for s in STAGES)
            and all(event["checks"][s] == "passed" for s in ("lint", "typecheck", "database", "test", "build", "full")),
            "Missing integration dispatch or incomplete verification")
    require(details["migration_files"] == details["verified_migrations"] == 2
            and all(type(details[k]) is int and details[k] >= 0 for k in DB_CLOCKS), "Invalid database evidence")
    pg_version = check_teardown(stderr, version, sockets)
    app.check_vitest_results(expected, details["tests"])
    check_probe(project, private_info(state), "../../")
    export = state / event["artifact"]
    app.build(export, True)
    app.probe_export(export, app.ROUTE, hashlib.sha256(version.encode()).hexdigest(), root, env["PATH"])
    require(details["typecheck_cache_restored"] is bool(prior)
            and details["cache_restored"] is bool(prior), "Unexpected verification cache state")
    row.update(integration_start_ms=observed["integration"], stages_ms=details["durations_ms"],
               integration_start_with_review_ms=review["wall_ms"] + observed["integration"],
               postgres_version=pg_version, teardown_verified=True, http_verified=True,
               exit_code=0)
    for key in (*DB_CLOCKS, "workers", "migration_files", "verified_migrations", "modules_ms", "queue_ms",
                "cache_restored", "typecheck_cache_restored", "tests", "typecheck_timings_ns"):
        row[key] = details[key]
    return row, plan


def trials(binary, source, pg_bin, *, previous=None, failure=False, rounds=1):
    binaries = {"previous": previous, "current": binary} if previous else {"current": binary}
    for number in range(1, rounds + 1):
        for row in cycle(binaries, source, pg_bin, failure, number):
            if rounds > 1:
                row["round"] = number
            yield row


def cycle(binaries, source, pg_bin, failure, number):
    phases = ("cold", "error", "repair") if failure else ("cold", "warm_edit")
    checkouts, prior, sockets = {}, {}, set()
    with ExitStack() as stack:
        nodes = set()
        for name, executable in binaries.items():
            cli, node, project, root = stack.enter_context(app.checkout(executable, source))
            nodes.add(node)
            expected = prepare(project, root)
            env = app.focused_env(node, root, "nativebuild", "db-probe")
            env["PATH"] = f"{pg_bin}:{env['PATH']}"
            checkouts[name] = (cli, project, root, env, expected, set())
        require(len(nodes) == 1, "Expected the same Node executable throughout the comparison")
        for index, phase in enumerate(phases):
            hashes = set()
            for name in binaries if (index + number) % 2 else reversed(binaries):
                cli, project, root, env, expected, seen = checkouts[name]
                probe = project / quick_types.PROBE
                version = "nb-quick-v1"
                if phase == "error":
                    quick_types.edit(probe, "10000")
                    version = None
                elif phase != "cold":
                    version = "nb-quick-v2"
                    before = probe.stat()
                    probe.write_text(f'export const version = "{version}";\n')
                    if failure:
                        os.utime(probe, ns=(before.st_atime_ns, before.st_mtime_ns))
                row, prior[name] = run(cli, project, root, env, phase, version, expected, seen, sockets, prior.get(name))
                hashes.add(prior[name]["source_hash"])
                require(len(hashes) == 1, "Compared different source inputs")
                if len(binaries) > 1:
                    row["runner"] = name
                yield row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--previous", type=Path, help="Alternate a trusted earlier release with the current binary")
    parser.add_argument("--failure", action="store_true", help="Insert a type error before the repaired build")
    parser.add_argument("--rounds", type=int, default=1, help="Repeat on fresh checkouts and reverse the starting order")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("--rounds must be positive")
    require(sys.platform == "darwin", "Use macOS for the quick app comparison")
    tools = [shutil.which(name) for name in ("initdb", "postgres")]
    require(all(tools) and len({Path(tool).resolve().parent for tool in tools}) == 1,
            "Put PostgreSQL 18 initdb and postgres on PATH together")
    pg_bin = Path(tools[0]).resolve().parent
    with redirect_stdout(io.StringIO()):
        source = app.fixture.prepare(offline=True)
    for row in trials(args.binary, source, pg_bin, previous=args.previous, failure=args.failure, rounds=args.rounds):
        print(json.dumps(row), flush=True)
    app.fixture.validate(source)


if __name__ == "__main__":
    main()
