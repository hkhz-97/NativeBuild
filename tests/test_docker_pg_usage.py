"""Use synthetic Linux process snapshots and a mocked exec client."""
import subprocess
import unittest
from unittest.mock import patch

from docker_pg_usage import PostgresUsage


class PostgresUsageTests(unittest.TestCase):
    def collect(self, data, status=0, timeout=False):
        argv = ["docker", "exec", "-i", "test"]
        with patch("docker_pg_usage.subprocess.Popen") as launch:
            process = launch.return_value
            process.returncode = status
            if timeout:
                process.communicate.side_effect = [subprocess.TimeoutExpired(argv, 3), (None, None)]
            with PostgresUsage(argv, {}) as pg:
                self.assertEqual(launch.call_args.args[0][:-1], argv + ["perl", "-e"])
                self.assertIs(launch.call_args.kwargs["stdin"], subprocess.PIPE)
                output = launch.call_args.kwargs["stdout"]
                output.write(data)
            self.assertTrue(output.closed)
            self.assertEqual(process.kill.called, timeout)
        return pg

    def test_child_cpu_moves_to_its_parent_when_reaped(self):
        # Each worker record contains pid, parent, start tick, total CPU ticks and RSS KiB.
        pg = self.collect(b"100 2,1,80,5,20 3,2,90,4,50\n"
                          b"102 2,1,80,6,25 3,2,90,6,45\n"
                          b"104 2,1,80,13,22\n")
        self.assertEqual(pg.samples, [dict(cpu_pct=150, rss_bytes=70 * 1024),
                                      dict(cpu_pct=50, rss_bytes=22 * 1024)])
        self.assertIsNone(pg.unavailable)
        self.assertEqual(pg.missed_samples, 0)

    def test_restart_and_reused_pid_begin_new_intervals(self):
        pg = self.collect(b"10 2,1,5,4,30\n12 2,1,11,1,20\n14 2,1,11,3,21\n"
                          b"16\n18 4,1,17,1,10\n20 4,1,17,1,20\n")
        self.assertEqual([s["cpu_pct"] for s in pg.samples], [100, 0])
        self.assertEqual(pg.missed_samples, 0)

    def test_bad_samples_do_not_move_the_baseline(self):
        pg = self.collect(b"10 2,1,5,4,20\n10 2,1,5,6,20\n12 !\n"
                          b"14 2,1,5,3,20\n16 2,1,5,5,20 4,1,15,2,8\n18 2,1,5,6,21\n")
        self.assertEqual(pg.samples, [dict(cpu_pct=25, rss_bytes=21 * 1024)])
        self.assertEqual(pg.missed_samples, 4)

    def test_unavailable_and_timeout_do_not_report_zeros(self):
        with patch("docker_pg_usage.subprocess.Popen", side_effect=OSError):
            with PostgresUsage(["docker"], {}) as pg:
                self.assertEqual(pg.unavailable, "launch_failed")
        for result, reason in [(self.collect(b"10\n"), "no_samples"), (self.collect(b"", 127), "perl_missing"),
                               (self.collect(b"", 1), "probe_failed"), (self.collect(b"", -9, True), "timeout")]:
            self.assertEqual(result.samples, [])
            self.assertEqual(result.unavailable, reason)
