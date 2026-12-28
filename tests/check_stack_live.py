"""Opt-in disposable Apple stack rehearsal. Requires a running runtime and builder.

Builds five local fixture variants, plus a resolver for application DNS.
Boots up to three guests at a time, or four with the resolver.
Only a loopback web port is published. PostgreSQL uses temporary guest storage.
"""
import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sys
import tempfile

from check_container_run import Failure, invoke
from measure_images import reviewed_apple_home, reviewed_program
import stack_images


SERVICES = ("db", "web", "migrate", "api")
DNS = """const dns = require('node:dns').promises;
dns.lookup('db', {family:4}).then(({address}) => {
  if (address !== process.argv[1]) process.exit(2);
  console.log('dns-ok');
}, () => process.exit(3));"""
ADDRESS = """const fs = require('node:fs');
const [service, expected] = process.argv.slice(1);
if (fs.readFileSync('/source/' + service, 'utf8') !== expected) process.exit(2);
console.log('address-ok');"""
APPLICATION_DNS = """const {Resolver} = require('node:dns').promises;
const [service, hostname, expected, server] = process.argv.slice(1);
const assert = require('node:assert/strict');
const resolver = new Resolver({timeout:750, tries:1});
assert.equal(require('node:fs').readFileSync('/source/resolver','utf8'), server);
resolver.setServers([server + ':1053']);
(async () => {
  for (const name of [service, hostname + '.']) {
    assert.deepEqual(await resolver.resolve4(name), [expected]);
  }
  await assert.rejects(resolver.resolve4('missing.' + hostname + '.'), {code:'ENOTFOUND'});
  console.log('application-dns-ok');
})().catch(() => process.exitCode = 2);"""


def require(condition, message):
    if not condition:
        raise Failure(message)


def approval(plan):
    token = plan.get("approval")
    require(re.fullmatch("[0-9a-f]{64}", token or ""), "Expected a reviewed approval")
    return token


def invoice(port, version):
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=6)
    try:
        client.request("GET", "/invoice", headers={"Connection": "close"})
        response = client.getresponse()
        require(response.status == 200, "Web invoice unavailable")
        body = response.read(4097)
        require(len(body) <= 4096 and json.loads(body) ==
                dict(total=325, rows=2, migrations=1, version=version), "Invoice or migration changed")
    finally:
        client.close()


