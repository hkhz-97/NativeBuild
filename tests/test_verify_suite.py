import json
from pathlib import Path
import re
import tempfile
import unittest

from measure_app import fingerprint
import verify_suite as suite
import verify_type_graph


class VerificationSuiteTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.project = Path(work.name).resolve()
        self.originals = suite.quick_app.fixture.template()
        for name, content in self.originals.items():
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

    def evidence(self, duplicate=False):
        files = list((self.project / "test").glob("*.test.mjs"))
        identities = []
        for path in files:
            text = path.read_text()
            group = re.search(r'describe\("([^"]+)"', text)[1]
            for title in re.findall(r'it\("([^"]+)"', text):
                row = [str(path.relative_to(self.project)), f"{group} {title}", "passed"]
                identities.append(json.dumps(row, separators=(",", ":")))
        if duplicate:
            identities[-1] = identities[-2]
        return dict(total=len(identities), passed=len(identities), files=len(files), skipped=0, failed=0,
                    todo=0, pending_suites=0, skipped_files=0, identity_sha256=fingerprint(identities))

    def test_existing_suite_is_unchanged(self):
        self.assertEqual(suite.install(self.project, 2), {})
        suite.check(self.evidence(), 2)
        with self.assertRaises(RuntimeError):
            suite.check(self.evidence(), 12)

    def test_expanded_suite_coexists_with_types_and_preserves_originals(self):
        graph = verify_type_graph.install(self.project)
        generated = suite.install(self.project, 12)
        self.assertEqual(sum(p.parent.name == "src" for p in generated), 282)
        self.assertEqual(sum(p.parent.name == "test" for p in generated), 10)
        for name, content in {**graph, **generated, verify_type_graph.ROUTE: verify_type_graph.HANDLER}.items():
            self.assertEqual((self.project / name).read_bytes(), content)
        for name, content in self.originals.items():
            if Path(name) != verify_type_graph.ROUTE:
                self.assertEqual((self.project / name).read_bytes(), content)
        tests = self.evidence()
        self.assertEqual(tests["passed"], 246)
        suite.check(tests, 12)
        with self.assertRaises(RuntimeError):
            suite.check(tests, 2)

    def test_missing_skipped_or_duplicate_tests_fail(self):
        suite.install(self.project, 12)
        tests = self.evidence()
        for changes in (dict(total=245, passed=245), dict(files=11), dict(passed=245, skipped=1),
                        dict(passed=245, todo=1), dict(skipped_files=1), dict(pending_suites=1)):
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                suite.check(dict(tests, **changes), 12)
        with self.assertRaisesRegex(RuntimeError, "identities|paths, titles"):
            suite.check(self.evidence(duplicate=True), 12)

    def test_reject_unsupported_sizes_and_existing_inputs(self):
        for size in (1, 12.0, 24):
            with self.assertRaises(ValueError):
                suite.install(self.project, size)
            with self.assertRaises(ValueError):
                suite.check(self.evidence(), size)
        original = self.project / "src/item.mjs"
        original.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            suite.install(self.project, 12)
        self.assertEqual(original.read_bytes(), b"keep")
