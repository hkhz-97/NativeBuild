"""Replay the live stack driver against a private Apple simulator without building images."""
import json
from pathlib import Path
import shutil
import textwrap
import unittest

from check_container_run import Failure, invoke
from check_stack_jobs import JOB
from check_volume_offline import MOUNTS
import check_stack_live as live
import check_stack_offline as stack


EXTRA = '''
    elif op == "logs":
        assert args[1] == "-n" and int(args[2]) > 0
        assert guests[name]["status"]["state"] == "running"
        print("fixture ready")
    elif op == "exec" and "application-dns-ok" in " ".join(args[8:]):
        assert args[1:5] == ["--uid", "1000", "--gid", "1000"]
        guest = guests[args[5]]
        assert guest["status"]["state"] == "running"
        assert guest["configuration"]["networks"][0]["options"]["aliases"][0].startswith("web.")
        assert args[6:8] == ["node", "-e"]
        print("wrong-address" if (home / "wrong-answer").exists() else "application-dns-ok")
    elif op == "exec" and "address-ok" in " ".join(args[8:]):
        assert args[1:5] == ["--uid", "1000", "--gid", "1000"]
        guest = guests[args[5]]
        assert guest["status"]["state"] == "running"
        assert guest["configuration"]["networks"][0]["options"]["aliases"][0].startswith("web.")
        assert args[6:8] == ["node", "-e"]
        service, address = args[-2:]
        assert service in ("db", "api")
        assert (home / "project" / "discovery" / service).read_bytes() == address.encode()
        with (home / "addresses-checked").open("a") as checked:
            print(service, file=checked)
        print("address-ok")
    elif op == "exec" and "dns-ok" in " ".join(args[8:]):
        assert args[1:5] == ["--uid", "1000", "--gid", "1000"]
        assert guests[args[5]]["status"]["state"] == "running"
        assert args[6:8] == ["node", "-e"]
        (home / "dns-checked").touch()
        if (home / "fail-dns").exists():
            sys.exit(3)
        print("dns-ok")
'''


