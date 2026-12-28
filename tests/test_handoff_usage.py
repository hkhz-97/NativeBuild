"""Use synthetic process trees to exercise the server observer and clock."""
import unittest
from unittest.mock import Mock, call, patch

import process_usage as usage
from handoff_usage import ServerUsage


def state(parent, start, **fields):
    value = usage._Usage(start=start, **fields)
    value.parent_pid = parent
    return value


class ServerUsageTests(unittest.TestCase):
    def test_only_accepted_samples_reach_callback_with_original_states_and_ticks(self):
        readings = [{1: state(None, 1, user=n)} for n in (100, 10, 200)]
        observe = Mock()
        with patch("process_usage.subprocess.Popen") as launch, patch("process_usage.select.kqueue") as queue, \
                patch("process_usage.time.monotonic", side_effect=range(100)), \
                patch("process_usage._ticks", side_effect=(0, 100, 200, 300)), \
                patch("process_usage._tree", side_effect=readings):
            launch.return_value.pid = 1
            launch.return_value.poll.side_effect = [None] * 6 + [0]
            queue.return_value.control.return_value = []
            result = usage.measure(["unused"], ".", {}, observe_tree=observe, include_ticks=True)
        self.assertEqual(observe.call_args_list, [call(readings[0], 100), call(readings[2], 300)])
        self.assertEqual([s["mach_ticks"] for s in result["samples"]], [100, 300])

    def test_nested_server_excludes_clients_and_tracks_reaped_backend(self):
        server = ServerUsage()
        server.observe_tree({1: state(None, 1)}, 100)
        server.pid = 2
        server.observe_tree({2: state(1, 2, user=10)}, 200)
        self.assertEqual(server.samples, [])
        server.observe_tree({4: state(3, 4, user=5, rss=200, exit=280),
                             3: state(2, 3, system=10, rss=20), 2: state(1, 2, user=20, rss=40),
                             5: state(1, 5, user=70, rss=40)}, 300)
        server.observe_tree({2: state(1, 2, user=30, child_user=5, child_system=10, rss=45),
                             3: state(1, 310, user=90, rss=80)}, 400)
        self.assertEqual([(s["cpu_pct"], s["rss_bytes"], s["processes"]) for s in server.samples],
                         [(25, 60, 2), (10, 45, 1)])
        self.assertEqual(server.missed_samples, 0)

    def test_incomplete_sample_does_not_rebase(self):
        server = ServerUsage()
        server.pid = 2
        for ticks, cpu in [(100, 50), (200, 30), (300, 150)]:
            server.observe_tree({2: state(1, 2, user=cpu)}, ticks)
        self.assertEqual(server.missed_samples, 1)
        sample, = server.samples
        self.assertEqual(sample["cpu_pct"], 50)
        self.assertEqual(sample["interval_ms"], 200 * usage._TICK_MS)

    def test_exit_and_pid_reuse_end_sampling(self):
        for end in [{}, {2: state(1, 2, exit=150)}, {2: state(1, 160, user=100)}]:
            with self.subTest(end=end):
                server = ServerUsage()
                server.pid = 2
                server.observe_tree({2: state(1, 2, user=10)}, 100)
                server.observe_tree(end, 200)
                server.observe_tree({2: state(1, 210, user=90)}, 300)
                self.assertEqual(server.samples, [])
                self.assertEqual(server.missed_samples, 0)
