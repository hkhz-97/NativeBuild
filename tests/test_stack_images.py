"""Offline checks for disposable Apple stack fixture construction and cleanup."""
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import check_stack_live as live
import stack_images as images


class StackImageChecks(unittest.TestCase):
    def setUp(self):
        tree = tempfile.TemporaryDirectory()
        self.addCleanup(tree.cleanup)
        self.home = Path(tree.name)
        template = self.home / "guest.mjs"
        template.write_text('["__NB_ROLE__","__NB_PASSWORD__","__NB_DISCOVERY__"]')
        guest = patch.object(images, "GUEST", template)
        guest.start()
        self.addCleanup(guest.stop)
        self.plan = dict(worker_identity={"cli": "reviewed"}, approval="approved",
                         context={"files": ["Dockerfile", images.SCRIPT]})

    @patch.object(images, "inspect_fixture")
    @patch.object(images.Worker, "review")
    def test_only_sql_roles_receive_the_disposable_login(self, review, inspect):
        review.return_value = self.plan

        def invoke(args, env):
            if args[0] == "build":
                self.assertEqual(args[args.index("--worker") + 1], "apple")
                self.assertEqual(args[-2:], ["--approve", "approved"])
                return args[3].parent.name
            self.assertEqual(args[0], "verify-image")
            return json.dumps({"manifest_digest": args[1].parent.name})

        layouts, identity = images.build(self.home, {}, invoke)
        self.assertEqual(identity, self.plan["worker_identity"])
        self.assertEqual(set(layouts), {"db", "migrate", "api", "web", "edited"})
        self.assertEqual(inspect.call_count, len(layouts))
        credentials = {}
        for role, (layout, digest) in layouts.items():
            source = layout.parent / "postgres-suite"
            inspect.assert_any_call(layout, source, digest)
            self.assertEqual((source / "Dockerfile").read_bytes(),
                             (images.ROOT / "fixtures/postgres-suite/Dockerfile").read_bytes())
            program = source / images.SCRIPT
            self.assertTrue(program.stat().st_mode & 4)
            self.assertEqual(layout.parent.stat().st_mode & 0o077, 0)
            assigned, credentials[role], discovery = json.loads(program.read_text())
            self.assertEqual(discovery, "system")
            self.assertEqual(assigned, role)
        self.assertTrue(len(credentials["db"]) == 64)
        self.assertTrue(credentials["db"] == credentials["migrate"] == credentials["api"])
        self.assertFalse(credentials["web"] or credentials["edited"])

    @patch.object(images.Worker, "review")
    def test_changed_worker_blocks_build(self, review):
        review.side_effect = [self.plan, dict(self.plan, worker_identity={"cli": "changed"})]
        invoke = Mock()
        with self.assertRaisesRegex(images.Failure, "worker changed"):
            images.build(self.home, {}, invoke)
        invoke.assert_not_called()

    @patch.object(images, "inspect_fixture")
    @patch.object(images.Worker, "review")
    def test_all_discovery_variants_compile_without_a_worker(self, review, inspect):
        review.return_value = self.plan

        def verify(args, env):
            if args[0] == "build":
                return args[3].parent.name
            self.assertEqual(args[0], "verify-image")
            return json.dumps({"manifest_digest": args[1].parent.name})

        with patch.object(images, "GUEST", images.ROOT / "tests/stack_guest.mjs"):
            for mode in ("system", "addresses", "application"):
                home = self.home / mode
                home.mkdir()
                layouts, _ = images.build(home, {}, verify, discovery=mode)
                self.assertEqual("resolver" in layouts, mode == "application")
                for role, (layout, _) in layouts.items():
                    program = layout.parent / "postgres-suite" / images.SCRIPT
                    body = program.read_text()
                    self.assertTrue(f'const discoveryMode = "{mode}"' in body)
                    self.assertEqual("export async function serveDNS" in body, mode == "application")
                    self.assertEqual('const password = ""' in body, role not in ("db", "api", "migrate"))
                    self.assertFalse("__NB_" in body)
                    # Do not echo generated source or a synthetic password on failure.
                    check = subprocess.run(["node", "--check", program], capture_output=True, timeout=10)
                    self.assertEqual(check.returncode, 0, f"Invalid {mode} guest for {role}")
        self.assertEqual(inspect.call_count, 16)

    def test_conflicting_modes_do_not_reach_build_or_runtime(self):
        with patch.object(images, "build") as build:
            with self.assertRaisesRegex(images.Failure, "Select one discovery mode"):
                live.check(self.home, verified_addresses=True, application_dns=True)
            build.assert_not_called()

    @patch.object(images.Worker, "review")
    def test_manifest_mismatch_stops_at_first_role(self, review):
        review.return_value = self.plan
        invoke = Mock(side_effect=["first", '{"manifest_digest":"different"}'])
        with self.assertRaisesRegex(images.Failure, "verification disagree"):
            images.build(self.home, {}, invoke)
        self.assertEqual(invoke.call_count, 2)


class StackCleanupChecks(unittest.TestCase):
    def failed_run(self, record):
        trial = tempfile.TemporaryDirectory()
        self.addCleanup(trial.cleanup)
        home = Path(trial.name).resolve()
        registry = home / "state/services/fixture.json"
        registry.parent.mkdir(parents=True)
        registry.write_text(record)
        with patch.object(live.sys, "platform", "darwin"), \
                patch.object(live.sys, "argv", ["check", "--allow-apple-stack"]), \
                patch.object(live.sys, "stderr", io.StringIO()) as err, \
                patch.object(live.tempfile, "mkdtemp", return_value=str(home)), \
                patch.object(live, "check", side_effect=ValueError("private diagnostic")):
            self.assertEqual(live.main(), 1)
            self.assertNotIn("private diagnostic", err.getvalue())
            self.assertEqual(str(home) in err.getvalue(), registry.exists())
        return registry

    def test_incomplete_or_unreadable_state_keeps_private_recovery_inputs(self):
        for key in ("services", "jobs", "replacement"):
            with self.subTest(key=key):
                record = json.dumps({key: {"web": "pending"}})
                self.assertEqual(self.failed_run(record).read_text(), record)
        self.assertEqual(self.failed_run("{").read_text(), "{")

    def test_failed_run_with_empty_registry_removes_fixture_directory(self):
        registry = self.failed_run('{"services":{}}')
        self.assertFalse(registry.parents[2].exists())


if __name__ == "__main__":
    unittest.main()
