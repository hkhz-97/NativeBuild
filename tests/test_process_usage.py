"""Small macOS process tree checks. Run with python3 tests/test_process_usage.py."""
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import process_usage
from mach_clock import milliseconds_per_tick
from process_usage import measure, usage


class ProcessTree(unittest.TestCase):
    @patch("process_usage.os.killpg")
    def test_owner_can_finish_cleanup_without_tree_signals(self, killpg):
        process = Mock(pid=301)
        process_usage._stop(process, {}, owner_grace=15)
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=15)
        killpg.assert_not_called()

    @patch("process_usage._tree", return_value={})
    @patch("process_usage.os.killpg")
    def test_unresponsive_owner_falls_back_to_tree_shutdown(self, killpg, _):
        process = Mock(pid=301)
        process.wait.side_effect = [subprocess.TimeoutExpired("owner", 15), 0, 0, 0]
        process_usage._stop(process, {}, owner_grace=15)
        killpg.assert_called_once_with(process.pid, process_usage.signal.SIGTERM)

    def test_nested_usage_keeps_parent_and_original_counters(self):
        children = {1: [2, 3], 2: [4], 3: [], 4: []}
        with patch("process_usage._read", side_effect=lambda pid: process_usage._Usage(
                start=pid, user=pid * 10, rss=pid * 100)) as read, \
                patch("process_usage._children", side_effect=children.__getitem__) as listed:
            tree = process_usage._tree(1)
        self.assertEqual({pid: (info.parent_pid, info.user, info.rss) for pid, info in tree.items()},
                         {1: (None, 10, 100), 2: (1, 20, 200), 3: (1, 30, 300), 4: (2, 40, 400)})
        self.assertEqual(read.call_count, 8)
        self.assertEqual(listed.call_count, 4)

    def test_reparented_child_discards_first_snapshot(self):
        children = {1: [2, 3], 2: [4], 3: [4], 4: []}
        roots = 0

        def list_children(pid):
            nonlocal roots
            if pid == 1:
                roots += 1
                if roots == 2:
                    children[3] = []
            return children[pid]

        with patch("process_usage._read", side_effect=lambda pid: process_usage._Usage(start=pid)), \
                patch("process_usage._children", side_effect=list_children):
            tree = process_usage._tree(1)
        self.assertEqual(roots, 2)
        self.assertEqual(tree[4].parent_pid, 2)

    def test_persistent_duplicate_discards_whole_sample(self):
        children = {1: [2, 2], 2: []}
        with patch("process_usage._read", side_effect=lambda pid: process_usage._Usage(start=pid)), \
                patch("process_usage._children", side_effect=children.__getitem__):
            self.assertEqual(process_usage._tree(1), {})


