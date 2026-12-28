"""Time a real stdio client and count its serialized prompt, tool and answer tokens."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from mcp_client import Client
from measure_scheduler import distribution
from process_usage import _sample, _ticks, _tree, usage

ROOT = Path(__file__).resolve().parents[2]
INTERVAL = 0.001


class Call:
    """Observe only the CLI or server tree. Rebase cumulative CPU on open connections."""
    def __init__(self, process=None):
        self.process = process
        self.stop = threading.Event()
        self.samples = []
        self.missed = 0

    @staticmethod
    def cpu(states):
        return sum(s.user + s.system + s.child_user + s.child_system for s in states.values())

    def observe(self):
        previous = start = self.started
        cpu = self.initial
        while not self.stop.wait(INTERVAL):
            if self.process is None:
                continue
            states = _tree(self.process.pid)
            now = _ticks()
            current = self.cpu(states)
            if not states or states[self.process.pid].exit or current < cpu:
                self.missed += 1
                continue
            self.samples.append(_sample(states, start, previous, now, current - cpu))
            previous, cpu = now, current

    def __enter__(self):
        states = _tree(self.process.pid) if self.process else {}
        if self.process and not states:
            raise ValueError("Missing server tree")
        self.initial = self.cpu(states)
        self.thread = threading.Thread(target=self.observe)
        self.started = _ticks()
        self.thread.start()
        self.wall = time.monotonic_ns()
        return self

    def __exit__(self, *_):
        self.wall = (time.monotonic_ns() - self.wall) / 1e6
        self.stop.set()
        self.thread.join()


def report(rows):
    samples = [sample for row in rows for sample in row.samples]
    return dict(wall_ms=distribution([row.wall for row in rows]), usage=usage(samples),
                sample_count=len(samples), missed_samples=sum(row.missed for row in rows),
                unsampled_commands=sum(not row.samples for row in rows))


def compare(direct, connected):
    deltas = distribution([b.wall - a.wall for a, b in zip(direct, connected)])
    return dict(direct=report(direct), connected=report(connected), paired_delta_ms=deltas,
                passed=deltas["p95"] <= 10)


def matched(client, binary, env, cases, pairs):
    """Alternate one CLI launch with one request on an open connection."""
    result = {}
    for name, tool, fields, cwd, argv, document, check in cases:
        direct, via = [], []
        source = None if document is None else json.dumps(document).encode()
        for pair in range(pairs):
            for via_server in ([False, True] if pair % 2 == 0 else [True, False]):
                if via_server:
                    with Call(client.proc) as row:
                        reply = client.call(tool, **fields)["result"]["structuredContent"]
                    via.append(row)
                else:
                    with Call() as row:
                        with subprocess.Popen([binary, *argv], cwd=cwd, env=env, stdout=subprocess.PIPE,
                                              stdin=subprocess.DEVNULL if source is None else subprocess.PIPE,
                                              stderr=subprocess.PIPE) as proc:
                            row.process = proc
                            out, err = proc.communicate(source, timeout=20)
                            if proc.returncode or err:
                                raise ValueError("CLI failed")
                            plan = json.loads(out)
                    direct.append(row)
            if not check(reply, plan):
                raise ValueError(f"{name}: different results")
        result[name] = dict(**compare(direct, via), response_bytes=len(json.dumps(reply, separators=(",", ":"))))
    return result


def same(*keys):
    return lambda reply, plan: all(reply[key] == plan[key] for key in keys)


def split(gain):
    """Two lanes. Moving one file helps only when the first lane is longer."""
    files = [["orders", 30], ["invoices", 30], ["returns", 30]] if gain else [["orders", 30]]
    lanes = [files, [["credits", 10 if gain else 30]]]
    return dict(version=1, plan=dict(scenario="scenario", serial=["cleanup"], together=[],
                                     lanes=[[name for name, _ in lane] for lane in lanes]),
                history=dict(success=True, scenario="scenario", scenario_ms=10, serial=["cleanup"],
                             lanes=[dict(overhead_ms=1, files=lane) for lane in lanes]))


def requests(root, binary, pairs, workspace, snapshot):
    from measure_compose import SERVICES, fixture

    project, env = workspace(root)
    app = shutil.copytree(ROOT / "fixtures/quick-app", root / "app",
                          ignore=shutil.ignore_patterns("node_modules", ".next", "dist", ".nativebuild"))
    stack = shutil.copytree(ROOT / "fixtures/compose", root / "stack")
    large = root / "large"
    fixture(large)
    initial = snapshot(root)
    cold, cleanup = [], []
    for _ in range(pairs):
        with Call() as row:
            client = Client(binary, env=env, cwd=root)
            row.process = client.proc
            try:
                client.initialize()
                listing = client.request("tools/list")["result"]
            except Exception:
                client.close()
                raise
        if len(listing["tools"]) != 22:
            raise ValueError("Missing tool")
        cold.append(row)
        start = time.monotonic_ns()
        client.close()
        cleanup.append((time.monotonic_ns() - start) / 1e6)
    result = dict(probe="request", cold=report(cold), pairs=pairs, interval_ms=1000 * INTERVAL,
                  queue_ms=None, execution_ms=None, cleanup_ms=distribution(cleanup))
    compose = same("order", "compatible", "executable", "blockers", "required_approvals")
    changed = dict(changed=["src/cart.mjs"])
    split_check = same("plan", "reason", "before_ms", "after_ms")
    cases = [
        ("inspect", "inspect", dict(project=str(project)), project, ["inspect", "."], None,
         lambda reply, plan: reply["source_hash"] == plan["source_hash"] and reply["tasks"] == sorted(plan["tasks"])),
        ("affected_tests", "affected_tests", dict(project=str(app), **changed), app,
         ["index", ".", "--changed", "src/cart.mjs"], None,
         lambda reply, plan: reply == {key: plan[key] for key in reply} and len(reply["tests"]) == 2),
        ("queue", "queue", {}, root, ["queue", "--json"], None, same("requests")),
        ("scheduler", "scheduler", dict(action="status", project=str(project)), project,
         ["scheduler", "status", ".", "--json"], None, same("slots", "queued")),
        ("rebalance_faster", "scheduler", dict(action="rebalance", document=split(True)), root,
         ["scheduler", "rebalance"], split(True),
         lambda reply, plan: split_check(reply, plan) and reply["reason"] == "faster"),
        ("rebalance_unchanged", "scheduler", dict(action="rebalance", document=split(False)), root,
         ["scheduler", "rebalance"], split(False),
         lambda reply, plan: split_check(reply, plan) and reply["reason"] == "no_gain"),
        ("compose", "compose", dict(action="plan", project=str(stack)), stack, ["compose", "plan", "."], None, compose),
        ("compose_large", "compose", dict(action="plan", project=str(large)), large, ["compose", "plan", "."], None,
         lambda reply, plan: compose(reply, plan) and len(reply["order"]) == SERVICES),
    ]
    with Client(binary, [project, app, stack, large], cwd=root, env=env) as client:
        client.initialize()
        client.request("tools/list")
        measured = matched(client, binary, env, cases, pairs)
    if initial != snapshot(root):
        raise ValueError("Discovery wrote to the workspace")
    result.update(measured)
    result["passed"] = (result["cold"]["wall_ms"]["p95"] <= 100
                        and all(row["passed"] for row in measured.values()))
    return result


def contention(root, binary, pairs):
    """Read one active and one waiting build. Other checkouts stay redacted."""
    from fair_queue import Queue

    queue = Queue(binary, root, "fair", 1, 60)
    try:
        queue.submit("A", queued=False)
        queue.submit("B")
        waiter = queue.ids["B"]
        rows = lambda report: [(row["request_id"], row["status"], row["reason"]) for row in report["requests"]]
        project = root / "A"
        cases = [
            ("queue", "queue", {}, root, ["queue", "--json"], None, lambda reply, plan: rows(reply) == rows(plan)),
            ("explain", "queue_control", dict(action="explain", request_id=waiter), root,
             ["queue", "explain", str(waiter), "--json"], None, same("reason", "blocking_request_ids")),
            ("scheduler", "scheduler", dict(action="status"), project, ["scheduler", "status", ".", "--json"], None,
             same("slots", "queued")),
        ]
        with Client(binary, [project], cwd=root, env=queue.env) as client:
            client.initialize()
            result = matched(client, binary, queue.env, cases, pairs)
        queue.finish("A")
        queue.finish("B")
    finally:
        for job in queue.jobs.values():
            if job.poll() is None:
                job.kill()
                job.wait()
    return dict(probe="contention", pairs=pairs, interval_ms=1000 * INTERVAL, active=1, waiting=1, **result,
                passed=all(row["passed"] for row in result.values()))


def images(root, binary, pairs):
    """Plan, build and verify the native example. Workers need a separate, authorized trial."""
    from review_host import connected, data, wait

    example = shutil.copytree(ROOT / "example", root / "example")
    linux = shutil.copytree(ROOT / "fixtures/sqlite-web", root / "linux",
                            ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    out = root / "out"
    out.mkdir()
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root),
               NATIVEBUILD_HOME=str(root / "state"))
    platform = "linux/arm64"
    direct, via, digests = [], [], set()
    with connected(binary, [example, linux, out], env, root) as (client, host):
        for pair in range(pairs):
            for via_server in ([False, True] if pair % 2 == 0 else [True, False]):
                target = out / f"{pair}-{int(via_server)}"
                if via_server:
                    with Call(client.proc) as row:
                        job = data(client.call("image", action="build", context=str(example), platform=platform,
                                               output=str(target), request_key=str(pair)))
                        host.decide(job)
                        job = wait(client, job)
                    if job["status"] != "passed":
                        raise ValueError("Connected image build failed")
                    digests.add(job["result"]["manifest_digest"])
                    via.append(row)
                else:
                    with Call() as row:
                        subprocess.check_output([binary, "explain", example, platform], env=env)
                        with subprocess.Popen([binary, "build", example, platform, target], env=env,
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                            row.process = proc
                            text, err = proc.communicate(timeout=20)
                            if proc.returncode or err:
                                raise ValueError("Direct image build failed")
                    digests.add(text.decode().strip())
                    direct.append(row)
        if len(digests) != 1:
            raise ValueError("Different images")
        layout = str(out / "0-0")
        cases = [
            ("inventory", "image", dict(action="inventory", project=str(linux)), linux,
             ["inspect", ".", "--containers"], None, same("plan_digest", "blockers", "docker_free")),
            ("explain", "image", dict(action="explain", context=str(linux), platform=platform), linux,
             ["explain", ".", platform], None,
             lambda reply, plan: reply["blocked"] == plan["blocked"]
             and reply["plan"]["context"]["digest"] == plan["context"]["digest"]),
            ("verify", "image", dict(action="verify", input=layout, platform=platform), root,
             ["verify-image", layout, platform], None, same("manifest_digest", "root_digest", "layer_count")),
        ]
        result = matched(client, binary, env, cases, pairs)
    result["build"] = compare(direct, via)
    return dict(probe="image", pairs=pairs, interval_ms=1000 * INTERVAL, worker="local", **result,
                passed=all(row["passed"] for row in result.values()))


def containers(binary, pairs):
    """Compare both interfaces on one simulated Apple CLI. No VM starts."""
    from check_stack_offline import StackChecks
    from review_host import connected, data, wait

    fixture = StackChecks()
    try:
        fixture.setUp()
        sim = fixture.sim
        project, layout = str(sim.project), str(fixture.layout)
        env = {**sim.env, "PATH": "/usr/bin:/bin", "NATIVEBUILD_MCP_POSTGRES_BIN": str(sim.home / "tools")}
        layouts = [f"db={layout}", f"web={layout}"]
        flags = [f"--layout={item}" for item in layouts]
        peer = fixture.network.plan("peer")
        sim.command(*peer.start)
        rows = {name: ([], []) for name in ("restart", "down", "up")}

        def cli(*args):
            with subprocess.Popen([binary, *args], cwd=project, env=sim.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) as proc:
                yield proc
                out, err = proc.communicate(timeout=60)
            if proc.returncode:
                raise ValueError("Direct container command failed")
            yield out

        def finish(command):
            next(command)
            return json.loads(next(command))

        def direct(action):
            with Call() as row:
                if action == "restart":
                    finish(cli("container", "ps", "."))
                    args = ["container", "restart", ".", "peer"]
                    approval = peer.approve[1]
                else:
                    args = [action, ".", *flags]
                    approval = finish(cli(*args))["approval"]
                command = cli(*args, "--approve", approval)
                row.process = next(command)
                next(command)
            return row

        def via(action, key):
            fields = dict(name="peer") if action == "restart" else dict(layouts=layouts)
            with Call(client.proc) as row:
                job = data(client.call("container" if action == "restart" else "stack", action=action,
                                       project=project, request_key=key, **fields))
                host.decide(job)
                job = wait(client, job)
            if job["status"] != "passed":
                raise ValueError("Connected container change failed")
            return row

        with connected(binary, [sim.project, fixture.layout], env, sim.home) as (client, host):
            direct("up")
            cases = [
                ("ps", "container", dict(action="ps", project=project), project, ["container", "ps", "."], None,
                 lambda reply, plan: reply["services"] == plan),
                ("resolve", "container", dict(action="resolve", project=project, name="web"), project,
                 ["container", "resolve", ".", "web"], None, lambda reply, plan: plan["address"] in json.dumps(reply)),
                ("plan", "container", dict(action="plan", image=sim.image, runtime="apple"), project,
                 ["container", "plan", sim.image, "--runtime=apple"], None,
                 lambda reply, plan: reply["plan"]["manifest_digest"] == plan["manifest_digest"]),
            ]
            result = matched(client, binary, env | {"PATH": sim.env["PATH"]}, cases, pairs)
            for pair in range(pairs):
                for via_server in ([False, True] if pair % 2 == 0 else [True, False]):
                    for action, sides in rows.items():
                        sides[via_server].append(via(action, f"{action}-{pair}") if via_server else direct(action))
            direct("down")
            fixture.network.remove(peer)
            if fixture.network.resources() != fixture.network.empty:
                raise ValueError("Resources remain")
        result.update({action: compare(*sides) for action, sides in rows.items()})
    finally:
        fixture.doCleanups()
    return dict(probe="container", pairs=pairs, interval_ms=1000 * INTERVAL, simulated=True, **result,
                passed=all(row["passed"] for row in result.values()))


def workflow_pair(pairs, client, connected, direct):
    """Alternate cached worker builds. Samples cover host clients, never the worker VM."""
    import os

    class Self:
        pid = os.getpid()

    sides = [], []
    for index in range(pairs):
        digests = set()
        for side in ([0, 1] if index % 2 == 0 else [1, 0]):
            # This process owns both the CLI and the server, so both trees match.
            with Call(Self) as row:
                digests.add((direct, connected)[side](index))
            sides[side].append(row)
        if len(digests) != 1:
            raise ValueError("Different images")
    a, b = map(report, sides)
    fraction = b["wall_ms"]["median"] / a["wall_ms"]["median"] - 1
    return dict(pairs=pairs, direct=a, connected=b, median_increase_pct=100 * fraction,
                paired_delta_ms=distribution([y.wall - x.wall for x, y in zip(*sides)]), passed=fraction <= .02)


def batches(root, binary, pairs, repetitions=5):
    """Compare whole approved batches, then rereads of a finished report."""
    from review_host import connected, data, wait

    project = shutil.copytree(ROOT / "fixtures/sqlite-web", root / "sqlite-web",
                              ignore=shutil.ignore_patterns("node_modules", ".nativebuild"))
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root),
               NATIVEBUILD_HOME=str(root / "state"))
    direct, via, inner = [], [], ([], [])
    with connected(binary, [project], env, root) as (client, host):
        for pair in range(pairs):
            for via_server in ([False, True] if pair % 2 == 0 else [True, False]):
                if via_server:
                    with Call(client.proc) as row:
                        job = data(client.call("bench", project=str(project), task="check", runs=repetitions,
                                               request_key=str(pair)))
                        host.decide(job)
                        job = wait(client, job)
                    report_, clock = job["result"], job["result"].get("timings")
                    if job["status"] != "passed" or report_["repetitions"] != repetitions:
                        raise ValueError("Connected batch failed")
                    via.append(row)
                else:
                    with Call() as row:
                        plan = json.loads(subprocess.check_output([binary, "inspect", project], env=env))
                        with subprocess.Popen([binary, "bench", project, "check", "--runs", str(repetitions),
                                               "--approve", plan["tasks"]["check"]["approval"]],
                                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                            row.process = proc
                            out, err = proc.communicate(timeout=60)
                            clock = json.loads(out)
                            if proc.returncode or err or clock["runs"] != repetitions:
                                raise ValueError("Direct batch failed")
                    direct.append(row)
                inner[via_server].append(clock["check"]["median_ms"])
        delivery = []
        for _ in range(pairs):
            with Call(client.proc) as row:
                data(client.call("request", handle=job["handle"]))
            delivery.append(row)
    fraction = report(via)["wall_ms"]["median"] / report(direct)["wall_ms"]["median"] - 1
    delivered = report(delivery)
    return dict(probe="bench", pairs=pairs, repetitions=repetitions, interval_ms=1000 * INTERVAL,
                batch=compare(direct, via), median_increase_pct=100 * fraction,
                check_median_ms=dict(direct=distribution(inner[0]), connected=distribution(inner[1])),
                delivery=delivered, passed=delivered["wall_ms"]["p95"] <= 10)


def context(root, binary, workspace):
    import tiktoken
    enc = tiktoken.get_encoding("o200k_base")
    project, env = workspace(root)
    prompt = json.loads(Path(__file__).with_name("prompts.json").read_text())["prepared"]
    skill = (ROOT / "skills/nativebuild/SKILL.md").read_text()
    # Clients list every installed skill. They load a focused skill only when they select it.
    focused = [dict(re.findall("^(name|description): (.+)$", path.read_text(), re.M))
               for path in sorted((ROOT / "skills").glob("nativebuild-*/SKILL.md"))]
    with Client(binary, [project], cwd=root, env=env) as client:
        client.initialize()
        tools = client.request("tools/list")["result"]["tools"]
        response = client.call("inspect")
    if len(response["result"]["structuredContent"]["tasks"]) != 7:
        raise ValueError("Unexpected result")

    def tokens(value):
        return len(enc.encode_ordinary(json.dumps(value, separators=(",", ":"), ensure_ascii=False)))

    baseline = tokens(dict(prompt=prompt))
    skill_only = tokens(dict(prompt=prompt, skill=skill))
    enabled = tokens(dict(prompt=prompt, skill=skill, skills=focused, tools=tools))
    answer = tokens(response)
    return dict(probe="context", tokenizer="tiktoken " + tiktoken.__version__, encoding=enc.name,
                disabled=baseline, skill=skill_only, focused_skills=len(focused),
                largest_skill=max(tokens(path.read_text()) for path in (ROOT / "skills").glob("nativebuild-*/SKILL.md")), enabled=enabled, added=enabled-baseline,
                result=answer, passed=enabled-baseline <= 2000 and answer <= 1000)


def direct_workflow(binary, project, env, repeat):
    argv = [binary, "verify", project, "--approve", "-"]
    if repeat > 1:
        argv.extend(["--repeat", str(repeat)])
    with Call() as row:
        with subprocess.Popen(argv, cwd=project, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            row.process = proc
            plan = json.loads(proc.stdout.readline())["tasks"]["verify"]
            digest = plan["approval"].encode()
            out, _ = proc.communicate(input=digest + b"\n", timeout=120)
            event = json.loads(out.splitlines()[-1])
            if proc.returncode or event["status"] != "passed":
                raise ValueError("Direct verification failed")
    row.execution = event["elapsed_ms"]
    row.queue = event["details"].get("queue_ms")
    row.approval = 0
    return row, event["run_id"], plan["source_hash"]


def connected_workflow(client, host, project, repeat, key):
    from review_host import data, wait

    with Call(client.proc) as row:
        params = dict(project=str(project), request_key=key)
        if repeat > 1:
            params["repeat"] = repeat
        job = data(client.call("verify", **params))
        host.decide(job)
        terminal = wait(client, job, 120)
        if terminal["status"] != "passed":
            raise ValueError("Connected verification failed")
        result = terminal["result"]
    row.execution = result["execution_ms"]
    row.queue = result["queue_ms"]
    row.approval = result["approval_ms"]
    return row, result["run_id"], job["review"]["source_hash"]


def evidence(state, record, repeat):
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(f"file:{state}/timeline.sqlite3?mode=ro", uri=True)) as db:
        raw = db.execute("SELECT details FROM runs WHERE run_id=?", (record,)).fetchone()
    details = json.loads(raw[0])
    result = details["workflow_result"]
    if (details.get("workflow_repetitions", 1) != repeat or len(result["tests"]) != 2 or
            result["skipped"] or result["pending"] or result["stages"][-1] != "cleanup"):
        raise ValueError("Incomplete verification evidence")
    return result


def workflow_summary(direct, connected):
    def one(rows):
        queue = [row.queue for row in rows if row.queue is not None]
        return dict(**report(rows), queue_ms=distribution(queue) if len(queue) == len(rows) else None,
                    execution_ms=distribution([row.execution for row in rows]),
                    host_decision_ms=distribution([row.approval for row in rows]))
    a, b = one(direct), one(connected)
    fraction = b["wall_ms"]["median"] / a["wall_ms"]["median"] - 1
    return dict(direct=a, connected=b, median_increase_pct=100*fraction,
                paired_delta_ms=distribution([y.wall-x.wall for x, y in zip(direct, connected)]),
                passed=b["wall_ms"]["median"] <= 1.02*a["wall_ms"]["median"])


def workflow(root, binary, pairs):
    """Run only the public seven-stage workflow, with automated test host decisions."""
    import os
    from review_host import connected
    project = shutil.copytree(ROOT / "fixtures/workflow", root / "workflow")
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root))
    result = dict(probe="workflow", pairs=pairs, interval_ms=1000*INTERVAL,
                  human_approval_ms=0, cleanup_ms=None)
    for name, repeat in [("single", 1), ("batch", 2)]:
        direct, via = [], []
        states = [root / (name + suffix) for suffix in ("-direct", "-connected")]
        environments = [dict(env, NATIVEBUILD_HOME=str(state)) for state in states]
        with connected(binary, [project], environments[1], root) as (client, host):
            for pair in range(pairs):
                compared = []
                for side in ([0, 1] if pair % 2 == 0 else [1, 0]):
                    if side:
                        row, record, source = connected_workflow(client, host, project, repeat, str(pair))
                        via.append(row)
                    else:
                        row, record, source = direct_workflow(binary, project, environments[0], repeat)
                        direct.append(row)
                    compared.append((source, evidence(states[side], record, repeat)))
                if compared[0] != compared[1]:
                    raise ValueError("Different workflow inputs or output")
        result[name] = workflow_summary(direct, via)
    result["passed"] = result["single"]["passed"] and result["batch"]["passed"]
    return result
