import copy
import unittest

from measure_pilot import check_proof, check_job, expected_proof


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

    def test_external_queue_cannot_fall_back_to_direct(self):
        job = dict(command="node workflow.mjs", state="passed", exitCode=0, lane="ci",
                   createdAt=10, startedAt=14, finishedAt=15)
        self.assertEqual(check_job(job), 4)
        for error in (dict(startedAt=None), dict(finishedAt=13), dict(command="npm test"),
                      dict(state="cancelled"), dict(exitCode=1), dict(lane="other")):
            with self.assertRaises(ValueError):
                check_job({**job, **error})
