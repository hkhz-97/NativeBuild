"""Check persistent services with a private Apple CLI simulator and real SQLite files."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest

import check_service_offline as sim


# Extend the service simulator's create step with the mounts actually requested.
MOUNTS = r'''
if op == "create":
    mounts = []
    for i, flag in enumerate(args):
        if flag == "--tmpfs":
            dest, options = args[i + 1].split(":")
            mounts.append(dict(destination=dest, source="tmpfs", type={"tmpfs": {}},
                               options=options.split(",")))
        elif flag == "--volume":
            source, dest, options = args[i + 1].split(":")
            assert Path(source).is_absolute() and Path(source).is_dir()
            mounts.append(dict(destination=dest, source=source, type={"virtiofs": {}},
                               options=options.split(",")))
    if mode == "wrong-mount":
        mounts[-1]["options"] = ["ro"]
    config["mounts"] = mounts
    instance.write_text(json.dumps(config))
'''


def seed(database):
    with closing(sqlite3.connect(database)) as db:
        db.executescript("""
            CREATE TABLE migrations (version INTEGER PRIMARY KEY, label TEXT NOT NULL);
            INSERT INTO migrations VALUES (1, 'items');
            CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT UNIQUE NOT NULL);
            INSERT INTO items VALUES (1, 'one'), (2, 'two');
            PRAGMA user_version = 1;
        """)


def contents(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return (
            db.execute("PRAGMA integrity_check").fetchall(),
            db.execute("PRAGMA user_version").fetchone(),
            db.execute("SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name").fetchall(),
            db.execute("SELECT * FROM migrations ORDER BY version").fetchall(),
            db.execute("SELECT * FROM items ORDER BY id").fetchall(),
        )


class VolumeChecks(unittest.TestCase):
    def setUp(self):
        self.sim = sim.ServiceChecks()
        self.addCleanup(self.sim.doCleanups)
        self.sim.setUp()
        self.sim.cli.write_text(f"#!{sys.executable} -IS\n" + sim.SIMULATOR + MOUNTS)
        self.sim.state.mkdir(mode=0o700)
        self.configure(True)
        self.command = self.sim.command
        self.project = self.sim.project
        self.instance = self.sim.home / "instance"
        self.plan = ["plan", self.sim.image, "--runtime", "apple",
                     "--project", self.project, "--service", "web"]
        self.volume_flags = ["--volume", "records", "--data-format", "sqlite3"]

    def configure(self, enabled):
        policy = dict(enabled=enabled, strategy="static", queue=dict(default_timeout_seconds=4))
        (self.sim.state / "config.json").write_text(json.dumps(dict(scheduler=policy)))

    def volume(self, action, *args, project=None, code=0):
        out = self.command("volume", action, project or self.project, *args, code=code)
        if code == 0:
            return json.loads(out)

    def create(self, name="records", project=None):
        created = self.volume("create", name, "--data-format", "sqlite3", project=project)
        self.assertEqual((created["name"], created["data_format"]), (name, "sqlite3"))
        self.assertTrue(created["id"])
        self.assertEqual(self.volume("inspect", name, project=project)["id"], created["id"])
        return created["id"]

    def start(self, *flags):
        review = json.loads(self.command(*self.plan, *flags))
        self.approve = ["--approve", review["approval"]]
        self.command("start", *self.sim.target, "--image", self.sim.image, *flags, *self.approve)
        self.sim.status("healthy")

    def remove(self):
        self.command("stop", *self.sim.target)
        self.command("rm", *self.sim.target, *self.approve)

    def folder(self, name="records"):
        scope = self.volume("inspect", name)["project"]
        return self.sim.state / "volumes" / scope / name

    def test_interrupted_restore_has_no_visible_volume_and_can_retry(self):
        self.create()
        folder = self.folder()
        source = folder / "data" / "pages"
        source.write_bytes(b"page" * 24576)
        backup = self.volume("backup", "records")["backup"]
        args = ["restore", self.project, backup, "retry", "--data-format", "sqlite3"]
        # Limit only this process. A write to the staged file must stop at 16 KiB.
        interrupt = """