def run_stack(project, images, port, env, invoke, probe, *, verified_addresses=False, application_dns=False):
    """Run only against a fresh private project and isolated scheduler state."""
    path = project / "compose.yaml"
    require(not (verified_addresses and application_dns), "Select one discovery mode")
    first_wave = SERVICES[:2] + (("resolver",) if application_dns else ())
    roles = {name: name for name in (*first_wave, *SERVICES[2:])}
    discovery = project / "discovery"
    records = project / "records" if application_dns else discovery
    sources = {}
    if verified_addresses or application_dns:
        sources.update(dict.fromkeys(("web", "migrate", "api"), discovery))
    if application_dns:
        sources["resolver"] = records
    for directory in set(sources.values()):
        directory.mkdir()
        directory.chmod(0o755)

    def write(mode):
        services = {name: {"image": "example/" + name + "@" + images[role][1],
                           "pull_policy": "never"} for name, role in roles.items()}
        services["migrate"]["depends_on"] = {"db": {"condition": "service_healthy"}}
        services["api"]["depends_on"] = {"migrate": {"condition": "service_completed_successfully"}}
        services["web"]["ports"] = [f"127.0.0.1:{port}:8080"]
        for name, directory in sources.items():
            services[name]["volumes"] = [f"./{directory.name}:/source:ro"]
        with path.open(mode) as stream:
            json.dump(dict(services=services, networks={"default": {"internal": True}}), stream)

    def cli(*args):
        return json.loads(invoke(list(args), env))

    def status():
        return {row["name"]: row for row in cli("container", "ps", project)}

    def apply(operation, *, subset=False, replace=False):
        selected = first_wave if subset else tuple(roles)
        args = [operation, project, "--workers", "2"]
        for name in selected:
            if subset:
                args.extend(["--service", name])
            args.extend(["--layout", f"{name}={images[roles[name]][0]}"])
            if name == "migrate":
                args.extend(["--job", name])
            else:
                args.extend(["--health-port", f"{name}=8080"])
        if replace:
            args.extend(["--replace", "web"])
        plan = cli(*args)
        require(plan["executable"] and plan["operation"] == operation and not plan["blockers"]
                and set(plan["runtime_plans"]) == set(selected), "Unexpected stack selection")
        require(plan["runtime_slots"] == (2 if subset else 1), "Unexpected startup concurrency")
        for name, row in plan["runtime_plans"].items():
            mounts = row["isolation"]["host_mounts"]
            if name in sources:
                require(len(mounts) == 1 and mounts[0]["destination"] == "/source"
                        and mounts[0]["mode"] == "ro" and mounts[0]["source"]["relative"] == sources[name].name,
                        "Unexpected discovery mount")
            else:
                require(not mounts, "Unexpected host mount")
            expected = ([dict(host="127.0.0.1", host_port=port, guest_port=8080, protocol="tcp")]
                        if name == "web" else [])
            require(row["manifest_digest"] == images[roles[name]][1] and row["runtime"] == "apple"
                    and row["platform"] == "linux/arm64" and row["isolation"]["network"]["host_only"]
                    and row["isolation"]["ports"] == expected, "Unexpected service plan")
        if replace:
            require(plan["replacement"]["service"] == "web" and
                    plan["replacement"]["rollback"] == "recreate_from_retained_image",
                    "Unexpected rollback contract")
        result = cli(*args, "--approve", approval(plan))
        require(result["status"] == "ok", "Stack operation failed")
        return result

    def resolve(service):
        target = cli("container", "resolve", project, service)
        address = ipaddress.IPv4Address(target["address"])
        require(target["service"] == service and target["hostname"] == f'{service}.{target["network"]}.test'
                and re.fullmatch(r'nb-[0-9a-f]{32}', target["network"]) and address.is_private
                and str(address) == target["address"],
                "Unexpected discovery result")
        return target

    def publish(directory, target):
        # Publish one complete record, never a partially written address.
        file = directory / target["service"]
        temp = file.with_suffix(".tmp")
        with temp.open("x") as stream:
            stream.write(target["address"])
        temp.chmod(0o644)
        temp.replace(file)

    def discover(service, web):
        target = resolve(service)
        address = target["address"]
        if application_dns:
            resolver = resolve("resolver")
            require(target["network"] == resolver["network"] and address != resolver["address"],
                    "Unexpected DNS server attachment")
            if service == "db":
                publish(discovery, resolver)
            publish(records, target)
            command = ["--", "node", "-e", APPLICATION_DNS, service, target["hostname"],
                       address, resolver["address"]]
            expected = "application-dns-ok"
        elif verified_addresses:
            publish(records, target)
            command = ["--", "node", "-e", ADDRESS, service, address]
            expected = "address-ok"
        else:
            command = ["--", "node", "-e", DNS, address]
            expected = "dns-ok"
        execution = cli("container", "exec-plan", project, "web", *command)
        require(execution["instance_id"] == web["instance_id"], "Web guest changed")
        try:
            answer = invoke(["container", "exec", project, "web", "--approve", approval(execution),
                             *command], env)
        except Failure as error:
            mode = "address file" if verified_addresses else "DNS"
            raise Failure(f"Guest {mode} check for {service} failed") from error
        require(answer == expected, "Guest discovery differs from the verified attachment")

    def check_data(version):
        endpoint = cli("container", "endpoint", project, "web", "8080")
        require(endpoint == dict(service="web", host="127.0.0.1", port=port, guest_port=8080,
                                 protocol="tcp"), "Unexpected web endpoint")
        probe(port, version)

    def verify_guests():
        rows = status()
        require(set(rows) == set(roles), "Unexpected guest count")
        for name, row in rows.items():
            state = "stopped" if name == "migrate" else "healthy"
            require(row["state"] == state and row["manifest_digest"] == images[roles[name]][1],
                    "Unexpected guest state or manifest")
        return rows

    def teardown():
        # A failed command may still have switched the active guest. Use
        # only our private journal and the matching verified image for down.
        for record in (Path(env["NATIVEBUILD_HOME"]) / "services").glob("*.json"):
            saved = json.loads(record.read_text())
            if saved.get("replacement"):
                args = ["compose", "recover", project, "web"]
                recovery = cli(*args)
                require(recovery["service"] == "web" and recovery["executable"],
                        "Unverified replacement state")
                cli(*args, "--approve", approval(recovery))
                saved = json.loads(record.read_text())
            web = saved["services"].get("web")
            if web and web["manifest"] != images[roles["web"]][1]:
                roles["web"] = "web" if web["manifest"] == images["web"][1] else "edited"
                write("w")
        result = apply("down")
        require(not status(), "Service records remain after down")
        queue = cli("queue", "--json")
        require(not queue["requests"] and not queue.get("services"), "Scheduler claims remain")
        require(not pending_state(Path(env["NATIVEBUILD_HOME"])), "Uncleared stack records")
        return result

    write("x")
    try:
        initial = apply("up", subset=True)
        require(set(initial["created"]) == set(first_wave), "Unexpected independent starts")
        first = status()
        require(set(first) == set(first_wave) and all(s["state"] == "healthy" for s in first.values()),
                "Initial guests are not ready")
        discover("db", first["web"])
        full = apply("up")
        require(set(full["created"]) == {"migrate", "api"} and set(full["reused"]) == set(first),
                "Expected a migration and API startup")
        before = verify_guests()
        require(all(before[k] == first[k] for k in first), "Existing guest changed during expansion")
        if verified_addresses or application_dns:
            discover("api", before["web"])
        require("fixture ready" in invoke(["container", "logs", project, "web", "--tail", "20"], env),
                "Missing web readiness log")
        check_data(1)
        repeat = apply("up")
        require(not repeat["created"] and repeat["completed"] == ["migrate"]
                and verify_guests() == before, "Repeated startup recreated a guest or replayed a job")
        check_data(1)
        roles["web"] = "edited"
        write("w")
        require(apply("up", replace=True)["replaced"] == ["web"], "Unexpected replacement")
        after = verify_guests()
        require(after["web"]["instance_id"] != before["web"]["instance_id"]
                and all(after[k] == before[k] for k in before if k != "web"),
                "Replacement changed the wrong guests")
        check_data(2)
    finally:
        removed = teardown()
    require(set(removed["removed"]) == set(roles), "Incomplete teardown")
    require(not teardown()["removed"], "Repeated teardown removed more guests")


