"""Validate the supported subset of tools/list input schemas, in both directions."""
from collections import defaultdict


# These CLI controls belong to the adapter. A caller must never supply an
# approval digest or turn off structured output through an MCP input field.
IMPLICIT = {"--json": "json", "--approve": "approve"}

# Only these argument groups intentionally cross tool boundaries. The CLI
# still checks the combined invocation. A tool cannot accept the other side.
SPLITS = {
    "inspect": ("nativebuild_inspect", "nativebuild_image", {"containers", "worker", "check_plan"}),
    "build": ("nativebuild_build", "nativebuild_image",
              {"platform", "output", "target", "mode", "worker", "socket", "pull", "no_cache"}),
}


# The action alone selects this mode. The caller cannot turn it off.
IMPLIED = {("nativebuild_image", "inventory"): "containers"}
# The alternate action of a split command. It repeats some fields of the default tool.
SHARED = {("nativebuild_image", "inventory"): "inspect", ("nativebuild_image", "build"): "build"}


def branches(name, schema):
    """A tool is one closed object or a union of closed action/mode objects."""
    if not schema or schema.get("type") != "object":
        raise ValueError(f"missing tool schema {name}")
    choices = schema.get("oneOf", [schema])
    if "oneOf" in schema and any(k not in {"$schema", "type", "oneOf", "title", "description"} for k in schema):
        raise ValueError(f"{name} must declare inputs inside each branch")
    if not isinstance(choices, list) or not choices:
        raise ValueError(f"empty schema branches {name}")
    result = {}
    for branch in choices:
        if (branch.get("type") != "object" or branch.get("additionalProperties") is not False
                or any(k in branch for k in ("patternProperties", "oneOf", "$ref"))):
            raise ValueError(f"{name} requires closed object inputs")
        props = branch.get("properties", {})
        required = branch.get("required", [])
        if not isinstance(props, dict) or not isinstance(required, list) or set(required) - props.keys():
            raise ValueError(f"invalid required fields on {name}")
        for prop in props.values():
            if not isinstance(prop, dict):
                raise ValueError(f"invalid property schema on {name}")
        tags = {}
        for tag in ("action", "mode"):
            if tag in props and "const" in props[tag]:
                value = props[tag]["const"]
                if not isinstance(value, str) or not value or tag not in required:
                    raise ValueError(f"{name} requires a fixed {tag}")
                tags[tag] = value
        if "oneOf" in schema and not tags:
            raise ValueError(f"missing action or mode discriminator on {name}")
        signature = tuple(tags.items())
        if signature in result:
            raise ValueError(f"ambiguous {name} branch {tags}")
        result[signature] = branch
    return result


def selection(key, row, rows):
    path, _, option = key.partition("::")
    name = row["tool"].partition(".")[0]
    parent = rows.get(path, {})
    inherited = parent.get("selector", {}) if parent.get("tool") == name else {}
    tags = row.get("selector", inherited)
    if (not isinstance(tags, dict) or set(tags) - {"action", "mode"}
            or any(not isinstance(value, str) or not value for value in tags.values())):
        raise ValueError("invalid action or mode selector")
    if inherited.get("action") and inherited["action"] != tags.get("action"):
        raise ValueError("wrong action for parent command")
    if option.startswith("mode/") and "mode" in tags and option != "mode/" + tags["mode"]:
        raise ValueError("wrong session mode")
    return tags


def check_tool(key, row, tools, rows):
    """Return all schema fields accounted for by this verified register row."""
    name, _, field = row["tool"].partition(".")
    _, _, option = key.partition("::")
    tags = selection(key, row, rows)
    choices = branches(name, tools.get(name))
    # Session options with no specific mode must work in every mode of that
    # action. Never match an action by looking for a convenient field name.
    matches = []
    for sig, schema in choices.items():
        branch = dict(sig)
        if name == "nativebuild_session" and "mode" not in tags:
            if option.startswith("mode/") and "mode" in branch:
                if branch["mode"] != option.split("/")[1]:
                    continue
            branch.pop("mode", None)
        if tags == branch:
            matches.append((sig, schema))
    if not matches:
        raise ValueError(f"no matching action or mode in {name} for {tags}")
    return [check_branch(key, row, rows, name, field, sig, schema) for sig, schema in matches]