import os, resource, signal, sys
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (16384, 16384))
os.execv(sys.argv[1], sys.argv[1:])
"""
        result = subprocess.run([sys.executable, "-IS", "-c", interrupt, sim.CLI,
                                 "container", "volume", *args], env=self.sim.env,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("File too large", result.stderr)
        self.assertEqual(list(folder.parent.iterdir()), [folder])
        self.assertEqual(source.read_bytes(), b"page" * 24576)
        self.volume("restore", *args[2:])
        self.assertEqual((self.folder("retry") / "data" / "pages").read_bytes(), source.read_bytes())

    def test_reject_damaged_backup_and_replaced_data_directory(self):
        self.create()
        folder = self.folder()
        data = folder / "data"
        source = data / "note"
        source.write_text("original")
        key = self.volume("backup", "records")["backup"]
        self.assertEqual(self.volume("backup", "records")["backup"], key)
        backup = self.sim.state / "backups" / folder.parent.name / key / "data" / "note"
        backup.write_text("tampered")
        self.volume("restore", key, "new", "--data-format", "sqlite3", code=1)
        self.assertEqual(list(folder.parent.iterdir()), [folder])
        self.assertEqual(source.read_text(), "original")
        data.rename(folder / "saved")
        data.mkdir(mode=0o700)
        self.volume("inspect", "records", code=1)
        self.command(*self.plan, *self.volume_flags, code=1)
        self.assertFalse(self.sim.calls.exists())

    def test_postgres_major_version_and_read_only_directories(self):
        flags = ["--data-format", "postgresql-16"]
        self.volume("create", "db", *flags)
        data = self.folder("db") / "data"
        version = data / "PG_VERSION"
        version.write_text("15\n")
        self.command(*self.plan, "--volume", "db", *flags, code=1)
        self.volume("backup", "db", code=1)
        version.write_text("16\n")
        nested = data / "tables"
        nested.mkdir()
        record = nested / "record"
        record.write_text("preserve")
        nested.chmod(0o500)
        try:
            self.volume("backup", "db", code=1)
            self.volume("rm-plan", "db", code=1)
            self.assertEqual(record.read_text(), "preserve")
            self.assertEqual(nested.stat().st_mode & 0o777, 0o500)
        finally:
            nested.chmod(0o700)
        self.command(*self.plan, "--volume", "db", *flags)
        self.volume("backup", "db")

    def test_postgres_cluster_in_its_own_folder(self):
        flags = ["--data-format", "postgresql-18"]
        self.volume("create", "db", *flags)
        cluster = self.folder("db") / "data/pgdata"
        cluster.mkdir(mode=0o700)
        self.volume("backup", "db", code=1)
        for version, code in (("17\n", 1), ("18\n", 0)):
            with self.subTest(version=version):
                (cluster / "PG_VERSION").write_text(version)
                self.command(*self.plan, "--volume", "db", *flags, code=code)
                self.volume("backup", "db", code=code)
        (cluster.parent / "PG_VERSION").write_text("17\n")
        self.volume("backup", "db", code=1)

    def test_replaced_source_denies_restart_but_permits_cleanup(self):
        assets = self.project / "assets"
        assets.mkdir()
        self.start("--source", "assets")
        assets.rename(self.project / "saved")
        assets.mkdir()
        self.command("restart", *self.sim.target, *self.approve, code=1)
        self.assertNotIn("stop", self.sim.events())
        self.sim.status("unknown")
        self.remove()

    def test_removal_reviews_every_file_and_preserves_backup(self):
        self.create()
        folder = self.folder()
        record = folder / "data" / "record"
        record.write_text("before")
        backup = self.volume("backup", "records")["backup"]
        approval = self.volume("rm-plan", "records")["approval"]
        args = ["rm", "records", "--approve", approval]
        extra = folder / "manual-export"
        extra.write_text("keep")
        self.volume(*args, code=1)
        self.assertEqual(extra.read_text(), "keep")
        extra.unlink()
        record.write_text("after")
        self.volume(*args, code=1)
        self.assertEqual(record.read_text(), "after")
        approval = self.volume("rm-plan", "records")["approval"]
        self.volume("rm", "records", "--approve", approval)
        self.assertFalse(folder.exists())
        self.volume("restore", backup, "recovered", "--data-format", "sqlite3")
        self.assertEqual((self.folder("recovered") / "data" / "record").read_text(), "before")

    def test_missing_registry_does_not_override_retained_claim(self):
        self.create()
        self.start(*self.volume_flags)
        registry, = (self.sim.state / "services").glob("*.json")
        saved = registry.with_suffix(".saved")
        registry.rename(saved)
        try:
            for op in ("backup", "rm-plan"):
                self.volume(op, "records", code=1)
        finally:
            saved.rename(registry)
        self.remove()

    def test_rejected_volume_mount_allows_never_started_cleanup(self):
        self.create()
        self.sim.mode.write_text("wrong-mount")
        self.sim.prepare(*self.volume_flags)
        self.command(*self.sim.start, code=1)
        self.assertNotIn("start", self.sim.events())
        self.command("rm", *self.sim.target, *self.sim.approve)
        self.volume("backup", "records")

    def mount(self, destination, mode):
        config = json.loads(self.instance.read_text())
        mount, = (m for m in config["mounts"] if m["destination"] == destination)
        self.assertEqual(mount["type"], {"virtiofs": {}})
        self.assertEqual(mount["options"], [mode])
        path = Path(mount["source"])
        self.assertTrue(path.is_absolute() and path.is_dir())
        self.assertEqual(path.resolve(), path)
        self.assertTrue(path.is_relative_to(self.sim.state if destination == "/data" else self.project))
        return path

    def test_sqlite_restart_detach_backup_and_restore_to_new_volume(self):
        original_id = self.create()
        self.start(*self.volume_flags)
        database = self.mount("/data", "rw") / "records.sqlite"
        seed(database)
        original = contents(database)
        self.assertEqual(original[0], [("ok",)])
        self.volume("backup", "records", code=1)
        self.command("restart", *self.sim.target, *self.approve)
        self.assertEqual(self.mount("/data", "rw"), database.parent)
        self.assertEqual(contents(database), original)
        self.command("stop", *self.sim.target)
        self.volume("backup", "records", code=1)
        self.command("rm", *self.sim.target, *self.approve)
        self.assertEqual(self.volume("inspect", "records")["id"], original_id)
        self.assertEqual(contents(database), original)

        backup = self.volume("backup", "records")["backup"]
        self.assertRegex(backup, r"^[0-9a-f]{64}$")
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("INSERT INTO items VALUES (3, 'after snapshot')")
        changed = contents(database)
        self.assertNotEqual(changed, original)
        self.volume("restore", backup, "records", "--data-format", "sqlite3", code=1)
        self.assertEqual(contents(database), changed)
        self.volume("restore", backup, "copy", "--data-format", "postgresql-16", code=1)
        self.volume("inspect", "copy", code=1)
        restored = self.volume("restore", backup, "copy", "--data-format", "sqlite3")
        self.assertNotEqual(restored["id"], original_id)
        self.start("--volume", "copy", "--data-format", "sqlite3")
        copy = self.mount("/data", "rw") / database.name
        self.assertFalse(copy.samefile(database))
        self.assertEqual(contents(copy), original)
        with closing(sqlite3.connect(copy)) as db, self.assertRaises(sqlite3.IntegrityError), db:
            db.execute("BEGIN")
            db.execute("ALTER TABLE items ADD COLUMN note TEXT")
            db.execute("INSERT INTO migrations VALUES (2, 'note')")
            db.execute("INSERT INTO items (id, label) VALUES (3, 'one')")
        self.assertEqual(contents(copy), original)
        self.assertEqual(contents(database), changed)
        self.remove()

    def test_volume_requires_matching_approval_format_and_scheduler(self):
        self.create()
        self.create("other")
        self.command(*self.plan, "--volume", "records", "--data-format", "postgresql-16", code=1)
        self.sim.prepare(*self.volume_flags)
        changed = self.sim.start.copy()
        changed[changed.index("records")] = "other"
        self.command(*changed, code=1)
        self.configure(False)
        self.command(*self.sim.start, code=1)
        self.assertFalse(self.sim.calls.exists())
        self.configure(True)
        self.command(*self.sim.start)
        self.approve = self.sim.approve
        self.remove()

    def test_backup_cannot_cross_checkout_boundaries(self):
        original_id = self.create()
        other = self.sim.home / "other"
        other.mkdir()
        self.volume("inspect", "records", project=other, code=1)
        self.assertNotEqual(self.create(project=other), original_id)
        backup = self.volume("backup", "records")["backup"]
        self.volume("restore", backup, "copy", "--data-format", "sqlite3", project=other, code=1)
        self.volume("inspect", "copy", project=other, code=1)
        self.assertFalse(self.sim.calls.exists())

    def test_source_rejects_escape_and_replacement_after_review(self):
        assets = self.project / "assets"
        assets.mkdir()
        outside = self.sim.home / "outside"
        outside.mkdir()
        (self.project / "link").symlink_to(outside, target_is_directory=True)
        for path in ("../outside", str(outside), "link"):
            with self.subTest(path=path):
                self.command(*self.plan, "--source", path, code=1)
        self.sim.prepare("--source", "assets")
        assets.rename(self.project / "previous")
        assets.symlink_to(outside, target_is_directory=True)
        self.command(*self.sim.start, code=1)
        self.assertFalse(self.sim.calls.exists())

    def test_refuse_runtime_that_changes_source_to_writable(self):
        assets = self.project / "assets"
        assets.mkdir()
        self.create()
        self.start(*self.volume_flags, "--source", "assets")
        self.assertEqual(self.mount("/source", "ro"), assets)
        self.mount("/data", "rw")
        original = self.instance.read_text()
        changed = json.loads(original)
        mount, = (m for m in changed["mounts"] if m["destination"] == "/source")
        mount["options"] = ["rw"]
        self.instance.write_text(json.dumps(changed))
        self.sim.status("unknown")
        self.command("restart", *self.sim.target, *self.approve, code=1)
        self.assertNotIn("stop", self.sim.events())
        self.instance.write_text(original)
        self.remove()

    def test_service_from_an_earlier_release_keeps_its_volume(self):
        self.create()
        self.start(*self.volume_flags)
        self.command("stop", *self.sim.target)
        registry, = (self.sim.state / "services").glob("*.json")
        text = registry.read_text()
        current, = json.loads(text)["services"]["web"]["resources"]
        legacy = hashlib.sha256(b"volume\0records").hexdigest()
        self.assertNotEqual(current, legacy)
        registry.write_text(text.replace(current, legacy))
        self.assertIn("web", self.command("ps", self.project))
        self.volume("backup", "records", code=1)

        flags = ["plan", self.sim.image, "--runtime", "apple", "--project", self.project,
                 "--service", "second", *self.volume_flags]
        approval = json.loads(self.command(*flags))["approval"]
        self.command("start", self.project, "second", "--image", self.sim.image, *self.volume_flags,
                     "--approve", approval, code=1)
        self.assertNotIn("second", self.command("ps", self.project))
        registry.write_text(text)
        self.command("rm", *self.sim.target, *self.approve)

    def test_link_inside_volume_blocks_snapshot_and_leaves_source_intact(self):
        self.create()
        self.start(*self.volume_flags)
        data = self.mount("/data", "rw")
        self.remove()
        outside = self.sim.home / "outside"
        outside.write_text("unchanged")
        (data / "link").symlink_to(outside)
        self.volume("backup", "records", code=1)
        self.assertEqual(outside.read_text(), "unchanged")
        self.assertTrue((data / "link").is_symlink())
        (data / "link").unlink()
        self.assertRegex(self.volume("backup", "records")["backup"], r"^[0-9a-f]{64}$")


if __name__ == "__main__":
    unittest.main()
