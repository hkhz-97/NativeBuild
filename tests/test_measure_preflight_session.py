from contextlib import nullcontext
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

import measure_preflight_session as benchmark


@unittest.skipUnless(sys.platform == "darwin", "Requires the macOS session sampler")
class PreflightProtocolTests(unittest.TestCase):
    def host(self, changes=""):
        script = """
import json, sys

for i in range(1, 4):
    assert input() == "inspect"
    approval = str(i) * 64
    source = ("a" if i <= 2 else "b") * 64
    review = dict(event="review", task="preflight-in-place", preflight_session=True, session_reused=i > 1,
                  in_place=True, source_hash=source, approval=approval, workers=4)
    start = dict(task=review["task"], run_id=i, source_hash=source, status="running")
    tests = dict(total=6, passed=6, skipped=0, failed=0, todo=0, files=2, pending_suites=0,
                 skipped_files=0, identity_sha256=IDENTITY)
    durations = dict(lint=1, typecheck=2, test=2)
    details = dict(application=True, in_place=True, preflight_session=True, session_reused=i > 1,
                   typecheck_cache_restored=i > 1, queue_ms=0, queued_ms=0, wait_reason=None, workers=4,
                   overlap=True, completed=dict.fromkeys(durations, True), durations_ms=durations,
                   typegen_ms=1, compiler_ms=1, tests=tests)
    end = dict(start, status="passed", exit_code=0, details=details,
               checks=dict(lint="passed", typecheck="passed", test="passed", full="pending", fast="passed"))
    CHANGES
    print(json.dumps(review), flush=True)
    assert input() == "run " + approval
    print(json.dumps(start), flush=True)
    print(json.dumps(end), flush=True)
assert not sys.stdin.read()
"""
        script = script.replace("IDENTITY", repr(benchmark.quick_app.fixture.EXPECTED_TESTS_SHA256))
        host = benchmark.PreflightSession(Path("nativebuild"), ".", {})
        host.argv = [sys.executable, "-B", "-c", script.replace("CHANGES", changes)]
        host.timeout = 5
        return host

    def test_review_each_request_and_emit_only_timing_and_stage_evidence(self):
        with self.host() as host:
            for phase in ("cold", "warm", "edited"):
                row = host.request(phase, 1)
                stage = row["stages"]["workflow"]
                self.assertEqual(row["gate_ms"], row["wall_ms"])
                self.assertLessEqual(stage["review_ms"], row["gate_ms"])
                self.assertIs(stage["session_reused"], phase != "cold")
                self.assertEqual(stage["compiler_ms"], 1)
                for key in ("run_id", "approval", "source_hash", "reply"):
                    self.assertNotIn(key, json.dumps(row))
        self.assertIn("wall_ms", host.teardown)

    def test_reject_replayed_challenge_or_stale_edit_before_approval(self):
        for change in ('review["approval"] = "1" * 64', 'review["source_hash"] = "a" * 64',
                       'review["preflight_session"] = False', 'review["workers"] = 1'):
            with self.subTest(change=change), self.assertRaises(ValueError):
                with self.host(change) as host:
                    for phase in ("cold", "warm", "edited"):
                        host.request(phase, 1)

    def test_require_identities_fresh_events_and_warm_compiler(self):
        for change in ('tests["identity_sha256"] = "wrong"', 'details["session_reused"] = False',
                       'details["reused_from_run_id"] = 1', 'end["source_hash"] = "f" * 64',
                       'start["run_id"] = end["run_id"] = 1'):
            with self.subTest(change=change), self.assertRaises((ValueError, RuntimeError)):
                with self.host(change) as host:
                    host.request("cold", 1)
                    host.request("warm", 1)


