"""Exercise approvals, evidence and cleanup without starting a workflow or service."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import job


class JobTest(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.root = Path(private.name).resolve()
        for name in ("node", "nativebuild"):
            (self.root / name).touch(mode=0o700)
        self.fixture = self.root / "fixtures" / "workflow"
        self.fixture.mkdir(parents=True)
        files, self.proof = job.inputs(job.ROOT, "tiny")
        for name, data in files.items():
            (self.fixture / name).write_bytes(data)
        self.task = dict(approval="a" * 64, source_hash="b" * 64, install=False, database=True,
                         workflow=dict(entry="workflow.mjs", workers=2, expected_result=self.proof,
                                       node_identity=job.node_identity(self.root / "node")))
        details = dict(queue_ms=1, workflow_id=7, request_id=5, requested_workers=2, effective_workers=2,
                       workflow_result=self.proof, workflow_stages=self.proof["stages"])
        self.end = dict(status="passed", task="verify", run_id=7, source_hash=self.task["source_hash"],
                        checks=dict(full="passed", database="passed"), details=details)
        self.seen = []
        sampler = type("Sampler", (), dict(measure=self.measure, usage=self.usage))
        mocks = [patch.dict(sys.modules, {"process_usage": sampler}),
                 patch.object(job.subprocess, "check_output", return_value=b'{"requests":[]}'),
                 patch.object(job.socket, "socket")]
        for mock in mocks:
            self.addCleanup(mock.stop)
        _, self.queue, probe = [m.start() for m in mocks]
        self.port = probe.return_value.__enter__.return_value.connect_ex
        self.port.return_value = 61

    @staticmethod
    def usage(samples):
        return {key: dict.fromkeys(("low", "median", "peak"), samples[0][key])
                for key in ("cpu_pct", "rss_bytes")}

    def measure(self, argv, project, env, **options):
        self.assertEqual(options["interval"], 0.005)
        self.assertEqual(argv[2:5], [project, "--workers", "2"])
        self.assertEqual(Path(env["HOME"]), project.parent)
        self.assertEqual(Path(env["NATIVEBUILD_HOME"]), project.parent / "state")
        if argv[1] == "inspect":
            self.seen.append(project)
            report = dict(source_hash=self.task["source_hash"], tasks=dict(verify=self.task))
            return dict(returncode=0, stdout=json.dumps(report), wall_ms=2, samples=[], missed_samples=1)
        self.assertEqual(argv[5:], ["--approve", self.task["approval"]])
        start = dict(status="running", run_id=7, details=dict(request_id=5))
        logs = "workflow prepared 2 workers\nworkflow ready\n" + "".join(
            f"workflow port {n}\n" for n in range(5000, 5004))
        return dict(returncode=0, stdout=json.dumps(start) + "\n" + json.dumps(self.end),
                    stderr=logs, wall_ms=15, samples=[dict(cpu_pct=70, rss_bytes=4096)], missed_samples=0)

    def tearDown(self):
        self.assertEqual(list(self.root.glob("job-*")), [])

    def test_isolated_jobs_report_only_measurements(self):
        with ThreadPoolExecutor(max_workers=3) as pool:
            rows = list(pool.map(lambda i: job.run_job(self.root, i, "tiny"), range(3)))
        self.assertEqual(len(set(self.seen)), 3)
        for i, row in enumerate(rows):
            self.assertEqual(row, dict(job=i, wall_ms=17, inspect_ms=2, run_ms=15, queue_ms=1,
                                       sample_count=1, missed_samples=1, unsampled_commands=1,
                                       **self.usage([dict(cpu_pct=70, rss_bytes=4096)])))

    def test_only_extend_the_disposable_worker(self):
        cpu, expected = job.inputs(self.root, "cpu")
        tiny, proof = job.inputs(self.root, "tiny")
        self.assertEqual(proof, expected)
        self.assertEqual(cpu, dict(tiny, **{"worker.mjs": job.CPU + tiny["worker.mjs"]}))

    def test_reject_unreviewed_input_before_inspection(self):
        for key, name in [(True, "tiny"), (-1, "tiny"), (10000, "cpu"), (0, "other")]:
            with self.assertRaises(ValueError):
                job.run_job(self.root, key, name)
        (self.fixture / "worker.mjs").write_text("changed")
        with self.assertRaises(ValueError):
            job.run_job(self.root, 0, "cpu")
        self.assertFalse(self.seen)

    def test_reject_wrong_approval_context_and_incomplete_evidence(self):
        for record, changes in [(self.task, {"install": True}), (self.task["workflow"], {"workers": 1}),
                                (self.end, {"source_hash": "stale"}), (self.end["details"], {"request_id": 8}),
                                (self.end["details"], {"workflow_result": dict(self.proof, skipped=False)})]:
            with self.subTest(changes=changes), patch.dict(record, changes), self.assertRaises(ValueError):
                job.run_job(self.root, 0, "tiny")
        self.port.return_value = 0
        with self.assertRaises(ValueError):
            job.run_job(self.root, 0, "tiny")
        self.port.return_value = 61
        self.queue.return_value = b'{"requests":[1]}'
        with self.assertRaises(ValueError):
            job.run_job(self.root, 0, "tiny")
