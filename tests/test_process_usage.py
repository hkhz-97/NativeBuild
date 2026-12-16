"""Small macOS process tree checks. Run with python3 tests/test_process_usage.py."""
import os
from pathlib import Path
import resource
import subprocess
import sys
import tempfile
import time
import unittest

from process_usage import measure, usage


class ProcessUsage(unittest.TestCase):
    def execute(self, script, **options):
        return measure([sys.executable, "-c", script], ".", os.environ, **options)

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
