"""Report what still ties a project to Docker, and check each planned replacement.

Reads the offline inventory only. It changes no project, runs no project code and
never uninstalls or reconfigures Docker. A complete map is not proof: the live
clean-machine rehearsal decides whether a profile works without Docker.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys

# A decision cannot clear these. The project still calls Docker.
DOCKER = {"credential_helper", "docker_cli", "docker_engine", "docker_host", "docker_sdk", "docker_socket"}
FIELDS = ("replacement", "evidence", "previous_command", "restore_point", "owner")


def key(task):
    return " ".join((task["kind"], task["path"], task["name"]))


def draft(plan):
    empty = dict.fromkeys(FIELDS, "")
    return dict(schema_version=1, plan_digest=plan["plan_digest"], decisions={key(task): dict(empty) for task in plan["tasks"]})


def report(plan, choices):
    if plan.get("schema_version") != 1 or choices.get("schema_version") != 1:
        raise ValueError("Unsupported schema version")
    decisions = choices["decisions"]
    known = {key(task) for task in plan["tasks"]}
    if len(known) != len(plan["tasks"]):
        raise ValueError("Ambiguous task names in this project")
    if unknown := sorted(decisions.keys() - known):
        raise ValueError("Decisions name unknown tasks: " + ", ".join(unknown))
    rows, open_items = [], []
    if choices["plan_digest"] != plan["plan_digest"]:
        open_items.append("The project changed after these decisions. Review them against a new draft.")
    for task in plan["tasks"]:
        chosen = decisions.get(key(task), {})
        if extra := chosen.keys() - set(FIELDS):
            raise ValueError(f"Unknown decision field for {key(task)}: {', '.join(sorted(extra))}")
        docker = sorted(DOCKER & set(task["blockers"]))
        missing = [field for field in FIELDS if not str(chosen.get(field, "")).strip()]
        rows.append(dict(task, unsupported=docker, missing=missing, **{field: chosen.get(field, "") for field in FIELDS}))
        if docker:
            open_items.append(f"{key(task)}: still uses {', '.join(docker)}")
        if missing:
            open_items.append(f"{key(task)}: missing {', '.join(missing)}")
    # Some findings belong to files outside every task.
    tasks = {name for task in plan["tasks"] for name in task["blockers"]}
    open_items += [f"project: still uses {name}" for name in sorted(DOCKER & set(plan["blockers"]) - tasks)]
    return dict(schema_version=1, plan_digest=plan["plan_digest"], tasks=rows, open=open_items,
                mapped=not open_items, docker_free=None if not open_items else False,
                next="Run the clean-machine rehearsal." if not open_items else "Resolve every open item.")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("project", type=Path)
    parser.add_argument("--decisions", type=Path, help="Reviewed copy of the --draft output")
    parser.add_argument("--draft", action="store_true", help="Print an empty decision file")
    parser.add_argument("--binary", type=Path, default=Path(__file__).resolve().parents[1] / "target/release/nativebuild")
    args = parser.parse_args()
    try:
        plan = json.loads(subprocess.run([args.binary.resolve(), "inspect", args.project, "--containers"],
                                         check=True, capture_output=True, timeout=60).stdout)
        if args.draft:
            print(json.dumps(draft(plan), indent=2))
            return 0
        choices = json.loads(args.decisions.read_text()) if args.decisions else dict(draft(plan), decisions={})
        result = report(plan, choices)
    except subprocess.CalledProcessError as error:
        print("Inventory failed: " + error.stderr.decode(errors="replace").strip(), file=sys.stderr)
        return 2
    except (OSError, KeyError, TypeError, AttributeError, ValueError, subprocess.TimeoutExpired) as error:
        print(f"Migration report failed: {error}", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return int(not result["mapped"])


if __name__ == "__main__":
    sys.exit(main())
