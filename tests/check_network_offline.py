"""Exercise project networking with the release CLI and an isolated Apple runtime simulator."""
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import socket
import subprocess
import sys
from types import SimpleNamespace
import unittest

import check_service_offline as sim


def fake_container():
    """Run inside the fixture's private executable. No sockets or guest programs."""
    from datetime import datetime, timezone
    import json
    import os
    from pathlib import Path
    import re
    import sys
    import tarfile

    home = Path(os.environ["HOME"])
    args = sys.argv[1:]
    op = " ".join(args[:2]) if args[0] in ("image", "network") else args[0]
    with (home / "calls").open("a") as log:
        print(op, file=log)
    mode = (home / "mode").read_text()
    inventory = home / "inventory.json"
    state = json.loads(inventory.read_text())
    networks, images, guests = state["networks"], state["images"], state["guests"]
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    name = args[-1]

    def values(flag):
        return [args[i + 1] for i, arg in enumerate(args) if arg == flag]

    def labels():
        result = dict(pair.split("=", 1) for pair in values("--label"))
        assert re.fullmatch("[0-9a-f]{32}", result["org.nativebuild.owner"])
        return result

    def emit(items):
        print(json.dumps(list(items)))

    def save():
        inventory.write_text(json.dumps(state))

    if op == "--version":
        print("container CLI version 1.7.1 (simulated)")
    elif op == "network list":
        assert args[2:] == ["--format", "json"]
        emit(networks.values())
    elif op == "network create":
        assert name not in networks and re.fullmatch("nb-[0-9a-f]{32}", name)
        assert "--internal" in args and "--option" not in args
        config = dict(name=name, creationDate=now, mode="hostOnly", plugin="container-network-vmnet",
                      labels=labels(), options={})
        subnet = f"192.168.{65 + len(networks)}"
        networks[name] = dict(id=name, configuration=config,
                              status=dict(ipv4Subnet=subnet + ".0/24", ipv4Gateway=subnet + ".1"))
        save()
        if mode == "lost-network-response":
            sys.exit(1)
        print(name)
    elif op == "network inspect":
        emit([networks[name]])
    elif op == "network delete":
        assert all(g["configuration"]["networks"][0]["network"] != name for g in guests.values())
        del networks[name]
        save()
    elif op == "image load":
        with tarfile.open(values("--input")[0]) as archive:
            root, = json.load(archive.extractfile("index.json"))["manifests"]
            tag = root["annotations"]["org.opencontainers.image.ref.name"]
            assert tag not in images and re.fullmatch("localhost/nativebuild:[0-9a-f]{32}", tag)
            index = json.load(archive.extractfile("blobs/sha256/" + root["digest"][7:]))
            variant, = index["manifests"]
            assert variant["digest"] == (home / "expected").read_text()
            images[tag] = dict(configuration=dict(name=tag, descriptor=root), variants=[variant])
        save()
    elif op == "image list":
        emit(images.values())
    elif op == "image inspect":
        emit([images[name]])
    elif op == "image delete":
        del images[name]
        save()
    elif op == "create":
        guest, = values("--name")
        assert guest not in guests and re.fullmatch("nb-[0-9a-f]{32}", guest)
        attachment, = values("--network")
        network, *fields = attachment.split(",")
        assert network in networks and fields
        domain = network + ".test"
        assert all(f.startswith("alias=") and f.endswith("." + domain) for f in fields)
        aliases = [f.split("=", 1)[1] for f in fields]
        # Apple reserves exact names across networks until the guest is deleted.
        def dns_names(hostname, aliases):
            return {value.rstrip(".").lower() for value in [hostname, *aliases]}

        requested = dns_names(guest, aliases)
        if len(requested) != len(aliases) + 1:
            sys.exit(1)
        for existing in guests.values():
            for link in existing["configuration"]["networks"]:
                options = link["options"]
                if requested & dns_names(options["hostname"], options.get("aliases", [])):
                    sys.exit(1)
        assert "--no-dns" not in args and values("--dns-domain") == [domain]
        assert values("--dns-search") == [domain] and values("--dns-option") == ["ndots:1"]
        dns = dict(nameservers=values("--dns"), domain=domain, searchDomains=values("--dns-search"),
                   options=values("--dns-option"))
        if mode == "inherited-dns":
            dns["nameservers"] = ["192.0.2.1"]
        ports = []
        for value in values("--publish"):
            host, port = re.fullmatch(r"127\.0\.0\.1:(\d+):(\d+)/tcp", value).groups()
            ports.append(dict(hostAddress="127.0.0.1", hostPort=int(host), containerPort=int(port),
                              proto="tcp", count=1))
        options = dict(hostname=guest, mtu=1280, aliases=aliases)
        config = dict(id=guest, labels=labels(), platform=dict(os="linux", architecture="arm64"),
                      image=dict(reference=name, descriptor=images[name]["configuration"]["descriptor"]),
                      runtimeHandler="container-runtime-linux", rosetta=False, virtualization=False,
                      resources=dict(cpus=2, memoryInBytes=2**31), readOnly=True, ssh=False,
                      initProcess=dict(user=dict(id=dict(uid=1000, gid=1000)), terminal=False,
                                       supplementalGroups=[]), capDrop=["ALL"], capAdd=[],
                      networks=[dict(network=network, options=options)], dns=dns, publishedPorts=ports,
                      publishedSockets=[], mounts=[dict(destination=dest, type={"tmpfs": {}},
                                                        source="tmpfs", options=["rw", "mode=1777"])
                                                   for dest in ("/tmp", "/data")])
        guests[guest] = dict(id=guest, configuration=config, status=dict(state="stopped"))
        save()
        print(guest)
    elif op == "ls":
        emit(guests.values())
    elif op == "inspect":
        emit([guests[name]])
    elif op == "start":
        assert guests[name]["status"]["state"] == "stopped"
        network = guests[name]["configuration"]["networks"][0]["network"]
        gateway = networks[network]["status"]["ipv4Gateway"]
        peers = [key for key, guest in guests.items()
                 if guest["configuration"]["networks"][0]["network"] == network]
        address = gateway.rsplit(".", 1)[0] + f".{2 + peers.index(name)}/24"
        link = dict(network=network, hostname=name, ipv4Address=address, ipv4Gateway=gateway)
        guests[name]["status"] = dict(state="running", startedDate=now, networks=[link])
        save()
        print(name)
    elif op == "copy":
        # Apple copies into running guests only. A stop discards the file.
        guest, path = name.split(":")
        source = Path(args[1])
        assert path == "/etc/hosts" and source.stat().st_mode & 0o777 == 0o644
        assert source.read_text().startswith("127.0.0.1 localhost\n")
        if mode == "copy-fails" or guests[guest]["status"]["state"] != "running":
            sys.exit(1)
        guests[guest]["status"]["hosts"] = source.read_text()
        save()
    elif op == "stop":
        assert guests[name]["status"]["state"] == "running"
        guests[name]["status"] = dict(state="stopped")
        save()
    elif op == "delete":
        assert args == ["delete", name] and guests[name]["status"]["state"] == "stopped"
        del guests[name]
        save()
    elif op == "exec":
        assert args[1:5] == ["--uid", "1000", "--gid", "1000"]
        assert guests[args[5]]["status"]["state"] == "running"
        assert args[6:8] == ["node", "-e"] and "8080" in " ".join(args[8:])
        sys.exit(int(mode == "unhealthy"))
    else:
        sys.exit(2)


