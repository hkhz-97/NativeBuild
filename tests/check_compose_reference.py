#!/usr/bin/env python3
"""Compare `compose plan` with the settings Docker Compose resolves from the same synthetic files.

Opt-in. It runs only `docker-compose config`, which needs no engine. Every value is synthetic.
A case may be blocked by NativeBuild on purpose. It must never be accepted with other settings.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/release/nativebuild"
PLUGIN = Path("/Applications/Docker.app/Contents/Resources/cli-plugins/docker-compose")
IMAGE = "    image: example/app:1\n"

# name: (files, extra arguments, environment, services, should NativeBuild accept it)
CASES = {
    "ports in short syntax": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:8080:80", "127.0.0.1:5353:53/udp"]\n'}, [], {}, [], None),
    "ports in long syntax": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports:\n      - target: 80\n        published: 8080\n        host_ip: 127.0.0.1\n'}, [], {}, [], True),
    "port on every address": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["8080:80"]\n'}, [], {}, [], None),
    "port range": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:8080-8081:80-81"]\n'}, [], {}, [], None),
    "ports merge": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:8080:80"]\n',
                     "compose.override.yaml": 'services:\n  a:\n    ports: ["127.0.0.1:8081:81", "127.0.0.1:8080:80"]\n'}, [], {}, [], True),
    "volumes merge by target": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    volumes: ["one:/data", "two:/more"]\nvolumes:\n  one: {{}}\n  two: {{}}\n',
                                 "compose.override.yaml": 'services:\n  a:\n    volumes: ["two:/data:ro"]\n'}, [], {}, [], True),
    "environment list over map": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    environment:\n      A: "1"\n      B: "2"\n',
                                   "compose.override.yaml": 'services:\n  a:\n    environment: ["B=3", "C=4"]\n'}, [], {}, [], True),
    "dependencies merge": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    depends_on: [b]\n  b:\n{IMAGE}  c:\n{IMAGE}',
                            "compose.override.yaml": 'services:\n  a:\n    depends_on:\n      c:\n        condition: service_completed_successfully\n'}, [], {}, [], True),
    "profile disabled": ({"compose.yaml": f'services:\n  a:\n{IMAGE}  b:\n{IMAGE}    profiles: [tools]\n'}, [], {}, [], True),
    "profile enabled": ({"compose.yaml": f'services:\n  a:\n{IMAGE}  b:\n{IMAGE}    profiles: [tools]\n'}, ["--profile", "tools"], {}, [], True),
    "service target": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    depends_on: [b]\n  b:\n{IMAGE}  c:\n{IMAGE}'}, [], {}, ["a"], True),
    "target enables its profile": ({"compose.yaml": f'services:\n  a:\n{IMAGE}  b:\n{IMAGE}    profiles: [tools]\n'}, [], {}, ["b"], True),
    "default with colon": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    user: "${{WHO:-1000:1000}}"\n'}, [], {"WHO": ""}, [], True),
    "default without colon": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    user: "1000${{WHO-:2000}}"\n'}, [], {"WHO": ""}, [], True),
    "alternative value": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:${{P:+9090}}:80"]\n'}, [], {"P": "yes"}, [], True),
    "nested default": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:${{P:-${{Q:-7070}}}}:80"]\n'}, [], {}, [], True),
    "dotenv file": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:${{P}}:80"]\n', ".env": 'P="6060" # note\n'}, [], {}, [], True),
    "environment over dotenv": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:${{P}}:80"]\n', ".env": "P=6060\n"}, [], {"P": "6161"}, [], True),
    "dotenv refers to itself": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:${{Q}}:80"]\n', ".env": "P=6060\nQ=${P}\n"}, [], {}, [], None),
    "explicit files skip the override": ({"compose.yaml": f'services:\n  a:\n{IMAGE}', "compose.override.yaml": 'services:\n  a:\n    restart: "no"\n',
                                          "b.yaml": 'services:\n  a:\n    restart: "on-failure:2"\n'}, ["-f", "compose.yaml", "-f", "b.yaml"], {}, [], True),
    "yml discovery": ({"docker-compose.yml": f'services:\n  a:\n{IMAGE}', "docker-compose.override.yml": 'services:\n  a:\n    restart: "on-failure:3"\n'}, [], {}, [], True),
    "aliases on two networks": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    networks:\n      x:\n        aliases: [one]\n      y:\nnetworks:\n  x:\n    internal: true\n  y: {{}}\n'}, [], {}, [], None),
    "health check as a string": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    healthcheck:\n      test: ready --now\n      interval: 1m30s\n      retries: 2\n'}, [], {}, [], None),
    "health check disabled": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    healthcheck:\n      test: ["CMD", "x"]\n',
                               "compose.override.yaml": 'services:\n  a:\n    healthcheck:\n      disable: true\n'}, [], {}, [], None),
    "reset tag": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:8080:80"]\n',
                   "compose.override.yaml": 'services:\n  a:\n    ports: !reset []\n'}, [], {}, [], None),
    "override tag": ({"compose.yaml": f'services:\n  a:\n{IMAGE}    ports: ["127.0.0.1:8080:80"]\n',
                      "compose.override.yaml": 'services:\n  a:\n    ports: !override ["127.0.0.1:9090:80"]\n'}, [], {}, [], None),
    "yaml anchors": ({"compose.yaml": f'x-base: &base\n  image: example/app:1\n  user: "1000:1000"\nservices:\n  a:\n    <<: *base\n    working_dir: /w\n'}, [], {}, [], None),
    "extends": ({"compose.yaml": f'services:\n  a:\n    extends:\n      service: b\n  b:\n{IMAGE}    user: "1000:1000"\n'}, [], {}, [], None),
}


def docker(plugin, root, args, env, services):
    argv = [str(plugin), *args, "config", "--format", "json", *services]
    done = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True)
    if done.returncode:
        return None, done.stderr.strip()
    return json.loads(done.stdout), None


def seconds(value):
    total, digits = 0, ""
    units = dict(h=3600, m=60, s=1)
    for char in str(value):
        if char.isdigit():
            digits += char
        else:
            total, digits = total + int(digits) * units[char], ""
    return total


def reference(config, root):
    """Reduce Docker's settings to the fields a plan prints. Plans hide commands and values."""
    result = {}
    networks = config.get("networks", {})
    for name, raw in config["services"].items():
        mounts = [dict(type=v["type"], target=v["target"], read_only=v.get("read_only", False),
                       source=v.get("source") if v["type"] == "volume" else
                       "checkout_directory" if v["type"] == "bind" else None) for v in raw.get("volumes", [])]
        tmpfs = raw.get("tmpfs", [])
        mounts += [dict(type="tmpfs", target=t, read_only=False, source=None)
                   for t in ([tmpfs] if isinstance(tmpfs, str) else tmpfs)]
        health = raw.get("healthcheck")
        result[name] = dict(
            depends_on={k: v["condition"] for k, v in raw.get("depends_on", {}).items()},
            environment=sorted(raw.get("environment", {})),
            networks={k: (sorted((v or {}).get("aliases", [])), networks[k].get("internal", False))
                      for k, v in raw.get("networks", {}).items()},
            ports=sorted((p.get("host_ip"), int(p["published"]), p["target"], p["protocol"]) for p in raw.get("ports", [])),
            profiles=sorted(raw.get("profiles", [])), mounts=sorted(mounts, key=lambda m: m["target"]),
            user=raw.get("user"), restart=raw.get("restart"), platform=raw.get("platform"), pull_policy=raw.get("pull_policy"),
            command=bool(raw.get("command")), entrypoint=bool(raw.get("entrypoint")), working_dir=bool(raw.get("working_dir")),
            build="build" in raw, image="image" in raw,
            health=None if not health else (health.get("disable", False), (health.get("test") or [None])[0],
                                            *(seconds(health.get(k, "0s")) for k in ("interval", "timeout")), health.get("retries")))
    return result


