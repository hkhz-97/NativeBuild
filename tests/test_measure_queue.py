"""Offline checks for independent scheduler evidence."""
import unittest

from measure_queue import InvalidTrial, concurrency, measure_reads, validate_queue


def request(n, project):
    return dict(request_id=n, project=project, status="queued", reason="legacy",
                task="build", run_id=None)


def marker(action, owner, project):
    return action, project, owner, owner + 100, 2 if action == "end" else 1


class QueueEvidence(unittest.TestCase):
    def test_duplicates_need_distinct_tickets_and_no_running_jobs(self):
        projects = ["a", "a"]
        rows = [request(1, "a"), request(2, "a")]
        self.assertEqual(validate_queue(rows, projects), {1: "a", 2: "a"})
        for change in (dict(request_id=1), dict(project="b"), dict(reason=None),
                       dict(status="running"), dict(run_id=1)):
            with self.subTest(change=change), self.assertRaises(InvalidTrial):
                validate_queue([rows[0], dict(rows[1], **change)], projects)

    def test_reads_require_stable_identities(self):
        reads = iter([[request(5, "a"), request(6, "b")],
                      [request(5, "b"), request(6, "a")]])
        with self.assertRaises(InvalidTrial):
            measure_reads(lambda: next(reads), ["a", "b"], {})

    def test_completed_work_can_reuse_a_checkout_without_overlapping(self):
        expected = {1: "a", 2: "b", 3: "c", 4: "a"}
        events = [marker("start", i, expected[i]) for i in (1, 2, 3)]
        events.extend([marker("end", 1, "a"), marker("start", 4, "a")])
        events.extend(marker("end", i, expected[i]) for i in (2, 3, 4))
        self.assertEqual(concurrency(events, expected), 3)
        for invalid in (events[:-1], events + [events[-1]], events[1:],
                        events[:1] + events, [marker("start", 3, "d")] + events[1:]):
            with self.subTest(invalid=invalid), self.assertRaises(InvalidTrial):
                concurrency(invalid, expected)

    def test_markers_catch_excess_concurrency_and_worktree_conflicts(self):
        for projects in ("abcd", "aabc"):
            expected = dict(enumerate(projects))
            events = [marker(action, i, project) for action in ("start", "end")
                      for i, project in expected.items()]
            with self.assertRaisesRegex(InvalidTrial, "limit exceeded|Overlapping writers"):
                concurrency(events, expected)


if __name__ == "__main__":
    unittest.main()