class NetworkChecks(unittest.TestCase):
    def setUp(self):
        self.sim = sim.ServiceChecks()
        self.addCleanup(self.sim.doCleanups)
        self.sim.setUp()
        self.sim.cli.write_text(f"#!{sys.executable} -IS\n" + inspect.getsource(fake_container)
                                + "\nfake_container()\n")
        self.sim.state.mkdir(mode=0o700)
        policy = dict(enabled=True, strategy="static", max_heavy=2, queue=dict(default_timeout_seconds=4))
        (self.sim.state / "config.json").write_text(json.dumps(dict(scheduler=policy)))
        self.inventory = self.sim.home / "inventory.json"
        self.empty = dict(networks={}, images={}, guests={})
        self.inventory.write_text(json.dumps(self.empty))
        self.command = self.sim.command
        with socket.socket() as first, socket.socket() as second:
            first.bind(("127.0.0.1", 0))
            second.bind(("127.0.0.1", 0))
            self.port = first.getsockname()[1]
            self.other_port = second.getsockname()[1]

    def resources(self):
        return json.loads(self.inventory.read_text())

    def settled(self):
        """Resources without the hosts files, which change in running peers at every start."""
        state = self.resources()
        for guest in state["guests"].values():
            guest["status"].pop("hosts", None)
        return state

    def plan(self, name, *options, project=None):
        project = project or self.sim.project
        flags = ["--network", "project", *options]
        review = json.loads(self.command("plan", self.sim.image, "--runtime", "apple",
                                         "--project", project, "--service", name, *flags))
        target = [project, name]
        approve = ["--approve", review["approval"]]
        return SimpleNamespace(target=target, approve=approve, network="nb-" + review["project"][:32],
                               start=["start", *target, "--image", self.sim.image, *flags, *approve])

    def endpoint(self, service, host, alias=None, port=8080):
        project, name = service.target
        args = ["endpoint", project, alias or name, str(port)]
        if host is None:
            self.assertEqual(self.command(*args, code=1), "")
            return
        item = json.loads(self.command(*args))
        self.assertEqual((item["host"], item["port"], item["guest_port"], item["service"]),
                         ("127.0.0.1", host, port, name))

    def resolve(self, service, alias, address):
        project, name = service.target
        args = ["resolve", project, alias]
        if address is None:
            self.assertEqual(self.command(*args, code=1), "")
            return
        item = json.loads(self.command(*args))
        self.assertEqual((item["service"], item["network"], item["address"], item["hostname"]),
                         (name, service.network, address, f"{alias}.{service.network}.test"))

    def remove(self, service):
        self.command("stop", *service.target)
        self.command("rm", *service.target, *service.approve)

    def test_shared_network_keeps_aliases_until_last_removal(self):
        web = self.plan("web", "--alias", "api", "--publish", f"{self.port}:8080", "--health-port", "8080")
        db = self.plan("db", "--alias", "store")
        self.assertFalse(self.sim.calls.exists())
        self.command(*web.start)
        self.command(*db.start)
        inventory = self.resources()
        self.assertEqual(list(inventory["networks"]), [web.network])
        self.assertEqual(self.sim.events().count("network create"), 1)
        items = json.loads(self.command("ps", self.sim.project))
        for service, alias in ((web, "api"), (db, "store")):
            guest, = (r["instance_id"] for r in items if r["name"] == service.target[1])
            link, = inventory["guests"][guest]["configuration"]["networks"]
            self.assertEqual(link["network"], web.network)
            self.assertCountEqual(link["options"]["aliases"],
                                  [f"{label}.{web.network}.test" for label in (service.target[1], alias)])
        self.resolve(web, "web", "192.168.65.2")
        self.resolve(db, "store", "192.168.65.3")
        self.endpoint(web, self.port)
        self.endpoint(web, self.port, "api")
        self.endpoint(web, None, port=9999)
        self.endpoint(db, None)
        self.sim.mode.write_text("unhealthy")
        self.endpoint(web, None, "api")
        self.resolve(web, "api", None)
        self.sim.mode.write_text("normal")
        self.command("stop", *web.target)
        self.endpoint(web, None)
        self.resolve(web, "web", None)
        self.command("start", *web.target, *web.approve)
        self.command("restart", *web.target, *web.approve)
        self.remove(db)
        self.assertEqual(self.resources()["networks"], inventory["networks"])
        self.endpoint(web, self.port, "api")
        self.remove(web)
        self.assertEqual(self.resources(), self.empty)
        self.assertEqual(self.sim.events().count("network delete"), 1)

    def hosts(self):
        """Names that each running guest can look up, without instance and qualified names."""
        result = {}
        for item in json.loads(self.command("ps", self.sim.project)):
            guest = self.resources()["guests"][item["instance_id"]]
            if text := guest["status"].get("hosts"):
                rows = [line.split() for line in text.splitlines()]
                self.assertEqual(rows[0], ["127.0.0.1", "localhost"])
                result[item["name"]] = {name: row[0] for row in rows[1:] for name in row[1:]
                                        if "." not in name and not name.startswith("nb-")}
        return result

    def test_running_guests_learn_every_current_name(self):
        db = self.plan("db", "--alias", "store")
        web = self.plan("web")
        self.command(*db.start)
        self.assertEqual(self.hosts(), {"db": {"db": "192.168.65.2", "store": "192.168.65.2"}})
        self.command(*web.start)
        names = {"db": "192.168.65.2", "store": "192.168.65.2", "web": "192.168.65.3"}
        self.assertEqual(self.hosts(), {"db": names, "web": names})
        # A new start leaves out a stopped peer and reaches guests that already run.
        self.command("stop", *db.target)
        self.command("restart", *web.target, *web.approve)
        self.assertEqual(self.hosts(), {"web": {"web": "192.168.65.3"}})
        self.command("start", *db.target, *db.approve)
        self.assertEqual(self.hosts(), {"db": names, "web": names})
        self.remove(web)
        self.remove(db)
        self.assertEqual(self.resources(), self.empty)

    def test_start_fails_when_the_guest_cannot_receive_names(self):
        web = self.plan("web")
        self.sim.mode.write_text("copy-fails")
        self.command(*web.start, code=1)
        self.sim.mode.write_text("normal")
        self.remove(web)
        self.assertEqual(self.resources(), self.empty)

    def test_networking_requires_an_explicit_service_plan(self):
        image = ["plan", self.sim.image, "--runtime", "apple"]
        service = [*image, "--project", self.sim.project, "--service", "web"]
        offline = json.loads(self.command(*service))
        self.assertEqual(offline["isolation"]["network"], "none")
        self.assertEqual(offline["isolation"]["ports"], [])
        self.command(*image, "--network", "project", code=1)
        self.command(*service, "--network", "host", code=2)
        self.command(*service, "--alias", "api", code=2)
        self.command(*service, "--publish", f"{self.port}:8080", code=2)
        web = self.plan("web", "--publish", f"{self.port}:8080")
        self.command(*web.start[:-2], "--approve", offline["approval"], code=1)
        (self.sim.state / "config.json").write_text('{"scheduler":{"enabled":false}}')
        self.command(*web.start, code=1)
        self.assertFalse(self.sim.calls.exists())
        self.assertEqual(self.resources(), self.empty)

    def test_planning_rejects_duplicate_alias_and_non_loopback_publish(self):
        plan = ["plan", self.sim.image, "--runtime", "apple", "--project", self.sim.project,
                "--service", "web", "--network", "project"]
        for options in (["--alias", "web"], ["--alias", "api", "--alias", "api"],
                        ["--alias", "localhost"], ["--publish", "0.0.0.0:38123:8080"],
                        ["--publish", "38123:8080", "--publish", "38123:8081"]):
            with self.subTest(options=options):
                self.command(*plan, *options, code=1)
        self.assertFalse(self.sim.calls.exists())

    def test_approval_and_endpoint_are_bound_to_actual_aliases_and_ports(self):
        web = self.plan("web", "--alias", "api", "--publish", f"{self.port}:8080")
        for flag, replacement in (("--alias", "other"), ("--publish", f"{self.other_port}:8080")):
            with self.subTest(flag=flag):
                changed = web.start.copy()
                changed[changed.index(flag) + 1] = replacement
                self.command(*changed, code=1)
                self.assertEqual(self.resources(), self.empty)
        self.command(*web.start)
        original = self.resources()
        for change in ("alias", "binding"):
            with self.subTest(change=change):
                altered = self.resources()
                guest, = altered["guests"].values()
                config = guest["configuration"]
                if change == "alias":
                    config["networks"][0]["options"]["aliases"].pop()
                else:
                    config["publishedPorts"][0]["hostAddress"] = "0.0.0.0"
                self.inventory.write_text(json.dumps(altered))
                self.endpoint(web, None, "api")
                self.inventory.write_text(json.dumps(original))
        self.endpoint(web, self.port, "api")
        self.remove(web)

    def test_name_and_alias_collisions_refused_before_mutation(self):
        web = self.plan("web", "--alias", "api")
        conflicts = [self.plan("web", "--alias", "other"), self.plan("api"),
                     self.plan("worker", "--alias", "web"), self.plan("worker", "--alias", "api")]
        self.command(*web.start)
        self.command(*web.start)
        self.assertEqual(self.sim.events().count("create"), 1)
        for conflict in conflicts:
            with self.subTest(target=conflict.target[1]):
                before = self.resources()
                self.command(*conflict.start, code=1)
                self.assertEqual(self.resources(), before)
        self.command("stop", *web.target)
        self.command(*conflicts[-1].start, code=1)
        self.assertEqual(self.sim.events().count("image load"), 1)
        self.command("rm", *web.target, *web.approve)

    def test_same_alias_in_other_checkout_and_machine_port_conflict(self):
        other = self.sim.home / "other"
        other.mkdir()
        options = ["--alias", "api", "--publish"]
        first = self.plan("web", *options, f"{self.port}:8080")
        conflict = self.plan("web", *options, f"{self.port}:8080", project=other)
        second = self.plan("web", *options, f"{self.other_port}:8080", project=other)
        self.command(*first.start)
        before = self.resources()
        denied = subprocess.run([sim.CLI, "container", *conflict.start, "--no-wait"],
                                env=self.sim.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(denied.returncode, 75, denied.stderr)
        self.assertIn("resource_conflict", denied.stderr)
        self.assertEqual(self.resources(), before)
        self.command(*second.start)
        self.assertNotEqual(first.network, second.network)
        self.assertCountEqual(self.resources()["networks"], [first.network, second.network])
        self.resolve(first, "api", "192.168.65.2")
        self.resolve(second, "api", "192.168.66.2")
        self.endpoint(first, self.port, "api")
        self.endpoint(second, self.other_port, "api")
        self.remove(first)
        self.endpoint(second, self.other_port, "api")
        self.remove(second)
        self.assertEqual(self.resources(), self.empty)

    def test_remove_never_started_guest_after_inherited_dns_rejected(self):
        web = self.plan("web")
        self.sim.mode.write_text("inherited-dns")
        self.command(*web.start, code=1)
        self.assertNotIn("start", self.sim.events())
        original = self.resources()
        altered = self.resources()
        guest, = altered["guests"].values()
        guest["configuration"]["labels"]["org.nativebuild.owner"] = "0" * 32
        self.inventory.write_text(json.dumps(altered))
        self.command("rm", *web.target, *web.approve, code=1)
        self.assertEqual(self.resources(), altered)
        self.inventory.write_text(json.dumps(original))
        self.command("rm", *web.target, *web.approve)
        self.assertEqual(self.resources(), self.empty)

    def test_missing_peer_network_is_not_recreated(self):
        web = self.plan("web")
        db = self.plan("db")
        self.command(*web.start)
        original = self.resources()
        missing = dict(original, networks={})
        self.inventory.write_text(json.dumps(missing))
        self.command(*db.start, code=1)
        self.assertEqual(self.resources(), missing)
        self.assertEqual(self.sim.events().count("network create"), 1)
        self.inventory.write_text(json.dumps(original))
        self.sim.status("healthy")
        self.remove(web)
        self.assertEqual(self.resources(), self.empty)

    def test_discovery_uses_one_verified_attachment_and_rejects_drift(self):
        web = self.plan("web", "--publish", f"{self.port}:8080")
        self.command(*web.start)
        original = self.resources()
        before = len(self.sim.events())
        self.resolve(web, "web", "192.168.65.2")
        events = self.sim.events()[before:]
        self.assertEqual(events.count("inspect"), 1)
        self.assertEqual(events.count("network inspect"), 1)
        for change in ("mode", "address", "gateway", "hostname"):
            with self.subTest(change=change):
                altered = self.resources()
                guest, = altered["guests"].values()
                link, = guest["status"]["networks"]
                if change == "mode":
                    altered["networks"][web.network]["configuration"]["mode"] = "nat"
                elif change == "address":
                    link["ipv4Address"] = "192.168.66.2/24"
                elif change == "gateway":
                    link["ipv4Gateway"] = "192.168.65.3"
                else:
                    link["hostname"] = "other-guest"
                self.inventory.write_text(json.dumps(altered))
                self.resolve(web, "web", None)
                self.endpoint(web, None)
                self.sim.status("unknown")
                self.inventory.write_text(json.dumps(original))
        self.remove(web)

    def test_occupied_loopback_port_leaves_no_service_or_runtime_resources(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            web = self.plan("web", "--publish", f"{port}:8080")
            self.command(*web.start, code=1)
            self.assertEqual(self.resources(), self.empty)
            self.assertEqual(json.loads(self.command("ps", self.sim.project)), [])
            self.assertNotIn("network create", self.sim.events())
        self.command(*web.start, "--no-wait")
        self.endpoint(web, port)
        self.remove(web)

    def test_concurrent_checkouts_claim_one_port_until_winner_stops(self):
        other = self.sim.home / "other"
        other.mkdir()
        port = self.port
        services = [self.plan("web", "--publish", f"{port}:8080", project=project)
                    for project in (self.sim.project, other)]
        subprocess.run([sim.CLI, "queue", "--json"], env=self.sim.env, check=True,
                       capture_output=True, timeout=10)

        def start(service):
            return subprocess.run([sim.CLI, "container", *service.start, "--no-wait"],
                                  env=self.sim.env, capture_output=True, text=True, timeout=20)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(start, services))
        codes = [result.returncode for result in results]
        self.assertCountEqual(codes, [0, 75], [result.stderr for result in results])
        winner, loser = services[codes.index(0)], services[codes.index(75)]
        # A simultaneous launch can hit the scheduler lock before checking ports.
        denied = start(loser)
        self.assertEqual(denied.returncode, 75, denied.stderr)
        self.assertIn("resource_conflict", denied.stderr)
        self.assertEqual(list(self.resources()["networks"]), [winner.network])
        self.assertEqual(json.loads(self.command("ps", loser.target[0])), [])
        self.endpoint(winner, port)
        self.command("stop", *winner.target)
        self.command(*loser.start, "--no-wait")
        self.endpoint(loser, port)
        self.command("rm", *winner.target, *winner.approve)
        self.remove(loser)
        self.assertEqual(self.resources(), self.empty)

    def test_changed_network_owner_blocks_discovery_and_deletion(self):
        web = self.plan("web", "--publish", f"{self.port}:8080")
        self.command(*web.start)
        original = self.resources()
        changed = self.resources()
        changed["networks"][web.network]["configuration"]["labels"]["org.nativebuild.owner"] = "0" * 32
        self.inventory.write_text(json.dumps(changed))
        self.endpoint(web, None)
        self.resolve(web, "web", None)
        self.sim.status("unknown")
        self.inventory.write_text(json.dumps(original))
        self.command("stop", *web.target)
        changed = self.resources()
        changed["networks"][web.network]["configuration"]["labels"]["org.nativebuild.owner"] = "0" * 32
        self.inventory.write_text(json.dumps(changed))
        self.command("rm", *web.target, *web.approve, code=1)
        self.assertNotIn("network delete", self.sim.events())
        self.assertIn(web.network, self.resources()["networks"])

    def test_remove_after_network_created_but_response_lost(self):
        web = self.plan("web")
        self.sim.mode.write_text("lost-network-response")
        self.command(*web.start, code=1)
        self.assertIn(web.network, self.resources()["networks"])
        self.sim.mode.write_text("normal")
        self.command("rm", *web.target, *web.approve)
        self.assertEqual(self.resources(), self.empty)
        self.assertEqual(json.loads(self.command("ps", self.sim.project)), [])
        self.assertNotIn("image load", self.sim.events())

    def test_retry_after_network_created_but_response_lost(self):
        web = self.plan("web", "--publish", f"{self.port}:8080")
        self.sim.mode.write_text("lost-network-response")
        self.command(*web.start, code=1)
        network = self.resources()["networks"][web.network]
        self.assertNotIn("create", self.sim.events())
        self.sim.mode.write_text("normal")
        self.command(*web.start)
        self.assertEqual(self.sim.events().count("network create"), 1)
        self.assertEqual(self.resources()["networks"][web.network], network)
        self.endpoint(web, self.port)
        self.remove(web)
        self.assertEqual(self.resources(), self.empty)


if __name__ == "__main__":
    unittest.main()