def planned(report):
    result = {}
    for name, raw in report["services"].items():
        health = raw.get("healthcheck")
        result[name] = dict(
            depends_on={k: v["condition"] for k, v in raw["depends_on"].items()}, environment=sorted(raw["environment"]),
            networks={k: (sorted(v["aliases"]), v["internal"]) for k, v in raw["networks"].items()},
            ports=sorted((p["host_ip"], p["published"], p["target"], p["protocol"]) for p in raw["ports"]),
            profiles=sorted(raw["profiles"]),
            mounts=sorted((dict(type=m["type"], target=m["target"], read_only=m["read_only"], source=m["source"])
                           for m in raw["volumes"]), key=lambda m: m["target"]),
            user=raw.get("user"), restart=raw.get("restart"), platform=raw.get("platform"), pull_policy=raw.get("pull_policy"),
            command="command" in raw, entrypoint="entrypoint" in raw, working_dir="working_dir" in raw,
            build="build" in raw, image="image" in raw,
            health=None if not health else (health.get("disable", False), health.get("test"),
                                            *(seconds(health.get(k, "0s")) for k in ("interval", "timeout")), health.get("retries")))
    return result


def check(plugin, name, root, args, extra, services, accept):
    env = dict(PATH="/usr/bin:/bin", HOME=str(root.parent), NATIVEBUILD_HOME=str(root.parent / "state"), **extra)
    config, refused = docker(plugin, root, args, env, services)
    ours = [str(CLI), "compose", "plan", str(root), *["--file" if a == "-f" else a for a in args]]
    for service in services:
        ours += ["--service", service]
    done = subprocess.run(ours, env=env, capture_output=True, text=True)
    report = json.loads(done.stdout) if done.stdout else dict(compatible=False, blockers=[dict(code=done.stderr.strip())])
    if not report["compatible"]:
        codes = sorted({row["code"] for row in report["blockers"]})
        return ("FAIL" if accept else "blocked"), ", ".join(codes)
    if refused:
        return "FAIL", "Docker Compose refused it: " + refused
    want, got = reference(config, root), planned(report)
    rows = [f"services {sorted(want)} != {sorted(got)}"] if set(want) != set(got) else []
    rows += [f"{service}.{field}: Docker {want[service][field]!r}, NativeBuild {got[service][field]!r}"
             for service in set(want) & set(got) for field in want[service] if want[service][field] != got[service][field]]
    return ("FAIL" if rows else "same"), "; ".join(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plugin", type=Path, default=PLUGIN)
    args = parser.parse_args()
    version = subprocess.run([args.plugin, "version", "--short"], capture_output=True, text=True, check=True).stdout.strip()
    print("Docker Compose", version)
    failed = 0
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp).resolve()
        example = work / "example"
        shutil.copytree(ROOT / "fixtures/compose", example)
        rows = [("bundled example", example, ["--env-file", "preview.env", "--profile", "*"], {}, [], True)]
        for number, (name, (files, extra, env, services, accept)) in enumerate(CASES.items()):
            root = work / f"case-{number}"
            root.mkdir()
            for path, text in files.items():
                (root / path).write_text(text)
            rows.append((name, root, extra, env, services, accept))
        for row in rows:
            status, detail = check(args.plugin, *row)
            failed += status == "FAIL"
            print(f"{status:8}{row[0]}" + (f": {detail}" if detail else ""))
    raise SystemExit(bool(failed))


if __name__ == "__main__":
    main()
