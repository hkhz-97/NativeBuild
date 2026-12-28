"""Offline controls for the paired image driver. Never launch a builder."""
import hashlib
import os
from pathlib import Path
import random
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

import check_image_cancel as cancel
import measure_images as bench


class ImageWorkerTests(unittest.TestCase):
    def test_completed_transfers_include_scoped_names_and_elapsed_time(self):
        key = "a" * 32
        log = (f"#3 transferring direct-context-{key}: 159B done\n"
               f"#5 transferring nb-context-{key}: 25.94kB 0.1s done\n"
               f"#6 transferring nb-dockerfile-{key}: 713B done\n"
               "#7 transferring context: 8.22kB\n"
               "#7 transferring context: 1.01MB 2.0s done\n")
        self.assertEqual(bench.context_transfers(log), ["159B", "25.94kB", "1.01MB"])

    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name).resolve()
        self.program = self.home / "container"
        self.program.write_bytes(b"worker")
        self.program.chmod(0o755)
        st = self.program.stat()
        self.identity = dict(cli=dict(path=str(self.program), device=st.st_dev, inode=st.st_ino,
                                      size=st.st_size, mtime=list(divmod(st.st_mtime_ns, 10**9)),
                                      ctime=list(divmod(st.st_ctime_ns, 10**9))))
        store = self.home / "store"
        store.mkdir()
        self.alias = self.home / "home"
        self.alias.symlink_to(store)
        st = store.stat()
        self.identity["home"] = dict(path=str(store), device=st.st_dev, inode=st.st_ino)
        self.env = dict(HOME=str(self.alias), DOCKER_CONFIG=str(self.home))

    def compare(self, name, edit, scenario, stale=None):
        self.copies = []
        worker = bench.Worker("apple", None, scenario)

        def review(source, env):
            data = (source / edit).read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            return dict(worker_identity=self.identity, approval="a" * 64 if stale == "approval" else digest,
                        context=dict(files=[edit], bytes=len(data),
                                     digest="b" * 64 if stale == "digest" else digest))

        def build(side, worker, source, plan, *args):
            target = source / edit
            self.copies.append((side, target.read_bytes(), target.stat().st_mtime_ns, plan["approval"]))
            return dict(manifest_digest=plan["approval"], fixture_digest=plan["approval"],
                        verified_ms=10, export_ms=8)

        with patch.object(bench.Worker, "review", side_effect=review), patch.object(bench, "build", build), \
                patch.object(bench, "host_memory"):
            return bench.compare(name, edit, SimpleNamespace(seed=42, runs=2), worker, self.home,
                                 self.env, random.Random(42), self.identity)

    def test_preserved_edits_change_only_contents_on_both_routes(self):
        for name, edit in (("sqlite-web", "app.js"), ("postgres-suite", "total.mjs")):
            with self.subTest(name=name):
                result = self.compare(name, edit, "preserved")
                self.assertEqual(len(self.copies), 6)
                self.assertEqual(len({len(x[1]) for x in self.copies}), 1)
                self.assertEqual(len({x[2] for x in self.copies}), 1)
                self.assertEqual(len({x[1] for x in self.copies}), 3)
                self.assertEqual(len({x[3] for x in self.copies}), 3)
                self.assertEqual({row["first"] for row in result["samples"]}, {"direct", "native"})
                for a, b in zip(self.copies[::2], self.copies[1::2]):
                    self.assertEqual(a[1:], b[1:])
                    self.assertNotEqual(a[0], b[0])

    def test_ordinary_edit_keeps_initial_source_unmodified(self):
        self.compare("sqlite-web", "app.js", "edited")
        self.assertEqual(self.copies[0][1], (bench.ROOT / "fixtures/sqlite-web/app.js").read_bytes())
        self.assertGreater(len(self.copies[2][1]), len(self.copies[0][1]))

    def test_repeated_approval_or_digest_blocks_export(self):
        for name, edit, stale in (("sqlite-web", "app.js", "approval"), ("postgres-suite", "total.mjs", "digest")):
            with self.subTest(stale=stale), self.assertRaisesRegex(ValueError, "fresh"):
                self.compare(name, edit, "preserved", stale)
            self.assertLessEqual(len(self.copies), 2)

    def test_refuse_an_edit_if_timestamp_restoration_failed(self):
        target = self.home / "app.js"
        target.write_bytes(b"test")
        os.utime(target, ns=(0, 0))
        with patch.object(bench.os, "utime"), self.assertRaisesRegex(ValueError, "timestamp"):
            bench.write_edit(target, b"test", 42, 0, preserve=True)

    def task(self, side):
        worker = bench.Worker("apple", None, "warm")
        plan = dict(worker_identity=self.identity, approval="d" * 64)
        return bench.build(side, worker, self.home / "sqlite-web", plan, self.home, self.env, None)

    def test_replaced_executable_is_rejected_before_launch(self):
        before = self.program.stat()
        replacement = self.home / "other"
        replacement.write_bytes(b"edited")
        replacement.chmod(0o755)
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(self.program)
        with patch.object(bench, "run") as run:
            with self.assertRaisesRegex(ValueError, "executable"):
                self.task("direct")
            run.assert_not_called()

    def test_direct_apple_rechecks_home_before_each_command(self):
        store = self.home / "store"
        for phase in ("build", "save", "delete"):
            commands = []

            def execute(argv, env, *args, **kwargs):
                self.assertEqual(env["HOME"], str(store))
                commands.append(argv[1] if argv[1] == "build" else argv[2])
                if phase == "save" or commands[-1] == "save":
                    self.alias.unlink()
                    self.alias.symlink_to(self.home)
                return "", "", 1

            self.alias.unlink()
            self.alias.symlink_to(self.home if phase == "build" else store)
            with self.subTest(phase=phase), patch.object(bench, "run", execute), \
                    self.assertRaisesRegex(ValueError, "home"):
                self.task("direct")
            stages = ["build", "save", "delete"]
            self.assertEqual(commands, stages[:stages.index(phase)])

    def test_direct_apple_rejects_replaced_home_directory(self):
        store = self.home / "store"
        store.rename(self.home / "old")
        store.mkdir()
        with patch.object(bench, "run") as run, self.assertRaisesRegex(ValueError, "home"):
            self.task("direct")
        run.assert_not_called()

    def test_save_and_delete_failures_keep_both_phases_private(self):
        failure = subprocess.CalledProcessError(7, "/private/path", stderr="hidden")
        with patch.object(bench, "run", side_effect=[("", "", 1), failure, failure]) as run, \
                self.assertRaises(bench.BuildFailure) as error:
            self.task("direct")
        self.assertEqual([cmd.args[1]["HOME"] for cmd in run.call_args_list], [str(self.home / "store")] * 3)
        self.assertIn("phase=save exit=7", str(error.exception))
        self.assertIn("phase=cleanup exit=7", str(error.exception))
        self.assertNotIn("/private", str(error.exception))
        self.assertNotIn("hidden", str(error.exception))

    def test_failure_messages_identify_the_phase_without_worker_output(self):
        ok = subprocess.CompletedProcess([], 0, "", "")
        failed = subprocess.CompletedProcess([], 7, "private output", "private error")
        for side, phase in (("direct", "export"), ("direct", "save"), ("direct", "cleanup"),
                            ("direct", "verify-image"), ("native", "build")):
            output = self.home / "image.tar"
            output.unlink(missing_ok=True)

            def execute(argv, **kwargs):
                if argv[1] == "image":
                    operation = "save" if argv[2] == "save" else "cleanup"
                elif argv[1] == "build" and side == "direct":
                    operation = "export"
                else:
                    operation = argv[1]
                if operation == phase:
                    return failed
                if operation == "save":
                    output.touch()
                return ok

            with self.subTest(phase=phase), patch.object(bench.sys, "platform", "linux"), \
                    patch.object(bench.subprocess, "run", side_effect=execute), self.assertRaises(RuntimeError) as err:
                self.task(side)
            message = str(err.exception)
            for value in ("sqlite-web", "warm", "apple", side, phase, "exit=7"):
                self.assertIn(value, message)
            self.assertNotIn("private", message)
            self.assertNotIn("/", message)

    def test_export_timeout_and_unavailable_worker_hide_command_paths(self):
        for error, status in ((subprocess.TimeoutExpired(["/private/tool"], 300), "timeout"),
                              (FileNotFoundError("/private/tool"), "unavailable")):
            with self.subTest(status=status), patch.object(bench, "run", side_effect=[error, ("", "", 0)]), \
                    self.assertRaisesRegex(RuntimeError, f"phase=export exit={status}") as err:
                self.task("direct")
            self.assertNotIn("/private", str(err.exception))


