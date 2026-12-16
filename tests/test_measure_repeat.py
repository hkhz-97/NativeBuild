import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from measure_mixed import InvalidTrial
from measure_pilot import STAGES
from measure_repeat import RepeatTrial
from measure_scheduler import TRACE, FIELDS


class RepeatTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        base = Path(work.name).resolve()
        node = base / "node"
        node.touch(mode=0o755)
        args = SimpleNamespace(runtime=node, binary="nb", count=2)
        self.direct = RepeatTrial(base / "direct", args, "node")
        self.candidate = RepeatTrial(base / "candidate", args, "candidate")
        self.assertEqual(self.direct.executable, node)
        self.assertEqual(self.candidate.executable, node)

    def test_direct_uses_independent_proofs_and_child_clocks(self):
        trial = self.direct

        def run(cmd, env, cwd, feedback):
            self.assertEqual(cmd, ["node", "workflow.mjs"])
            with (cwd / "workflow-result.json").open("x") as result:
                json.dump(trial.expected, result)
            with (cwd / "workflow-output.txt").open("x") as output:
                output.write("notes:paper\nphotos:cloud\n")
            return dict(returncode=0, stderr="workflow ready\n", wall_ms=12, feedback_ms=1)

        with patch("measure_pilot.timed", side_effect=run), patch("measure_pilot.check_ports"):
            result = trial.batch()
        self.assertEqual(result["child_ms"], [12, 12])
        self.assertEqual(result["wall_ms"], 24)
        with patch.object(trial, "run", side_effect=[[1, 2], [3]]):
            self.assertEqual(trial.batch(sample=True), [1, 2, 3])

    def test_inspection_and_verified_batch_must_agree(self):
        trial = self.candidate
        task = dict(workflow=dict(repetitions=2, node_identity=trial.node_identity,
                                  entry="workflow.mjs", expected_result=trial.expected),
                    approval="digest", source_hash="inputs")
        with patch.object(trial, "cli", return_value={"tasks": {"verify": task}}) as cli:
            self.assertEqual(trial.command()[0], ["nb", "verify", trial.project,
                                                 "--repeat", "2", "--approve", "digest"])
            cli.assert_called_once_with("inspect", trial.project, "--repeat", "2")
            task["workflow"]["repetitions"] = 1
            with self.assertRaises(InvalidTrial):
                trial.command()
            task["workflow"]["repetitions"] = 2
        start = dict(status="running", run_id=1, details=dict(request_id=2))
        end = dict(status="passed", run_id=1, task="verify", source_hash="inputs",
                   checks=dict(full="passed", database="passed"),
                   details=dict(request_id=2, workflow_id=1, workflow_stages=STAGES, queue_ms=0,
                                workflow_repetitions=2, workflow_result=trial.expected))
        phases = dict.fromkeys(FIELDS, 0)
        phases["children"] = 1
        out = dict(returncode=0, stdout=json.dumps(start) + "\n" + json.dumps(end),
                   stderr="workflow ready\n" * 2 + TRACE + json.dumps(phases))
        with patch.object(trial, "cli", return_value={"requests": []}), patch("measure_pilot.check_ports") as ports:
            with self.assertRaises(ValueError):
                trial.record(dict(out, stderr="workflow ready\n"), task, set())
            with self.assertRaisesRegex(ValueError, "Incomplete workflow batch"):
                end["details"]["workflow_repetitions"] = 1
                trial.record(dict(out, stdout=json.dumps(start) + "\n" + json.dumps(end)), task, set())
            self.assertEqual(trial.record(out, task, set())["run_id"], 1)
            ports.assert_called_with(out["stderr"], expected=8)
            with self.assertRaises(ValueError):
                trial.record(out, task, set())
