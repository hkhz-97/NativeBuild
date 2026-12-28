import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import ci_parity

IMAGE = "sha256:" + "a" * 64


def example():
    check = dict(name="tests", status="passed", passed=12, failed=0, skipped=1, identity="b" * 64, source="c" * 40, image_digest=IMAGE)
    return dict(schema_version=1, source="c" * 40, platform="linux/arm64", worker_architecture="arm64", image_digest=IMAGE, seconds=100,
                checks=[check, dict(check, name="migrations")], artifacts=[dict(name="image", digest=IMAGE, signed=True)])


class Parity(unittest.TestCase):
    def problems(self, change):
        candidate = copy.deepcopy(example())
        change(candidate)
        result = ci_parity.compare(example(), candidate)
        self.assertEqual(result["parity"], not result["problems"])
        return result["problems"]

    def test_equal_runs(self):
        self.assertEqual(self.problems(lambda run: None), [])

    def test_differences_fail(self):
        def edit(field, value):
            return lambda run: run["checks"][0].update({field: value})

        for name, change, message in (
                ("missing", lambda run: run["checks"].pop(), "migrations: missing check"),
                ("extra", lambda run: run["checks"].append(dict(run["checks"][0], name="new")), "new: extra check"),
                ("skip", edit("skipped", 2), "tests: different skipped"),
                ("identity", edit("identity", "d" * 64), "tests: different identity"),
                ("result", edit("status", "failed"), "tests: different status"),
                ("source", edit("source", "e" * 40), "candidate tests: tested another source or image"),
                ("image", edit("image_digest", "sha256:" + "f" * 64), "candidate tests: tested another source or image"),
                ("signature", lambda run: run["artifacts"][0].update(signed=False), "image: unsigned artifact"),
                ("artifact", lambda run: run["artifacts"].clear(), "image: missing artifact"),
                ("emulation", lambda run: run.update(worker_architecture="amd64"), "candidate: an emulated run cannot qualify linux/arm64")):
            with self.subTest(name):
                self.assertEqual(self.problems(change), [message])
        self.assertIn("different platform", self.problems(lambda run: run.update(platform="linux/amd64", worker_architecture="amd64")))

    def test_incomplete_reports_are_rejected(self):
        for change in (lambda run: run.pop("source"), lambda run: run.update(source="main"), lambda run: run["checks"].clear(),
                       lambda run: run["checks"].append(run["checks"][0]), lambda run: run.update(seconds=0),
                       lambda run: run["checks"][0].pop("skipped")):
            with self.assertRaises(ValueError):
                self.problems(change)

    def test_regression_limit(self):
        for seconds, slow in ((105, False), (106, True)):
            result = ci_parity.compare(example(), dict(example(), seconds=seconds))
            self.assertEqual((result["parity"], result["slower_than_limit"]), (True, slow))


if __name__ == "__main__":
    unittest.main()
