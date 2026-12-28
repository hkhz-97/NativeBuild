from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import measure_sustained as trial


class SustainedTests(unittest.TestCase):
    def test_upgrade_must_preserve_actual_runs_and_drain_every_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            with closing(sqlite3.connect(home / "timeline.sqlite3", isolation_level=None)) as db:
                db.executescript("""
                    PRAGMA user_version=2;
                    CREATE TABLE runs(run_id INTEGER PRIMARY KEY, status TEXT, details TEXT);
                    INSERT INTO runs(status) VALUES ('passed'), ('passed'), ('passed');
                """)
                seed = trial.timeline(home, 2, 1)
                with self.assertRaisesRegex(trial.mixed.InvalidTrial, "schema"):
                    trial.timeline(home, 3, 1)
                db.executescript("""
                    PRAGMA user_version=3;
                    CREATE TABLE scheduler_tasks(id INTEGER);
                    INSERT INTO runs(status) SELECT status FROM runs;
                """)
                self.assertEqual(trial.timeline(home, 3, 2, seed), seed)
                db.execute("INSERT INTO scheduler_tasks VALUES (1)")
                with self.assertRaisesRegex(trial.mixed.InvalidTrial, "requests"):
                    trial.timeline(home, 3, 2, seed)
                db.execute("DELETE FROM scheduler_tasks")
                db.execute("UPDATE runs SET details='changed' WHERE run_id=1")
                with self.assertRaisesRegex(trial.mixed.InvalidTrial, "legacy"):
                    trial.timeline(home, 3, 2, seed)
                db.execute("UPDATE runs SET status='failed' WHERE run_id=5")
                with self.assertRaisesRegex(trial.mixed.InvalidTrial, "history"):
                    trial.timeline(home, 3, 2, seed)

    def test_rotation_keeps_approvals_attached_and_history_in_project_order(self):
        inputs = [(Path(name), None, None) for name in ("left", "right", "web")]
        plan = (["a", "b", "c"], [1, 2, 3], {})
        events = [dict(queue_ms=i) for i in range(3)]
        with patch.object(trial, "host"), patch.object(trial.mixed, "run", return_value={}) as run, \
                patch.object(trial, "admissions", return_value=events) as reads, \
                patch.object(trial, "timeline") as check:
            row = trial.batch("binary", "home", inputs, ("static", plan, ["seed"]), 2)
            self.assertEqual(run.call_args.args[3:], ([inputs[2], *inputs[:2]], (["c", "a", "b"], [3, 1, 2], {})))
            reads.assert_called_once_with("binary", {}, inputs, "static", 3)
            check.assert_called_once_with("home", 3, 4, ["seed"])
            self.assertEqual(row["first_project"], "web")
            self.assertEqual([a["project"] for a in row["admissions"]], ["left", "right", "web"])
            events[0]["queue_ms"] = -1
            with self.assertRaisesRegex(trial.mixed.InvalidTrial, "wait"):
                trial.batch("binary", "home", inputs, ("static", plan, ()), 0)

    def test_interruption_preserves_last_private_incomplete_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            output = work / "progress.json"
            args = SimpleNamespace(output=output, binary="current", legacy="previous", seconds=5, interval=3,
                                   strategy=None)
            report = dict(verdict="incomplete")
            plans = dict.fromkeys(("clean_static", "upgraded_static", "clean_adaptive", "upgraded_adaptive"))
            order = []
            now = 0

            def advance(delay):
                nonlocal now
                now += delay

            def run(_, home, inputs, plan, index):
                if index == 2:
                    raise KeyboardInterrupt
                order.append(home.name)
                advance(0.1)
                return {}

            with patch.object(trial.subprocess, "check_output", return_value="26"), \
                    patch.object(trial.mixed, "projects"), patch.object(trial, "prepare", return_value=plans), \
                    patch.object(trial, "baseline", return_value=dict(matching_processes=0)), \
                    patch.object(trial, "batch", side_effect=run), patch.object(trial.time, "sleep", advance), \
                    patch.object(trial.time, "monotonic", lambda: now), self.assertRaises(KeyboardInterrupt):
                trial.compare(args, work, report)
            saved = json.loads(output.read_text())
            self.assertEqual(order, [*plans, *reversed(plans)])
            self.assertEqual(saved["completed_rounds"], 2)
            self.assertEqual(saved["verdict"], "incomplete")
            self.assertEqual(saved["runs"]["upgraded_adaptive"][1]["start_s"], 3)
            self.assertEqual(output.stat().st_mode & 0o077, 0)

    def test_cli_preserves_existing_reports_and_never_qualifies_short_or_failed_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            old, new, output = (work / name for name in ("old", "new", "report"))
            old.write_text("legacy")
            new.write_text("current")
            args = ["driver", "--binary", str(new), "--legacy", str(old), "--output", str(output)]
            with patch.object(trial.sys, "platform", "darwin"), patch.object(trial, "compare") as run, \
                    redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
                for bad in ("0", "nan", "-1", "inf"):
                    with patch.object(trial.sys, "argv", [*args, "--interval", bad]), self.assertRaises(SystemExit):
                        trial.main()
                run.assert_not_called()
                with patch.object(trial.sys, "argv", [*args, "--seconds", "3"]):
                    self.assertEqual(trial.main(), 0)
                    self.assertEqual(json.loads(output.read_text())["verdict"], "smoke")
                output.unlink()
                with patch.object(trial.sys, "argv", [*args, "--strategy", "static"]):
                    self.assertEqual(trial.main(), 0)
                    self.assertEqual(json.loads(output.read_text())["verdict"], "partial")
                output.unlink()
                with patch.object(trial.sys, "argv", [*args, "--interval", "3600"]):
                    self.assertEqual(trial.main(), 0)
                    self.assertEqual(json.loads(output.read_text())["verdict"], "smoke")
                with patch.object(trial.sys, "argv", args):
                    with self.assertRaises(SystemExit):
                        trial.main()
                    self.assertEqual(json.loads(output.read_text())["verdict"], "smoke")
                    output.unlink()
                    run.side_effect = ValueError("private output")
                    self.assertEqual(trial.main(), 1)
                    failed = json.loads(output.read_text())
                    self.assertEqual((failed["verdict"], failed["failure"]), ("invalid", "ValueError"))


if __name__ == "__main__":
    unittest.main()