class RehearsalChecks(unittest.TestCase):
    def setUp(self):
        self.stack = stack.StackChecks()
        self.addCleanup(self.stack.doCleanups)
        self.stack.setUp()
        self.sim = self.stack.sim
        self.sim.project.joinpath("compose.yaml").unlink()
        source = self.sim.cli.read_text()
        branch = '    elif op == "start":'
        self.assertEqual(source.count(branch), 1)
        create = "        guests[guest] = dict(id=guest"
        self.assertEqual(source.count(create), 1)
        mounts = textwrap.indent(MOUNTS.split("    instance.write_text")[0], "        ")
        source = source.replace(create, mounts + create)
        self.sim.cli.write_text(source.replace(branch, JOB + EXTRA + branch))
        self.images = {role: (Path(self.stack.layout), self.sim.digest)
                       for role in ("db", "migrate", "api", "web")}
        edited = self.sim.home / "edited"
        shutil.copytree(self.stack.layout, edited)
        self.images["edited"] = (edited, self.sim.digest)
        self.resolved = {}
        self.queries = []
        self.versions = []
        self.actions = []

    def command(self, args, env):
        self.assertEqual(env["PATH"], str(self.sim.cli.parent))
        self.assertEqual(env["HOME"], str(self.sim.home))
        self.assertEqual(env["NATIVEBUILD_HOME"], str(self.sim.state))
        if args[0] == "up" and "--service" in args and "resolver" in self.images:
            self.assertEqual(args[args.index("--workers") + 1], "2")
        if tuple(args[:2]) == ("container", "exec") and "application-dns-ok" in args[-5]:
            service, hostname, expected, resolver = args[-4:]
            self.assertIn(service, ("db", "api"))
            self.assertEqual(hostname, self.resolved[service]["hostname"])
            self.assertEqual(expected, self.resolved[service]["address"])
            self.assertEqual(resolver, self.resolved["resolver"]["address"])
            self.check_discovery(application_dns=True, before_job=service == "db")
            self.queries.append(service)
        result = invoke(args, env)
        if tuple(args[:2]) == ("container", "resolve"):
            record = json.loads(result)
            self.resolved[record["service"]] = record
        if args[0] in ("up", "down") and "--approve" in args:
            self.actions.append("replace" if "--replace" in args else args[0])
        return result

    def check_discovery(self, *, application_dns=False, before_job=False):
        directory = self.sim.project / "discovery"
        records = self.sim.project / "records" if application_dns else directory
        names = {"db"} if before_job else {"db", "api"}
        expected_services = {"db", "web"} if before_job else {"db", "web", "migrate", "api"}
        if application_dns:
            expected_services.add("resolver")
            self.assertEqual(set(directory.iterdir()), {directory / "resolver"})
            self.assertFalse((self.sim.home / "addresses-checked").exists())
            self.assertEqual((self.sim.home / "jobs").exists(), not before_job)
        else:
            checked = (self.sim.home / "addresses-checked").read_text().splitlines()
            self.assertCountEqual(checked, ["db", "api"])
        self.assertEqual({file.name for file in records.iterdir()}, names)
        self.assertFalse((self.sim.home / "dns-checked").exists())
        services = {}
        for guest in self.stack.network.resources()["guests"].values():
            config = guest["configuration"]
            name = config["networks"][0]["options"]["aliases"][0].split(".", 1)[0]
            services[name] = guest
            binds = [mount for mount in config["mounts"] if mount["type"] != {"tmpfs": {}}]
            source = records if name == "resolver" else directory
            expected = dict(destination="/source", source=str(source),
                            options=["ro"], type={"virtiofs": {}})
            self.assertEqual(binds, [] if name == "db" else [expected])
        self.assertEqual(set(services), expected_services)
        if application_dns:
            names.add("resolver")
        for name in names:
            interface, = services[name]["status"]["networks"]
            address = interface["ipv4Address"].split("/")[0]
            self.assertEqual(self.resolved[name]["address"], address)
            source = directory if name == "resolver" else records
            self.assertEqual((source / name).read_bytes(), address.encode())

    def replay(self, fail=False, verified_addresses=False, application_dns=False):
        if application_dns:
            self.images["resolver"] = (Path(self.stack.layout), self.sim.digest)

        def probe(port, version):
            self.assertEqual(port, self.stack.network.port)
            self.assertIn(version, (1, 2))
            if verified_addresses or application_dns:
                self.check_discovery(application_dns=application_dns)
            self.versions.append(version)
            if fail and version == 2:
                raise Failure("Injected invoice failure")

        live.run_stack(self.sim.project, self.images, self.stack.network.port,
                       self.sim.env, self.command, probe, verified_addresses=verified_addresses,
                       application_dns=application_dns)

    def assert_clean(self, *, application_dns=False):
        starts = [line.split()[1] for line in self.stack.changes.read_text().splitlines()
                  if line.startswith("start ")]
        initial = ["db", "web", "resolver"] if application_dns else ["db", "web"]
        self.assertCountEqual(starts[:len(initial)], initial)
        self.assertEqual(starts[len(initial):], ["migrate", "api", "web"])
        self.assertEqual(len((self.sim.home / "jobs").read_text().splitlines()), 1)
        self.assertEqual(self.actions.count("replace"), 1)
        self.assert_drained()

    def assert_drained(self):
        self.assertEqual(self.actions[-1], "down")
        self.assertEqual(self.stack.network.resources(), self.stack.network.empty)
        queue = json.loads(self.stack.invoke(["queue", "--json"]))
        self.assertEqual(queue["requests"], [])
        self.assertFalse(queue.get("services"))
        self.assertEqual(json.loads(self.sim.command("ps", self.sim.project)), [])

    def test_guest_dns_failure_stops_before_migration(self):
        (self.sim.home / "fail-dns").touch()
        with self.assertRaisesRegex(Failure, "Guest DNS check for db failed"):
            self.replay()
        self.assertFalse((self.sim.home / "jobs").exists())
        self.assertFalse((self.sim.project / "discovery").exists())
        self.assertEqual(self.actions, ["up", "down"])
        self.assertFalse(self.versions)
        self.assert_drained()

    def test_complete_rehearsal(self):
        self.replay()
        self.assertEqual(set(self.versions), {1, 2})
        self.assertIn("logs", self.sim.events())
        self.assertTrue((self.sim.home / "dns-checked").exists())
        self.assertGreaterEqual(self.actions.count("up"), 3)
        self.assertEqual(self.actions.count("down"), 2)
        self.assert_clean()

    def test_verified_addresses_are_read_only_and_match_live_attachments(self):
        self.replay(verified_addresses=True)
        self.assertEqual(set(self.versions), {1, 2})
        self.assertEqual(self.actions.count("down"), 2)
        self.assert_clean()

    def test_application_dns_clients_receive_only_the_resolver_address(self):
        self.replay(application_dns=True)
        self.assertEqual(self.queries, ["db", "api"])
        self.assertEqual(self.versions, [1, 1, 2])
        self.assertEqual(self.actions.count("down"), 2)
        self.assert_clean(application_dns=True)

    def test_wrong_application_dns_answer_stops_before_migration(self):
        (self.sim.home / "wrong-answer").touch()
        with self.assertRaises(Failure):
            self.replay(application_dns=True)
        self.assertEqual(self.queries, ["db"])
        self.assertFalse((self.sim.home / "jobs").exists())
        self.assertEqual(self.actions, ["up", "down"])
        self.assertFalse(self.versions)
        self.assert_drained()

    def test_failed_invoice_probe_cleans_up_the_replacement(self):
        with self.assertRaisesRegex(Failure, "Injected invoice failure"):
            self.replay(fail=True)
        self.assert_clean()


if __name__ == "__main__":
    unittest.main()