class ProcessUsage(unittest.TestCase):
    def test_slow_tree_read_does_not_inflate_integrated_cpu(self):
        # A descheduled reader finishes the first snapshot 200 ms late.
        now = [0.0]
        tick_ms = milliseconds_per_tick()

        def wait(*args):
            now[0] += 0.1
            return []

        def snapshot(pid):
            now[0] = 0.3
            return {pid: process_usage._Usage(user=round(80 / tick_ms), rss=512)}

        with patch("process_usage.subprocess.Popen") as launch, patch("process_usage.select.kqueue") as queue, \
                patch("process_usage.time.monotonic", side_effect=lambda: now[0]), \
                patch("process_usage._ticks", side_effect=lambda: round(now[0] * 1000 / tick_ms)), \
                patch("process_usage._tree", side_effect=snapshot):
            process = launch.return_value
            process.pid = 42
            process.poll.side_effect = [None, None, 0]
            queue.return_value.control.side_effect = wait
            result = measure(["unused"], ".", {}, interval=0.1, include_ticks=True)
        sample, = result["samples"]
        self.assertAlmostEqual(sample["elapsed_ms"] * sample["cpu_pct"] / 100, 80, places=3)
        self.assertAlmostEqual(sample["elapsed_ms"], 300, places=3)
        self.assertAlmostEqual(sample["mach_ticks"] * tick_ms, sample["elapsed_ms"], places=3)

    def test_reap_exited_process_even_if_group_signal_is_denied(self):
        with patch("process_usage.subprocess.Popen") as launch, patch("process_usage._tree", return_value={}), \
                patch("process_usage.os.killpg", side_effect=PermissionError):
            process = launch.return_value
            process_usage._stop(process, {})
            process.wait.assert_called_with()

    def test_partial_counter_does_not_inflate_next_cpu_sample(self):
        readings = [{42: process_usage._Usage(user=n)} for n in (100, 10, 200)]
        with patch("process_usage.subprocess.Popen") as launch, patch("process_usage.select.kqueue") as queue, \
                patch("process_usage.time.monotonic", side_effect=range(100)), \
                patch("process_usage._ticks", side_effect=(0, 100, 200, 300)), \
                patch("process_usage._tree", side_effect=readings):
            process = launch.return_value
            process.pid = 42
            process.poll.side_effect = [None] * 6 + [0]
            queue.return_value.control.return_value = []
            result = measure(["unused"], ".", {})
        self.assertEqual(result["missed_samples"], 1)
        self.assertEqual([s["cpu_pct"] for s in result["samples"]], [100, 50])

    def test_root_exit_before_poll_is_neither_a_live_nor_a_missed_sample(self):
        readings = [{42: process_usage._Usage(user=100, rss=512)},
                    {42: process_usage._Usage(user=150, exit=175)}]
        with patch("process_usage.subprocess.Popen") as launch, patch("process_usage.select.kqueue") as queue, \
                patch("process_usage.time.monotonic", side_effect=range(100)), \
                patch("process_usage._ticks", side_effect=(0, 100, 200)), \
                patch("process_usage._tree", side_effect=readings):
            process = launch.return_value
            process.pid = 42
            process.poll.side_effect = [None] * 4 + [0]
            queue.return_value.control.return_value = []
            result = measure(["unused"], ".", {})
        self.assertEqual(result["missed_samples"], 0)
        self.assertEqual([(s["cpu_pct"], s["rss_bytes"]) for s in result["samples"]], [(100, 512)])

    def execute(self, script, **options):
        return measure([sys.executable, "-c", script], ".", os.environ, **options)

    def test_inline_review_waits_for_a_complete_inspection_and_counts_one_process(self):
        def approve(line):
            self.assertEqual(line, b"review this\n")
            return b"confirmed\n"

        script = """
import sys, time
sys.stdout.write("review ")
sys.stdout.flush()
time.sleep(0.06)
print("this", flush=True)
print(input())
"""
        result = self.execute(script, interval=0.01, timeout=3, reply=approve)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["stdout"], "confirmed\n")
        self.assertGreaterEqual(result["wall_ms"], 60)
        self.assertTrue(result["samples"])

    def test_inline_review_fails_closed_before_approval(self):
        def reject(_):
            self.fail("Incomplete or oversized inspections must never be approved")

        with self.assertRaisesRegex(ValueError, "Missing complete"):
            self.execute("print('partial', end='')", reply=reject)
        with self.assertRaisesRegex(ValueError, "Oversized"):
            self.execute("print('x' * 1048576, flush=True); input()", timeout=3, reply=reject)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.execute("input()", timeout=0.15, reply=reject)

    def test_observe_split_writes_during_and_after_inline_review(self):
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "seen"

            def observe(stream, chunk, elapsed):
                events.append((stream, chunk, elapsed))
                if stream == "stderr" and chunk.endswith(b"warning"):
                    marker.touch()
                if stream == "stdout" and chunk.endswith(b"first"):
                    marker.with_suffix(".first").touch()

            def approve(line):
                self.assertEqual(line, b"review this\n")
                return b"confirmed\n"

            script = f"""
import os, time
def wait(path):
    while not os.path.exists(path):
        time.sleep(0.005)
os.write(1, b'review ')
os.write(2, b'warning')
wait({str(marker)!r})
print('this', flush=True)
answer = input()
os.write(1, b'first')
wait({str(marker.with_suffix('.first'))!r})
print(answer)
os.write(2, b'!')
"""
            result = self.execute(script, timeout=3, reply=approve, observe=observe)
        self.assertEqual(result["returncode"], 0)
        self.assertEqual((result["stdout"], result["stderr"]), ("firstconfirmed\n", "warning!"))
        for name in ("stdout", "stderr"):
            chunks = [chunk for stream, chunk, _ in events if stream == name]
            self.assertEqual(b"".join(chunks), result[name].encode())
        self.assertLess(events[1][2], result["wall_ms"])
        self.assertTrue(all(0 <= ms <= result["wall_ms"] for _, _, ms in events))

    def test_observe_exit_drains_unreported_output_in_bounded_chunks(self):
        events = []
        with patch("process_usage.select.kqueue") as queue:
            queue.return_value.control.side_effect = lambda *args: time.sleep(0.005) or []
            result = self.execute("print('x' * 150000)", timeout=3,
                                  observe=lambda *event: events.append(event))
        self.assertEqual(b"".join(data for _, data, _ in events), result["stdout"].encode())
        self.assertTrue(all(stream == "stdout" and len(data) <= 65536 and ms == result["wall_ms"]
                            for stream, data, ms in events))

    def test_observer_error_stops_command(self):
        def reject(*_):
            raise ValueError("observer failed")

        with self.assertRaisesRegex(ValueError, "observer failed"):
            self.execute("import time; print('started', flush=True); time.sleep(20)", timeout=3, observe=reject)

    def test_inaccessible_process_does_not_cancel_or_fabricate_samples(self):
        with patch("process_usage._read", side_effect=PermissionError):
            result = self.execute("import time; time.sleep(0.13); print('done')", interval=0.02)
        self.assertEqual((result["returncode"], result["stdout"]), (0, "done\n"))
        self.assertEqual(result["samples"], [])
        self.assertGreater(result["missed_samples"], 0)

    def test_transient_process_access_error_retries_the_entire_tree(self):
        read = process_usage._read
        denied = True

        def once(pid):
            nonlocal denied
            if denied:
                denied = False
                raise PermissionError
            return read(pid)

        with patch("process_usage._read", side_effect=once):
            result = self.execute("import time; time.sleep(0.15)", interval=0.02)
        self.assertEqual(result["returncode"], 0)
        self.assertTrue(result["samples"])
        self.assertEqual(result["missed_samples"], 0)

    def test_child_cpu_and_rss_include_waited_work(self):
        child = """
import sys, time
data = bytearray(32 * 1024**2)
print("child", file=sys.stderr)
end = time.monotonic() + 0.35
while time.monotonic() < end:
    pass
"""
        before = resource.getrusage(resource.RUSAGE_CHILDREN)
        result = self.execute(f"""
import subprocess, sys, time
time.sleep(0.06)
subprocess.run([sys.executable, "-c", {child!r}], check=True)
time.sleep(0.08)
print("parent")
sys.exit(3)
""", interval=0.05)
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        self.assertEqual(result["returncode"], 3)
        self.assertEqual((result["stdout"], result["stderr"]), ("parent\n", "child\n"))
        samples = result["samples"]
        self.assertGreaterEqual(len(samples), 5)
        self.assertGreaterEqual(samples[0]["elapsed_ms"], 45)
        self.assertGreater(samples[0]["cpu_pct"], 0)
        self.assertTrue(all(0 < s["rss_bytes"] and s["elapsed_ms"] <= result["wall_ms"] for s in samples))
        self.assertIn(2, {s["processes"] for s in samples})
        report = usage(samples)
        self.assertGreater(report["rss_bytes"]["peak"] - report["rss_bytes"]["low"], 24 * 1024**2)
        # Compare actual CPU work, even if other tests are competing for cores.
        actual = (after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime) * 1000
        measured = previous = 0
        for sample in samples:
            measured += (sample["elapsed_ms"] - previous) * sample["cpu_pct"] / 100
            previous = sample["elapsed_ms"]
        self.assertAlmostEqual(measured, actual, delta=25 + result["wall_ms"] - previous)

    def test_short_run_has_no_invented_zero(self):
        result = self.execute("print('x' * 1000000)", interval=3)
        self.assertEqual(result["samples"], [])
        self.assertEqual(len(result["stdout"]), 1000001)
        self.assertIsNone(usage([])["rss_bytes"]["median"])

    def test_timeout_removes_descendants_in_distinct_process_groups(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "child"
            script = f"""
import subprocess, sys
p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], start_new_session=True)
with open({str(marker)!r}, 'w') as f:
    f.write(str(p.pid))
p.wait()
"""
            with self.assertRaises(subprocess.TimeoutExpired):
                self.execute(script, timeout=0.5)
            pid = int(marker.read_text())
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
                time.sleep(0.01)
            self.fail("Descendant survived timeout cleanup")


if __name__ == "__main__":
    unittest.main()
