"""NB-66. Volume data, backups and separately approved removal over MCP."""
import json
import shutil
import sqlite3
import unittest

from simulated import Simulated
import check_volume_offline as storage


class Volumes(Simulated):
    def setUp(self):
        self.vol = storage.VolumeChecks()
        self.addCleanup(self.vol.doCleanups)
        self.vol.setUp()
        self.sim = self.vol.sim
        self.project = str(self.sim.project)
        self.other = self.sim.home / "other"
        self.other.mkdir()
        self.service = dict(project=self.project, name="web")
        self.records = dict(project=self.project, name="records")
        self.format = dict(data_format="sqlite3")
        self.attach(self.sim.home, [self.sim.project, self.sim.home / "layout", self.other])

    def create(self):
        job = self.submit("volume_create", **self.records, **self.format)
        self.assertFalse((self.sim.state / "volumes").exists())
        return self.finish(job)["result"]["volume"]

    def database(self, name="records"):
        return self.vol.folder(name) / "data/records.sqlite"

    def test_backup_restore_and_removal(self):
        created = self.create()
        self.assertEqual(self.read("volume_inspect", **self.records)["volume"], created)
        storage.seed(self.database())
        rows = storage.contents(self.database())
        attached = dict(image=self.sim.image, volume="records", **self.format)
        job = self.submit("start", **attached, **self.service)
        self.assertIn("/data", json.dumps(job["review"]["plan"]["isolation"]))
        self.finish(job)

        # An attached volume can be read, but not copied or removed.
        self.assertIn("must be detached", self.change("volume_backup", "failed", **self.records)["message"])
        for action in ("volume_rm_plan", "volume_rm"):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, "Removal refused"):
                (self.read if action.endswith("plan") else self.submit)(action, **self.records)
        self.change("stop", **self.service)
        self.change("rm", **self.service)
        self.assertEqual(storage.contents(self.database()), rows)

        job = self.submit("volume_backup", **self.records)
        self.assertIn("shares its failure risk", job["review"]["risk"])
        backup = self.finish(job)["result"]["volume"]["backup"]
        restore = dict(project=self.project, backup=backup)
        for args in (dict(name="records", data_format="sqlite3"), dict(name="copy", data_format="files"),
                     dict(name="copy", data_format="sqlite3", backup="0" * 64),
                     dict(name="copy", data_format="sqlite3", project=str(self.other))):
            with self.subTest(args=args):
                self.change("volume_restore", "failed", **{**restore, **args})
        copy = self.change("volume_restore", name="copy", **restore, **self.format)["volume"]
        self.assertEqual((copy["restored_from"], copy["data_format"]), (backup, "sqlite3"))
        self.assertEqual(storage.contents(self.database("copy")), rows)

        target = dict(project=self.project, name="copy")
        plan = self.read("volume_rm_plan", **target)["plan"]
        self.assertEqual((plan["volume"]["name"], plan["keep_backups"]), ("copy", True))
        job = self.submit("volume_rm", **target)
        self.assertEqual((job["review"]["permanent"], job["review"]["plan"]), (True, plan))
        with sqlite3.connect(self.database("copy")) as db:
            db.execute("create table later (id integer)")
        self.assertEqual(self.finish(job)["status"], "stale")
        self.assertTrue(self.database("copy").exists())
        self.assertEqual(self.finish(self.submit("volume_rm", **target), False)["status"], "refused")
        removed = self.change("volume_rm", **target)
        self.assertEqual(removed["volume"], {"name": "copy", "state": "removed"})
        with self.assertRaises(ValueError):
            self.read("volume_inspect", **target)
        # Only the approved copy is gone. The backup can still be restored.
        self.assertEqual(storage.contents(self.database()), rows)
        self.change("volume_restore", name="again", **restore, **self.format)
        self.assertEqual(storage.contents(self.database("again")), rows)

    def test_attached_settings(self):
        self.create()
        source = self.sim.project / "assets"
        source.mkdir()
        settings = dict(volume="records", source="assets", **self.format)
        plan = self.read("plan", image=self.sim.image, runtime="apple", project=self.project, service="web", **settings)["plan"]
        job = self.submit("start", image=self.sim.image, **settings, **self.service)
        self.assertEqual(job["review"]["plan"], plan)
        mounts = json.dumps(plan["isolation"])
        self.assertIn("/source", mounts)
        self.assertNotIn(str(source), mounts)
        self.assertEqual(self.finish(job)["status"], "passed")
        for args in (dict(settings, source="../other"), dict(settings, source=str(source)),
                     dict(settings, data_format="files"), dict(settings, volume="missing")):
            with self.subTest(args=args):
                self.refused("start", "plan refused", image=self.sim.image, project=self.project, name="copy", **args)

    def test_needs_the_scheduler(self):
        """The reason is known before the host is asked, also for a saved service."""
        self.create()
        first = dict(image=self.sim.image, volume="records", **self.format, **self.service)
        self.vol.configure(False)
        self.refused("start", "scheduler.enabled", **first)
        self.vol.configure(True)
        self.change("start", **first)
        self.change("stop", **self.service)
        self.vol.configure(False)
        for action in ("start", "restart"):
            with self.subTest(action=action):
                self.refused(action, "scheduler.enabled", **self.service)

    def test_identity(self):
        self.create()
        with self.assertRaises(ValueError):
            self.read("volume_inspect", project=str(self.other), name="records")
        self.change("volume_create", "failed", **self.records, **self.format)
        job = self.submit("volume_rm", **self.records)
        folder = self.vol.folder()
        data = folder / "data"
        shutil.move(str(data), str(folder / "old"))
        shutil.copytree(folder / "old", data)
        self.assertIn(self.finish(job)["status"], ("stale", "refused"))
        self.assertTrue(data.exists())
        self.refused("volume_backup", "Volume unavailable", **self.records)

    def test_inputs(self):
        for args in (dict(data_format="mysql"), dict(data_format="postgresql-9"), dict(name="Upper")):
            with self.subTest(args=args):
                self.change("volume_create", "failed", **{**self.records, **self.format, **args})
        for name in ("../x", "--data-format", "a/b"):
            with self.subTest(name=name):
                self.refused("volume_create", project=self.project, name=name, **self.format)
        self.change("volume_create", project=self.project, name="pg", data_format="postgresql-18")
        self.change("volume_create", project=self.project, name="plain", data_format="files")
        self.assertEqual(self.submit("volume_rm", self.review_only(), project=self.project, name="plain")["status"],
                         "review_only")
        self.invalid("volume_rm", approve="0" * 64, **self.records)


if __name__ == "__main__":
    unittest.main()
