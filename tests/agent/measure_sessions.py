"""Time reviewed sessions and watches against the direct CLI on public fixtures."""
import json
import os
from pathlib import Path
import random
import select
import shutil
import statistics
import subprocess
import tempfile
import time

from measure_mcp import Call, INTERVAL, report
from measure_scheduler import distribution
from process_usage import _ticks, _TICK_MS, _tree
from review_host import connected, data
import sessions

ROOT = Path(__file__).resolve().parents[2]
LIMIT_MS = 10
IDLE_SECONDS = 60


def compare(direct, via, **extra):
    """Pair each edit. Only time outside the CLI's own execution counts against the limit.

    Execution varies by more than the limit between equal runs, so wall time is reported, not judged.
    """
    deltas = distribution([b.wall - a.wall for a, b in zip(direct, via)])
    outside = [distribution([row.wall - row.execution for row in rows]) for rows in (direct, via)]
    added = distribution([(b.wall - b.execution) - (a.wall - a.execution) for a, b in zip(direct, via)])
    return dict(direct=report(direct), connected=report(via), paired_delta_ms=deltas,
                outside_execution_ms=dict(direct=outside[0], connected=outside[1]),
                paired_outside_delta_ms=added,
                passed=added["p95"] is not None and added["p95"] <= LIMIT_MS, **extra)


def mode(binary, prepared, options, edits):
    direct_rows, via_rows, order = [], [], []
    with sessions.pair(binary, prepared, options) as (direct, client, host, first, second):
        for number in range(edits):
            results = {}
            failed = 0
            for side in ("direct", "connected") if number % 2 == 0 else ("connected", "direct"):
                failed = sessions.edit(first if side == "direct" else second, number)
                if side == "direct":
                    with Call(direct.proc) as row:
                        results[side] = direct.request()
                    direct_rows.append(row)
                else:
                    with Call(client.proc) as row:
                        results[side] = sessions.request(client, host, second, options, str(number))
                    via_rows.append(row)
                row.execution = results[side]["execution"]
            sessions.agree(results["direct"], results["connected"], failed, options)
            order.append(results["connected"])
        helpers = sessions.descendants(client.proc.pid)
        start = time.monotonic_ns()
        direct.close()
        direct_stop = (time.monotonic_ns() - start) / 1e6
        start = time.monotonic_ns()
        data(client.call("request", handle=order[-1]["handle"], cancel=True))
        via_stop = (time.monotonic_ns() - start) / 1e6
        sessions.require(not sessions.alive(helpers), "A closed session left helpers")
    queue = [row["queue"] for row in order if row["queue"] is not None]
    return dict(mode=sessions.label(options), edits=edits,
                **compare(direct_rows, via_rows, first=compare(direct_rows[:1], via_rows[:1]),
                          later=compare(direct_rows[1:], via_rows[1:]),
                          queue_ms=distribution(queue) if len(queue) == edits else None,
                          teardown_ms=dict(direct=direct_stop, connected=via_stop)))


def control(binary, prepared, options, edits):
    """Compare two direct sessions. This shows the variation without MCP."""
    rows = ([], [])
    with tempfile.TemporaryDirectory() as work:
        root = Path(work).resolve()
        copies = [sessions.checkout(prepared, root, name) for name in ("direct", "connected")]
        opened = []
        try:
            for project, env in copies:
                opened.append(sessions.Direct(binary, project, env, options))
            for number in range(edits):
                results = [None, None]
                for side in ((0, 1) if number % 2 == 0 else (1, 0)):
                    failed = sessions.edit(copies[side][0], number)
                    with Call(opened[side].proc) as row:
                        results[side] = opened[side].request()
                    row.execution = results[side]["execution"]
                    rows[side].append(row)
                sessions.agree(*results, failed, options)
        finally:
            for direct in opened:
                direct.close()
    return dict(mode=sessions.label(options), edits=edits, **compare(*rows))


def watch_control(root, binary, edits):
    """Compare two direct watchers with the same seeded polling phase."""
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root))
    projects = [shutil.copytree(ROOT / "fixtures/sqlite-web", root / name) for name in ("direct", "connected")]
    source = (projects[0] / "app.js").read_text()
    rows, phase, opened = ([], []), random.Random(55), []
    try:
        for project in projects:
            opened.append(Watcher(binary, project, dict(env, NATIVEBUILD_HOME=str(root / (project.name + "-state")))))
        for watcher in opened:
            watcher.result()
        for number in range(edits):
            failing = number % 3 == 1
            text = source + f"// {number}\n" + ("function (" if failing else "")
            for side in ((0, 1) if number % 2 == 0 else (1, 0)):
                time.sleep(phase.uniform(.3, .6))
                with Call(opened[side].proc) as row:
                    (projects[side] / "app.js").write_text(text)
                    event = opened[side].result()
                sessions.require(event["status"] == ("failed" if failing else "passed"), "Watch results differ")
                row.execution = event["elapsed_ms"]
                rows[side].append(row)
    finally:
        for watcher in opened:
            watcher.close()
    return dict(edits=edits, **compare(*rows))


