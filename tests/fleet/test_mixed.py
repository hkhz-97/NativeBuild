"""The mixed comparison must authorize, dispatch and count the same work on every route."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import job
import measure
import mixplan
from test_measure import bundle
from test_planner import host
from test_results import job as measurement
from test_scheduled import FakeSession
import worker


class MixedTests(unittest.TestCase):
    def test_only_mixed_workers_can_receive_extra_inputs(self):
        names = (*worker.FILES, *job.MIXED_FILES)
        self.assertIn(repr(tuple(job.MIXED_FILES)), measure.command(None, mixed=True)[-1])
        self.assertNotIn("typescript/lib/", measure.command(None)[-1])
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            worker.unpack(Path(tmp), bundle(names))
        with patch.object(worker, "EXTRA", tuple(job.MIXED_FILES)):
            for bad in (names[:-1], (*names, "extra.js"), (*names, names[-1])):
                with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
                    worker.unpack(Path(tmp), bundle(bad))
            with tempfile.TemporaryDirectory() as tmp:
                worker.unpack(Path(tmp), bundle(names))
        request = dict(workload="mixed", jobs=[0], slots=1)
        with self.assertRaises(ValueError):
            worker.dispatch(request, self.fail)
        self.assertEqual(worker.dispatch(request, lambda i, _: i, mixed=True), [0])

    def test_no_unpinned_or_linked_cart_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            name = "fixtures/quick-app/src/cart.mjs"
            path = root / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                job.read_mixed(root, name)
            path.unlink()
            path.symlink_to(job.ROOT / name)
            with self.assertRaises(ValueError):
                job.read_mixed(root, name)

    def test_suite_and_sqlite_are_independent_of_compiler(self):
        with patch.object(job, "read_mixed", wraps=job.read_mixed) as read:
            self.assertEqual(job.inputs(job.ROOT, "mixed", 2), job.inputs(job.ROOT, "tiny"))
            read.assert_not_called()
            files, proof = job.inputs(job.ROOT, "mixed", 1)
            self.assertEqual(set(files), {*job.FILES, "cart.mjs", "suite.mjs"})
            self.assertIn(b'from "./suite.mjs"', files["workflow.mjs"])
            spec = json.loads(files["package.json"])["nativebuild"]["workflow"]
            self.assertEqual(spec["output_sha256"], job.output_digest("suite"))
            self.assertEqual(proof["output_sha256"], spec["output_sha256"])

    def test_reject_swapped_missing_and_duplicate_proofs(self):
        def row(i):
            return dict(measurement(i), output_sha256=job.output_digest(job.kind(i)))
        jobs = [0, 1, 2]
        rows = [row(i) for i in reversed(jobs)]
        self.assertEqual(measure.checked_jobs(rows, jobs, "mixed"), list(map(measurement, jobs)))
        for bad in (measurement(0), dict(row(1), job=0), row(2), dict(row(0), job=False), None):
            with self.assertRaises(ValueError):
                measure.checked_jobs([bad, row(1), row(2)], jobs, "mixed")
        with self.assertRaises(ValueError):
            measure.checked_jobs(rows, jobs, "tiny")

    def test_fixed_controls_get_same_starting_order_and_keep_their_ids(self):
        for route in measure.ROUTES:
            groups = measure.assign(route, 12, "mixed", 6)
            for i, (_, ids, _) in enumerate(groups):
                self.assertEqual(sorted(ids), list(range(i, 12, len(groups))))
                times = [mixplan.BASE_MS[job.kind(j)] for j in ids]
                self.assertEqual(times, sorted(times, reverse=True))

    def test_short_batch_skips_remote_setup_even_with_cached_tools(self):
        local = FakeSession(None)
        with patch.object(measure, "local_capacity", return_value=host()), \
                patch.object(measure, "LocalSession", return_value=local), \
                patch.object(measure, "Session", side_effect=AssertionError):
            report = measure.compare(["one", "two"], 3, 1, ["mixed"], 3, True, standalone=True)
        self.assertEqual(report["transport"], "local")
        self.assertFalse(report["admission"]["connect"])
        # Both short jobs fit beside the build on a single additional slot.
        self.assertEqual(local.calls, [(2, [0, 1, 2], "mixed")])
        self.assertTrue(local.closed)

    def test_actual_assignments_reported_and_learning_snapshots_preserved(self):
        workers = [FakeSession(None) for _ in range(3)]
        report = measure.scheduled_rounds(workers, 12, 3, "mixed", 6, True)
        plans = report["plans"]
        self.assertEqual(plans[0]["costs_ms"], mixplan.initial_costs(3))
        self.assertNotEqual(plans[0]["costs_ms"], plans[1]["costs_ms"])
        for i, session in enumerate(workers):
            expected = [(p["slots"][i], p["assignments"][i], "mixed")
                        for p in plans if p["slots"][i]]
            self.assertEqual(session.calls, expected)
        by_kind = report["routes"]["adaptive"]["by_kind"]
        self.assertEqual(set(by_kind), set(job.EVIDENCE))
        for name, result in by_kind.items():
            self.assertEqual(result["jobs"], 12)
            self.assertEqual(result["output_sha256"], job.output_digest(name))
            self.assertEqual(result["sample_count"], 36)
