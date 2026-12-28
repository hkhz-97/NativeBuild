"""Exercise the Compose preview with temporary inputs and no running container tools."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from image_reference import CLI


PRIVATE = "fixture-value-never-print"


def isolated(home):
    return dict(HOME=str(home), NATIVEBUILD_HOME=str(home / "state"), TMPDIR=str(home),
                PATH=str(home / "no-tools"))


def command(project, *options):
    argv = [CLI, "compose", "plan", project, *options]
    if sys.platform != "darwin":
        return argv
    allowed = json.dumps(str(CLI.resolve()))
    policy = ("(version 1)(allow default)(deny network*)(deny file-write*)(deny process-fork)"
              f"(deny process-exec (require-not (literal {allowed})))")
    return ["/usr/bin/sandbox-exec", "-p", policy, *argv]


def snapshot(home):
    def item(path):
        info = path.lstat()
        contents = path.readlink() if path.is_symlink() else path.read_bytes() if path.is_file() else None
        return info.st_ino, info.st_mode, info.st_mtime_ns, contents
    return {path.relative_to(home): item(path) for path in home.rglob("*")}


class ComposeChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.project = self.home / "project"
        self.project.mkdir()
        self.env = isolated(self.home)

    def write(self, name, data):
        (self.project / name).write_text(textwrap.dedent(data).lstrip())

    def plan(self, *args, blocked=False):
        before = snapshot(self.home)
        result = subprocess.run(command(self.project, *args), cwd=self.home, env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15)
        self.assertEqual(snapshot(self.home), before)
        self.assertNotIn(PRIVATE, result.stdout + result.stderr)
        self.assertEqual(result.returncode, int(blocked), result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["version"], 1)
        self.assertIs(report["executable"], False)
        self.assertIs(report["compatible"], not blocked)
        self.assertEqual(bool(report["blockers"]), blocked)
        self.assertIsInstance(report["required_approvals"], list)
        self.assertIsInstance(report["missing_capabilities"], list)
        for issue in report["blockers"]:
            self.assertTrue({"file", "service", "field", "code"}.issubset(issue))
            self.assertTrue(issue["code"])
        return report

    def test_file_order_graph_and_redacted_values(self):
        self.write("base.yml", """
            services:
              web:
                image: example/web:1
                depends_on: [db]
                env_file: [web.env]
                environment:
                  LABEL: base
                command: [node, startup.js]
                ports: ["127.0.0.1:18080:8080"]
              db:
                image: example/database:1
        """)
        self.write("web.env", f"KEY={PRIVATE}\nLABEL=from-file\n")
        self.write("patch.yml", f"""
            services:
              web:
                environment: ["LABEL={PRIVATE}", "EXTRA=yes"]
                command: [node, "{PRIVATE}"]
                healthcheck:
                  test: ["CMD", "probe", "{PRIVATE}"]
                ports: ["127.0.0.1:18080:8080", "127.0.0.1:18443:8443"]
        """)
        flags = ["-f", "base.yml", "-f", "patch.yml"]
        report = self.plan(*flags)
        self.assertEqual(report, self.plan(*flags))
        self.assertEqual(report["files"], ["base.yml", "patch.yml"])
        self.assertEqual(report["order"], ["db", "web"])
        self.assertTrue(report["required_approvals"])
        self.assertTrue(report["missing_capabilities"])
        web = report["services"]["web"]
        self.assertEqual(web["depends_on"]["db"]["condition"], "service_started")
        self.assertEqual(web["environment"], {"KEY": "env_file", "LABEL": "environment",
                                              "EXTRA": "environment"})
        self.assertEqual([(p["host_ip"], p["published"], p["target"], p["protocol"])
                          for p in web["ports"]],
                         [("127.0.0.1", 18080, 8080, "tcp"), ("127.0.0.1", 18443, 8443, "tcp")])

    def test_interpolation_file_and_shell_precedence(self):
        self.write("compose.yaml", """
            services:
              web:
                image: example/web:1
                ports: ["127.0.0.1:${WEB_PORT}:8080"]
        """)
        for index, name in enumerate((".env", "first.env", "last.env"), start=1):
            self.write(name, f"WEB_PORT={18080 + index}\n")
        flags = ["--env-file", "first.env", "--env-file", "last.env"]
        for args, expected in (([], 18081), (flags[:2], 18082), (flags, 18083)):
            with self.subTest(port=expected):
                record = self.plan(*args)["services"]["web"]
                self.assertEqual(record["ports"][0]["published"], expected)
        self.env["WEB_PORT"] = "19000"
        self.assertEqual(self.plan(*flags)["services"]["web"]["ports"][0]["published"], 19000)

    def test_required_variable_is_checked_before_overrides(self):
        self.write("base.yml", """
            services:
              worker:
                image: example/job:1
                command: ["run", "${REQUIRED:?fixture-value-never-print}"]
        """)
        self.write("later.yml", "services: {worker: {command: [run]}}")
        flags = ["-f", "base.yml", "-f", "later.yml"]
        report = self.plan(*flags, blocked=True)
        self.assertEqual(report["blockers"][0]["file"], "base.yml")
        self.env["REQUIRED"] = PRIVATE
        self.plan(*flags)

    def test_explicit_project_env_replaces_defaults_and_resolves_in_file_order(self):
        self.write(".env", "BAD=${UNSET:?not selected}")
        self.write("one.env", "FIRST=18000\nSECOND=18001")
        self.write("two.env", "SECOND=18002\nWEB_PORT=$SECOND\nDB_PORT=$FIRST")
        self.write("compose.yaml", """
            services:
              web:
                image: web
                ports: ["127.0.0.1:$WEB_PORT:80", "127.0.0.1:$DB_PORT:81"]
                environment: [FIRST, SECOND]
        """)
        args = ["--env-file", "one.env", "--env-file", "two.env"]
        web = self.plan(*args)["services"]["web"]
        self.assertEqual([port["published"] for port in web["ports"]], [18002, 18000])
        self.assertEqual(web["environment"], {"FIRST": "project_env", "SECOND": "project_env"})
        self.env["SECOND"] = "19000"
        web = self.plan(*args)["services"]["web"]
        self.assertEqual(web["ports"][0]["published"], 19000)
        self.assertEqual(web["environment"]["SECOND"], "shell")

    def test_profile_selection_and_explicit_service_closure(self):
        self.write("compose.yaml", """
            services:
              db: {image: "example/db:1"}
              web: {image: "example/web:1", depends_on: [db]}
              migrate: {image: "example/job:1", profiles: [tools], depends_on: [db]}
              debug: {image: "example/debug:1", profiles: [tools]}
        """)
        self.assertEqual(self.plan()["order"], ["db", "web"])
        self.assertEqual(set(self.plan("--profile", "tools")["services"]),
                         {"db", "web", "migrate", "debug"})
        selected = self.plan("--service", "migrate")
        self.assertEqual(selected["order"], ["db", "migrate"])
        self.assertEqual(selected["services"]["migrate"]["profiles"], ["tools"])
        self.plan("--service", "absent", blocked=True)

    def test_target_does_not_activate_unrelated_dependency_profile(self):
        self.write("compose.yaml", """
            services:
              db: {image: "example/db:1", profiles: [data]}
              migrate: {image: "example/job:1", profiles: [tools], depends_on: [db]}
              peer: {image: "example/peer:1", profiles: [data]}
        """)
        self.plan("--service", "migrate", blocked=True)
        selected = self.plan("--profile", "data", "--service", "migrate")
        self.assertEqual(selected["order"], ["db", "migrate"])

    def test_inactive_service_blockers_and_override_provenance(self):
        self.write("base.yml", """
            services:
              web: {image: "example/web:1"}
              debug: {image: "example/debug:1", profiles: [tools]}
        """)
        self.write("extra.yml", f"""
            services:
              debug:
                privileged: true
                unknown_setting: "{PRIVATE}"
        """)
        flags = ["-f", "base.yml", "-f", "extra.yml"]
        self.assertEqual(self.plan(*flags)["order"], ["web"])
        issues = self.plan(*flags, "--profile", "tools", blocked=True)["blockers"]
        fields = {(item["file"], item["service"], item["field"]) for item in issues}
        for field in ("unknown_setting", "privileged"):
            self.assertIn(("extra.yml", "debug", field), fields)

    def test_cycles_and_undefined_dependencies(self):
        for dependency in ("web", "absent"):
            with self.subTest(dependency=dependency):
                self.write("compose.yaml", f"""
                    services:
                      web: {{image: "example/web:1", depends_on: [db]}}
                      db: {{image: "example/db:1", depends_on: [{dependency}]}}
                """)
                issues = self.plan(blocked=True)["blockers"]
                self.assertTrue(any(item["field"].startswith("depends_on") for item in issues))

    def test_override_exposes_conflicting_host_port(self):
        self.write("base.yml", """
            services:
              web:
                image: example/web:1
                ports: ["127.0.0.1:18080:8080"]
              metrics:
                image: example/metrics:1
        """)
        self.write("later.yml", """
            services:
              metrics:
                ports: ["127.0.0.1:18080:9090"]
        """)
        issues = self.plan("-f", "base.yml", "-f", "later.yml", blocked=True)["blockers"]
        self.assertTrue(any(item["field"].startswith("ports") for item in issues))

    def test_input_paths_cannot_escape_through_links_or_parent_components(self):
        outside = self.home / "outside.yml"
        outside.write_text("services: {app: {image: 'example/app:1'}}\n")
        (self.project / "link.yml").symlink_to(outside)
        os.link(outside, self.project / "hardlink.yml")
        os.mkfifo(self.project / "fifo.yml")
        (self.project / "parent").symlink_to(self.home, target_is_directory=True)
        for name in ("../outside.yml", "link.yml", "parent/outside.yml", "hardlink.yml", "fifo.yml"):
            with self.subTest(path=name):
                self.plan("-f", name, blocked=True)
        source = self.home / "outside.env"
        source.write_text(f"TOKEN={PRIVATE}\n")
        (self.project / "link.env").symlink_to(source)
        self.write("compose.yaml", "services: {web: {image: 'example/web:1'}}")
        self.plan("--env-file", "link.env", blocked=True)
        self.write("compose.yaml", "services: {web: {image: 'example/web:1', env_file: link.env}}")
        self.plan(blocked=True)

    def test_invalid_yaml_and_unsupported_fields_do_not_print_values(self):
        for content in (f"services: [{{image: '{PRIVATE}'",
                        f"services: {{web: {{image: 'example/web:1', image: '{PRIVATE}'}}}}",
                        f"services: {{web: {{image: 'example/web:1'}}}}\nunknown: {PRIVATE}"):
            self.write("compose.yaml", content)
            self.plan(blocked=True)

    def test_interpolated_identifiers_cannot_disclose_values(self):
        self.env["TOKEN"] = PRIVATE
        for field in ('depends_on: ["${TOKEN}"]', 'profiles: ["${TOKEN}"]',
                      'networks: {default: {aliases: ["${TOKEN}"]}}',
                      'volumes: ["${TOKEN}:/data"]', 'environment: ["${TOKEN}"]'):
            with self.subTest(field=field):
                self.write("compose.yaml", f"services:\n  web:\n    image: web:1\n    {field}")
                self.plan(blocked=True)
        self.write("compose.yaml", 'services: {web: {image: "web:${TOKEN}", environment: ["KEY=${TOKEN}"]}}')
        self.plan()

    def test_service_files_interpolate_earlier_values_without_leaking_to_peers(self):
        self.write("first.env", f"A={PRIVATE}")
        self.write("second.env", "B=${A:?required}")
        self.write("compose.yaml", "services: {web: {image: web, env_file: [first.env, second.env]}}")
        self.assertEqual(self.plan()["services"]["web"]["environment"], {"A": "env_file", "B": "env_file"})
        self.write("compose.yaml", """
            services:
              web: {image: web, env_file: [first.env, second.env]}
              worker: {image: worker, env_file: second.env}
        """)
        issues = self.plan(blocked=True)["blockers"]
        self.assertEqual([x["service"] for x in issues], ["worker"])

    def test_cycle_does_not_blame_its_consumer(self):
        self.write("compose.yaml", """
            services:
              app: {image: web, depends_on: [db]}
              db: {image: db, depends_on: [migrate]}
              migrate: {image: migrate, depends_on: [db]}
        """)
        plan = self.plan(blocked=True)
        self.assertEqual(plan["order"], [])
        self.assertEqual({item["service"] for item in plan["blockers"]
                          if item["code"] == "dependency_cycle"}, {"db", "migrate"})

    def test_interpolation_preserves_dotted_service_name(self):
        self.write("compose.yaml", 'services: {web.local: {image: "web:${VERSION:?required}"}}')
        issue, = self.plan(blocked=True)["blockers"]
        self.assertEqual((issue["service"], issue["field"]), ("web.local", "image"))

    def test_nested_override_paths_use_base_file_directory(self):
        (self.project / "base" / "app").mkdir(parents=True)
        self.write("base/app/Dockerfile", "FROM scratch")
        self.write("base/web.env", f"KEY={PRIVATE}")
        self.write("base/compose.yml", "services: {web: {image: web}}")
        self.write("patch.yml", "services: {web: {build: ./app, env_file: web.env, volumes: ['./app:/source:ro']}}")
        self.plan("-f", "base/compose.yml", "-f", "patch.yml")

    def test_dependency_readiness_must_be_possible(self):
        for condition, setting, code in (
            ("service_healthy", {"healthcheck": {"disable": True}}, "healthcheck_disabled"),
            ("service_completed_successfully", {"restart": "on-failure:3"}, "conflicting_restart"),
        ):
            with self.subTest(condition=condition):
                self.write("compose.yaml", json.dumps({"services": {
                    "web": {"image": "web", "depends_on": {"job": {"condition": condition}}},
                    "job": {"image": "job", **setting},
                }}))
                issue, = self.plan(blocked=True)["blockers"]
                self.assertEqual((issue["service"], issue["field"], issue["code"]),
                                 ("web", "depends_on.job", code))

    def test_bundled_compose_stack_and_blocked_overlay(self):
        shutil.copytree(Path(__file__).resolve().parents[1] / "fixtures" / "compose",
                        self.project, dirs_exist_ok=True)
        report = self.plan()
        self.assertEqual(report["files"], ["compose.yaml", "compose.override.yaml"])
        self.assertEqual(report["order"], ["db", "migrate", "web"])
        self.assertEqual(report["inactive_services"], ["diagnostics"])
        db, migrate, web = (report["services"][name] for name in report["order"])
        self.assertEqual(db["image"], {"pinned": False, "tagged": True})
        self.assertEqual(db["pull_policy"], "missing")
        self.assertEqual(db["healthcheck"], {"test": "CMD", "interval": "5s", "timeout": "2s",
                                              "retries": 5})
        self.assertEqual(db["networks"]["default"]["aliases"], ["storage"])
        self.assertIs(db["networks"]["default"]["internal"], True)
        self.assertEqual(db["volumes"], [{"type": "volume", "source": "records",
                                           "target": "/data", "read_only": False}])
        self.assertEqual(migrate["depends_on"]["db"]["condition"], "service_healthy")
        self.assertEqual(migrate["restart"], "no")
        self.assertEqual(web["depends_on"]["migrate"]["condition"], "service_completed_successfully")
        self.assertEqual(web["build"], {"context": "local", "custom_dockerfile": True, "target": True})
        self.assertEqual((web["platform"], web["pull_policy"]), ("linux/arm64", "build"))
        self.assertEqual((web["command"], web["entrypoint"], web["user"], web["working_dir"]),
                         ("argv", "argv", "1000:1000", "absolute"))
        self.assertEqual(web["environment"], {"MODE": "environment", "REGION": "env_file"})
        self.assertEqual(web["restart"], "on-failure:3")
        self.assertEqual(web["ports"], [{"host_ip": "127.0.0.1", "published": 18080,
                                         "target": 8080, "protocol": "tcp"}])
        self.assertCountEqual(web["volumes"], [
            {"type": "bind", "source": "checkout_directory", "target": "/source", "read_only": True},
            {"type": "tmpfs", "source": None, "target": "/tmp", "read_only": False},
        ])
        self.assertTrue({"service_start", "image_build", "environment", "project_network",
                         "read_only_bind", "volume_identity"}.issubset(report["required_approvals"]))
        self.assertTrue({"stack_reconciliation", "health_dependency", "one_shot_dependency",
                         "bounded_restart"}.issubset(report["missing_capabilities"]))
        self.env["NB_EXAMPLE_PORT"] = "19080"
        active = self.plan("--profile", "tools")
        self.assertEqual(active["order"], ["db", "migrate", "web", "diagnostics"])
        self.assertEqual(active["services"]["diagnostics"]["profiles"], ["tools"])
        port, = active["services"]["web"]["ports"]
        self.assertEqual(port["published"], 19080)

        blocked = self.plan("-f", "compose.yaml", "-f", "blocked.yaml", blocked=True)
        fields = {(item["service"], item["field"]) for item in blocked["blockers"]
                  if item["file"] == "blocked.yaml"}
        self.assertTrue({("web", "privileged"), ("web", "network_mode"), ("web", "build.ssh"),
                         ("web", "build.context"), ("web", "volumes.0.source"), ("db", "restart"),
                         (None, "networks.external_net.external")}.issubset(fields), fields)

    def test_compatibility_matrix_blockers_identify_the_field(self):
        cases = [
            ("image", "Invalid Image", "image"),
            ("build", {"context": "https://example.invalid/build.git"}, "build.context"),
            ("build", {"context": ".", "dockerfile": "../escape"}, "build.dockerfile"),
            ("build", {"context": ".", "target": "invalid stage"}, "build.target"),
            ("build", {"secrets": ["key"]}, "build.secrets"),
            ("platform", "windows/amd64", "platform"),
            ("pull_policy", "every_12h", "pull_policy"),
            ("command", {"exec": "run"}, "command"),
            ("entrypoint", [False], "entrypoint"),
            ("user", "0:0", "user"),
            ("working_dir", "relative", "working_dir"),
            ("environment", {"KEY": ["nested"]}, "environment"),
            ("env_file", ["../outside.env"], "env_file.0"),
            ("depends_on", {"db": {"condition": "unknown"}}, "depends_on.db.condition"),
            ("depends_on", {"db": {"condition": "service_started", "required": False}},
             "depends_on.db.required"),
            ("healthcheck", {"test": ["UNKNOWN", "first"]}, "healthcheck.test"),
            ("restart", "always", "restart"),
            ("profiles", "tools", "profiles"),
            ("networks", ["missing"], "networks.missing"),
            ("networks", {"default": {"aliases": ["bad alias"]}}, "networks.default.aliases.0"),
            ("ports", ["0.0.0.0:18080:8080"], "ports.0.host_ip"),
            ("ports", ["127.0.0.1:18080:8080/udp"], "ports.0.protocol"),
            ("volumes", ["./app:/source:rw"], "volumes.0.read_only"),
            ("volumes", ["undeclared:/data"], "volumes.0"),
            ("tmpfs", ["relative"], "tmpfs.0.target"),
        ]
        self.write("Dockerfile", "FROM scratch AS preview\n")
        for key, value, field in cases:
            with self.subTest(field=field):
                web = {"image": "example/web:1", key: value}
                self.write("case.yaml", json.dumps({"services": {"web": web, "db": {"image": "db:1"}}}))
                issues = self.plan("-f", "case.yaml", blocked=True)["blockers"]
                self.assertIn(("case.yaml", "web", field),
                              [(item["file"], item["service"], item["field"]) for item in issues])


if __name__ == "__main__":
    unittest.main()
