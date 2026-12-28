"""Measure standalone SQLite backup and restore on fresh private volumes on macOS."""
from contextlib import closing
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

from image_reference import CLI
from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure, usage


ROUNDS = 8
INTERVAL = 0.005
ROWS = 4096
WIDTH = 4096
SQLITE = "/usr/bin/sqlite3"
ROUTES = ("nativebuild", "sqlite")
SCHEMA = ("CREATE TABLE migrations(version INTEGER PRIMARY KEY, label TEXT NOT NULL)",
          "CREATE TABLE items(id INTEGER PRIMARY KEY, value BLOB NOT NULL)")


def records():
    for index in range(1, ROWS + 1):
        yield index, hashlib.shake_256(index.to_bytes(4, "big")).digest(WIDTH)


def seed(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("PRAGMA user_version=1")
        for statement in SCHEMA:
            db.execute(statement)
        db.execute("INSERT INTO migrations VALUES (1,'items')")
        db.executemany("INSERT INTO items VALUES (?,?)", records())
    if list(path.parent.iterdir()) != [path]:
        raise RuntimeError("Expected a single closed database")


def verify(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or db.execute("SELECT sql FROM sqlite_master ORDER BY name DESC").fetchall()
                != [(statement,) for statement in SCHEMA]
                or db.execute("SELECT * FROM migrations").fetchall() != [(1, "items")]):
            raise RuntimeError("Invalid database, schema or migration history")
        actual = db.execute("SELECT id, value FROM items ORDER BY id")
        if any(row != expected for row, expected in zip_longest(actual, records())):
            raise RuntimeError("Missing or incorrect rows")


def disk(root):
    files = [p.stat() for p in root.rglob("*") if p.is_file()]
    return sum(s.st_size for s in files), sum(s.st_blocks * 512 for s in files)


def digest(value):
    if not re.fullmatch("[0-9a-f]{64}", value):
        raise RuntimeError("Invalid storage identity")
    return value


def pair(home, turn, results):
    state = home / "state"
    project = home / "project"
    state.mkdir(mode=0o700)
    project.mkdir()
    env = dict(HOME=str(home), TMPDIR=str(home), NATIVEBUILD_HOME=str(state), PATH="/usr/bin:/bin")
    nb = [CLI, "container", "volume"]
    sql = [SQLITE, "-batch", "-bail"]
    create = [*nb, "create", project, "source", "--data-format", "sqlite3"]
    volume = json.loads(subprocess.check_output(create, cwd=project, env=env, stderr=subprocess.PIPE, timeout=30))
    checkout = digest(volume["project"])
    scope = state / "volumes" / checkout
    source = scope / "source/data/records.db"
    seed(source)
    verify(source)

    def timed(route, operation, argv):
        before = disk(home)
        result = measure(argv, project, env, interval=INTERVAL, stdin=subprocess.DEVNULL)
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
            report = timed(route, "backup", [*nb, "backup", project, "source"])
            key = digest(json.loads(report)["backup"])
            backup = state / "backups" / checkout / key / "data/records.db"
            restore = [*nb, "restore", project, key, "copy", "--data-format", "sqlite3"]
            restored = scope / "copy/data/records.db"
        else:
            timed(route, "backup", [*sql, source, ".backup snapshot.db"])
            backup = project / "snapshot.db"
            restored = project / "copy.db"
            restore = [*sql, restored, ".restore snapshot.db"]
        verify(backup)
        timed(route, "restore", restore)
        verify(restored)
        if len({file.stat().st_ino for file in (source, backup, restored)}) != 3:
            raise RuntimeError("Expected three independent database files")
        verify(source)
    return source.stat().st_size


def summary(rows):
    samples = [sample for row in rows for sample in row["samples"]]
    result = {key: distribution([row[key] for row in rows])
              for key in ("wall_ms", "growth_bytes", "allocated_growth_bytes")}
    return dict(result, usage=usage(samples), sample_count=len(samples),
                missed_samples=sum(row["missed_samples"] for row in rows),
                unsampled_commands=sum(not row["samples"] for row in rows))


def main():
    if sys.platform != "darwin":
        raise SystemExit("Volume measurement requires macOS")
    results = {f"{route}_{op}": [] for route in ROUTES for op in ("backup", "restore")}
    try:
        version = subprocess.check_output([SQLITE, "-version"], timeout=10, text=True).split()[0]
        sizes = []
        for turn in range(ROUNDS + 1):
            with tempfile.TemporaryDirectory() as work:
                sizes.append(pair(Path(work).resolve(), turn, results))
        if len(set(sizes)) != 1:
            raise RuntimeError("Fixture size changed")
    except Exception as error:
        print(json.dumps(dict(errors=1, failure=type(error).__name__,
                              reason=str(error) if type(error) is RuntimeError else None,
                              completed_commands={k: len(v) for k, v in results.items()})))
        return 1
    print(json.dumps(dict(errors=0, pairs=ROUNDS, interval_ms=1000 * INTERVAL,
                          sqlite_cli=version, sqlite_fixture=sqlite3.sqlite_version,
                          rows=ROWS, payload_bytes=ROWS * WIDTH, database_bytes=sizes[0],
                          operations={k: summary(v) for k, v in results.items()}), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
