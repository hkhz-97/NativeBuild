"""NB-17. Kill one controller and check that history and its worker stay correct."""
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
BINARY = str(Path(os.environ.get("CARGO_TARGET_DIR", ROOT / "target")).resolve() / "release/nativebuild")


class Crash(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.env = dict(HOME=str(self.work), NATIVEBUILD_HOME=str(self.work / "state"),
                        PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin")

    def start(self, name):
        app = shutil.copytree(ROOT / "fixtures/sqlite-web", self.work / name, ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
        marker = self.work / f"{name}.pid"
        (app / "check.mjs").write_text("import fs from 'node:fs';fs.writeFileSync(" + json.dumps(str(marker))
                                       + ",String(process.pid));setInterval(()=>{},1000)")
        approval = self.call("inspect", app)["tasks"]["test"]["approval"]
        run = subprocess.Popen([BINARY, "run", app, "test", "--approve", approval], env=self.env, cwd=self.work,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(run.stdout.close)
        self.addCleanup(run.wait)
        self.addCleanup(self.stop, run.pid)
        deadline = time.monotonic() + 15
        while not marker.is_file() or not marker.read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        worker = int(marker.read_text())
        self.addCleanup(self.stop, worker)
        return app, run, worker

    @staticmethod
    def stop(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def call(self, *args):
        return json.loads(subprocess.check_output([BINARY, *map(str, args)], env=self.env, cwd=self.work))

    def test_dead_controller(self):
        crashed, run, worker = self.start("crashed")
        run.kill()
        run.wait()
        os.kill(worker, 0)
        row, = self.call("history", crashed)
        self.assertEqual((row["status"], row["details"]["interrupted"], row["exit_code"]), ("failed", True, None))
        # Recovery reports the run. It never signals a process it cannot prove it owns.
        os.kill(worker, 0)
        self.assertEqual(self.call("history", crashed), [row])

    def test_two_projects(self):
        """One project crashes. The other keeps its preview, and the crashed one runs again."""
        app, run, worker = self.start("crashed")
        other = shutil.copytree(ROOT / "fixtures/sqlite-web", self.work / "other", ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
        run.kill()
        run.wait()
        self.stop(worker)
        approval = self.call("inspect", other)["tasks"]["preview"]["approval"]
        preview = subprocess.Popen([BINARY, "run", other, "preview", "--approve", approval], env=self.env, cwd=self.work,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.addCleanup(preview.stderr.close)
        self.addCleanup(preview.wait)
        self.addCleanup(preview.terminate)
        url = next(line for line in preview.stderr if "http://127.0.0.1:" in line)
        url = "http://127.0.0.1:" + url.split("http://127.0.0.1:")[1].split("/")[0].split()[0]
        self.assertEqual([row["status"] for row in self.call("history", app)], ["failed"])
        self.assertEqual([row["status"] for row in self.call("history", other)], ["running"])
        with urllib.request.urlopen(url, timeout=5) as reply:
            self.assertEqual(reply.status, 200)

    def test_database_check(self):
        """Kill the controller while it runs the SQLite journey, then repeat the full check."""
        app = shutil.copytree(ROOT / "fixtures/sqlite-web", self.work / "database", ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
        saved = app / "saved.sqlite"
        with sqlite3.connect(saved) as db:
            db.execute("create table kept(id integer)")
        before = saved.read_bytes()
        tasks = self.call("inspect", app)["tasks"]
        for _ in range(5):
            run = subprocess.Popen([BINARY, "run", app, "journey", "--approve", tasks["journey"]["approval"]], env=self.env,
                                   cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            run.stdout.readline()
            run.kill()
            run.communicate()
            row = self.call("history", app)[0]
            if row["status"] == "failed":
                break
        self.assertEqual((row["status"], row["details"].get("interrupted"), row["checks"]["database"]), ("failed", True, "failed"))
        subprocess.run([BINARY, "run", app, "verify", "--approve", tasks["verify"]["approval"]], env=self.env, cwd=self.work,
                       check=True, capture_output=True, timeout=60)
        self.assertEqual(self.call("history", app)[0]["status"], "passed")
        self.assertEqual(saved.read_bytes(), before)

    @unittest.skipUnless(shutil.which("postgres"), "requires PostgreSQL 18 on PATH and access to the npm registry")
    def test_postgres(self):
        """Kill the controller during a PostgreSQL test. The next command retires only its database."""
        app = shutil.copytree(ROOT / "fixtures/postgres-suite", self.work / "postgres", ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
        script, marker = app / "integration.mjs", self.work / "database.json"
        original = script.read_text()
        env = dict(self.env, PATH=f"{Path(shutil.which('postgres')).parent}:{self.env['PATH']}")

        def start():
            tasks = json.loads(subprocess.check_output([BINARY, "inspect", app], env=env))["tasks"]
            return subprocess.Popen([BINARY, "run", app, "integration", "--approve", tasks["integration"]["approval"]], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        script.write_text("import fs from 'node:fs';const out=" + json.dumps(str(marker)) + ";fs.writeFileSync(out+'.new',"
                          "JSON.stringify([process.pid,process.env.PGHOST]));fs.renameSync(out+'.new',out);setInterval(()=>{},1000)")
        run = start()
        self.addCleanup(run.wait)
        self.addCleanup(run.kill)
        deadline = time.monotonic() + 90
        while not marker.is_file():
            self.assertIsNone(run.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.05)
        worker, home = json.loads(marker.read_text())
        server = int((Path(home) / "data/postmaster.pid").read_text().split()[0])
        self.addCleanup(self.stop, server)
        self.addCleanup(self.stop, worker)
        self.call("history", app)
        self.assertTrue(Path(home).is_dir(), "A live controller keeps its database")
        run.kill()
        run.wait()
        self.assertEqual(self.call("history", app)[0]["status"], "failed")
        self.stop(worker)
        deadline = time.monotonic() + 130
        while subprocess.run(["ps", "-p", str(server)], stdout=subprocess.DEVNULL).returncode == 0:
            self.assertLess(time.monotonic(), deadline, "The server kept running without its data")
            time.sleep(.5)
        self.call("history", app)
        self.assertFalse(Path(home).exists())
        script.write_text(original)
        self.assertEqual(start().wait(timeout=120), 0)
        self.assertEqual(self.call("history", app)[0]["checks"]["database"], "passed")

    def test_worker_export(self):
        """Kill the controller while its image worker writes. Nothing appears at the final path."""
        tools, output, marker = self.work / "tools", self.work / "output", self.work / "worker.pid"
        deleted = self.work / "deleted"
        tools.mkdir()
        output.mkdir()
        worker = tools / "container"
        worker.write_text(f"#!/bin/sh\ncase \"$1\" in build) echo $$ > '{marker}'; exec sleep 60 ;; image) echo \"$4\" >> '{deleted}' ;; *) echo '[]' ;; esac\n")
        worker.chmod(0o700)
        env = dict(self.env, PATH=f"{tools}:{self.env['PATH']}")
        source = ROOT / "fixtures/sqlite-web"
        flags = ["--mode", "auto", "--target", "runtime", "--worker", "apple"]
        plan = json.loads(subprocess.check_output([BINARY, "explain", source, "linux/arm64", *flags], env=env))
        run = subprocess.Popen([BINARY, "build", source, "linux/arm64", output / "image", *flags, "--approve", plan["approval"]],
                               env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 15
        while not marker.is_file() or not marker.read_text().strip():
            self.assertIsNone(run.poll())
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        self.addCleanup(self.stop, int(marker.read_text()))
        run.kill()
        run.wait()
        self.assertFalse((output / "image").exists())
        stage, = output.iterdir()
        record, = (self.work / "state/exports").iterdir()
        again = [BINARY, "build", source, "linux/arm64", output / "again", *flags, "--approve", plan["approval"]]

        def retry():
            """The stand-in builds nothing, so end it and let the build fail after its cleanup."""
            marker.unlink()
            run = subprocess.Popen(again, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 15
            while not marker.is_file() or not marker.read_text().strip():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.02)
            pid = int(marker.read_text())
            left = stage.exists(), record.exists(), deleted.is_file() and record.name in deleted.read_text()
            self.stop(pid)
            self.assertNotEqual(run.wait(30), 0)
            return left

        worker = int(marker.read_text())
        self.assertEqual(retry(), (True, True, False), "A worker that survives keeps its files")
        self.stop(worker)
        self.assertEqual(retry(), (False, False, True))
        self.assertEqual(list(output.iterdir()), [])
        subprocess.run([BINARY, "build", ROOT / "example", "linux/arm64", output / "image"], env=env, check=True, capture_output=True, timeout=60)
        subprocess.run([BINARY, "verify-image", output / "image", "linux/arm64"], env=env, check=True, capture_output=True)

    def test_live_controller(self):
        app, _, _ = self.start("live")
        row, = self.call("history", app)
        self.assertEqual((row["status"], row["details"]), ("running", {}))


class Storage(unittest.TestCase):
    def test_full_disk_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            env = dict(HOME=str(work), NATIVEBUILD_HOME=str(work / "state"), PATH="/usr/bin:/bin")
            source = shutil.copytree(ROOT / "example", work / "source")
            recipe = (source / "Dockerfile").read_text()
            asset = next(path for path in source.rglob("*") if path.is_file() and path.name != "Dockerfile" and path.name in recipe)
            volume = work / "small"
            subprocess.check_call(["hdiutil", "create", "-quiet", "-size", "8m", "-fs", "APFS", "-volname", "small", work / "small.dmg"])
            subprocess.check_call(["hdiutil", "attach", "-quiet", "-nobrowse", "-mountpoint", volume, work / "small.dmg"])
            try:
                command = [BINARY, "build", source, "linux/arm64", volume / "image"]
                original = asset.read_bytes()
                asset.write_bytes(os.urandom(16 << 20))
                failed = subprocess.run(command, env=env, capture_output=True, text=True)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("No space left", failed.stderr)
                self.assertEqual([path.name for path in volume.iterdir() if path.name[:1] != "." or path.name.startswith(".tmp")], [])
                asset.write_bytes(original)
                subprocess.run(command, env=env, check=True, capture_output=True)
                subprocess.run([BINARY, "verify-image", volume / "image", "linux/arm64"], env=env, check=True, capture_output=True)
            finally:
                subprocess.check_call(["hdiutil", "detach", "-quiet", "-force", volume])


def measure():
    """Time history on 1,000 stored runs, with none and with 50 to recover."""
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp).resolve()
        env = dict(HOME=str(work), NATIVEBUILD_HOME=str(work / "state"), PATH="/usr/bin:/bin")
        command = [BINARY, "history", str(ROOT / "example")]
        subprocess.check_output(command, env=env)
        db = sqlite3.connect(work / "state/timeline.sqlite3")
        owner = json.dumps(dict(owner=dict(pid=2 ** 30, started_us=1)))
        db.executemany("INSERT INTO runs(project,source_hash,task,started_at_ms,status,details) VALUES('p','h','test',1,'passed',?)", [(owner,)] * 1000)
        db.commit()
        result = {}
        for name, count in (("none", 0), ("recover_50", 50)):
            times = []
            for _ in range(20):
                db.execute("UPDATE runs SET status='passed'")
                db.execute("UPDATE runs SET status='running' WHERE run_id<=?", (count,))
                db.commit()
                start = time.perf_counter()
                subprocess.check_output(command, env=env)
                times.append((time.perf_counter() - start) * 1000)
            if db.execute("SELECT count(*) FROM runs WHERE status='running'").fetchone() != (0,):
                raise ValueError("A run was not recovered")
            result[name] = [round(f(times), 2) for f in (min, statistics.median, max)]
        db.close()
        print(json.dumps(dict(runs=1000, samples=20, milliseconds_low_median_peak=result)))


if __name__ == "__main__":
    measure() if sys.argv[1:] == ["--measure"] else unittest.main()
