"""Verify one reviewed SQLite fixture in a disposable, pre-verified macOS bundle."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests"))

# Base SQLite workflow. Optional inputs below have their own pins.
FILES = {
    "notes.test.mjs": "968b6f0dff8e581f2afc221573a99bcb75d3d7491fed4dae5240ef005dd9dfce",
    "photos.test.mjs": "f226ac780fc33368992bd55bfbcfe4ea3294f1e5a38d851bb98acb98c0ceea08",
    "package.json": "7f11ddacea1f88b3a958ab324548fd4e2a19efa01c851f8784bee75d82d7c946",
    "worker.mjs": "689dc07448f043b4e1913fb8e98dbb231e22c88d0374ec4bb240c3959c752879",
    "workflow.mjs": "b9e93242aaabfa67d44d6d3940b3e46db0b065447deef59521a4f79801e7419a",
}
BUILD = {
    "fixtures/fleet/build.mjs": "07fdf5d5e39cee1b9243100508843c0e74d611955d2d2398c678c61599348189",
    "typescript/lib/typescript.js": "3ae902c92cc44dace175c0e69e13a4b0899f6983c6121d76b9ab8dd5795e7675",
    "typescript/lib/lib.es5.d.ts": "c430d44666289dae81f30fa7b2edebf186ecc91a2d4c71266ea6ae76388792e1",
    "typescript/lib/lib.decorators.d.ts": "8e7f8264d0fb4c5339605a15daadb037bf238c10b654bb3eee14208f860a32ea",
    "typescript/lib/lib.decorators.legacy.d.ts": "782dec38049b92d4e85c1585fbea5474a219c6984a35b004963b00beb1aab538",
    "typescript/LICENSE.txt": "a7d00bfd54525bc694b6e32f64c7ebcf5e6b7ae3657be5cc12767bce74654a47",
    "typescript/ThirdPartyNoticeText.txt": "1af3c68039c57e539422da82a4faada506ce6d0ea6f90e0b699d02dbcdb7a90c",
}
SUITE = {
    "fixtures/fleet/suite.mjs": "19132ea686632d2a24234916eb221efc6ec39771843567b9296f7341d4d859a6",
    "fixtures/quick-app/src/cart.mjs": "40c781aedd2004a9d0bbe463c6ccdeefa3dc65d03bf1a225d89b328c68626663",
}
MIXED_FILES = {**BUILD, **SUITE}
# Every prefix of 3, 6, 9 or 12 jobs has equal numbers of each kind.
KINDS = ("build", "suite", "sqlite", "suite", "sqlite", "build",
         "sqlite", "build", "suite", "build", "suite", "sqlite")
EVIDENCE = {
    "build": b"build 86 ccfca47c15c7e4782dec351a5b7e921bf0791e042c0904f51947e3c953f573e3\n",
    "suite": b"cart passed=64 sha256=de61934aa8cda985c34748c64c0cedf45d08aa3c0e8d79333c6c013ccf065fec\n",
    "sqlite": b"",
}
CPU = b"""
import { gzipSync, gunzipSync } from 'node:zlib';
const page = Buffer.alloc(1024 * 1024, '<article><h2>Sample</h2><p>Workflow item</p></article>');
for (let part = 0; part < 96; part++) {
  page.writeUInt32LE(part);
  const compressed = gzipSync(page, { level: 6 });
  if (!gunzipSync(compressed).equals(page)) throw new Error('Asset round trip failed');
}
"""


def require(ok):
    if not ok:
        raise ValueError("Invalid fleet job or evidence")


def check_record(actual, expected):
    # Distinguish JSON numbers and booleans even though Python compares 0 and False equally.
    require(json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True))


def kind(index):
    require(type(index) is int and 0 <= index < len(KINDS))
    return KINDS[index]


def output_digest(kind):
    return hashlib.sha256(EVIDENCE[kind] + b"notes:paper\nphotos:cloud\n").hexdigest()


def read_mixed(root, name, *, prepared=False):
    """Only use reviewed bytes from the local quick-app cache or the worker bundle."""
    digest = MIXED_FILES[name]
    if prepared and name.startswith("typescript/"):
        paths = sorted((root / "target/quick-app").glob("*/app/node_modules/" + name))
    else:
        paths = [root / name]
    for path in paths:
        if path.resolve() == path and path.is_file() and path.stat().st_size <= 10 * 1024**2:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() == digest:
                return data
    raise ValueError("Missing or changed mixed fixture input")


def inputs(root, workload, index=0, *, prepared=False):
    fixture = root / "fixtures" / "workflow"
    files = {}
    for name, digest in FILES.items():
        path = fixture / name
        require(path.is_file() and path.resolve() == path)
        files[name] = path.read_bytes()
        require(hashlib.sha256(files[name]).hexdigest() == digest)
    if workload == "cpu":
        files["worker.mjs"] = CPU + files["worker.mjs"]
    package = json.loads(files["package.json"])
    spec = package["nativebuild"]["workflow"]
    if workload == "mixed":
        case = kind(index)
        if case != "sqlite":
            for name in BUILD if case == "build" else SUITE:
                dest = "typescript.cjs" if name.endswith("/typescript.js") else Path(name).name
                files[dest] = read_mixed(root, name, prepared=prepared)
            entry = f'import {{ evidence }} from "./{case}.mjs";\n'.encode()
            files["workflow.mjs"] = entry + files["workflow.mjs"].replace(
                b'let output = "";', b"let output = evidence;")
            spec["output_sha256"] = output_digest(case)
            files["package.json"] = json.dumps(package).encode()
        require(spec["output_sha256"] == output_digest(case))
    proof = dict(version=1, skipped=0, pending=0, output_sha256=spec["output_sha256"],
                 stages="migrate ready restart test worker output cleanup".split(),
                 tests=[dict(test, status="passed") for test in spec["tests"]])
    return files, proof


def node_identity(node):
    # Match the CLI's tool identity after the controller verifies the bundle bytes.
    m = node.stat()
    h = hashlib.sha256(hashlib.sha256(os.fsencode(node)).digest())
    h.update(struct.pack("<QQQqqqq", m.st_dev, m.st_ino, m.st_size,
                         *divmod(m.st_mtime_ns, 10**9), *divmod(m.st_ctime_ns, 10**9)))
    return h.hexdigest()


def check_services(stderr):
    lines = stderr.splitlines()
    require(lines.count("workflow prepared 2 workers") == lines.count("workflow ready") == 1)
    ports = [int(p) for p in re.findall(r"^workflow port (\d+)$", stderr, re.M)]
    require(len(ports) == 4 and ports[0] != ports[1] and ports[2] != ports[3])
    for port in ports:
        with socket.socket() as probe:
            probe.settimeout(1)
            require(probe.connect_ex(("127.0.0.1", port)) != 0)


def run_job(root: Path, job: int, workload: str, *, local_tools=None, monitor=None) -> dict:
    require(type(job) is int and 0 <= job <= 9999 and workload in ("tiny", "cpu", "mixed"))
    root = root.resolve(strict=True)
    if local_tools is None:
        node, binary = root / "node", root / "nativebuild"
    else:
        node, binary = local_tools["node"], local_tools["nativebuild"]
    for tool in (node, binary):
        require(tool.is_file() and not tool.is_symlink() and os.access(tool, os.X_OK))
    files, proof = inputs(root if local_tools is None else ROOT, workload, job,
                          prepared=local_tools is not None)
    from process_usage import measure, usage

    with tempfile.TemporaryDirectory(dir=root, prefix=f"job-{job}-") as directory:
        home = Path(directory)
        project, tmp, state = home / "project", home / "tmp", home / "state"
        for path in (project, tmp, state):
            path.mkdir(mode=0o700)
        for name, data in files.items():
            (project / name).write_bytes(data)
        config = dict(scheduler=dict(enabled=True, strategy="static", max_concurrent=1,
                                     max_heavy=1, max_full_checks=1, max_per_project=1))
        (state / "config.json").write_text(json.dumps(config))
        env = dict(PATH=f"{node.parent}:/usr/bin:/bin", HOME=directory, TMPDIR=str(tmp),
                   NATIVEBUILD_HOME=str(state), CI="1", npm_config_offline="true")

        def invoke(command, *args):
            row = measure([binary, command, project, "--workers", "2", *args], project, env,
                          interval=0.005, timeout=30, stdin=subprocess.DEVNULL,
                          include_ticks=monitor is not None)
            require(row["returncode"] == 0)
            if monitor is not None:
                from mach_clock import milliseconds_per_tick
                monitor.account(row["samples"], milliseconds_per_tick())
            return row

        inspect = invoke("inspect")
        report = json.loads(inspect["stdout"])
        task = report["tasks"]["verify"]
        require(task["install"] is False and not task.get("in_place") and task["database"] is True)
        require(re.fullmatch("[0-9a-f]{64}", task["approval"]))
        require(re.fullmatch("[0-9a-f]{64}", task["source_hash"]))
        require(task["source_hash"] == report["source_hash"])
        check_record(task["workflow"], dict(entry="workflow.mjs", workers=2, expected_result=proof,
                                            node_identity=node_identity(node)))
        run = invoke("verify", "--approve", task["approval"])
        start, end = map(json.loads, run["stdout"].splitlines())
        require(start["status"] == "running" and end["status"] == "passed" and end["task"] == "verify")
        require(start["run_id"] == end["run_id"] and end["source_hash"] == task["source_hash"])
        require(end["checks"]["full"] == end["checks"]["database"] == "passed")
        details = end["details"]
        require(start["details"]["request_id"] == details["request_id"])
        require(details["workflow_id"] == end["run_id"] and details["workflow_stages"] == proof["stages"])
        require(details["requested_workers"] == details["effective_workers"] == 2)
        check_record(details["workflow_result"], proof)
        require(type(details["queue_ms"]) is int and details["queue_ms"] >= 0)
        check_services(run["stderr"])
        require(not any(tmp.iterdir()) and {p.name: p.read_bytes() for p in project.iterdir()} == files)
        queue = subprocess.check_output([binary, "queue", "--json"], cwd=project, env=env,
                                        stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
        require(json.loads(queue)["requests"] == [])

    samples = inspect["samples"] + run["samples"]
    evidence = {"output_sha256": details["workflow_result"]["output_sha256"]} if workload == "mixed" else {}
    return dict(job=job, wall_ms=inspect["wall_ms"] + run["wall_ms"], inspect_ms=inspect["wall_ms"],
                run_ms=run["wall_ms"], queue_ms=details["queue_ms"], sample_count=len(samples),
                missed_samples=inspect["missed_samples"] + run["missed_samples"],
                unsampled_commands=sum(not row["samples"] for row in (inspect, run)), **usage(samples), **evidence)
