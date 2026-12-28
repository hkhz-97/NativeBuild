"""Checks for the macOS session sampler with a small line-oriented host."""
import io
import os
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mach_clock import milliseconds_per_tick
from process_usage import _Usage, usage
from session_process import Session


PREVIEW = (b'NB_FAIL ["test/cart.test.mjs","cart total > returns zero for an empty cart",'
           b'"expected +0 to be 1 // Object.is equality"]\n')


def session(script, **kwargs):
    return Session([sys.executable, "-B", "-c", script], ".", os.environ, **kwargs)


class SessionProcess(unittest.TestCase):
    def test_missing_initial_tree_excludes_unobserved_work_from_first_interval(self):
        scale = milliseconds_per_tick()
        host = session("", interval=0.010)
        host.process = SimpleNamespace(pid=42, stdin=io.BytesIO(), stdout=io.BytesIO())
        states = [{}, {42: _Usage(user=round(2 / scale))}, {42: _Usage(user=round(6 / scale))}]
        clock = iter((0., .010, .020, .030))
        now = next(clock)

        def wait(streams, writers, errors, timeout):
            nonlocal now
            now = next(clock)
            return (streams if now >= .030 else [], [], [])

        with patch("session_process.time.monotonic", lambda: now), \
                patch("session_process._ticks", lambda: round(now * 1000 / scale)), \
                patch("session_process.select.select", wait), patch("session_process._tree", side_effect=states), \
                patch.object(host, "_read", return_value={"id": 1}):
            result = host.request({"id": 1})
        sample, = result["samples"]
        self.assertEqual(result["missed_samples"], 1)
        self.assertAlmostEqual(sample["elapsed_ms"], 20)
        self.assertAlmostEqual(sample["interval_ms"], 10)
        self.assertAlmostEqual(sample["interval_ms"] * sample["cpu_pct"] / 100, 4)

    def test_delayed_tree_preserves_sampled_cpu_time(self):
        scale = milliseconds_per_tick()
        now = 0.0
        cpu = 0

        def wait(streams, writers, errors, timeout):
            nonlocal now
            now += timeout
            return (streams if now >= 0.030 else [], [], [])

        def tree(pid):
            nonlocal now, cpu
            now += 0.005
            cpu += round(5 / scale)
            return {pid: _Usage(user=cpu)}

        host = session("", interval=0.010)
        with patch("session_process.subprocess.Popen") as launch, \
                patch("session_process.time.monotonic", lambda: now), \
                patch("session_process._ticks", lambda: round(now * 1000 / scale)), \
                patch("session_process.select.select", wait), patch("session_process._tree", tree), \
                patch.object(host, "_read", return_value={"id": 1}):
            launch.return_value.stdin = io.BytesIO()
            samples = host.request({"id": 1})["samples"]
        self.assertEqual(len(samples), 2)
        starts = [0, samples[0]["elapsed_ms"]]
        work = sum((s["elapsed_ms"] - start) * s["cpu_pct"] / 100 for s, start in zip(samples, starts))
        self.assertAlmostEqual(work, cpu * scale)

    def test_start_repeated_request_idle_and_shutdown(self):
        script = """
import json, os, sys, time
time.sleep(0.06)
for line in sys.stdin:
    message = json.loads(line)
    print("diagnostic", flush=True)
    print("NB_RES", end="", flush=True)
    time.sleep(0.06)
    print("ULT " + json.dumps(dict(id=message["id"], pid=os.getpid())), flush=True)
time.sleep(0.06)
"""
        with session(script, timeout=5) as host:
            first = host.request({"id": 1})
            quiet = host.idle(0.06)
            second = host.request({"id": 2})
        self.assertEqual(first["reply"]["pid"], second["reply"]["pid"])
        self.assertEqual([first["reply"]["id"], second["reply"]["id"]], [1, 2])
        self.assertGreaterEqual(first["wall_ms"], 120)
        for row in (first, quiet, second, host.teardown):
            self.assertGreaterEqual(row["wall_ms"], 60)
            self.assertGreaterEqual(row["missed_samples"], 0)
            self.assertGreater(usage(row["samples"])["rss_bytes"]["peak"], 0)
        self.assertNotIn("reply", quiet)
        self.assertNotIn("reply", host.teardown)

    def test_preview_uses_the_request_clock_and_stays_out_of_the_next_reply(self):
        script = f"""
import json, os, sys, time
preview = {PREVIEW!r}
for i, line in enumerate(sys.stdin, 1):
    if i == 1:
        os.write(2, b"diagnostic\\nNB_")
        time.sleep(0.03)
        os.write(2, preview[3:])
        time.sleep(0.03)
    if i == 3:
        os.write(2, preview.replace(b"+0 to be 1", b"1 to be +0"))
    print("NB_RESULT " + json.dumps(dict(id=i)), flush=True)
"""
        with session(script, preview=True, timeout=5) as host:
            first = host.request({"id": 1})
            quiet = host.idle(0.03)
            repaired = host.request({"id": 2})
            dependency = host.request({"id": 3})
        self.assertTrue(host.process.stderr.closed)
        self.assertGreaterEqual(first["preview_ms"], 30)
        for row, kind in ((first, "failed"), (dependency, "dependency-failed")):
            self.assertEqual(row["preview_kind"], kind)
            self.assertLessEqual(row["preview_ms"], row["wall_ms"])
            self.assertNotIn("NB_FAIL", str(row))
        for row in (repaired, quiet, host.teardown):
            self.assertNotIn("preview_ms", row)
            self.assertNotIn("preview_kind", row)

    def test_reject_duplicate_malformed_and_truncated_previews(self):
        for output in (PREVIEW * 2, b"NB_FAIL invalid\n", PREVIEW.replace(b"cart", b"other"), PREVIEW[:-1]):
            script = f"""import os, sys
input()
os.write(2, {output!r})
print('NB_RESULT {{"id":1}}', flush=True)
sys.stdin.read()
"""
            with self.subTest(output=output), self.assertRaisesRegex(ValueError, "preview"):
                with session(script, preview=True, timeout=5) as host:
                    host.request({"id": 1})
            self.assertTrue(host.process.stderr.closed)

    def test_reject_preview_outside_request(self):
        script = f"""import os, sys
input()
print('NB_RESULT {{"id":1}}', flush=True)
sys.stdin.read()
os.write(2, {PREVIEW!r})
"""
        with self.assertRaisesRegex(ValueError, "preview"):
            with session(script, preview=True, timeout=5) as host:
                host.request({"id": 1})

    def test_idle_cannot_supply_a_late_preview(self):
        script = f"""import os, sys
input()
print('NB_RESULT {{"id":1}}', flush=True)
input()
os.write(2, {PREVIEW!r})
sys.stdin.read()
"""
        with self.assertRaisesRegex(ValueError, "preview"):
            with session(script, preview=True, timeout=5) as host:
                host.request({"id": 1})
                host.process.stdin.write(b"emit\n")
                host.idle(1)

    def test_reject_stale_duplicate_or_malformed_results(self):
        for result in ('{"id":2}', '{"id":true}', '[]', 'invalid', '{"id":1}\nNB_RESULT {"id":1}'):
            with self.subTest(result=result), self.assertRaises(ValueError):
                with session(f"input(); print('NB_RESULT ' + {result!r}, flush=True); input()") as host:
                    host.request({"id": 1})

    def test_incomplete_result_and_unsuccessful_shutdown(self):
        with self.assertRaisesRegex(ValueError, "Missing complete"):
            with session("input(); print('NB_RESULT {}', end='')") as host:
                host.request({"id": 1})
        script = """import sys
input()
print('NB_RESULT {"id":1}', flush=True)
sys.stdin.read()
sys.exit(3)
"""
        with self.assertRaisesRegex(ValueError, "Unsuccessful"):
            with session(script) as host:
                host.request({"id": 1})

    def test_timeout_does_not_expose_the_command(self):
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            with session("import time; input(); time.sleep(20)", timeout=0.15) as host:
                host.request({"id": 1})
        self.assertNotIn("time.sleep", str(caught.exception))