def idle(process, seconds):
    """Sample one idle tree. CPU is the share of one core over the whole period."""
    states = _tree(process.pid)
    start, before = _ticks(), Call.cpu(states)
    rss = []
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(.5)
        states = _tree(process.pid)
        rss.append(sum(s.rss for s in states.values() if not s.exit))
    return dict(seconds=seconds, cpu_pct=100 * (Call.cpu(states) - before) / (_ticks() - start),
                rss_mib=dict(low=min(rss) / 2**20, median=statistics.median(rss) / 2**20, peak=max(rss) / 2**20),
                processes=len(states))


def after_sessions(binary, prepared):
    """Leave only the MCP connection open after a warm session has closed."""
    options = dict(action="test")
    with sessions.pair(binary, prepared, options) as (direct, client, host, _, second):
        direct.close()
        job = sessions.request(client, host, second, options, "only")
        retained = sum(s.rss for s in _tree(client.proc.pid).values()) / 2**20
        data(client.call("request", handle=job["handle"], cancel=True))
        result = idle(client.proc, IDLE_SECONDS)
    # The server itself is the extra cost, so its whole tree counts.
    result.update(retained_session_rss_mib=retained,
                  passed=result["cpu_pct"] <= .5 and result["rss_mib"]["peak"] <= 32 and result["processes"] == 1)
    return result


class Watcher:
    def __init__(self, binary, project, env):
        plan = json.loads(subprocess.check_output([binary, "inspect", project], env=env))["tasks"]["check"]
        self.proc = subprocess.Popen([binary, "watch", project, "check", "--approve", plan["approval"]], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        self.pending = b""

    def result(self):
        while True:
            while b"\n" not in self.pending:
                sessions.require(select.select([self.proc.stdout], [], [], 30)[0], "Watch timed out")
                part = os.read(self.proc.stdout.fileno(), 65536)
                sessions.require(part, "Watch ended")
                self.pending += part
            line, self.pending = self.pending.split(b"\n", 1)
            event = json.loads(line)
            if event["status"] in ("passed", "failed"):
                return event

    def close(self):
        self.proc.terminate()
        self.proc.wait(timeout=20)
        self.proc.stdout.close()


def watch(root, binary, edits, idle_seconds=20):
    """Compare edit-to-result delay. Both sides poll, so their phase differs."""
    env = dict(PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", HOME=str(root))
    projects = [shutil.copytree(ROOT / "fixtures/sqlite-web", root / name) for name in ("direct", "connected")]
    states = [dict(env, NATIVEBUILD_HOME=str(root / (p.name + "-state"))) for p in projects]
    source = (projects[0] / "app.js").read_text()
    rows = ([], [])
    phase = random.Random(55)
    with connected(binary, [projects[1]], states[1], root) as (client, host):
        direct = Watcher(binary, projects[0], states[0])
        try:
            job = data(client.call("watch", project=str(projects[1]), task="check", request_key="watch"))
            host.decide(job)

            def update(generation):
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    reply = data(client.call("request", handle=job["handle"], wait_ms=1000))
                    row = reply.get("watch", [{}])[0]
                    if row.get("current") and row["generation"] > generation and row["status"] != "running":
                        return row
                raise ValueError("Missing watch result")

            direct.result()
            generation = update(0)["generation"]
            for number in range(edits):
                failing = number % 3 == 1
                text = source + f"// {number}\n" + ("function (" if failing else "")
                outcomes = []
                for side in ((0, 1) if number % 2 == 0 else (1, 0)):
                    # Alternation alone locks each side to one phase of the
                    # 150 ms source poll. Spread the edits over that interval.
                    time.sleep(phase.uniform(.3, .6))
                    with Call((direct if side == 0 else client).proc) as row:
                        (projects[side] / "app.js").write_text(text)
                        if side == 0:
                            event = direct.result()
                            row.execution = event["elapsed_ms"]
                        else:
                            event = update(generation)
                            generation = event["generation"]
                            row.execution = event["latest"]["execution_ms"]
                    rows[side].append(row)
                    outcomes.append(event["status"])
                sessions.require(outcomes == ["failed" if failing else "passed"] * 2, "Watch results differ")
            waiting = dict(direct=idle(direct.proc, idle_seconds), connected=idle(client.proc, idle_seconds))
            start = time.monotonic_ns()
            data(client.call("request", handle=job["handle"], cancel=True))
            while not data(client.call("request", handle=job["handle"], wait_ms=1000))["done"]:
                pass
            stop = (time.monotonic_ns() - start) / 1e6
        finally:
            direct.close()
    return dict(edits=edits, **compare(*rows, idle=waiting, teardown_ms=stop))


def session(root, binary, prepared, edits, selected=None, null=False):
    result = dict(probe="session", control=null, interval_ms=1000 * INTERVAL, tick_ms=_TICK_MS,
                  first_useful_output_ms=None, modes=[])
    for _, options in sessions.modes():
        if selected is None or sessions.label(options) in selected:
            result["modes"].append((control if null else mode)(binary, prepared, options, edits))
    if selected is None or "watch" in selected:
        result["watch"] = (watch_control if null else watch)(root, binary, edits)
    if not null and (selected is None or "idle" in selected):
        result["idle_connection"] = after_sessions(binary, prepared)
    parts = result["modes"] + [result[key] for key in ("watch", "idle_connection") if key in result]
    result["passed"] = all(part["passed"] for part in parts)
    return result