def check_branch(key, row, rows, name, field, sig, schema):
    path, _, option = key.partition("::")
    shape = row["shape"]
    props = schema.get("properties", {})
    if name == "nativebuild_session" and "action" in props and "action" not in dict(sig):
        # One flat object serves all session commands. The action names the
        # command and the catalog's flags alone determine the mode.
        action = path.removesuffix("-session")
        if action not in props["action"].get("enum", []) or "action" not in schema.get("required", []):
            raise ValueError(f"missing session action {action}")
        if option.startswith("mode/"):
            missing = set(shape["flags"]) - props.keys()
            if missing or field != "mode" or "mode" in props:
                raise ValueError(f"session mode requires its flags {sorted(missing)}")
            return name, sig, "action", action
    if not option and not field:
        return name, sig, None, None
    if option in IMPLICIT:
        flag = IMPLICIT[option]
        if (field != flag or shape.get("id") != flag or shape.get("long") != option
                or flag in props or rows.get(path, {}).get("tool") != name
                or rows[path]["state"] != "covered"):
            raise ValueError(f"{option} must be managed by the adapter")
        return name, sig, None, None
    if field and IMPLIED.get((name, dict(sig).get("action"))) == field:
        if field in props or shape.get("id") != field or shape.get("arity", {}).get("max") != 0:
            raise ValueError(f"{field} must be implied by the action")
        return name, sig, None, None
    prop = props.get(field)
    if not field or not isinstance(prop, dict):
        raise ValueError(f"missing tool field {row['tool']}")
    if option.startswith(("task/", "mode/")):
        variant = option.split("/")[-1]
        if variant != prop.get("const") and variant not in prop.get("enum", []):
            raise ValueError(f"missing tool variant {variant}")
        return name, sig, field, variant

    if shape.get("required") and field not in schema.get("required", []):
        raise ValueError(f"tool field must be required {field}")
    if shape.get("repeatable"):
        if prop.get("type") != "array" or "items" not in prop:
            raise ValueError(f"tool field must allow repeated values {field}")
        prop = prop["items"]
    if "range" in shape and (prop.get("type") != "integer" or
            [prop.get("minimum"), prop.get("maximum")] != list(map(int, shape["range"]))):
        raise ValueError(f"wrong tool range {field}")
    if "allowed_values" in shape and sorted(prop.get("enum", [])) != sorted(shape["allowed_values"]):
        raise ValueError(f"wrong tool choices {field}")
    if shape.get("arity", {}).get("max") == 0 and prop.get("type") != "boolean":
        raise ValueError(f"expected boolean field {field}")
    if prop.get("type") not in {"string", "integer", "number", "boolean"}:
        raise ValueError(f"unsupported input type for {field}")

    def peer(arg, *, conflict=False):
        for other, entry in rows.items():
            if not other.startswith(path + "::") or entry["shape"].get("id") != arg:
                continue
            tool, _, target = entry["tool"].partition(".")
            if tool == name and target in props and entry["state"] == "covered":
                other_tags = selection(other, entry, rows)
                if all(dict(sig).get(k) == v for k, v in other_tags.items()):
                    return target
            if conflict and path in SPLITS:
                default, alternate, special = SPLITS[path]
                own_tool = alternate if shape.get("id") in special else default
                other_tool = alternate if arg in special else default
                if (name == own_tool and tool == other_tool and tool != name
                        and target not in props and arg not in props):
                    return None
        raise ValueError(f"missing related field {arg}")

    for arg in shape.get("requires", []):
        if IMPLIED.get((name, dict(sig).get("action"))) == arg:
            continue
        # A field that is always present satisfies its dependents.
        if peer(arg) in schema.get("required", []):
            continue
        if peer(arg) not in schema.get("dependentRequired", {}).get(field, []):
            raise ValueError(f"missing dependency {field} requires {arg}")
    for arg in shape.get("conflicts", []):
        related = peer(arg, conflict=True)
        if related is None:
            continue
        pair = {field, related}
        clauses = [clause.get("not", {}) for clause in [schema, *schema.get("allOf", [])]]
        clauses += [choice for clause in clauses for choice in clause.get("anyOf", [])]
        if len(pair) != 2 or not any(set(clause.get("required", [])) == pair for clause in clauses):
            raise ValueError(f"missing conflict {field} and {arg}")
    for arg in shape.get("required_unless", []):
        alternatives = [item.get("required") for item in schema.get("anyOf", [])]
        if [field] not in alternatives or [peer(arg)] not in alternatives:
            raise ValueError(f"missing conditional requirement {field} or {arg}")
    return name, sig, field, None


