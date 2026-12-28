"""Reduce an isolated NativeBuild test-files run to comparable Vitest evidence."""
import json
import re


ZERO_COUNTS = {"failed", "skipped", "todo", "skipped_files", "pending_suites"}
TEST_FIELDS = ZERO_COUNTS | {"files", "total", "passed", "identity_sha256"}
UUID_FIELDS = {"uuid_v4_titles", "identity_without_uuid_v4_sha256"}


def _require(ok):
    if not ok:
        raise ValueError("Invalid selected Vitest evidence")


def _count(value):
    return type(value) is int and 0 <= value < 2**64


def _digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def validate_proof(proof, file_count, expected=None):
    """Compare exact identities only after checking both sides for numeric aliases."""
    _require(_count(file_count) and file_count > 0)
    _require(type(proof) is dict and proof.keys() == {"files", "tests", "identity_sha256"})
    _require(_count(proof["files"]) and proof["files"] == file_count
             and _count(proof["tests"]) and proof["tests"] >= file_count
             and _digest(proof["identity_sha256"]))
    if expected is not None:
        _require(proof == validate_proof(expected, file_count))
    return proof


def _unique(pairs):
    row = dict(pairs)
    _require(len(row) == len(pairs))
    return row


def _invalid_constant(_):
    raise ValueError("Invalid JSON number")


def _event(line):
    try:
        return json.loads(line, object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        raise ValueError("Invalid NativeBuild event") from None


def validate_event(stdout: str, source: str, file_count: int, workers: int) -> dict:
    """Check both CLI events and discard all project, title and run metadata."""
    _require(type(stdout) is str and _digest(source) and _count(workers) and 1 <= workers <= 255)
    lines = stdout.removesuffix("\n").split("\n")
    _require(len(lines) == 2)
    start, end = map(_event, lines)
    for event, status in ((start, "running"), (end, "passed")):
        _require(type(event) is dict and event.get("task") == "test-files"
                 and event.get("source_hash") == source and event.get("status") == status
                 and _count(event.get("run_id")) and 0 < event["run_id"] < 2**63
                 and event.get("artifact") is None and event.get("skip_reason") is None
                 and event.get("stop_requested", False) is False)
        if event is end or "checks" in event:
            checks = event.get("checks")
            _require(type(checks) is dict and checks.get("fast") == status
                     and checks.get("full") == "pending" and checks.get("test") is None
                     and all(v == "pending" for k, v in checks.items() if k not in ("fast", "test")))
        details = event.get("details", {})
        _require(type(details) is dict and details.get("fallback") is None
                 and details.get("pool", "forks") == "forks" and "native_imports" not in details
                 and "reused_from_run_id" not in details and details.get("in_place", False) is False
                 and details.get("node_compile_cache", False) is False)
        for key in ("workers", "effective_workers", "requested_workers"):
            if key in details and not (key == "requested_workers" and details[key] is None):
                _require(_count(details[key]) and details[key] == workers)
        if event is start:
            _require(details.get("application", True) is True and "tests" not in details
                     and details.get("selection", "files") == "files")
    _require(start["run_id"] == end["run_id"] and start.get("exit_code") is None
             and _count(end.get("exit_code")) and end["exit_code"] == 0)
    details = end.get("details")
    _require(type(details) is dict and details.get("application") is True and "workers" in details
             and details.get("selection") == "files" and details.get("stage", "test") == "test")
    tests = details.get("tests")
    # gate.rs adds separate fingerprints for empty or nonpassing files. Neither
    # belongs in a successful shard, even if the remaining assertions all pass.
    _require(type(tests) is dict and tests.keys() in (TEST_FIELDS, TEST_FIELDS | UUID_FIELDS))
    _require(all(_count(tests[k]) and tests[k] == 0 for k in ZERO_COUNTS)
             and _count(tests["passed"]) and tests["passed"] == tests["total"])
    proof = validate_proof(dict(files=tests["files"], tests=tests["total"],
                                identity_sha256=tests["identity_sha256"]), file_count)
    if "uuid_v4_titles" in tests:
        _require(_count(tests["uuid_v4_titles"]) and 0 < tests["uuid_v4_titles"] <= tests["total"]
                 and _digest(tests["identity_without_uuid_v4_sha256"]))
    return proof
