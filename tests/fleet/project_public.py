"""Fixed, independently verifiable test groups for the bundled quick application."""
import hashlib
from pathlib import Path
import signal
import tempfile

import app_bundle
import app_result
import project_evidence
import project_runner
import project_selection


OVERLAY_SHA256 = "ad4375e9983048e809cad8cc8bfd4934ca0ca2a6392577751ccaf0d4fb150669"
# Sorted [relative path, full title, outcome] lines from the reviewed fixture.
EXPECTED = (
    dict(files=4, tests=75, identity_sha256="24f196fb03b12aeda236f955be4c7ac319245a00c54fcd0e2e63345dece3ac57"),
    dict(files=4, tests=96, identity_sha256="1478f8bb8ba1f9ecf9b46b2c651f866dbd514a2755fdb554e2a5ce8274e0f145"),
    dict(files=4, tests=75, identity_sha256="e5ae8a92f65a4cf9a437fe54c10a0e089a4da3785f06b06f9e59c86f54d2a715"),
)
COMMANDS = {b"shard 1\n": 1, b"shard 2\n": 2}


def prepare(project):
    import quick_tests

    app_bundle.reviewed_sources()
    app_bundle.fixture.validate_sources(project)
    overlay = quick_tests.expanded_files()
    digest = hashlib.sha256()
    for path, data in sorted(overlay.items()):
        digest.update(str(path).encode() + b"\0" + hashlib.sha256(data).digest())
    if digest.hexdigest() != OVERLAY_SHA256:
        raise ValueError("Unreviewed test overlay")
    for path, data in overlay.items():
        with (project / path).open("xb") as target:
            target.write(data)
    files = [str(path) for path in (*quick_tests.BASE_TESTS, *overlay)]
    return project_selection.select(project, files, 3)


def _metrics(row):
    if type(row) is not dict or row.keys() != app_result.COMMON:
        raise ValueError("Unexpected measurement fields")
    app_result._measurements(row)
    if (row["sample_count"] + row["missed_samples"]) * project_runner.INTERVAL_MS > row["wall_ms"] + .01:
        raise ValueError("Too many samples for this measurement")


def validate(report, indexes):
    if (type(report) is not dict or report.keys() != {"inspection", "groups", "test_ms"}
            or not app_result._number(report["test_ms"]) or type(report["groups"]) is not list
            or len(report["groups"]) != len(indexes)):
        raise ValueError("Invalid group report")
    _metrics(report["inspection"])
    for row, i in zip(report["groups"], indexes):
        if (type(row) is not dict or row.keys() != {"index", "proof", "metrics"}
                or type(row["index"]) is not int or row["index"] != i):
            raise ValueError("Unexpected group")
        project_evidence.validate_proof(row["proof"], EXPECTED[i]["files"], EXPECTED[i])
        _metrics(row["metrics"])
        if row["metrics"]["wall_ms"] > report["test_ms"]:
            raise ValueError("Group exceeds test interval")
    return report


def run(binary, node, source, indexes):
    from standalone_probe import clone

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        project = root / "app"
        clone(source, project)
        groups = prepare(project)
        task, inspection = project_runner.inspect_project(binary, node, project, root)
        result = project_runner.execute(binary, node, project, root, task, groups, indexes)
        return validate(dict(inspection=inspection, **result), indexes)


def _request(stream):
    signal.alarm(600)
    try:
        return stream.readline(32)
    finally:
        signal.alarm(0)


def serve(root, stream, send, source):
    """The worker gets exactly one numbered public group, never a project argument."""
    command = _request(stream)
    if command in (b"", b"quit\n"):
        return
    if command not in COMMANDS:
        raise ValueError("Expected a numbered public group")
    send(run(root / "nativebuild", root / "node", source, (COMMANDS[command],)))
    if _request(stream) not in (b"", b"quit\n"):
        raise ValueError("Expected end of public rehearsal")