class PreflightComparisonTests(unittest.TestCase):
    def test_reverse_warm_order_then_rotate_each_position(self):
        cold, warm, *edits = list(benchmark.schedule(12))
        self.assertEqual(cold, ("cold", 1, benchmark.RUNNERS))
        self.assertEqual(warm, ("warm", 1, benchmark.RUNNERS[::-1]))
        self.assertEqual([x[1] for x in edits], list(range(1, 13)))
        for position in zip(*(x[2] for x in edits)):
            self.assertCountEqual(position, benchmark.RUNNERS * 3)

    def test_every_round_checks_edited_digests_and_rejects_queue_wait(self):
        def stage(queued=0):
            return dict(stages=dict(workflow=dict(queued_ms=queued, reason=None)))

        with tempfile.TemporaryDirectory() as work, \
                patch.object(benchmark.quick_app, "checkout") as checkout, \
                patch.object(benchmark.quick_app, "check_launchers", create=True), \
                patch.object(benchmark.preflight, "repository"), \
                patch.object(benchmark.preflight, "trial", return_value=stage()) as trial, \
                patch.object(benchmark.preflight, "check_compilation") as check, \
                patch.object(benchmark, "PreflightSession") as session:
            root = Path(work).resolve()
            project = root / "app"
            for name in ("src", "test", "app/nb-measure-quick"):
                (project / name).mkdir(parents=True)
            probe = project / benchmark.quick_types.PROBE
            probe.write_text('export const version = "nb-quick-v1";\n')
            checkout.side_effect = lambda *args: nullcontext((None, root / "node", project, root))
            host = session.return_value.__enter__.return_value
            host.request.side_effect = [stage(), stage(), stage(), stage(4)]
            trials = benchmark.trials(None, None, None, 2, 0, True)
            with self.assertRaisesRegex(ValueError, "queue"):
                list(trials)
            self.assertEqual(check.call_count, 4)
            self.assertEqual(len(check.call_args.args[2]), 273)
            self.assertEqual(probe.read_text(), 'export const version: string = "002";\n')
            for call in trial.call_args_list:
                self.assertTrue(call.kwargs["cached_references"] and call.kwargs["type_graph"])
                self.assertIs(call.kwargs["inline"], call.args[0] == "workflow")

    def test_previous_compares_matching_edits_and_samples_the_same_idle_window(self):
        old, new = Path("old"), Path("new")
        barrier = Barrier(2, timeout=5)

        def idle(seconds):
            self.assertEqual(seconds, 10)
            barrier.wait()
            return dict(wall_ms=seconds * 1000)

        def host(binary, project, env):
            self.assertEqual(project, root / binary / "app")
            self.assertEqual(Path(env["NATIVEBUILD_HOME"]), project.parent / "state")
            peer = Mock(teardown=dict(wall_ms=2), idle=idle)

            def request(phase, index):
                peer.source = (project / benchmark.quick_types.PROBE).read_text()
                return dict(phase=phase, round=index, stages=dict(workflow=dict(queued_ms=0, reason=None)))

            peer.request = request
            return nullcontext(peer)

        with tempfile.TemporaryDirectory() as work, \
                patch.object(benchmark.quick_app, "checkout") as checkout, \
                patch.object(benchmark.quick_app, "check_launchers", create=True), \
                patch.object(benchmark.preflight, "repository"), \
                patch.object(benchmark.preflight, "check_compilation") as check, \
                patch.object(benchmark, "PreflightSession", side_effect=host):
            root = Path(work).resolve()
            for binary in (old, new):
                project = root / binary / "app"
                for name in ("src", "test", "app/nb-measure-quick"):
                    (project / name).mkdir(parents=True)
                (project / benchmark.quick_types.PROBE).write_text('export const version = "nb-quick-v1";\n')
            checkout.side_effect = lambda exe, _: nullcontext((exe, root / "node", root / exe / "app", root / exe))
            rows = list(benchmark.trials(new, None, None, 4, 10, True, previous=old))
            self.assertEqual([r["runner"] for r in rows[:-4]], ["previous", "session", "session", "previous"] * 3)
            self.assertEqual([(r["phase"], r["runner"]) for r in rows[-4:]],
                             [(phase, runner) for phase in ("idle", "exit") for runner in benchmark.PAIRED])
            self.assertEqual(check.call_count, 12)
            for call in check.call_args_list:
                project, state, files = call.args
                self.assertEqual(state, project.parent / "state")
                self.assertEqual(len(files), 273)
            for binary in (old, new):
                probe = root / binary / "app" / benchmark.quick_types.PROBE
                self.assertEqual(probe.read_text(), 'export const version: string = "004";\n')

    def test_previous_rejects_different_sources(self):
        peers = [Mock(source=digest) for digest in ("a", "b")]
        for peer in peers:
            peer.request.return_value = dict(stages=dict(workflow=dict(queued_ms=0, reason=None)))
        with patch.object(benchmark.quick_app, "checkout", side_effect=lambda *a: nullcontext((None,) * 4)), \
                patch.object(benchmark, "session_env", return_value=({}, None)), \
                patch.object(benchmark.preflight, "check_compilation"), \
                patch.object(benchmark, "PreflightSession", side_effect=[nullcontext(peer) for peer in peers]):
            with self.assertRaisesRegex(ValueError, "Different reviewed sources"):
                list(benchmark.trials(None, None, None, 1, 0, False, previous=Path("old")))

    def test_previous_reports_both_shutdowns_and_excludes_idle(self):
        rows = []
        for phase, index, order in benchmark.schedule(2, benchmark.PAIRED):
            for name in order:
                gate = (10 if name == "previous" else 8) * index
                rows.append(dict(runner=name, phase=phase, round=index, gate_ms=gate, wall_ms=gate,
                                 samples=[], missed_samples=1))
        for name, shutdown in (("previous", 5), ("session", 1)):
            rows.extend(dict(runner=name, phase=phase, wall_ms=wall, samples=[], missed_samples=1)
                        for phase, wall in (("idle", 999), ("exit", shutdown)))
        out = io.StringIO()
        stats = {"cpu_pct": dict(low=None), "rss_bytes": dict(low=None)}
        with patch.object(benchmark.quick_app, "usage", return_value=stats, create=True):
            benchmark.report(rows, 2, out, benchmark.PAIRED)
        self.assertIn("Session minus previous, 2/2 wins, paired medians -3.0 ms and -20.0%", out.getvalue())
        self.assertRegex(out.getvalue(), r"previous +55\.0\n")
        self.assertRegex(out.getvalue(), r"session +41\.0\n")
        for missing in range(-4, 0):
            with self.assertRaises(ValueError):
                benchmark.report([r for r in rows if r is not rows[missing]], 2, io.StringIO(), benchmark.PAIRED)

    def test_pair_by_edit_and_include_startup_and_shutdown_without_idle(self):
        rows = []
        for phase, index, order in benchmark.schedule(2):
            for name in order:
                gate = (20, 10, 5, 6)[benchmark.RUNNERS.index(name)] * index
                rows.append(dict(runner=name, phase=phase, round=index, gate_ms=gate, wall_ms=gate + 1,
                                 samples=[], missed_samples=1))
        rows.extend(dict(runner="session", phase=phase, wall_ms=wall, samples=[], missed_samples=1)
                    for phase, wall in (("idle", 999), ("exit", 3)))
        out = io.StringIO()
        stats = {"cpu_pct": dict(low=None), "rss_bytes": dict(low=None)}
        with patch.object(benchmark.quick_app, "usage", return_value=stats, create=True):
            benchmark.report(rows, 2, out)
        self.assertIn("Session minus node, 2/2 wins, paired medians -21.0 ms and -70.0%", out.getvalue())
        self.assertIn("Session minus workflow, 0/2 wins, paired medians +1.5 ms and +20.0%", out.getvalue())
        self.assertIn("unavailable", out.getvalue())
        self.assertRegex(out.getvalue(), r"session +33\.0\n")
        for bad in (rows[:-1], rows[1:], rows + [rows[0]], rows + rows[-1:]):
            with self.assertRaises(ValueError):
                benchmark.report(bad, 2, io.StringIO())
