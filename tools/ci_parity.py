"""Compare one CI reference run with one candidate run on the same platform.

Both inputs are reports that the operator exported from completed runs. This
tool starts no job, contacts no service and changes no pipeline.
"""
import argparse
import json
from pathlib import Path
import re
import sys

REPORT = {"schema_version", "source", "platform", "worker_architecture", "image_digest", "seconds", "checks", "artifacts"}
CHECK = {"name", "status", "passed", "failed", "skipped", "identity", "source", "image_digest"}
ARTIFACT = {"name", "digest", "signed"}
ARCHITECTURE = {"linux/arm64": "arm64", "linux/amd64": "amd64"}
SHA = re.compile(r"sha256:[0-9a-f]{64}")


def shaped(value, fields, what):
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError(f"{what} needs exactly these fields: {', '.join(sorted(fields))}")
    return value


def named(rows, fields, what):
    result = {}
    for row in rows:
        name = shaped(row, fields, what)["name"]
        if name in result:
            raise ValueError(f"Duplicate {what.lower()} {name}")
        result[name] = row
    return result


def validate(report):
    shaped(report, REPORT, "Report")
    if report["schema_version"] != 1 or report["platform"] not in ARCHITECTURE:
        raise ValueError("Unsupported schema version or platform")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", report["source"]) or not SHA.fullmatch(report["image_digest"]):
        raise ValueError("Expected an exact source revision and image digest")
    if type(report["seconds"]) not in (int, float) or report["seconds"] <= 0:
        raise ValueError("Expected a positive duration")
    checks, artifacts = named(report["checks"], CHECK, "Check"), named(report["artifacts"], ARTIFACT, "Artifact")
    if not checks:
        raise ValueError("A report without checks proves nothing")
    for row in artifacts.values():
        if not SHA.fullmatch(row["digest"]) or type(row["signed"]) is not bool:
            raise ValueError("Expected an artifact digest and a signature result")
    return checks, artifacts


def compare(reference, candidate):
    (expected, files), (actual, built) = validate(reference), validate(candidate)
    problems = []
    for name in ("source", "platform"):
        if reference[name] != candidate[name]:
            problems.append(f"different {name}")
    for label, report, checks in (("reference", reference, expected), ("candidate", candidate, actual)):
        if report["worker_architecture"] != ARCHITECTURE[report["platform"]]:
            problems.append(f"{label}: an emulated run cannot qualify {report['platform']}")
        for name, row in checks.items():
            if row["source"] != report["source"] or row["image_digest"] != report["image_digest"]:
                problems.append(f"{label} {name}: tested another source or image")
    for name, row in expected.items():
        other = actual.get(name)
        if other is None:
            problems.append(f"{name}: missing check")
            continue
        for field in ("status", "passed", "failed", "skipped", "identity"):
            if row[field] != other[field]:
                problems.append(f"{name}: different {field}")
    problems += [f"{name}: extra check" for name in sorted(actual.keys() - expected.keys())]
    for name, row in files.items():
        if name not in built:
            problems.append(f"{name}: missing artifact")
        elif row["signed"] and not built[name]["signed"]:
            problems.append(f"{name}: unsigned artifact")
    change = round(candidate["seconds"] / reference["seconds"] - 1, 4)
    return dict(platform=reference["platform"], parity=not problems, problems=problems,
                seconds_change=change, slower_than_limit=change > .05)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reference", type=Path)
    parser.add_argument("candidate", type=Path)
    args = parser.parse_args()
    try:
        result = compare(*(json.loads(path.read_text()) for path in (args.reference, args.candidate)))
    except (OSError, KeyError, TypeError, ValueError) as error:
        print(f"Comparison failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(not result["parity"])


if __name__ == "__main__":
    sys.exit(main())
