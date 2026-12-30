"""Measure backup and restore of a stopped PostgreSQL cluster on macOS.

The direct route is PostgreSQL's file system level backup: copy the stopped data
directory with cp. Unlike NativeBuild, cp does not verify its copy. Every copy is
opened by PostgreSQL outside the timers to compare rows, schema and migrations.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from image_reference import CLI
from measure_volume import INTERVAL, digest, disk, summary
from process_usage import measure

ROUTES = ("nativebuild", "copy")
ROWS = 4096
SEED = (
    "CREATE TABLE migrations(version integer PRIMARY KEY, label text NOT NULL)",
    "CREATE TABLE items(id integer PRIMARY KEY, value text NOT NULL)",
    "ALTER TABLE items ALTER COLUMN value SET STORAGE EXTERNAL",
    "INSERT INTO migrations VALUES (1, 'items')",
    "INSERT INTO items SELECT i, (SELECT string_agg(md5((i * 1000 + j)::text), '') "
    f"FROM generate_series(1, 128) j) FROM generate_series(1, {ROWS}) i",
    "CHECKPOINT",
)
CHECK = ("SELECT 'rows=' || count(*) || ' digest=' || md5(string_agg(id || value, '' ORDER BY id)) "
         "|| ' migrations=' || (SELECT string_agg(version || label, ',') FROM migrations) AS fixture FROM items")


class Postgres:
    def __init__(self, tools):
        self.tools = tools
        self.env = dict(PATH="/usr/bin:/bin", LC_ALL="C", DYLD_LIBRARY_PATH=str(tools.parent / "lib"))
        self.version = subprocess.check_output([tools / "postgres", "--version"], env=self.env, text=True).split()[2]

    def single(self, data, statements):
        """Run a server without a listener. It exits cleanly before this returns."""
        result = subprocess.run([self.tools / "postgres", "--single", "-j", "-D", data, "postgres"], env=self.env,
                                input="".join(s + ";\n\n" for s in statements), text=True,
                                capture_output=True, timeout=120)
        if result.returncode or "ERROR" in result.stderr or "FATAL" in result.stderr:
            raise RuntimeError("PostgreSQL fixture command failed")
        return result.stdout

    def create(self, data):
        subprocess.run([self.tools / "initdb", "-D", data, "-U", "nativebuild", "--no-sync", "--locale=C",
                        "--encoding=UTF8", "--auth=reject"], env=self.env, check=True, capture_output=True)
        self.single(data, SEED)

    def verify(self, data):
        lines = [line for line in self.single(data, [CHECK]).splitlines() if 'fixture = "' in line]
        if len(lines) != 1 or f"rows={ROWS} " not in lines[0] or "migrations=1items" not in lines[0]:
            raise RuntimeError("Missing rows, schema or migration history")
        return lines[0]


def pair(postgres, home, turn, results):
    state, project = home / "state", home / "project"
    state.mkdir(mode=0o700)
    project.mkdir()
    env = dict(HOME=str(home), TMPDIR=str(home), NATIVEBUILD_HOME=str(state), PATH="/usr/bin:/bin")
    nb = [str(CLI), "container", "volume"]
    kind = "postgresql-" + postgres.version.split(".")[0]
    volume = json.loads(subprocess.check_output([*nb, "create", project, "source", "--data-format", kind],
                                                cwd=project, env=env))
    checkout = digest(volume["project"])
    scope = state / "volumes" / checkout
    source = scope / "source/data/pgdata"
    postgres.create(source)
    expected = postgres.verify(source)
    size = disk(source)[0]
    copies = []

    def timed(route, operation, argv):
        before = disk(home)
        result = measure([str(a) for a in argv], project, env, interval=INTERVAL, stdin=subprocess.DEVNULL)
        if result["returncode"]:
            raise RuntimeError(f"{route} {operation} failed")
        after = disk(home)
        if turn:
            result["growth_bytes"] = after[0] - before[0]
            result["allocated_growth_bytes"] = after[1] - before[1]
            results[f"{route}_{operation}"].append(result)
        return result["stdout"]

    for route in ROUTES if turn % 2 else reversed(ROUTES):
        if route == "nativebuild":
            key = digest(json.loads(timed(route, "backup", [*nb, "backup", project, "source"]))["backup"])
            timed(route, "restore", [*nb, "restore", project, key, "copy", "--data-format", kind])
            copies.append(scope / "copy/data/pgdata")
        else:
            timed(route, "backup", ["/bin/cp", "-pR", source, project / "backup"])
            timed(route, "restore", ["/bin/cp", "-pR", project / "backup", project / "copy"])
            copies.append(project / "copy")
    # PostgreSQL writes to a directory that it opens. Check only after both routes finished.
    for data in (*copies, source):
        if postgres.verify(data) != expected:
            raise RuntimeError("Restored records differ")
    return size, sum(1 for p in source.rglob("*") if p.is_file())


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--postgres-bin", type=Path, required=True, help="Directory with initdb and postgres")
    parser.add_argument("--pairs", type=int, default=20)
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Volume measurement requires macOS")
    if args.pairs < 2 or args.pairs % 2:
        parser.error("Use an even number of pairs to balance both orders")
    postgres = Postgres(args.postgres_bin.resolve(strict=True))
    results = {f"{route}_{op}": [] for route in ROUTES for op in ("backup", "restore")}
    for turn in range(args.pairs + 1):
        with tempfile.TemporaryDirectory() as work:
            size, files = pair(postgres, Path(work).resolve(), turn, results)
    first = {op: sum(a["wall_ms"] < b["wall_ms"] for a, b in zip(*(results[f"{r}_{op}"] for r in ROUTES)))
             for op in ("backup", "restore")}
    print(json.dumps(dict(pairs=args.pairs, postgres=postgres.version, rows=ROWS, cluster_bytes=size, files=files,
                          interval_ms=1000 * INTERVAL, nativebuild_first=first,
                          operations={k: summary(v) for k, v in results.items()}), indent=2))


if __name__ == "__main__":
    main()
