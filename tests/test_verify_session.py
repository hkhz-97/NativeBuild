"""Exercise verify-session benchmark framing with a small scripted child."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from measure_preflight import quick_app
from measure_preflight_session import PreflightSession
from verify_session import (DIAGNOSTIC, VerifySession, build_peak, build_processes, build_timings, failure_timings,
                            split_compiler_rss, vitest_stage_timings)


class CompilerMemoryTests(unittest.TestCase):
    def test_failed_edit_uses_compiler_dispatch_and_observed_diagnostic(self):
        clocks = dict(typegen=2_000_000, validate=10, restore=10, tsc=4_000_000)
        details = dict(durations_ms=dict(lint=3, typecheck=7), failed_typecheck_timings_ns=clocks,
                       compiler_start_mach_ticks=100)
        row = dict(first_error_ms=10, wall_ms=13, inspect_ms=1)
        with patch.dict(sys.modules, process_usage=SimpleNamespace(_TICK_MS=0.1)):
            self.assertEqual(failure_timings(details, row, 130),
                             dict(typegen=2, validate=0.00001, restore=0.00001, tsc=4,
                                  dispatch_to_error=3, after_error=3))
            # A delayed reader can receive the diagnostic after the command returns.
            self.assertEqual(failure_timings(details, dict(row, first_error_ms=12), 150)["dispatch_to_error"], 5)
            for bad in (dict(compiler_start_mach_ticks=True), dict(compiler_start_mach_ticks=0),
                        dict(compiler_start_mach_ticks=131), dict(compiler_start_mach_ticks=129),
                        dict(compiler_start_mach_ticks=60), dict(failed_typecheck_timings_ns=None),
                        *(dict(failed_typecheck_timings_ns=c) for c in
                          [dict(clocks, publish=0), dict(clocks, restore=-1), dict(clocks, validate=True),
                           dict(clocks, tsc=6_000_000), dict(clocks, typegen=0)])):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    failure_timings(dict(details, **bad), row, 130)

    def test_project_timings_charge_handoff_to_build(self):
        clocks = dict(typegen=1_000_000, tsc=2_000_000, restore=10, validate=10, publish=10, handoff=2_000_000)
        details = dict(durations_ms=dict(build=2, typecheck=3), typecheck_timings_ns=clocks, publication_ns=100)
        self.assertEqual(build_timings(details, 6)["typecheck_timings_ms"]["tsc"], 2)
        for invalid in (dict(tsc=3_000_000), dict(handoff=3_000_000), dict(extra=0)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                build_timings(dict(details, typecheck_timings_ns=dict(clocks, **invalid)), 6)

    def test_build_timings_include_publication_once_and_bound_compiler_calls(self):
        details = dict(durations_ms=dict(build=9, test=4), publication_ns=1_500_000)
        self.assertEqual(build_timings(details, 15), {"publication_ms": 1.5})
        calls = dict(show_config=1_500_000, no_emit=8_000_000)
        details.update(next_compiler_timings_ns=calls, next_show_config="shared")
        self.assertEqual(build_timings(details, 15),
                         dict(publication_ms=1.5, next_compiler_ms=dict(show_config=1.5, no_emit=8)))
        for invalid in (dict(publication_ns=True), dict(publication_ns=3_000_000),
                        dict(next_compiler_timings_ns={"show_config": 1}),
                        dict(next_compiler_timings_ns=dict(calls, no_emit=9_000_000))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                build_timings(dict(details, **invalid), 15)

    def test_build_processes_separate_the_parent_from_nested_workers(self):
        def proc(parent, rss):
            return SimpleNamespace(parent_pid=parent, start=10, rss=rss, exit=0)

        tree = {1: proc(None, 5), 2: proc(1, 21), 3: proc(1, 100)}
        self.assertEqual(build_processes(tree, 1, (2, 10)),
                         dict(cli_rss_bytes=5, next_rss_bytes=100, descendants=0,
                              descendants_rss_bytes=0, largest_descendant_rss_bytes=0))
        tree.update({4: proc(3, 70), 5: proc(4, 115), 6: proc(3, 10)})
        self.assertEqual(build_processes(tree, 1, (2, 10)),
                         dict(cli_rss_bytes=5, next_rss_bytes=100, descendants=3,
                              descendants_rss_bytes=195, largest_descendant_rss_bytes=115))
        self.assertIsNone(build_processes(tree, 1, (2, 11)))
        for parent in (1, 2, 100):
            tree[4].parent_pid = parent
            self.assertIsNone(build_processes(tree, 1, (2, 10)))
        tree[4].parent_pid = 3
        tree[4].exit = 1
        self.assertIsNone(build_processes(tree, 1, (2, 10)))
        self.assertIsNone(build_processes({1: tree[1], 2: tree[2]}, 1, (2, 10)))

    def test_only_use_samples_entirely_inside_the_build(self):
        samples = [dict(elapsed_ms=ms, rss_bytes=rss, compiler_rss_bytes=compiler,
                        other_rss_bytes=rss - compiler)
                   for ms, rss, compiler in [(28, 99, 40), (31, 98, 40), (50, 50, 30),
                                              (65, 75, 20), (74, 65, 35), (86, 100, 40)]]
        stages = dict(lint=5, typecheck=5, test=5, build=70)
        peak = build_peak(samples, 100, stages)
        self.assertEqual(peak, dict(samples=3, rss_bytes=75, compiler_rss_bytes=20, other_rss_bytes=55))
        split = build_peak(samples, 100, stages, lambda i: None if i == 3 else {"index": i})
        self.assertIsNone(split["build_processes"])
        self.assertEqual([i for i, s in enumerate(samples) if "build_processes" in s], [2, 3, 4])
        self.assertEqual(build_peak(samples, 100, stages, lambda i: {"index": i})["build_processes"], {"index": 3})
        samples[3].update(compiler_rss_bytes=None, other_rss_bytes=None)
        self.assertIsNone(build_peak(samples, 100, stages)["compiler_rss_bytes"])

    def test_short_build_or_missing_samples_have_no_measured_peak(self):
        for samples in ([], [dict(elapsed_ms=96, rss_bytes=30)]):
            self.assertIsNone(build_peak(samples, 100, dict(lint=80, build=10)))

    def test_only_the_same_live_compiler_contributes_to_the_split(self):
        state = SimpleNamespace(start=10, rss=45, exit=0)
        for tree, expected in [
                ({2: state}, (45, 55)), ({}, (None, None)), ({3: state}, (None, None)),
                ({2: SimpleNamespace(start=11, rss=33, exit=0)}, (None, None)),
                ({2: SimpleNamespace(start=10, rss=45, exit=1)}, (None, None)),
                ({2: SimpleNamespace(start=10, rss=0, exit=0)}, (0, 100))]:
            with self.subTest(tree=tree):
                sample = dict(rss_bytes=100, cpu_pct=50)
                split_compiler_rss(sample, tree, (2, 10))
                self.assertEqual(sample, dict(rss_bytes=100, cpu_pct=50, compiler_rss_bytes=expected[0],
                                              other_rss_bytes=expected[1]))


@unittest.skipUnless(sys.platform == "darwin", "Requires the macOS session sampler")
class VerificationProtocolTests(unittest.TestCase):
    def test_build_peak_uses_the_matching_tree_before_the_build_process_exits(self):
        host = VerifySession(Path("nativebuild"), ".", {}, 2, 5)
        host.process = SimpleNamespace(pid=1)
        retained = {1: SimpleNamespace(start=10, parent_pid=None, rss=5, exit=0),
                    2: SimpleNamespace(start=20, parent_pid=1, rss=20, exit=0)}

        def measure(*, data, idle, observe):
            samples = []
            for elapsed, rss in [(10, 300), (40, 100), (55, 80), (75, 120), (99, 200)]:
                observe({**retained, 3: SimpleNamespace(start=30, parent_pid=1, rss=rss, exit=0)})
                samples.append(dict(elapsed_ms=elapsed, rss_bytes=25 + rss))
            details = dict(durations_ms=dict(lint=20, build=70))
            return dict(wall_ms=100, samples=samples, reply=dict(exit_code=0, details=details))

        with patch.object(PreflightSession, "_measure", side_effect=measure), \
                patch("process_usage._tree", return_value=retained) as after:
            row = host._measure(data=b"inspect\n")
        after.assert_called_once_with(1)
        peak = row["build_peak"]
        self.assertEqual(peak["samples"], 2)
        self.assertEqual(peak["rss_bytes"], 145)
        self.assertEqual(peak["build_processes"]["next_rss_bytes"], 120)
        self.assertNotIn("pid", json.dumps(row))

    def host(self, changes="", *, share_typescript=False, threads=False, native_imports=False, prime_vitest=False):
        script = """
