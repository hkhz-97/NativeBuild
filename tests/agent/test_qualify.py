import json
from pathlib import Path
import unittest

import qualify

ROWS = {"test": dict(state="covered", test="tests/agent/test_a.py::Case.test_run"), "mcp": dict(state="local", test="x")}
DONE = {name: "passed" for _, names in qualify.RECOVERY.values() for name in names}


class Qualification(unittest.TestCase):
    def test_only_a_pass_counts(self):
        for outcome in ("passed", "failed", "blocked", None):
            with self.subTest(outcome=outcome):
                outcomes = dict(DONE, **({"test_a.Case.test_run": outcome} if outcome else {}))
                routes, _, gaps = qualify.assess(ROWS, outcomes)
                self.assertEqual((routes["mapped"], routes["local"], routes[outcome or "missing"]), (1, 1, 1))
                self.assertEqual(routes["exercised"], int(outcome in ("passed", "failed")))
                self.assertEqual(bool(gaps), outcome != "passed")

    def test_pending_routes_are_missing(self):
        routes, _, gaps = qualify.assess({"test": dict(ROWS["test"], state="pending")}, dict(DONE, **{"test_a.Case.test_run": "passed"}))
        self.assertEqual((routes["mapped"], routes["missing"], len(gaps)), (0, 1, 1))

    def test_recovery_needs_every_case(self):
        name, (_, tests) = next(iter(qualify.RECOVERY.items()))
        _, recovery, gaps = qualify.assess({}, dict(DONE, **{tests[-1]: "blocked"}))
        self.assertEqual((recovery[name]["result"], len(gaps)), ("blocked", 1))

    def test_references_exist(self):
        names = set()

        def walk(suite):
            for item in suite:
                walk(item) if isinstance(item, unittest.TestSuite) else names.add(item.id())

        walk(unittest.defaultTestLoader.discover(str(qualify.HERE)))
        rows = json.loads((qualify.HERE / "routes.json").read_text())["routes"].values()
        expected = DONE.keys() | {qualify.identity(row["test"]) for row in rows if row["state"] != "local"}
        self.assertEqual(expected - names, set())

    def test_failed_subtest_fails_the_case(self):
        class Case(unittest.TestCase):
            def test_run(self):
                for value in (1, 2):
                    with self.subTest(value=value):
                        self.assertEqual(value, 2)

        with open("/dev/null", "w") as null:
            result = unittest.TextTestRunner(stream=null, resultclass=qualify.Evidence).run(Case("test_run"))
        self.assertEqual(list(result.outcomes.values()), ["failed"])


if __name__ == "__main__":
    unittest.main()
