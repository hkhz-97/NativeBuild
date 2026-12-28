"""Exercise approval, isolation, public commands and resource evidence offline."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import project_public as public
import project_runner as runner
from test_project_evidence import SOURCE, PROOF, encode, events


BINARY = Path("/tools/nativebuild")
NODE = Path("/tools/node")
PLAN = dict(application=True, install=False, database=False, cache_only=False,
            source_hash=SOURCE, approval="12" * 32)


def metrics():
    usage = {key: dict(low=1, median=2, peak=3) for key in ("cpu_pct", "rss_bytes")}
    return dict(wall_ms=63, sample_count=3, missed_samples=0, usage=usage)


class LocalTests(unittest.TestCase):
    def setUp(self):
        checkout = tempfile.TemporaryDirectory()
        self.addCleanup(checkout.cleanup)
        self.root = Path(checkout.name).resolve()
        self.files = ["b.test.ts", "c.test.ts", "a.test.ts"]
        for path in self.files:
            (self.root / path).write_text("test")

    def trial(self, token=PLAN["approval"]):
        return runner.local(BINARY, NODE, self.root, token, self.files, 3, 1)

    def test_isolated_review_and_disjoint_tasks(self):
        def command(node, argv, project, scratch, *, stage_timings=False):
            self.assertFalse(stage_timings)
            self.assertEqual((node, project), (NODE, self.root))
            if argv[1] == "inspect":
                return json.dumps({"tasks": {"test-files": PLAN}}), metrics()
            self.assertEqual(argv[:-1], [BINARY, "test", project, "--approve", PLAN["approval"],
                                         "--workers", "1", "--file"])
            return encode(events()), metrics()

        with patch.object(runner, "invoke", side_effect=command) as invoke:
            report = self.trial()
        self.assertEqual(invoke.call_count, 4)
        self.assertEqual([row["proof"] for row in report["groups"]], [PROOF] * 3)
        calls = invoke.call_args_list
        self.assertCountEqual([c.args[1][-1] for c in calls[1:]], self.files)
        self.assertEqual(len({c.args[-1] for c in calls}), 4)
        self.assertFalse(any(c.args[-1].parent.exists() for c in calls))
        for private in [*self.files, str(self.root), SOURCE, PLAN["approval"]]:
            self.assertNotIn(private, json.dumps(report))

    def test_mismatch_and_unexpected_plans_fail_before_dispatch(self):
        for changed in (dict(approval="cc" * 32), dict(install=True), dict(database=True),
                        dict(cache_only=True), dict(application=1), dict(in_place=True),
                        dict(source_hash=SOURCE.upper())):
            output = json.dumps({"tasks": {"test-files": dict(PLAN, **changed)}})
            with self.subTest(changed=changed), patch.object(runner, "invoke", return_value=(output, {})) as cmd:
                with self.assertRaises(ValueError):
                    self.trial()
                cmd.assert_called_once()

    def test_clean_environment_and_nonzero_exit(self):
        sampler = Mock()
        sampler.measure.return_value = dict(returncode=1, stdout=encode(events()))
        with patch.dict(sys.modules, {"process_usage": sampler}), self.assertRaises(ValueError):
            runner.invoke(NODE, [BINARY], self.root, self.root / "isolated")
        env = sampler.measure.call_args.args[2]
        self.assertEqual(set(env), {"PATH", "HOME", "TMPDIR", "NATIVEBUILD_HOME",
                                    "NEXT_TELEMETRY_DISABLED", "npm_config_offline", "CI"})
        self.assertEqual(env["PATH"], "/tools:/usr/bin:/bin")
        self.assertEqual(Path(env["HOME"]), self.root / "isolated")
        sampler.usage.assert_not_called()

    def test_local_trace_keeps_only_nested_numeric_timings(self):
        pair = events()
        details = pair[1]["details"]
        details.update(prepare_ms=10, modules_ms=5, durations_ms=dict(test=20))
        trace = dict(prepare_ns=16000000, execute_ns=20000000, cleanup_ns=4000000,
                     admission_ns=0, wait_ns=0, publish_ns=0, other_ns=0, children=1, total_ns=40000000)
        sampler = Mock()
        sampler.usage.return_value = {}

        def attempt():
            sampler.measure.return_value = dict(returncode=0, stdout=encode(pair), wall_ms=41,
                                                stderr="private log\nnativebuild.scheduler.v1 " + json.dumps(trace),
                                                samples=[], missed_samples=1)
            with tempfile.TemporaryDirectory() as root, patch.dict(sys.modules, {"process_usage": sampler}):
                return runner.run_shard(BINARY, NODE, self.root, Path(root), PLAN, self.files[:1], 0, 1, True)

        report = attempt()
        self.assertEqual(sampler.measure.call_args.args[2]["NATIVEBUILD_MEASURE_SCHEDULER"], "1")
        self.assertEqual(report["metrics"]["scheduler_ms"]["cleanup"], 4)
        self.assertEqual(report["metrics"]["stages_ms"], dict(snapshot_and_plan=10, modules=5, test=20))
        self.assertNotIn("private log", str(report))
        for data, change in [(details, dict(modules_ms=7)), (details, dict(prepare_ms=True)),
                             (details, dict(durations_ms=dict(test=21))), (trace, dict(total_ns=1)),
                             (trace, dict(children=2)), (trace, dict(total_ns=42000000, wait_ns=2000000))]:
            with self.subTest(change=change), patch.dict(data, change), self.assertRaises(ValueError):
                attempt()


class PublicTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(index=1, proof=public.EXPECTED[1].copy(), metrics=metrics())
        self.report = dict(inspection=metrics(), test_ms=70, groups=[self.row])

    def test_fixed_proofs_and_resource_limits(self):
        self.assertEqual(public.validate(self.report, (1,)), self.report)
        for obj, change in [(self.report, dict(test_ms=50)), (self.report, dict(project="path")),
                            (self.row, dict(index=True)), (self.row["proof"], dict(identity_sha256="b" * 64)),
                            (self.row["metrics"], dict(sample_count=4)),
                            (self.row["metrics"], dict(wall_ms=float("nan"))),
                            (self.row["metrics"]["usage"]["cpu_pct"], dict(median=5))]:
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(ValueError):
                public.validate(self.report, (1,))

    @patch.object(public.signal, "alarm")
    @patch.object(public, "run")
    def test_only_one_numbered_peer_request(self, run, alarm):
        root = Path("worker")
        source = root / "app"
        send = Mock()
        for bad in (b"shard 0\n", b"shard 3\n", b"shard 1 name\n", b"one\n", b"shard 2", b"x" * 100):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                public.serve(root, io.BytesIO(bad), send, source)
        public.serve(root, io.BytesIO(b"quit\n"), send, source)
        run.assert_not_called()
        public.serve(root, io.BytesIO(b"shard 1\nquit\n"), send, source)
        run.assert_called_once_with(root / "nativebuild", root / "node", source, (1,))
        send.assert_called_once_with(run.return_value)
        run.reset_mock()
        with self.assertRaises(ValueError):
            public.serve(root, io.BytesIO(b"shard 2\nshard 1\n"), send, source)
        run.assert_called_once_with(root / "nativebuild", root / "node", source, (2,))
        alarm.assert_called_with(0)

    def test_unreviewed_overlay_is_rejected_before_writing(self):
        generated = Mock(BASE_TESTS=())
        generated.expanded_files.return_value = {Path("added.test.ts"): b"unexpected"}
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(sys.modules, {"quick_tests": generated}), \
                patch.object(public.app_bundle, "reviewed_sources"), \
                patch.object(public.app_bundle.fixture, "validate_sources"):
            root = Path(directory)
            with self.assertRaises(ValueError):
                public.prepare(root)
            self.assertEqual(list(root.iterdir()), [])