class ImageCancellationTests(unittest.TestCase):
    def test_cancellation_waits_for_dependency_install_on_both_workers(self):
        job = Mock(pid=7)
        with tempfile.TemporaryFile() as logs:
            logs.write(b"#1 [internal] load build definition\n")
            logs.flush()
            job.poll.side_effect = [None, 1]
            with patch.object(cancel.time, "sleep"), self.assertRaisesRegex(cancel.Failure, "npm ci"):
                cancel.wait_for_build(job, logs)
        for stage in (b"build 4/6", b"linux/arm64 build 3/6"):
            with self.subTest(stage=stage), tempfile.TemporaryFile() as logs:
                logs.write(b"#10 [" + stage + b"] RUN npm ci --no-fund\n")
                logs.flush()
                job.poll.side_effect = [None, 1]
                cancel.wait_for_build(job, logs)

    def test_observation_failure_still_allows_cleanup_before_forcing_exit(self):
        for stalled in (False, True):
            with self.subTest(stalled=stalled), tempfile.TemporaryDirectory() as tmp, \
                    patch.object(cancel.subprocess, "Popen") as start, \
                    patch.object(cancel, "wait_for_build", side_effect=cancel.Failure("observation")):
                job = start.return_value
                job.poll.return_value = None
                if stalled:
                    job.wait.side_effect = [subprocess.TimeoutExpired("worker", 20), 1]
                worker = Mock(provider="apple", flags=[])
                worker.review.return_value = {"approval": "a" * 64}
                with self.assertRaisesRegex(cancel.Failure, "grace" if stalled else "observation"):
                    cancel.rehearse(worker, Path(tmp), Path(tmp))
                expected = [call.terminate(), call.wait(timeout=20)]
                if stalled:
                    expected.extend([call.kill(), call.wait(timeout=5)])
                job.assert_has_calls(expected)
                self.assertEqual(job.kill.called, stalled)


if __name__ == "__main__":
    unittest.main()
