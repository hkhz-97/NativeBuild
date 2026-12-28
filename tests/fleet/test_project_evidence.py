"""Tamper with synthetic test-files events without launching a worker or Vitest."""
import json
import unittest

from project_evidence import validate_event, validate_proof


SOURCE = "ab" * 32
PROOF = dict(files=1, tests=1, identity_sha256="cd" * 32)


def events():
    common = dict(run_id=1, task="test-files", source_hash=SOURCE, project="example")
    pending = dict(database="pending", full="pending", linux="pending", ci="pending")
    tests = dict(files=1, total=1, passed=1, failed=0, skipped=0, todo=0, pending_suites=0,
                 skipped_files=0, identity_sha256=PROOF["identity_sha256"])
    start = dict(application=True, requested_workers=1, effective_workers=1)
    details = dict(start, selection="files", workers=1, stage="test", tests=tests)
    return [dict(common, status="running", checks=dict(pending, fast="running"), exit_code=None, details=start),
            dict(common, status="passed", checks=dict(pending, fast="passed"), exit_code=0, details=details)]


def encode(pair):
    return "".join(json.dumps(row) + "\n" for row in pair)


class ProjectEvidenceTests(unittest.TestCase):
    def test_only_exact_assertion_coverage_leaves_worker(self):
        pair = events()
        self.assertEqual(validate_event(encode(pair), SOURCE, 1, 1), PROOF)
        details = pair[1]["details"]
        for event in pair:
            event["details"].update(requested_workers=None, effective_workers=2)
        details.update(workers=2, pool="forks", node_compile_cache=False, in_place=False)
        details["tests"].update(files=2, passed=3, total=3, uuid_v4_titles=1,
                                identity_without_uuid_v4_sha256="f" * 64)
        proof = validate_event(encode(pair).rstrip(), SOURCE, 2, 2)
        self.assertEqual(proof, dict(PROOF, files=2, tests=3))
        with self.assertRaises(ValueError):
            validate_proof(proof, 2, dict(proof, identity_sha256="f" * 64))

    def test_exactly_two_unambiguous_json_events(self):
        pair = events()
        valid = encode(pair)
        for stdout in (None, b"", "", valid + "\n", "log\n" + valid, valid + valid,
                       encode(pair[:1]), encode(pair[::-1]), encode([None, pair[1]]),
                       valid.replace('"total": 1', '"total": 0, "total": 1'),
                       valid.replace('"run_id": 1', '"run_id": 2, "run_id": 1'),
                       valid.replace('"example"', 'NaN'), "bad\n{}\n"):
            with self.subTest(stdout=stdout), self.assertRaises(ValueError):
                validate_event(stdout, SOURCE, 1, 1)

    def test_reject_wrong_run_source_or_scope(self):
        for i in (0, 1):
            for key, value in (("task", "test"), ("source_hash", "a" * 64), ("run_id", 2),
                               ("run_id", 0), ("run_id", 1.0), ("run_id", True), ("status", "failed"),
                               ("exit_code", False), ("stop_requested", True), ("skip_reason", "stale"),
                               ("artifact", "build"), ("checks", []), ("details", None)):
                pair = events()
                pair[i][key] = value
                with self.subTest(i=i, key=key, value=value), self.assertRaises(ValueError):
                    validate_event(encode(pair), SOURCE, 1, 1)
            for key, value in (("fast", "pending"), ("test", "passed"), ("full", "passed"),
                               ("database", "passed")):
                pair = events()
                pair[i]["checks"][key] = value
                with self.subTest(i=i, key=key), self.assertRaises(ValueError):
                    validate_event(encode(pair), SOURCE, 1, 1)
            for key, value in (("effective_workers", True), ("requested_workers", 2),
                               ("application", 1), ("selection", "all"), ("fallback", "all")):
                pair = events()
                pair[i]["details"][key] = value
                with self.subTest(i=i, key=key), self.assertRaises(ValueError):
                    validate_event(encode(pair), SOURCE, 1, 1)
        for source, files, workers in (("b" * 64, 1, 1), (SOURCE, 2, 1), (SOURCE, True, 1),
                                       (SOURCE, 1, 2), (SOURCE, 1, True), (SOURCE, 1, 1.0)):
            with self.subTest(files=files, workers=workers), self.assertRaises(ValueError):
                validate_event(encode(events()), source, files, workers)

    def test_no_fallback_reuse_or_in_place_execution(self):
        for key, value in (("workers", True), ("workers", 1.0), ("stage", "build"),
                           ("pool", "threads"), ("native_imports", True), ("in_place", True),
                           ("node_compile_cache", 0), ("reused_from_run_id", 4), ("tests", [])):
            pair = events()
            pair[1]["details"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                validate_event(encode(pair), SOURCE, 1, 1)

    def test_strict_counts_and_complete_files(self):
        for key, value in events()[1]["details"]["tests"].items():
            invalid = (None, 1 - value, float(value), bool(value)) if type(value) is int else (None,)
            for wrong in invalid:
                pair = events()
                tests = pair[1]["details"]["tests"]
                if wrong is None:
                    del tests[key]
                else:
                    tests[key] = wrong
                with self.subTest(key=key, wrong=wrong), self.assertRaises(ValueError):
                    validate_event(encode(pair), SOURCE, 1, 1)
        for changes in (dict(total=0, passed=0), dict(empty_files_sha256=SOURCE),
                        dict(nonpassing_files_sha256=SOURCE), dict(uuid_v4_titles=1),
                        dict(uuid_v4_titles=True, identity_without_uuid_v4_sha256=SOURCE),
                        dict(uuid_v4_titles=2, identity_without_uuid_v4_sha256=SOURCE),
                        dict(uuid_v4_titles=1, identity_without_uuid_v4_sha256="invalid")):
            pair = events()
            pair[1]["details"]["tests"].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_event(encode(pair), SOURCE, 1, 1)

    def test_validate_both_proofs_before_comparing(self):
        self.assertEqual(validate_proof(PROOF, 1, PROOF.copy()), PROOF)
        for wrong in ([], {}, dict(PROOF, project="extra"), dict(PROOF, files=True),
                      dict(PROOF, tests=True), dict(PROOF, tests=1.0), dict(PROOF, tests=0),
                      dict(PROOF, tests=2**64), dict(PROOF, files=2)):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                validate_proof(wrong, 1)
            with self.subTest(expected=wrong), self.assertRaises(ValueError):
                validate_proof(PROOF, 1, wrong)
        for digest in (None, 1, "G" * 64, "A" * 64, "0" * 63, SOURCE + "\n"):
            with self.subTest(digest=digest), self.assertRaises(ValueError):
                validate_proof(dict(PROOF, identity_sha256=digest), 1)
        for expected in (dict(PROOF, tests=2), dict(PROOF, identity_sha256=SOURCE)):
            with self.assertRaises(ValueError):
                validate_proof(PROOF, 1, expected)
        with self.assertRaises(ValueError):
            validate_proof(dict(PROOF, files=2), 2)


if __name__ == "__main__":
    unittest.main()