def pending_state(state):
    for path in (state / "services").glob("*.json"):
        record = json.loads(path.read_text())
        if any(record.get(key) for key in ("services", "jobs", "replacement")):
            return True
    return False


def check(home, *, verified_addresses=False, application_dns=False):
    require(not (verified_addresses and application_dns), "Select one discovery mode")
    state = home / "state"
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps({"scheduler": {
        "enabled": True, "strategy": "static", "max_heavy": 2, "queue": {"default_timeout_seconds": 30},
    }}))
    (home / "client").mkdir()
    project = home / "project"
    project.mkdir()
    env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"], DOCKER_CONFIG=str(home / "client"),
               NATIVEBUILD_HOME=str(state), TMPDIR=str(home))
    mode = "application" if application_dns else "addresses" if verified_addresses else "system"
    images, identity = stack_images.build(home, env, invoke, discovery=mode)
    require(len({digest for _, digest in images.values()}) == (6 if application_dns else 5),
            "Expected distinct role images")
    reviewed_apple_home(env["HOME"], identity)
    require(Path(shutil.which("container", path=env["PATH"])).resolve() == reviewed_program(identity),
            "Apple runtime changed after build")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    run_stack(project, images, port, env, invoke, invoice,
              verified_addresses=verified_addresses, application_dns=application_dns)
    with socket.socket() as sock:
        sock.settimeout(1)
        require(sock.connect_ex(("127.0.0.1", port)) != 0, "Web listener still active")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-apple-stack", action="store_true", required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verified-addresses", action="store_true",
                       help="Read verified addresses from a directory instead of testing guest DNS")
    modes.add_argument("--application-dns", action="store_true",
                       help="Add an unprivileged DNS guest for explicit Node application lookups on UDP 1053")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Apple Container requires macOS")
    home = Path(tempfile.mkdtemp(prefix="nb-stack-")).resolve()
    try:
        check(home, verified_addresses=args.verified_addresses, application_dns=args.application_dns)
    except Exception as error:
        # Preserve state on incomplete teardown. Never print raw runtime output.
        reason = str(error) if isinstance(error, Failure) else type(error).__name__
        print(f"FAIL {reason}", file=sys.stderr)
        return 1
    finally:
        try:
            keep = pending_state(home / "state")
        except (ValueError, OSError, AttributeError):
            keep = True
        if keep:
            print(f"Retained private recovery directory {home}", file=sys.stderr)
        else:
            shutil.rmtree(home)
    discovery = ("application DNS (system lookup untested)" if args.application_dns else
                 "verified addresses (guest DNS untested)" if args.verified_addresses else "guest system DNS")
    print(f"PASS two-worker startup, {discovery}, PostgreSQL migration, invoice checks, replacement and teardown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
