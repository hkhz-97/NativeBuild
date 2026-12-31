"""Offline route checks. No application, MCP server or build is required."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

import coverage as gate


def catalog(commands):
    body = dict(commands=commands, schema_version=1)
    return dict(body, fingerprint=gate.digest(body))


def command(name):
    return dict(path=name.split(), id=name, arguments=[], aliases=[], ranges={},
                category="execution", effects=["run_project_code"], rules=[], task_families=[])


class Register(unittest.TestCase):
    def setUp(self):
        self.rows = gate.register(gate.ROUTES.read_bytes())
        self.routes = {k: v["shape"] for k, v in self.rows.items()}

    def test_host_controls_cannot_acquire_a_command_or_grant(self):
        from tool_contract import CONTROL, KEY, RUN_TOOLS
        tools = {name: {"properties": {"request_key": KEY}, "required": ["request_key"]}
                 for name in RUN_TOOLS}
        tools["nativebuild_request"] = copy.deepcopy(CONTROL)
        self.assertEqual(set(gate.adapter(tools, self.rows)), RUN_TOOLS)
        for key in ["approve", "argv", "run_id", "project"]:
            changed = copy.deepcopy(tools)
            changed["nativebuild_request"]["properties"][key] = {"type": "string"}
            with self.assertRaisesRegex(ValueError, "control"):
                gate.adapter(changed, self.rows)
        tools["nativebuild_test"]["required"] = []
        with self.assertRaisesRegex(ValueError, "request_key"):
            gate.adapter(tools, self.rows)

    def test_commands(self):
        self.assertIn("inspect", self.routes)
        for key in ("run", "queue", "queue cancel", "container exec"):
            self.assertNotEqual(self.rows[key]["state"], "local")
        self.assertIn("run_project_code", self.routes["run"]["effects"])

    def test_local_entries(self):
        for key, row in self.rows.items():
            if row["state"] == "local":
                self.assertTrue(row["reason"])
                self.assertEqual(row["reason"], gate.local_reason(key, row["shape"]))

    def test_mcp_startup(self):
        for key in ("mcp", "mcp::--root"):
            shape = self.routes[key]
            self.assertTrue(gate.local_reason(key, shape))
            self.assertIsNone(gate.local_reason("run", shape))
            self.assertIsNone(gate.local_reason(key, self.routes["run"]))
            self.assertIsNone(gate.local_reason(key, dict(shape, effects=["run_project_code"])))
            self.assertIsNone(gate.local_reason(key, dict(shape, task_families=["test"])))
        self.assertIsNone(gate.local_reason("mcp::--run", self.routes["mcp::--root"]))

    def test_approval_window(self):
        shape = self.routes["approve"]
        self.assertTrue(gate.local_reason("approve", shape))
        self.assertIsNone(gate.local_reason("approve", dict(shape, effects=["run_project_code"])))
        self.assertIsNone(gate.local_reason("approve::--yes", shape))

    def test_mode(self):
        for key in ("mode", "mode::<mode>", "mcp::--current-project", "agent install::--current-project"):
            shape = self.routes[key]
            self.assertTrue(gate.local_reason(key, shape))
            self.assertIsNone(gate.local_reason("run", shape))
        self.assertIsNone(gate.local_reason("mode", dict(self.routes["mode"], effects=["run_project_code"])))

    def test_development_services(self):
        for key in ("compose start", "compose stop::--delete-volumes", "compose status"):
            self.assertTrue(gate.local_reason(key, self.routes[key]))
        self.assertIsNone(gate.local_reason("compose start", dict(self.routes["compose start"], effects=["publish_image"])))
        self.assertIsNone(gate.local_reason("compose plan", self.routes["compose plan"]))

    def test_installer(self):
        for key in ("agent install", "agent status", "agent install::--root", "agent uninstall::--approve"):
            shape = self.routes[key]
            self.assertTrue(gate.local_reason(key, shape))
            self.assertIsNone(gate.local_reason("agent run", shape))
        self.assertIsNone(gate.local_reason("agent install", dict(self.routes["agent install"], effects=["run_project_code"])))
        self.assertIsNone(gate.local_reason("agent upgrade::--root", self.routes["agent install::--root"]))
        self.assertIsNone(gate.local_reason("agent install::--force", self.routes["agent install::--approve"]))
        choices = dict(self.routes["agent install::<client>"], allowed_values=["other"])
        self.assertIsNone(gate.local_reason("agent install::<client>", choices))

    def test_transfers(self):
        for key in ("pull", "push", "pull::<source>", "push::--credentials", "push::--approve"):
            shape = self.routes[key]
            self.assertTrue(gate.local_reason(key, shape))
            self.assertIsNone(gate.local_reason(key.replace("pull", "run").replace("push", "run"), shape))
        self.assertIsNone(gate.local_reason("push", dict(self.routes["push"], effects=["network"])))
        self.assertIsNone(gate.local_reason("push::--force", self.routes["push::--approve"]))
        self.assertIsNone(gate.local_reason("push::--credentials", dict(self.routes["push::--credentials"], allowed_values=["file"])))

    def test_storage(self):
        for key in ("storage", "storage::--clean", "storage::--approve", "container inventory", "container inventory::<project>",
                    "container usage", "container usage::<project>"):
            self.assertTrue(gate.local_reason(key, self.routes[key]))
        self.assertIsNone(gate.local_reason("storage", dict(self.routes["storage"], effects=["write_checkout"])))
        self.assertIsNone(gate.local_reason("storage::--clean", self.routes["storage::--approve"]))

    def test_arguments(self):
        self.assertTrue(self.routes["run::--approve"]["required"])
        self.assertTrue(self.routes["test::--file"]["repeatable"])
        self.assertIn("affected", self.routes["test::--file"]["conflicts"])
        self.assertEqual(self.routes["test-session::--file"]["requires"], ["isolated"])
        self.assertEqual(self.routes["build::--approve"]["required_unless"], ["platform"])
        self.assertEqual(self.routes["test::--workers"]["range"], ["1", "4"])
        self.assertIn("run::--workers", self.rows)
        self.assertIn("verify-session::--workers", self.rows)

    def test_tasks(self):
        self.assertIn("run::task/sqlite-web/journey", self.rows)
        self.assertNotIn("run::task/postgres-suite/journey", self.rows)
        self.assertIn("run::task/postgres-suite/fast", self.rows)
        self.assertIn("run::task/app/test-files", self.rows)
        self.assertIn("run::task/database/integration-threads", self.rows)
        self.assertNotIn("run::task/app/integration-threads", self.rows)

    def test_modes(self):
        self.assertEqual(self.routes["test-session::mode/isolated-files"]["flags"], ["isolated", "file"])
        self.assertIn("prime_vitest", self.routes["verify-session::mode/primed"]["flags"])
        self.assertIn("preflight-session::mode/in-place", self.routes)

    def test_rejects_stale_mapping(self):
        del self.routes["queue cancel"]
        self.assertIn("queue cancel: stale route", gate.check(self.routes, self.rows, self.rows, {}))

    def test_new_flag_task_command_and_session_mode_are_named_independently(self):
        base = command("test")
        original = gate.inventory(catalog([base]), {})
        for key in ("test::--fake", "run::task/app/fake", "test fake", "test::mode/fake"):
            with self.subTest(key=key):
                commands = [copy.deepcopy(base)]
                profiles = {}
                if key == "test::--fake":
                    commands[0]["arguments"].append(dict(id="fake", long="--fake"))
                elif key == "test fake":
                    commands.append(command("test fake"))
                elif key == "test::mode/fake":
                    commands[0]["session_modes"] = {"fake": []}
                else:
                    profiles["app"] = ["fake"]
                current = gate.inventory(catalog(commands), profiles)
                errors = gate.check({k: current[k] for k in current.keys() - original.keys()}, {}, {}, {})
                self.assertEqual(errors, [f"{key}: missing route"])

    def test_rejects_new_backlog_and_reopened_gap(self):
        key = "test::--file"
        rows = {key: dict(self.rows[key], state="pending")}
        for prior in ({}, {key: dict(rows[key], state="covered")}):
            self.assertIn("reopened gap", gate.check({key: self.routes[key]}, rows, prior, {})[0])

    def test_rejects_local_workload_and_unapproved_reason(self):
        for key in ("run", "test::--help"):
            row = dict(self.rows[key], state="local", reason="easy to skip", tool=None, skill=None)
            errors = gate.check({key: self.routes[key]}, {key: row}, self.rows, {})
            self.assertIn(f"{key}: unapproved local", errors[0])

    def test_detects_argument_drift(self):
        key = "test::--file"
        for field in ("required", "conflicts", "repeatable", "aliases", "range"):
            with self.subTest(field=field):
                change = dict(self.routes[key], **{field: "changed"})
                errors = gate.check({key: change}, {key: self.rows[key]}, self.rows, {})
                self.assertEqual(errors, [key + ": CLI contract changed"])

    def test_rejects_tampered_fingerprint_duplicate_keys_and_schema(self):
        changed = catalog([])
        changed["commands"].append(command("extra"))
        with self.assertRaisesRegex(ValueError, "fingerprint"):
            gate.inventory(changed, {})
        with self.assertRaisesRegex(ValueError, "duplicate key test"):
            gate.register('{"version":1,"routes":{"test":{},"test":{}}}')
        with self.assertRaisesRegex(ValueError, "schema"):
            gate.inventory(dict(schema_version=True), {})
        with self.assertRaisesRegex(ValueError, "duplicate route"):
            gate.inventory(catalog([command("extra"), command("extra")]), {})


class Mapped(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "tests").mkdir()
        (self.root / "tests/test_run.py").write_text("class Check:\n    def test_work(self): pass\n")
        (self.root / "skills").mkdir()
        (self.root / "skills/SKILL.md").write_text("## Run checks\n\n```\n## Example\n```\n")
        self.key = "test::--file"
        self.shape = dict(id="file", repeatable=True)
        self.row = dict(owner="NB-53", state="covered", test="tests/test_run.py::Check.test_work",
                        skill="skills/SKILL.md#run-checks", tool="nativebuild_test.files", shape=self.shape)
        self.schema = dict(type="object", additionalProperties=False, properties={"files": dict(type="array", items={"type": "string"})})

    def errors(self):
        response = dict(result={"tools": [dict(name="nativebuild_test", inputSchema=self.schema)]})
        return gate.check({self.key: self.shape}, {self.key: self.row}, {},
                          gate.tool_schemas(json.dumps(response)), self.root)

    def test_accepts_verified_mapping(self):
        self.assertEqual(self.errors(), [])

    def test_broken_skill_link(self):
        for target in ("skills/SKILL.md#absent", "skills/SKILL.md#example", "skills/../README.md#run"):
            self.row["skill"] = target
            self.assertIn(f"{self.key}: ", self.errors()[0])
            self.assertIn(target, self.errors()[0])

    def test_missing_case(self):
        self.row["test"] = "tests/test_run.py::Check.test_missing"
        self.assertIn("missing test case", self.errors()[0])

    def test_missing_tool_and_wrong_type(self):
        self.schema["properties"]["files"]["type"] = "string"
        self.assertIn("repeated values", self.errors()[0])
        self.row["tool"] = "nativebuild_test.missing"
        self.assertIn("missing tool field", self.errors()[0])
        self.row["tool"] = "nativebuild_other.files"
        self.assertTrue(any("missing tool schema" in message for message in self.errors()))

    def test_server_must_publish_schemas_and_each_tool_needs_coverage(self):
        self.assertIn("tools/list", gate.check({"mcp": {}}, {}, {}, {})[0])
        self.assertIn("extra: no covered CLI route", gate.check({}, {}, {}, {"extra": {}}))

    def test_inventory_case_cannot_qualify_a_tool(self):
        self.row["test"] = "tests/agent/test_coverage.py::Register.test_tasks"
        (self.root / "tests/agent").mkdir()
        (self.root / "tests/agent/test_coverage.py").write_text("class Register:\n    def test_tasks(self): pass\n")
        self.assertIn("behavior test", self.errors()[0])

    def test_rejects_wrong_range_missing_requirement_and_wrong_variant(self):
        self.shape.update(required=True, range=["1", "4"])
        self.assertIn("must be required", self.errors()[0])
        self.schema["required"] = ["files"]
        self.assertIn("wrong tool range", self.errors()[0])
        self.key = "test-session::mode/isolated"
        self.assertIn("missing tool variant", self.errors()[0])

    def test_requires_and_conflicts_use_actual_peer_fields(self):
        self.schema["properties"]["threads"] = dict(type="boolean")
        peer = dict(self.row, tool="nativebuild_test.threads", shape=dict(id="threads"))
        rows = {self.key: self.row, "test::--threads": peer}
        tools = {"nativebuild_test": self.schema}
        self.shape.update(requires=["threads"])
        with self.assertRaisesRegex(ValueError, "missing dependency"):
            gate.check_tool(self.key, self.row, tools, rows)
        self.schema["dependentRequired"] = {"files": ["threads"]}
        gate.check_tool(self.key, self.row, tools, rows)
        del self.shape["requires"]
        del self.schema["dependentRequired"]
        self.shape.update(conflicts=["threads"])
        with self.assertRaisesRegex(ValueError, "missing conflict"):
            gate.check_tool(self.key, self.row, tools, rows)
        self.schema["allOf"] = [{"not": {"required": ["threads", "files"]}}]
        gate.check_tool(self.key, self.row, tools, rows)

    def test_unregistered_input_and_open_object_are_rejected(self):
        self.schema["properties"]["execute"] = {"type": "boolean"}
        self.assertIn("unmapped tool field execute", self.errors()[0])
        del self.schema["additionalProperties"]
        self.assertIn("closed object", self.errors()[0])
        with self.assertRaisesRegex(ValueError, "incomplete tools/list"):
            gate.tool_schemas('{"result":{"tools":[],"nextCursor":"more"}}')

    def test_covered_effect_change_requires_review_even_with_an_updated_register(self):
        self.shape["effects"] = ["read_project", "write_checkout"]
        previous = {self.key: dict(self.row, shape=dict(self.shape, effects=["read_project"]))}
        errors = gate.check({self.key: self.shape}, {self.key: self.row}, previous,
                            {"nativebuild_test": self.schema}, self.root)
        self.assertIn("new effects require review: write_checkout", errors[0])

    def test_matching_field_on_another_action_is_insufficient(self):
        def branch(action, has_files):
            props = {"action": {"const": action}}
            if has_files:
                props.update(self.schema["properties"])
            return dict(type="object", required=["action"], additionalProperties=False, properties=props)

        self.row["selector"] = {"action": "check"}
        tools = {"nativebuild_test": dict(type="object", oneOf=[branch("check", False), branch("run", True)])}
        with self.assertRaisesRegex(ValueError, "missing tool field"):
            gate.check_tool(self.key, self.row, tools, {self.key: self.row})
        tools["nativebuild_test"]["oneOf"][0] = branch("check", True)
        errors = gate.check({self.key: self.shape}, {self.key: self.row}, {}, tools, self.root)
        self.assertEqual(errors, ["nativebuild_test: unmapped tool branch {'action': 'run'}"])
        rows = {"test": dict(self.row, tool="nativebuild_test", selector={"action": "run"})}
        with self.assertRaisesRegex(ValueError, "wrong action for parent"):
            gate.check_tool(self.key, self.row, tools, rows)

    def test_session_selection_must_match_action_and_mode(self):
        def branch(mode, files=False):
            props = {"action": {"const": "test"}, "mode": {"const": mode}}
            if files:
                props.update(self.schema["properties"])
            return dict(type="object", required=["action", "mode"], additionalProperties=False, properties=props)

        choices = [branch("isolated"), branch("isolated-files", True)]
        tools = {"nativebuild_session": dict(type="object", oneOf=choices)}
        command_row = dict(self.row, shape={}, selector={"action": "test"}, tool="nativebuild_session")
        rows = {"test-session": command_row}
        for mode in ("isolated", "isolated-files"):
            rows["test-session::mode/" + mode] = dict(command_row, shape={"flags": []},
                                                       tool="nativebuild_session.mode")
        key = "test-session::--file"
        rows[key] = dict(self.row, selector={"action": "test", "mode": "isolated-files"},
                         tool="nativebuild_session.files")
        routes = {k: v["shape"] for k, v in rows.items()}
        self.assertEqual(gate.check(routes, rows, {}, tools, self.root), [])
        rows[key]["selector"]["mode"] = "isolated"
        self.assertIn("missing tool field", gate.check(routes, rows, {}, tools, self.root)[0])
        choices.append(branch("unexpected"))
        self.assertTrue(any("unmapped session mode unexpected" in message
                            for message in gate.check(routes, rows, {}, tools, self.root)))

    def test_one_flat_session_object_covers_commands_and_modes(self):
        flags = {"isolated": {"type": "boolean"}, "file": {"type": "array", "items": {"type": "string"}}}
        action = {"type": "string", "enum": ["test"]}
        schema = dict(type="object", additionalProperties=False, required=["action"],
                      properties=dict(action=action, **flags))
        row = dict(self.row, shape={}, tool="nativebuild_session")
        mode = dict(row, tool="nativebuild_session.mode", shape={"flags": ["isolated", "file"]})
        rows = {"test-session": row, "test-session::mode/isolated-files": mode}
        tools = {"nativebuild_session": schema}
        for key, item in rows.items():
            gate.check_tool(key, item, tools, rows)
        with self.assertRaisesRegex(ValueError, "missing session action verify"):
            gate.check_tool("verify-session", row, tools, {"verify-session": row})
        del schema["properties"]["file"]
        with self.assertRaisesRegex(ValueError, "session mode requires its flags"):
            gate.check_tool("test-session::mode/isolated-files", mode, tools, rows)
        schema["properties"]["file"] = flags["file"]
        action["enum"].append("deploy")
        bindings = [b for key, item in rows.items() for b in gate.check_tool(key, item, tools, rows)]
        self.assertTrue(any("unmapped variant deploy" in error for error in gate.uncovered(tools, bindings)))

    def test_adapter_controls_cannot_be_exposed_as_fields(self):
        for flag in ("json", "approve"):
            key = "test::--" + flag
            item = dict(self.row, shape={"long": "--" + flag, "id": flag}, tool="nativebuild_test." + flag)
            rows = {key: item, "test": dict(self.row, tool="nativebuild_test")}
            tools = {"nativebuild_test": dict(type="object", additionalProperties=False, properties={})}
            gate.check_tool(key, item, tools, rows)
            tools["nativebuild_test"]["properties"][flag] = {"type": "string"}
            with self.assertRaisesRegex(ValueError, "managed by the adapter"):
                gate.check_tool(key, item, tools, rows)

    def test_discovery_can_cover_all_eleven_rows_while_container_inventory_is_pending(self):
        prior = gate.register(gate.ROUTES.read_bytes())
        # Exercise only discovery with synthetic schemas. Later owners have
        # their own live release tests.
        for key, row in prior.items():
            if row["owner"] != "NB-52" and row["state"] == "covered":
                case = "tasks" if "::task/" in key else "arguments" if "::" in key else "commands"
                row.update(state="pending", test="tests/agent/test_coverage.py::Register.test_" + case)
        rows = copy.deepcopy(prior)
        routes = {k: v["shape"] for k, v in rows.items()}
        selected = [k for k, v in rows.items() if v["owner"] == "NB-52" and v["state"] == "covered"]
        self.assertEqual(len(selected), 11)
        # Borrow the actual inventory test file for the unchanged backlog.
        import shutil
        (self.root / "tests/agent").mkdir()
        for name in ("test_coverage.py", "test_install.py", "test_approve.py"):
            shutil.copy(Path(__file__).with_name(name), self.root / "tests/agent" / name)
        shutil.copy(gate.ROOT / "tests/check_registry.py", self.root / "tests")
        for key in selected:
            rows[key].update(state="covered", test=self.row["test"], skill=self.row["skill"])

        def closed(**fields):
            return dict(type="object", properties=fields, additionalProperties=False)

        project = {"type": "string"}
        tools = {
            "nativebuild_discover": closed(),
            "nativebuild_history": closed(project=project),
            "nativebuild_affected_tests": closed(project=project, changed=dict(type="array", items=project)),
            "nativebuild_inspect": closed(project=project, workers=dict(type="integer", minimum=1, maximum=4),
                                         repeat=dict(type="integer", minimum=2, maximum=16)),
        }
        inspect = tools["nativebuild_inspect"]
        inspect["not"] = {"required": ["workers", "repeat"]}
        self.assertEqual(gate.check(routes, rows, prior, tools, self.root), [])
        del inspect["not"]
        self.assertTrue(any("missing conflict" in error
                            for error in gate.check(routes, rows, prior, tools, self.root)))
        inspect["properties"]["containers"] = {"type": "boolean"}
        self.assertTrue(any("missing related field containers" in error
                            for error in gate.check(routes, rows, prior, tools, self.root)))

    def test_project_and_image_build_flags_stay_on_separate_tools(self):
        rows = gate.register(gate.ROUTES.read_bytes())
        key = "build::--reuse"
        flags = ("reuse", "in_place", "reuse_compiler")
        for flag in flags:
            rows["build::--" + flag.replace("_", "-")]["state"] = "covered"
        props = {flag: {"type": "boolean"} for flag in flags}
        conflicts = [{"not": {"required": ["reuse", flag]}} for flag in flags[1:]]
        tools = {"nativebuild_build": dict(type="object", additionalProperties=False,
                                           properties=props, allOf=conflicts)}
        gate.check_tool(key, rows[key], tools, rows)
        props["platform"] = {"type": "string"}
        with self.assertRaisesRegex(ValueError, "missing related field platform"):
            gate.check_tool(key, rows[key], tools, rows)
        del props["platform"]
        rows["build::<platform>"]["tool"] = "nativebuild_other.platform"
        with self.assertRaisesRegex(ValueError, "missing related field platform"):
            gate.check_tool(key, rows[key], tools, rows)

    def test_unregistered_task_variant_is_rejected(self):
        self.key = "run::task/app/test"
        self.row["tool"] = "nativebuild_test.task"
        self.schema["properties"] = {"task": {"type": "string", "enum": ["test", "publish"]}}
        self.assertIn("unmapped variant publish", self.errors()[0])
