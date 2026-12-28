"""Time approved preflight sessions, inline preflight, direct Node and npm on offline quick apps."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
import time

import measure_preflight as preflight
from measure_preflight import quick_app, quick_tests, quick_types, require
if sys.platform == "darwin":
    from session_process import Session
else:
    Session = object


RUNNERS = (*preflight.THREE_WAY_RUNNERS, "session")
PAIRED = ("previous", "session")


class PreflightSession(Session):
    def __init__(self, binary, project, env):
        argv = [binary, "preflight-session", ".", "--workers", "4", "--idle-seconds", "300"]
        super().__init__(argv, project, env, interval=0.01, timeout=preflight.GATE_TIMEOUT)
        self.approvals = set()
        self.sources = set()
        self.seen = set()

    def request(self, phase, index):
        self.phase = phase
        self.last_id = len(self.seen) + 1
        self.source = None
        self.events = []
        self.started = time.monotonic()
        row = self._measure(data=b"inspect\n")
        stage = row.pop("reply")
        wall = row["wall_ms"]
        require(type(stage["queue_ms"]) is int and 0 <= stage["queue_ms"] <= wall, "Invalid admission clock")
        stage.update(wall_ms=wall, outside_queue_ms=wall)
        return dict(runner="session", phase=phase, round=index, gate_ms=wall, setup_ms=None,
                    with_setup_ms=wall, cached_references=True, stages=dict(workflow=stage), **row)

    def approve(self, review):
        require(isinstance(review, dict) and review.get("event") == "review"
                and review.get("task") == preflight.WORKFLOW_TASK and review.get("workers") == 4
                and review.get("preflight_session") is True and review.get("in_place") is True
                and review.get("session_reused") is (self.phase != "cold")
                and all(isinstance(review.get(k), str) and re.fullmatch("[0-9a-f]{64}", review[k])
                        for k in ("approval", "source_hash")), "Unexpected preflight session review")
        source, approval = review["source_hash"], review["approval"]
        require(approval not in self.approvals, "Repeated approval challenge")
        require((source in self.sources) is (self.phase == "warm"), "Unexpected session source hash")
        self.sources.add(source)
        self.approvals.add(approval)
        self.source = source
        reply = f"run {approval}\n".encode()
        require(self.process.stdin.write(reply) == len(reply), "Incomplete session approval")
        self.review_ms = (time.monotonic() - self.started) * 1000

    def _read(self, expected):
        chunk = os.read(self.process.stdout.fileno(), 65536)
        if not chunk:
            require(expected is None and not self.pending, "Incomplete session response")
            return False
        require(expected is not None, "Unexpected output between requests")
        *lines, self.pending = (self.pending + chunk).split(b"\n")
        require(len(self.pending) <= 1024 * 1024, "Oversized session response")
        if not lines:
            return None
        if self.source is None:
            require(len(lines) == 1 and not self.pending, "Unexpected output before approval")
            self.approve(json.loads(lines[0]))
            return None
        self.events.extend(lines)
        if len(self.events) < 2:
            return None
        require(len(self.events) == 2 and not self.pending, "Unexpected extra session event")
        return self.result()

    def result(self):
        end = quick_app.verify_event(b"\n".join(self.events), preflight.WORKFLOW_TASK, self.source, self.seen)
        details = end["details"]
        require(details.get("preflight_session") is True and "reused_from_run_id" not in details
                and details.get("session_reused") is (self.phase != "cold"), "Expected fresh preflight work")
        return dict(preflight.check_workflow(end, self.phase), review_ms=self.review_ms, preflight_session=True,
                    session_reused=details["session_reused"], reason=details["wait_reason"],
                    queue_ms=details["queue_ms"], queued_ms=details["queued_ms"])


def schedule(edits, runners=RUNNERS):
    yield "cold", 1, runners
    yield "warm", 1, runners[::-1]
    if runners == PAIRED:
        orders = (runners if i % 2 == 0 else runners[::-1] for i in range(edits))
    else:
        orders = preflight.schedule(edits, runners)
    for index, order in enumerate(orders, 1):
        yield "edited", index, order


def session_env(checkout, files):
    _, node, project, root = checkout
    env = quick_app.focused_env(node, root, "nativebuild", "session")
    quick_app.check_launchers(project, quick_app.fixture.TOOLS)
    quick_tests.generated_files(project, files)
    preflight.repository(project, env, False, files)
    state = Path(env["NATIVEBUILD_HOME"])
    state.mkdir(mode=0o700)
    (state / "config.json").write_text(json.dumps(dict(scheduler=preflight.POLICY)))
    return env, state


def trials(binary, source, npm, edits, idle, type_graph, previous=None):
    runners = PAIRED if previous is not None else RUNNERS
    with ExitStack() as stack:
        copies = {r: stack.enter_context(quick_app.checkout(previous if r == "previous" else binary, source))
                  for r in runners}
        files = preflight.type_graph_files() if type_graph else {}
        hosts, states = {}, {}
        for name in runners:
            if name in PAIRED:
                exe, _, project, _ = copies[name]
                env, states[name] = session_env(copies[name], files)
                hosts[name] = stack.enter_context(PreflightSession(exe, project, env))

        for phase, index, order in schedule(edits, runners):
            for runner in order:
                if runner in hosts:
                    project = copies[runner][2]
                    if phase == "edited":
                        quick_types.edit(project / quick_types.PROBE, f'"{index:03d}"')
                    row = hosts[runner].request(phase, index)
                    row["runner"] = runner
                    preflight.check_compilation(project, states[runner], files)
                    if type_graph:
                        row["type_graph_modules"] = len(files)
                else:
                    row = preflight.trial(runner, copies[runner], npm, phase, index, cached_references=True,
                                          inline=runner == "workflow", type_graph=type_graph)
                if runner in hosts or runner == "workflow":
                    stage = row["stages"]["workflow"]
                    require(stage["queued_ms"] == 0 and stage["reason"] is None
                            and stage.get("wait_ms", 0) == 0, "Preflight waited in the queue")
                yield row
            if previous is not None:
                require(hosts["session"].source == hosts["previous"].source, "Different reviewed sources")

        if idle:
            with ThreadPoolExecutor(max_workers=len(hosts)) as pool:
                windows = {name: pool.submit(host.idle, idle) for name, host in hosts.items()}
                for name, future in windows.items():
                    yield dict(runner=name, phase="idle", **future.result())
    for name, host in hosts.items():
        yield dict(runner=name, phase="exit", **host.teardown)


def report(rows, edits, stream, runners=RUNNERS):
    def triple(info, scale=1):
        if info["low"] is None:
            return "unavailable"
        return "/".join(f"{info[k] / scale:.1f}" for k in ("low", "median", "peak"))

    groups = {}
    clocks = {name: {} for name in runners}
    sessions = set(runners).intersection(PAIRED)
    for row in rows:
        phase, name = row["phase"], row["runner"]
        require(name in clocks, "Unexpected preflight runner")
        groups.setdefault((phase, name), []).append(row)
        if phase in ("idle", "exit"):
            require(name in sessions and len(groups[phase, name]) == 1, "Unexpected session lifetime row")
            continue
        key = phase, row["round"]
        require(key not in clocks[name] and row["gate_ms"] > 0, "Duplicate or invalid preflight")
        clocks[name][key] = row["gate_ms"]
    expected = {(phase, i) for phase, i, _ in schedule(edits, runners)}
    require(all(times.keys() == expected for times in clocks.values())
            and all(("exit", name) in groups for name in sessions)
            and len({("idle", name) in groups for name in sessions}) == 1,
            "Incomplete preflight series")

    print("Medians in ms. CPU and RSS show sampled low/median/peak.", file=stream)
    print("Phase   Runner      Checks    Outer  CPU %                RSS MiB               Missed", file=stream)
    for (phase, name), group in groups.items():
        usage = quick_app.usage([sample for row in group for sample in row["samples"]])
        checks = f"{median(r['gate_ms'] for r in group):.1f}" if "gate_ms" in group[0] else "n/a"
        wall = median(r["wall_ms"] for r in group)
        print(f"{phase:7} {name:10} {checks:>7} {wall:8.1f}  "
              f"{triple(usage['cpu_pct']):20} {triple(usage['rss_bytes'], 2**20):20} "
              f"{sum(r['missed_samples'] for r in group):6}", file=stream)
    for name in runners[:-1]:
        pairs = [(clocks["session"][k], t) for k, t in clocks[name].items() if k[0] == "edited"]
        deltas = [s - t for s, t in pairs]
        percentages = [100 * (s - t) / t for s, t in pairs]
        print(f"Session minus {name}, {sum(d < 0 for d in deltas)}/{edits} wins, paired medians "
              f"{median(deltas):+.1f} ms and {median(percentages):+.1f}%", file=stream)
    print("Active batch in ms includes cold startup, warm, edits and shutdown. Idle is separate.", file=stream)
    for name, times in clocks.items():
        shutdown = groups["exit", name][0]["wall_ms"] if name in sessions else 0
        print(f"{name:10} {sum(times.values()) + shutdown:.1f}", file=stream)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=preflight.ROOT / "target/release/nativebuild")
    parser.add_argument("--previous", type=Path, help="Compare two preflight-session binaries on separate copies")
    parser.add_argument("--edits", type=int, default=12)
    parser.add_argument("--idle", type=int, default=10, help="Idle sampling time in seconds after the edits")
    parser.add_argument("--type-graph", action="store_true", help="Add 273 TypeScript modules on each route")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("Use macOS for the quick app fixture")
    require(1 <= args.edits <= 100 and 0 <= args.idle < 120, "Use 1 to 100 edits and 0 to 119 idle seconds")
    binary = quick_app.executable(args.binary)
    previous = quick_app.executable(args.previous) if args.previous else None
    npm = quick_app.npm_cli() if previous is None else None
    with redirect_stdout(io.StringIO()):
        source = quick_app.fixture.prepare(offline=True)
    rows = []
    for row in trials(binary, source, npm, args.edits, args.idle, args.type_graph, previous):
        print(json.dumps(row), flush=True)
        rows.append(row)
    quick_app.fixture.validate(source)
    report(rows, args.edits, sys.stderr, PAIRED if previous is not None else RUNNERS)


if __name__ == "__main__":
    main()
