import copy
from pathlib import Path
import tempfile
import unittest

from measure_pilot import Trial, check_proof, expected_proof


class PilotTests(unittest.TestCase):
    def setUp(self):
        self.proof = expected_proof(dict(
            tests=[dict(path=f"{group}.mjs", title="stores the object") for group in ("a", "b")],
            output_sha256="b" * 64))

    def test_equal_counts_do_not_prove_coverage(self):
        check_proof(self.proof, self.proof)
        for modify in (lambda r: r["tests"].reverse(),
                       lambda r: r["tests"][0].update(title="different"),
                       lambda r: r["tests"][1].update(status="failed"),
                       lambda r: r.update(skipped=1), lambda r: r.update(pending=False),
                       lambda r: r["stages"].remove("restart"),
                       lambda r: r.update(output_sha256="c" * 64)):
            altered = copy.deepcopy(self.proof)
            modify(altered)
            with self.assertRaises(ValueError):
                check_proof(altered, self.proof)

    def test_reference_runs_node_directly(self):
        with tempfile.TemporaryDirectory() as work:
            trial = Trial(Path(work), Path("unused"), "node")
            self.assertEqual(trial.command(), (["node", "workflow.mjs"], None))
            self.assertFalse(trial.scheduled)
            self.assertFalse(trial.native)
