"""Plan isolated tests with an operator-configured CLI. Never run a project task."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess


def digest(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def compatible(catalog):
    if not isinstance(catalog, dict):
        return False
    data = dict(catalog)
    fingerprint = data.pop("fingerprint", None)
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return bool(type(data.get("schema_version")) is int and data["schema_version"] == 1
            and re.fullmatch(r"0\.1\.\d+", str(data.get("binary_version")))
            and data.get("project_eligibility") == "inspect"
            and hashlib.sha256(canonical.encode()).hexdigest() == fingerprint
            and {"inspect", "test", "index"} <= {
                row.get("id") for row in data.get("commands", []) if isinstance(row, dict)
            })


def relative(path):
    return (isinstance(path, str) and path and not path.startswith("-")
            and path.isprintable() and "\\" not in path
            and ":" not in path and all(part not in ("", ".", "..") and not part.startswith("-")
                                        for part in path.split("/")))


def eligible(task):
    return (isinstance(task, dict) and digest(task.get("source_hash"))
            and digest(task.get("approval")) and task.get("install") is False
            and all(task.get(key, False) is False for key in
                    ("database", "cache_only", "in_place", "native_imports")))


def select(plan, hint, changed):
    tasks = plan.get("tasks", {})
    task, files = "test", []
    focused = tasks.get("test-files")
    tests = hint.get("tests")
    if (changed and eligible(focused) and hint.get("status") == "ready"
            and hint.get("advisory") is True and hint.get("selection") == "files"
            and hint.get("source_hash") == focused["source_hash"]
            and hint.get("changed") == sorted(set(changed))
            and isinstance(tests, list) and tests and all(map(relative, tests))
            and len(tests) == len(set(tests))):
        task, files = "test-files", tests
    if not eligible(tasks.get(task)):
        reason = "No eligible isolated test task. Check the project's documented commands."
        if "existing local npm installation" in str(plan.get("next_unavailable", "")):
            reason = "Missing local dependencies. Ask the owner for a prepared checkout."
        return {"unavailable": reason}
    return {"task": task, "files": files, "source_hash": tasks[task]["source_hash"]}


def propose(binary, project, changed, read):
    catalog = read(binary, "capabilities", "--json")
    if not compatible(catalog):
        return {"unavailable": "Check the configured CLI and its compatible v1 catalog."}
    plan = read(binary, "inspect", project)
    hint = {}
    if changed and all(map(relative, changed)):
        args = [arg for path in changed for arg in ("--changed", path)]
        try:
            hint = read(binary, "index", project, *args)
        except (ValueError, subprocess.SubprocessError):
            pass
    if read(binary, "capabilities", "--json") != catalog:
        return {"unavailable": "CLI changed. Discard the review and rediscover."}
    result = select(plan, hint, changed)
    if "task" in result:
        result["fingerprint"] = catalog["fingerprint"]
        result["writes"] = "Temporary checkout and local run state. Project code runs unsandboxed."
        result["pending"] = ["broader verification", "release checks"]
        if result["files"]:
            result["pending"].insert(0, "full suite")
        result["argv"] = [binary, "test", project, "--approve", "<reviewed-digest>"]
        for path in result["files"]:
            result["argv"].extend(["--file", path])
    return result


def query(*args):
    data = subprocess.check_output(args, timeout=30, stdin=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    result = json.loads(data)
    if not isinstance(result, dict):
        raise ValueError
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--changed", action="append")
    scope.add_argument("--full", action="store_true")
    args = parser.parse_args()
    binary = os.environ.get("NATIVEBUILD_BIN", "")
    if not Path(binary).is_absolute() or not Path(args.project).is_absolute():
        result = {"unavailable": "Configure absolute NATIVEBUILD_BIN and checkout paths."}
    else:
        try:
            result = propose(binary, args.project, args.changed or [], query)
        except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
            result = {"unavailable": "Verify CLI compatibility and project prerequisites."}
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
