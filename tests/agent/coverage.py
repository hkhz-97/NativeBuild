"""Check installed CLI routes against the reviewed Phase H register."""
import argparse
import ast
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time

from fixture_routes import discover
from tool_contract import adapter, check_tool, uncovered

ROOT = Path(__file__).resolve().parents[2]
ROUTES = Path(__file__).with_name("routes.json")
BUDGET = 30
# One-time bootstrap when the target branch has no register. Subsequent CI
# checks compare to the target revision, including routes that have graduated.
BOOTSTRAP = "bcf2c497b25d0cfa5e7e3979daf474c3ae572e91f07569824ab438305572c75b"


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key {key}")
        result[key] = value
    return result


def read_json(raw):
    return json.loads(raw, object_pairs_hook=unique)


def digest(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def inventory(catalog, profiles):
    body = dict(catalog)
    if type(body["schema_version"]) is not int or body["schema_version"] != 1:
        raise ValueError("unsupported catalog schema")
    fingerprint = body.pop("fingerprint")
    if digest(body) != fingerprint:
        raise ValueError("catalog fingerprint mismatch")
    routes = {}

    def add(key, shape):
        if key in routes:
            raise ValueError(f"duplicate route {key}")
        routes[key] = shape

    for command in body["commands"]:
        path = " ".join(command["path"]) or "nativebuild"
        if path != command["id"]:
            raise ValueError(f"incorrect command ID {path}")
        add(path, {key: command[key] for key in
                   ("aliases", "category", "effects", "rules", "task_families")})
        for arg in command["arguments"]:
            name = arg["long"] or arg["short"] or f"<{arg['id']}>"
            # Store the parser contract, excluding display text and empty fields.
            shape = {k: v for k, v in arg.items() if k != "help" and v not in (False, None, [])}
            if name in command["ranges"] or arg["id"] in command["ranges"]:
                shape["range"] = command["ranges"].get(name) or command["ranges"][arg["id"]]
            add(f"{path}::{name}", shape)
        for mode, flags in command.get("session_modes", {}).items():
            add(f"{path}::mode/{mode}", {"flags": flags})
    for profile, tasks in profiles.items():
        for task in tasks:
            add(f"run::task/{profile}/{task}", {"task": task})
    return routes


def register(raw):
    doc = read_json(raw)
    if type(doc["version"]) is not int or doc["version"] != 1 or not isinstance(doc["routes"], dict):
        raise ValueError("unsupported route register")
    return doc["routes"]


# Host-side installer. Any other command or argument under `agent` needs review.
INSTALLER = {
    "agent status": ["read_state", "read_client_profile", "read_tool_identity"],
    **{f"agent {name}": ["read_state", "write_state", "read_client_profile", "write_client_profile",
                         "read_tool_identity"] for name in ("install", "upgrade", "uninstall")},
}


def installer_reason(key, shape):
    path, _, option = key.partition("::")
    if path not in INSTALLER:
        return None
    if not option:
        if (shape.get("category"), shape.get("effects"), shape.get("task_families")) == ("local_admin", INSTALLER[path], []):
            return "Only the host changes client profiles. No tool can install or remove itself."
    elif path != "agent status" and (
            (option == "<client>" and shape.get("allowed_values") == ["claude-code", "codex", "cursor", "opencode"])
            or (option == "--approve" and shape.get("id") == "approve")
            or (path == "agent install" and option == "--root" and shape.get("repeatable") is True)
            or (path == "agent install" and option == "--current-project" and shape.get("id") == "current_project")):
        return "Only the host selects a client, its checkouts and the reviewed change."
    return None


TRANSFER = {
    "pull": (["network", "read_credentials", "write_image"], ["<source>", "<platform>", "<output>"]),
    "push": (["network", "read_credentials", "read_image", "publish_image"], ["<input>", "<platform>", "<destination>"]),
}


def transfer_reason(key, shape):
    path, _, option = key.partition("::")
    if path not in TRANSFER:
        return None
    effects, values = TRANSFER[path]
    if not option:
        if (shape.get("category"), shape.get("effects"), shape.get("task_families")) == ("local_admin", effects, []):
            return "Only the host exchanges images with a registry. No tool can publish or use registry credentials."
    elif (option in values
          or (option == "--credentials" and shape.get("allowed_values") == ["none", "keychain", "env"])
          or (option == "--approve" and shape.get("id") == "approve")):
        return "Only the host selects a registry, its credentials and the reviewed transfer."
    return None


def storage_reason(key, shape):
    if key == "storage" and (shape.get("category"), shape.get("effects"), shape.get("task_families")) == (
            "local_admin", ["read_state", "write_state"], []):
        return "Only the host removes caches that every project shares."
    if key == "container inventory" and (shape.get("category"), shape.get("effects"), shape.get("task_families")) == (
            "local_admin", ["read_state"], []):
        return "Only the host reads this saved overview. Tools report live services and named volumes."
    if key == "container inventory::<project>" and shape.get("id") == "project":
        return "Only the host selects a checkout for this saved overview."
    if key == "container usage" and (shape.get("category"), shape.get("effects"), shape.get("task_families")) == (
            "local_admin", ["query_runtime", "read_state"], []):
        return "Only the host measures its running guests. Tools report service health."
    if key == "container usage::<project>" and shape.get("id") == "project":
        return "Only the host selects a checkout to measure."
    if (key == "storage::--clean" and shape.get("requires") == ["approve"]) or (
            key == "storage::--approve" and shape.get("requires") == ["clean"]):
        return "Only the host selects a cache and its reviewed identity."
    return None


DEVELOPMENT = {
    "compose start": ["read_project", "read_env_files", "network", "query_runtime", "write_state", "download_runtime",
                      "start_vm", "run_guest_code", "start_service", "stop_service", "remove_service",
                      "project_network", "bind_loopback", "write_volume"],
    "compose stop": ["query_runtime", "read_state", "write_state", "stop_service", "remove_service", "delete_volume"],
    "compose status": ["query_runtime", "read_state"],
}


def development_reason(key, shape):
    path, _, option = key.partition("::")
    if path not in DEVELOPMENT or option == "--help":
        return None
    if option or (shape.get("category"), shape.get("effects"), shape.get("task_families")) == ("local_admin", DEVELOPMENT[path], []):
        return "Only the CLI runs development services. The user answers at the terminal or approves the exact review."
    return None


def local_reason(key, shape):
    if reason := development_reason(key, shape):
        return reason
    if reason := installer_reason(key, shape) or transfer_reason(key, shape) or storage_reason(key, shape):
        return reason
    if key == "mcp" and shape == {
            "aliases": [], "category": "local_admin", "task_families": [],
            "effects": ["read_metadata", "read_project", "read_state", "read_tool_identity", "read_stdin"],
            "rules": ["Host startup only. Each --root authorizes one canonical checkout for read-only discovery."]}:
        return "Only the host starts a read-only stdio connection. No recursive tool."
    if key == "mcp::--root" and shape == {
            "arity": {"min": 1, "max": 1}, "id": "root", "long": "--root",
            "repeatable": True, "value_names": ["PATH"]}:
        return "Only the host configures the startup allowlist."
    if key == "mcp::--current-project" and shape.get("id") == "current_project":
        return "Only the host configures the startup allowlist."
    if key == "mode" and (shape.get("category"), shape.get("effects"), shape.get("task_families")) == (
            "local_admin", ["read_state", "write_state"], []):
        return "Only a person at a terminal chooses the mode. No tool can approve itself."
    if key == "mode::<mode>" and shape.get("allowed_values") == ["ask", "checks", "bypass"]:
        return "Only a person at a terminal chooses the mode. No tool can approve itself."
    if key == "approve" and (shape.get("category"), shape.get("effects"), shape.get("task_families")) == (
            "local_admin", ["read_stdin", "read_state", "write_state"], []):
        return "Only a person at a terminal answers requests. No tool can approve itself."
    path, _, suffix = key.partition("::")
    if not suffix and (path in ("nativebuild", "agent") or path.split()[-1] == "help"):
        if shape.get("category") == "local_admin" and shape.get("effects") == ["read_metadata"]:
            return "Parser entry point or generated help. No independent operation."
    if suffix == "--help" and shape.get("id") == "help":
        return "Clap renders help locally and exits before dispatch."
    if key == "nativebuild::--version" and shape.get("id") == "version":
        return "Clap prints the installed version locally and exits before dispatch."
    return None


def source(root, reference, folder, extension):
    path, separator, label = reference.partition("#" if extension == ".md" else "::")
    target = (root / path).resolve()
    if (not separator or not label or Path(path).is_absolute() or ".." in Path(path).parts
            or not target.is_relative_to(root / folder) or target.suffix != extension
            or not target.is_file()):
        raise ValueError(f"missing or invalid reference {reference}")
    return target, label


@lru_cache(maxsize=128)
def check_case(root, reference):
    target, label = source(root, reference, "tests", ".py")
    name, _, method = label.partition(".")
    for cls in ast.parse(target.read_text()).body:
        if isinstance(cls, ast.ClassDef) and cls.name == name and method.startswith("test_"):
            if any(isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == method
                   for fn in cls.body):
                return
    raise ValueError(f"missing test case {reference}")


def check_skill(root, reference):
    path, label = source(root, reference, "skills", ".md")
    fenced = False
    for line in path.read_text().splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and re.match(r"^#{1,6} +", line):
            title = line.lstrip("# ").strip().lower()
            if re.sub(r"[^\w -]", "", title).replace(" ", "-") == label:
                return
    raise ValueError(f"missing skill heading {reference}")


def tool_schemas(raw):
    doc = read_json(raw)
    result = doc.get("result", doc)
    if result.get("nextCursor") is not None:
        raise ValueError("incomplete tools/list response")
    tools = result["tools"]
    return unique((tool["name"], tool["inputSchema"]) for tool in tools)


def check(routes, rows, previous, tools, root=ROOT):
    errors = []
    bindings = []
    try:
        tools = adapter(tools, rows)
    except (ValueError, TypeError, AttributeError) as error:
        errors.append(str(error))
    if "mcp" in routes and not tools:
        errors.append("mcp: supply the installed server's tools/list response with --tools")
    mapped = {row["tool"].partition(".")[0] for row in rows.values()
              if isinstance(row, dict) and row.get("state") == "covered" and isinstance(row.get("tool"), str)}
    for tool in sorted(tools.keys() - mapped):
        errors.append(f"{tool}: no covered CLI route")
    for key in sorted(routes.keys() - rows.keys()):
        errors.append(f"{key}: missing route")
    for key in sorted(rows.keys() - routes.keys()):
        errors.append(f"{key}: stale route")
    for key in sorted(routes.keys() & rows.keys()):
        row = rows[key]
        try:
            if row["shape"] != routes[key]:
                raise ValueError("CLI contract changed")
            if not re.fullmatch(r"NB-\d+", row["owner"]):
                raise ValueError("missing roadmap owner")
            if previous is not None and key in previous:
                prior = previous[key]["shape"]
                added = set(row["shape"].get("effects", [])) - set(prior.get("effects", []))
                if added:
                    raise ValueError(f"new effects require review: {', '.join(sorted(added))}")
            check_case(root, row["test"])
            reason = local_reason(key, routes[key])
            if row["state"] == "local":
                if not reason or row.get("reason") != reason or row["tool"] or row["skill"]:
                    raise ValueError("unapproved local administration exemption")
            elif row["state"] in ("pending", "covered"):
                if not row["tool"].startswith("nativebuild_") or not row["skill"].startswith("skills/"):
                    raise ValueError("missing tool or skill destination")
                if row["state"] == "covered":
                    if row["test"].startswith("tests/agent/test_coverage.py::Register."):
                        raise ValueError("covered routes need a behavior test")
                    check_skill(root, row["skill"])
                    bindings.extend(check_tool(key, row, tools, rows))
            else:
                raise ValueError("unknown route state")
            if previous is not None:
                if row["state"] == "pending" and previous.get(key) != row:
                    raise ValueError("new, changed or reopened gap")
                if row["state"] == "local" and key in previous and previous[key] != row:
                    raise ValueError("changed or reopened local entry")
        except (KeyError, ValueError, TypeError, AttributeError, OSError, SyntaxError) as error:
            errors.append(f"{key}: {error}")
    errors.extend(uncovered(tools, bindings))
    if previous is None and digest(rows) != BOOTSTRAP:
        errors.append("unreviewed initial register, supply a trusted --previous for later revisions")
    return errors


def main():
    start = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/nativebuild")
    parser.add_argument("--routes", type=Path, default=ROUTES)
    parser.add_argument("--previous", type=Path, help="Register from the target revision")
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--tools", type=Path, help="Actual MCP tools/list response")
    source_group.add_argument("--live-tools", action="store_true", help="List tools on the trusted release")
    args = parser.parse_args()
    try:
        catalog, profiles = discover(args.binary.resolve(), ROOT / "fixtures", read_json, start + BUDGET)
        rows = register(args.routes.read_bytes())
        previous = register(args.previous.read_bytes()) if args.previous else None
        if args.live_tools:
            from mcp_client import tool_list
            tools = tool_schemas(tool_list(args.binary.resolve()))
        else:
            tools = tool_schemas(args.tools.read_bytes()) if args.tools else {}
        errors = check(inventory(catalog, profiles), rows, previous, tools)
        elapsed = time.monotonic() - start
        if elapsed > BUDGET:
            errors.append(f"coverage exceeded {BUDGET} seconds")
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        counts = {state: sum(row["state"] == state for row in rows.values())
                  for state in ("pending", "covered", "local")}
        print(json.dumps(dict(routes=len(rows), commands=len(catalog["commands"]),
                              tasks=sum(map(len, profiles.values())), **counts)))
        return 0
    except (OSError, KeyError, TypeError, ValueError, AttributeError, subprocess.TimeoutExpired) as error:
        print(f"coverage failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