# These controls belong to the transport. Keep their shape exact so they
# can never grow an approval field or an arbitrary task/command selector.
RUN_TOOLS = {"nativebuild_" + name for name in ("diagnose", "run_task", "test", "build", "verify")}
KEYED_TOOLS = RUN_TOOLS | {"nativebuild_session", "nativebuild_watch", "nativebuild_bench",
                           "nativebuild_queue_control", "nativebuild_stop", "nativebuild_image",
                           "nativebuild_container", "nativebuild_compose", "nativebuild_stack"}
# These actions of a keyed tool only read. They start no request.
READS = {("nativebuild_queue_control", "explain"), ("nativebuild_image", "inventory"),
         ("nativebuild_image", "explain"), ("nativebuild_image", "verify"), ("nativebuild_compose", "plan"),
         *(("nativebuild_container", action) for action in
           ("plan", "ps", "resolve", "endpoint", "logs", "exec_plan", "volume_inspect", "volume_rm_plan"))}
# The checkout of an index listener, and the tool whose options to describe.
CONTROLS = {("nativebuild_events", "project"), ("nativebuild_discover", "tool")}
# The CLI reads this document on stdin, so the catalog has no argument for it.
STDIN = {("nativebuild_scheduler", "rebalance", "document")}
KEY = {"type": "string", "maxLength": 80}
CONTROL = {"type": "object", "additionalProperties": False, "required": ["handle"],
           "properties": {"handle": {"type": "string"}, "cancel": {"type": "boolean"},
                          "wait_ms": {"type": "integer", "minimum": 0, "maximum": 1000}}}


def adapter(tools, rows):
    active = {row.get("tool") for row in rows.values()
              if isinstance(row, dict) and row.get("state") == "covered" and isinstance(row.get("tool"), str)}
    if RUN_TOOLS <= active and "nativebuild_request" not in tools:
        raise ValueError("missing request control")
    if "nativebuild_request" in tools:
        if not RUN_TOOLS <= active or tools["nativebuild_request"] != CONTROL:
            raise ValueError("invalid request control")
        for name in sorted(RUN_TOOLS | (KEYED_TOOLS & tools.keys())):
            schema = tools.get(name, {})
            for branch in schema.get("oneOf", [schema]):
                props = branch.get("properties", {})
                if (name, props.get("action", {}).get("const")) in READS:
                    if "request_key" in props:
                        raise ValueError(f"{name}: a read accepts no request_key")
                elif "request_key" not in branch.get("required", []) or props.get("request_key") != KEY:
                    raise ValueError(f"{name}: require a bounded request_key")
    return {name: schema for name, schema in tools.items() if name != "nativebuild_request"}


def uncovered(tools, bindings):
    """A valid forward mapping alone does not detect extra server inputs."""
    inputs = defaultdict(set)
    variants = defaultdict(set)
    for name, signature, field, variant in bindings:
        inputs[name, signature].add(field)
        if variant is not None:
            variants[name, signature, field].add(variant)
    for name, schema in tools.items():
        try:
            choices = branches(name, schema)
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            yield f"{name}: {error}"
            continue
        for signature, branch in choices.items():
            if (name, signature) not in inputs:
                yield f"{name}: unmapped tool branch {dict(signature)}"
                continue
            fields = set(inputs[name, signature])
            path = SHARED.get((name, dict(signature).get("action")))
            if path:
                default = SPLITS[path][0]
                original = tools.get(default, {}).get("properties", {})
                verified = {field for (tool, _), names in inputs.items() if tool == default for field in names}
                fields |= {field for field, prop in branch["properties"].items()
                           if field in verified and {k: v for k, v in original[field].items() if k != "description"} == prop}
            if "mode" in dict(signature) and not variants.get((name, signature, "mode")):
                yield f"{name}: unmapped session mode {dict(signature)['mode']}"
            for field, prop in branch.get("properties", {}).items():
                if (name, field) in CONTROLS and prop.get("type") == "string":
                    continue
                if ((name, dict(signature).get("action"), field) in STDIN and prop.get("type") == "object"
                        and field in branch.get("required", [])):
                    continue
                if name in KEYED_TOOLS and field == "request_key" and prop == KEY and field in branch.get("required", []):
                    continue
                if field in IMPLICIT.values():
                    yield f"{name}: adapter control {field} cannot be a tool input"
                if field not in fields and field not in dict(signature):
                    yield f"{name}: unmapped tool field {field} in {dict(signature)}"
                known = variants.get((name, signature, field))
                if known:
                    for extra in sorted(set(prop.get("enum", [])) - known):
                        yield f"{name}.{field}: unmapped variant {extra}"
