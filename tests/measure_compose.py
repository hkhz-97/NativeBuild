"""Time a read-only 100-service Compose preview on macOS, including sandbox launch."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from check_compose_offline import PRIVATE, command, isolated, snapshot
from measure_scheduler import distribution

if sys.platform == "darwin":
    from process_usage import measure, usage


ROUNDS = 30
INTERVAL = 0.005
SERVICES = 100


def fixture(project):
    project.mkdir()
    (project / ".env").write_text(f"API_KEY={PRIVATE}\n")
    lines = ["services:"]
    dependencies = {}
    for index in range(SERVICES):
        name = f"svc{index:03d}"
        lines.extend([f"  {name}:", "    image: example/web:1",
                      '    environment: {API_KEY: "${API_KEY}"}',
                      f'    ports: ["127.0.0.1:{18000 + index}:8080"]'])
        parent = f"svc{(index - 1) // 2:03d}" if index else None
        if parent:
            lines.append(f"    depends_on: [{parent}]")
        dependencies[name] = parent
    (project / "compose.yaml").write_text("\n".join(lines) + "\n")
    return dependencies


def verify(result, dependencies):
    if result["returncode"] or PRIVATE in result["stdout"] + result["stderr"]:
        raise RuntimeError("Failed or unredacted preview")
    plan = json.loads(result["stdout"])
    if (plan["version"] != 1 or plan["compatible"] is not True or plan["executable"] is not False
            or plan["blockers"] or set(plan["services"]) != set(dependencies)
            or len(plan["order"]) != SERVICES or set(plan["order"]) != set(dependencies)):
        raise RuntimeError("Unexpected compatibility result or service set")
    position = {name: index for index, name in enumerate(plan["order"])}
    for index, (name, parent) in enumerate(dependencies.items()):
        node = plan["services"][name]
        deps = node.get("depends_on", {})
        if set(deps) != ({parent} if parent else set()):
            raise RuntimeError("Unexpected dependency")
        if parent and (position[parent] >= position[name] or deps[parent]["condition"] != "service_started"):
            raise RuntimeError("Incorrect dependency order or condition")
        port, = node["ports"]
        if ((port["host_ip"], port["published"], port["target"], port["protocol"])
                != ("127.0.0.1", 18000 + index, 8080, "tcp")
                or node["environment"] != {"API_KEY": "environment"}):
            raise RuntimeError("Incorrect binding or environment source")
    return plan


def run(home):
    project = home / "project"
    dependencies = fixture(project)
    baseline = snapshot(home)
    argv, env = command(project), isolated(home)
    rows = []
    reference = None
    for _ in range(ROUNDS + 1):
        row = measure(argv, home, env, interval=INTERVAL, stdin=subprocess.DEVNULL, timeout=15)
        result = verify(row, dependencies)
        if snapshot(home) != baseline:
            raise RuntimeError("Preview changed the checkout or private state")
        if reference is None:
            reference = result
        else:
            if result != reference:
                raise RuntimeError("Preview changed between launches")
            rows.append(row)
    samples = [sample for row in rows for sample in row["samples"]]
    return dict(services=SERVICES, warmups=1, runs=ROUNDS, errors=0, sandboxed=True,
                interval_ms=INTERVAL * 1000, wall_ms=distribution([row["wall_ms"] for row in rows]),
                sample_count=len(samples), usage=usage(samples),
                missed_samples=sum(row["missed_samples"] for row in rows),
                unsampled_commands=sum(not row["samples"] for row in rows))


def main():
    if sys.platform != "darwin":
        raise SystemExit("Compose measurement requires macOS and sandbox-exec")
    with tempfile.TemporaryDirectory() as work:
        result = run(Path(work).resolve())
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