import json, subprocess, sys, time

def spawn():
    return subprocess.Popen(["/bin/cat"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)

compiler = spawn()
for i in range(1, 5):
    if not sys.stdin.readline():
        break
    error = i == 3
    source = "aabc"[i - 1] * 64
    review = dict(event="review", task="verify-in-place", verify_session=True, session_reused=i > 1,
                  in_place=True, source_hash=source, approval=str(i) * 64, workers=2, node_compile_cache=True)
    start = dict(task=review["task"], run_id=i, source_hash=source, status="running")
    stages = dict(lint=1, typecheck=2)
    if not error:
        stages.update(test=3, build=4)
    details = dict(application=True, in_place=True, verify_session=True, session_reused=i > 1,
                   workers=2, queue_ms=0,
                   typecheck_cache_restored=i > 1, workspace_cache_present=i > 1,
                   completed={"lint": True} if error else dict.fromkeys(stages, True),
                   durations_ms=stages, stage="typecheck" if error else "build")
    if not error:
        details.update(tests=dict(total=6, passed=6, skipped=0, failed=0, todo=0, files=2,
                                  pending_suites=0, skipped_files=0, identity_sha256=IDENTITY))
    checks = dict(lint="passed", typecheck="failed" if error else "passed",
                  test="pending" if error else "passed", build="pending" if error else "passed")
    end = dict(start, status="failed" if error else "passed", exit_code=2 if error else 0,
               artifact=None if error else f"builds/{i}", details=details, checks=checks)
    diagnostic = ERROR if error else ""
    CHANGES
    print(json.dumps(review), flush=True)
    if not sys.stdin.readline().strip() == "run " + review["approval"]:
        break
    print(json.dumps(start), flush=True)
    if diagnostic:
        print(diagnostic, file=sys.stderr, flush=True)
    print(json.dumps(end), flush=True)
sys.stdin.read()
compiler.communicate()
"""
        script = script.replace("IDENTITY", repr(quick_app.fixture.EXPECTED_TESTS_SHA256))
        script = script.replace("ERROR", repr(DIAGNOSTIC))
        host = VerifySession(Path("nativebuild"), ".", {}, 2, 5, share_typescript=share_typescript,
                             threads=threads, native_imports=native_imports, prime_vitest=prime_vitest)
        self.assertEqual("--prime-vitest" in host.argv, prime_vitest)
        self.assertEqual("--native-imports" in host.argv, native_imports)
        self.assertEqual("--share-typescript" in host.argv, share_typescript)
        self.assertEqual("--threads" in host.argv, threads)
        host.argv = [sys.executable, "-B", "-c", script.replace("CHANGES", changes)]
        return host

    def requests(self, host):
        for phase, letter in zip(("cold", "warm", "error", "repair"), "aabc"):
            yield host.request(phase, dict(source_hash=letter * 64, approval="9" * 64))

    def test_untraced_requests_reject_failure_clocks(self):
        for field in ("failed_typecheck_timings_ns", "compiler_start_mach_ticks"):
            for condition in ("error", "not error"):
                with self.subTest(field=field, condition=condition), self.assertRaisesRegex(
                        ValueError, "Unexpected failed type check timings"):
                    with self.host(f'if {condition}: details["{field}"] = 1') as host:
                        list(self.requests(host))

    def test_require_the_reviewed_module_runner_when_tests_run(self):
        pool = 'review["pool"] = "threads"\n    if not error: details["pool"] = "threads"'
        reviewed = '\n    review["native_imports"] = True'
        completed = '\n    if not error: details["native_imports"] = True'
        with self.host(pool + reviewed + completed, threads=True, native_imports=True) as host:
            rows = [r for r, _ in self.requests(host)]
        self.assertEqual([r.get("native_imports") for r in rows], [True, True, None, True])
        for enabled, changes in ((True, reviewed), (True, completed), (False, reviewed), (False, completed)):
            with self.subTest(enabled=enabled, changes=changes), self.assertRaises((ValueError, RuntimeError)):
                with self.host(pool + changes, threads=True, native_imports=enabled) as host:
                    list(self.requests(host))

    def test_vitest_priming_needs_approval_and_only_runs_cold(self):
        opts = dict(threads=True, native_imports=True, share_typescript=True)
        base = ('review.update(pool="threads", native_imports=True, share_typescript=True)'
                '\n    if not error: details.update(pool="threads", native_imports=True, next_typescript="shared")')
        approval = '\n    review["prime_vitest"] = True'
        cold = '\n    if i == 1: details["vitest_primed"] = True'
        with self.host(base + approval + cold, prime_vitest=True, **opts) as host:
            rows = [r for r, _ in self.requests(host)]
        self.assertEqual([r.get("vitest_primed") for r in rows], [True, None, None, None])
        for enabled, changes in (
            (False, approval), (False, cold), (True, cold), (True, approval),
            (True, approval + cold.replace("True", "1")),
            (True, approval + cold + '\n    if i == 2: details["vitest_primed"] = True'),
            (True, approval + cold + '\n    if error: details["vitest_primed"] = True'),
        ):
            with self.subTest(enabled=enabled, changes=changes), self.assertRaises((ValueError, RuntimeError)):
                with self.host(base + changes, prime_vitest=enabled, **opts) as host:
                    list(self.requests(host))
        for missing in opts:
            with self.subTest(missing=missing), self.assertRaises(ValueError):
                self.host(prime_vitest=True, **{**opts, missing: False})

    def test_handoff_includes_rechecking_and_report_but_excludes_vitest(self):
        clocks = dict(vitest=5_000_000, recheck=2_000_000, report=500_000, to_build=3_000_000)
        details = dict(vitest_timings_ns=clocks, durations_ms=dict(test=7, build=8))
        self.assertEqual(vitest_stage_timings(details), dict(vitest=5, recheck=2, report=0.5, to_build=3))
        for invalid in (dict(to_build=2_000_000), dict(to_build=13_000_000), dict(vitest=0),
                        dict(report=-1), dict(recheck=True), dict(extra=1)):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                vitest_stage_timings(dict(details, vitest_timings_ns={**clocks, **invalid}))

    def test_require_the_reviewed_pool_and_match_it_when_tests_run(self):
        reviewed = 'review["pool"] = "threads"'
        completed = 'if not error: details["pool"] = "threads"'
        shared = 'review["share_typescript"] = True\n    if not error: details["next_typescript"] = "shared"'
        for enabled in (False, True):
            changes = "\n    ".join([reviewed, completed] + ([shared] if enabled else []))
            with self.host(changes, threads=True, share_typescript=enabled) as host:
                rows = [row for row, _ in self.requests(host)]
            self.assertEqual([r.get("pool") for r in rows], ["threads", "threads", None, "threads"])
        for threads, changes in (
            (True, reviewed), (True, completed),
            (True, reviewed + '\n    details["pool"] = "forks"'),
            (False, reviewed), (False, completed),
        ):
            with self.subTest(threads=threads, changes=changes), self.assertRaises((ValueError, RuntimeError)):
                with self.host(changes, threads=threads) as host:
                    list(self.requests(host))

    def test_preload_requires_a_cold_shared_session(self):
        shared = 'review["share_typescript"] = True\n    if not error: details["next_typescript"] = "shared"'
        marker = 'details["compiler_preloaded"] = True'
        with self.host(shared + '\n    if i == 1: ' + marker, share_typescript=True) as host:
            rows = [row for row, _ in self.requests(host)]
        self.assertEqual([r.get("compiler_preloaded") for r in rows], [True, None, None, None])
        for enabled, changes in ((False, marker), (True, shared + '\n    ' + marker),
                                 (True, shared + '\n    details["compiler_preloaded"] = 1')):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "preload"):
                with self.host(changes, share_typescript=enabled) as host:
                    list(self.requests(host))

    def test_require_the_review_and_completed_shared_check_only_on_builds(self):
        shared = 'review["share_typescript"] = True\n    if not error: details["next_typescript"] = "shared"'
        with self.host(shared, share_typescript=True) as host:
            rows = [row for row, _ in self.requests(host)]
        self.assertEqual([r.get("next_typescript") for r in rows], ["shared", "shared", None, "shared"])
        self.assertNotIn("next_typescript", rows[2])
        for enabled, changes in (
            (True, ""), (True, 'review["share_typescript"] = True'),
            (True, shared.replace('"shared"', '"fallback"')),
            (True, shared.replace("if not error: ", "")),
            (False, 'review["share_typescript"] = True'),
            (False, 'details["next_typescript"] = "shared"'),
        ):
            with self.subTest(enabled=enabled, changes=changes), self.assertRaises((ValueError, RuntimeError)):
                with self.host(changes, share_typescript=enabled) as host:
                    list(self.requests(host))

    def test_time_review_through_terminal_reply_and_match_first_diagnostic(self):
        with self.host() as host:
            results = list(self.requests(host))
        self.assertIn("wall_ms", host.teardown)
        for i, (row, artifact) in enumerate(results, 1):
            self.assertNotIn("pool", row)
            self.assertLessEqual(row["inspect_ms"], row["wall_ms"])
            self.assertEqual(row["queue_ms"], 0)
            self.assertIs(row["session_reused"], i > 1)
            self.assertNotIn("approval", json.dumps(row))
            self.assertNotIn("run_id", json.dumps(row))
            if i == 3:
                self.assertIsNone(artifact)
                self.assertEqual(row["diagnostic"], DIAGNOSTIC)
                self.assertLessEqual(row["inspect_ms"], row["first_error_ms"])
                self.assertLessEqual(row["first_error_ms"], row["wall_ms"])
                self.assertEqual(set(row["stages_ms"]), {"lint", "typecheck"})
            else:
                self.assertEqual(artifact, f"builds/{i}")
                self.assertNotIn("first_error_ms", row)
                self.assertEqual(row["tests"]["passed"], 6)

    def test_split_uses_each_sample_and_covers_idle(self):
        with self.host("time.sleep(0.06)") as host:
            host.interval = 0.005
            rows = [row for row, _ in self.requests(host)]
            rows.append(host.idle(0.06))
        for row in rows:
            samples = row["samples"]
            self.assertTrue(any(s["compiler_rss_bytes"] is not None for s in samples))
            for sample in samples:
                self.assertNotIn("pid", json.dumps(sample))
                if sample["compiler_rss_bytes"] is None:
                    self.assertIsNone(sample["other_rss_bytes"])
                else:
                    self.assertEqual(sample["compiler_rss_bytes"] + sample["other_rss_bytes"], sample["rss_bytes"])

    def test_refuse_lost_extra_or_replaced_compiler(self):
        for change in ("compiler.communicate()", "extra = spawn()", "compiler.communicate(); compiler = spawn()"):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "compiler"):
                with self.host("if i == 2: " + change) as host:
                    list(self.requests(host))

    def test_refuse_stale_approval_diagnostic_and_artifact(self):
        for change in ('review["approval"] = "1" * 64', 'review["source_hash"] = "a" * 64',
                       'review["approval"] = "9" * 64', 'details["session_reused"] = False',
                       'if error: details["workers"] = 3', 'if error: del details["queue_ms"]',
                       'details["queue_ms"] = -1', 'details["queue_ms"] = 99999999',
                       'if not error: details["workers"] = 3', 'end["artifact"] = "builds/1"',
                       'if not error: del stages["build"]', 'if error: checks["test"] = "passed"',
                       'details["queued_ms"] = 5', 'diagnostic = ""', 'diagnostic = "error TS1234: extra"',
                       r'if error: diagnostic += "\n" + diagnostic'):
            with self.subTest(change=change), self.assertRaises((ValueError, RuntimeError)):
                with self.host(change) as host:
                    list(self.requests(host))
