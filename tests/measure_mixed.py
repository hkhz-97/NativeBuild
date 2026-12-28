#!/usr/bin/env python3
"""Compare two concurrent builds and a SQLite verification on macOS.

The main clock covers the first CLI launch through the last CLI exit. The
external sampler includes the same isolated Python launcher in both arms,
including its interpreter startup and shutdown. Inspection, output validation
and removal of the two published artifacts happen outside both clocks.
"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from measure_scheduler import check_build, distribution, fixture

if sys.platform == "darwin":
    from process_usage import measure, usage


INTERVAL = 0.01
# Each child owns its own stdout and stderr. Launch all three before waiting.
LAUNCH = """
import json, subprocess, sys, time
args = json.loads(sys.argv[1])
jobs = []
started = time.monotonic_ns()
try:
    for i, command in enumerate(args):
        with open(str(i)+'.out','wb') as out, open(str(i)+'.err','wb') as err:
            jobs.append(subprocess.Popen(command, stdout=out, stderr=err))
    codes = [job.wait() for job in jobs]
    finished = time.monotonic_ns()
    print(json.dumps([(finished-started)/1e6, codes]))
finally:
    for job in jobs:
        if job.poll() is None:
            job.terminate()
            job.wait()
"""

# All workers use the same monotonic clock. The interval ends on Node exit,
# after the task has written its output or finished HTTP and SQLite teardown.
MARKERS = """
const stamp = phase => console.error('mixed.' + phase, process.pid, String(process.hrtime.bigint()));
stamp('start');
process.on('exit', () => stamp('end'));
"""
WEB = """
export function createApp(db) {
  return (req, res) => {
    if (req.method === 'POST' && req.url === '/save' && req.headers['x-role'] === 'writer') {
      db.exec('INSERT INTO visits VALUES (1)');
      return res.end('saved');
    }
    if (req.method === 'GET' && req.url === '/page' && req.headers['x-role'] === 'reader') {
      const row = db.prepare('SELECT id FROM visits').get();
      return res.end('visible ' + row.id);
    }
    res.writeHead(403).end();
  };
}
export async function journey({request, db}) {
  db.exec('CREATE TABLE visits (id INTEGER PRIMARY KEY)');
  const reply = await request('/save', {method:'POST', role:'writer', body:{id:1}});
  if (reply.status !== 200 || reply.text !== 'saved') throw new Error('Journey failed');
  return {visits:db.prepare('SELECT COUNT(*) AS n FROM visits').get().n};
}
export function routes() {
  return [{path:'/page', role:'reader', status:200, contains:'visible 1'}];
}
"""


class InvalidTrial(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise InvalidTrial(reason)


def projects(work, node):
    inputs = []
    for name in ("left", "right"):
        project = work / name
        expected = fixture(project, True)
        script = project / "build.mjs"
        script.write_text(MARKERS + script.read_text())
        inputs.append((project, "build", expected))
    app = work / "web"
    app.mkdir()
    (app / "package.json").write_text('{"nativebuild":{"sqlite":"web.mjs"}}')
    (app / ".node-version").write_text(node + "\n")
    (app / "web.mjs").write_text(MARKERS + WEB)
    inputs.append((app, "verify", None))
    return inputs


def worker(lines):
    marks = [line.split() for line in lines if line.startswith("mixed.")]
    require(len(marks) == 2 and [m[0] for m in marks] == ["mixed.start", "mixed.end"],
            "Missing or duplicate Node worker markers")
    (_, pid, begin), (_, end_pid, end) = marks
    require(pid == end_pid and int(pid) > 0 and int(begin) < int(end), "Invalid worker lifetime")
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return int(begin), int(end)
    raise InvalidTrial("Node worker remained after process exit")


def check_verify(end, lines):
    require(end["checks"]["full"] == end["checks"]["database"] == "passed",
            "SQLite verification missing full or database completion")
    responses = [re.sub(r" \([0-9.]+ ms\)$", "", line) for line in lines if " → " in line]
    require(responses == ["writer POST /save → 200", "reader GET /page → 200"],
            "Wrong journey or route responses")
    results = [json.loads(line) for line in lines if line.startswith("{")]
    require(results == [{"result": {"visits": 1}, "routes": 1, "posts": 1}],
            "Unexpected SQLite journey, visits or route count")


def prepare(binary, home, slots, inputs):
    home.mkdir(mode=0o700)
    tmp = home / "tmp"
    tmp.mkdir()
    if slots:
        policy = {"scheduler": {"enabled": True, "max_concurrent": 4,
                                "max_heavy": slots, "max_full_checks": 1}}
        (home / "config.json").write_text(json.dumps(policy))
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(tmp), NATIVEBUILD_HOME=str(home))
    commands, identities = [], []
    for project, task, _ in inputs:
        plan = json.loads(subprocess.check_output([binary, "inspect", project], env=env,
                                                 stderr=subprocess.PIPE, timeout=30))
        approval = plan["tasks"][task]["approval"]
        commands.append([str(binary), "run", str(project), task, "--approve", approval])
        identities.append((plan["project"], plan["tasks"][task]["source_hash"]))
    return commands, identities, env


def run(binary, home, slots, inputs, plan):
    commands, identities, env = plan
    capture = home / "capture"
    capture.mkdir()
    result = measure([sys.executable, "-I", "-S", "-c", LAUNCH, json.dumps(commands)],
                     capture, env, timeout=90, interval=INTERVAL)
    require(result["returncode"] == 0 and result["samples"], "Launcher failed or missing samples")
    wall_ms, codes = json.loads(result["stdout"])
    if any(codes):
        errors = [(capture / f"{i}.err").read_text().strip().splitlines()[-1:] for i in range(3)]
        raise InvalidTrial(f"CLI exit codes {codes}: {errors}")
    require(0 < wall_ms <= result["wall_ms"], "Invalid CLI wall clock")

    windows, runs = [], set()
    for i, (_, task, expected) in enumerate(inputs):
        output = capture / f"{i}.out"
        errors = capture / f"{i}.err"
        stdout = output.read_text()
        lines = errors.read_text().splitlines()
        start, end = map(json.loads, stdout.splitlines())
        require(start["status"] == "running" and end["status"] == "passed"
                and start["run_id"] == end["run_id"] and end["run_id"] not in runs
                and all(event["task"] == task and (event["project"], event["source_hash"]) == identities[i]
                        for event in (start, end)), "Invalid run events or unexpected inputs")
        runs.add(end["run_id"])
        windows.append(worker(lines))
        if task == "build":
            require(lines.count("fixture.start") == lines.count("fixture.complete") == 1,
                    "Unexpected build count")
            check_build(stdout, home, expected)
        else:
            check_verify(end, lines)
        output.unlink()
        errors.unlink()
    capture.rmdir()
    require(not any((home / "tmp").iterdir()) and not any((home / "builds").iterdir()),
            "Unexpected snapshots or artifacts")
    if slots:
        queue = json.loads(subprocess.check_output([binary, "queue", "--json"], env=env,
                                                  stderr=subprocess.PIPE, timeout=30))
        require(queue["requests"] == [], "Unreleased scheduler claims")

    peak = max(sum(a <= t < b for a, b in windows) for t, _ in windows)
    require(peak <= (slots or 1), "Too many concurrent workers")
    origin = min(begin for begin, _ in windows)
    return dict(wall_ms=wall_ms, launcher_wall_ms=result["wall_ms"], peak_workers=peak,
                worker_intervals_ms=[[(t - origin) / 1e6 for t in window] for window in windows],
                samples=result["samples"], builds=2, verified=1, posts=1, routes=1)


def summarize(rows):
    samples = [s for row in rows for s in row["samples"]]
    return dict(wall_ms=distribution(r["wall_ms"] for r in rows),
                launcher_wall_ms=distribution(r["launcher_wall_ms"] for r in rows),
                peak_workers=Counter(r["peak_workers"] for r in rows),
                totals={key: sum(r[key] for r in rows) for key in ("builds", "verified", "posts", "routes")},
                samples=len(samples), usage=usage(samples))


def compare(variants, work, pairs, report):
    node = subprocess.check_output(["node", "-p", "process.versions.node"],
                                   env={"PATH": os.environ["PATH"]}, timeout=15).decode().strip()
    inputs = projects(work, node)
    plans = {name: prepare(binary, work / name, slots, inputs)
             for name, (binary, slots) in variants.items()}
    require(all(p[1] == plans["baseline"][1] for p in plans.values()), "Fixture identities differ")
    report.update(node=node, sha256={k: hashlib.sha256(path.read_bytes()).hexdigest()
                                     for k, (path, _) in variants.items()},
                  warmup={}, runs={k: [] for k in variants})
    for pair in range(pairs + 1):
        for name in (variants if pair % 2 else reversed(variants)):
            binary, slots = variants[name]
            report["current"] = dict(variant=name, pair=pair)
            row = run(binary, work / name, slots, inputs, plans[name])
            if pair:
                report["runs"][name].append(row)
            else:
                report["warmup"][name] = row
    del report["current"]
    summary = report["summary"] = {name: summarize(rows) for name, rows in report["runs"].items()}
    require(max(summary["candidate"]["peak_workers"]) > 1, "No concurrent worker overlap")
    old, new = (summary[k]["wall_ms"]["median"] for k in ("baseline", "candidate"))
    report.update(median_change_percent=100 * (new / old - 1),
                  verdict="measured" if pairs >= 20 else "smoke")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--single", action="store_true", help="Also test one slot in the static scheduler")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 1 or args.output.exists():
        parser.error("Use macOS, a positive pair count and a new private report file")
    variants = {"baseline": (args.baseline.resolve(strict=True), None),
                "candidate": (args.binary.resolve(strict=True), 3)}
    if args.single:
        variants["single"] = variants["candidate"][0], 1
    report = dict(schema_version=1, interval_ms=1000 * INTERVAL, pairs=args.pairs, verdict="invalid")
    try:
        with tempfile.TemporaryDirectory() as work:
            compare(variants, Path(work).resolve(), args.pairs, report)
    except InvalidTrial as exc:
        report["failure"] = str(exc)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        # Keep raw output, private paths and approval digests out of reports.
        report["failure"] = type(exc).__name__
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")
    print(json.dumps({k: v for k, v in report.items() if k not in ("warmup", "runs")}, indent=2))
    return int(report["verdict"] == "invalid")


if __name__ == "__main__":
    sys.exit(main())
