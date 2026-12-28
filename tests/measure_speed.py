#!/usr/bin/env python3
"""Compare the bundled workflow on direct Node and two static NativeBuild releases.

Each NativeBuild time includes a fresh inspection and request through cleanup.
Resource samples cover the warm run command, including any inline inspection.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile
import time

from measure_mixed import InvalidTrial, require
from measure_pilot import ENTRY, Trial, check_proof, digest
from measure_scheduler import INTERVAL, PHASES, distribution, trace
from measure_workflow import host, paired, paired_summary, timed

if sys.platform == "darwin":
    from process_usage import measure, usage


def nativebuild_tool_identity(executable):
    path = executable.resolve(strict=True)
    metadata = path.stat()
    identity = hashlib.sha256(hashlib.sha256(os.fsencode(path)).digest())
    identity.update(struct.pack("<QQQqqqq", metadata.st_dev, metadata.st_ino, metadata.st_size,
                                *divmod(metadata.st_mtime_ns, 10**9), *divmod(metadata.st_ctime_ns, 10**9)))
    return identity.hexdigest()


class SpeedTrial(Trial):
    def __init__(self, base, args, name):
        binary = args.baseline if name == "baseline" else args.binary
        route = "node" if name in ("node", "tuned", "runtime") else "legacy" if name == "legacy" else "static"
        super().__init__(base, binary, route)
        self.flags = args.node_arg if name == "tuned" else []
        self.matched = name in ("baseline", "candidate") and getattr(args, "matched_baseline", False)
        configured = name == "candidate" or self.matched
        self.inline = configured and getattr(args, "inline", False)
        self.workers = getattr(args, "workers", None) if configured or name == "tuned" else None
        if self.workers and not self.native:
            self.env["NATIVEBUILD_WORKERS"] = str(self.workers)
        self.runtime = "node"
        if args.runtime and name in ("runtime", "candidate", "legacy"):
            self.runtime = "runtime"
            self.env["PATH"] = str(args.runtime.parent) + os.pathsep + self.env["PATH"]
        self.executable = Path(shutil.which("node", path=self.env["PATH"])).resolve(strict=True)
        if self.runtime == "runtime":
            require(self.executable.samefile(args.runtime), "Requested Node was not selected")
        self.node_identity = nativebuild_tool_identity(self.executable)

    def command(self):
        if self.workers and self.native:
            workers = ["--workers", str(self.workers)]
            task = self.cli("inspect", self.project, *workers)["tasks"]["verify"]
            require(task["workflow"].get("workers") == self.workers, "Incorrect worker approval")
            return [self.binary, "verify", self.project, *workers, "--approve", task["approval"]], task
        if self.flags:
            return [ENTRY[0], *self.flags, ENTRY[1]], None
        return super().command()

    def check_contract(self, task):
        contract = task["workflow"]
        require(contract["entry"] == ENTRY[1], "Different workflow entry point")
        require(contract.get("workers") == self.workers, "Incorrect worker approval")
        check_proof(contract["expected_result"], self.expected)
        require(contract["node_identity"] == self.node_identity, "NativeBuild selected a different Node")

    def run(self, edit=None, sample=False):
        if not self.inline:
            return super().run(edit, sample)
        if edit is not None:
            self.edit(edit)
        begin = time.monotonic_ns()
        workers = ["--workers", str(self.workers)] if self.workers else []
        cmd = [self.binary, "verify", self.project, *workers, "--approve", "-"]
        env = dict(self.env, NATIVEBUILD_MEASURE_SCHEDULER="1")
        task = {}

        def approve(report):
            task.update(report["tasks"]["verify"])
            self.check_contract(task)
            require(re.fullmatch("[0-9a-f]{64}", task["approval"]), "Invalid approval digest")
            return (task["approval"] + "\n").encode()

        if sample:
            with tempfile.TemporaryFile() as stdin:
                stdin.write(approve(self.cli("inspect", self.project, *workers)))
                stdin.seek(0)
                out = measure(cmd, self.project, env, timeout=30, interval=INTERVAL, stdin=stdin)
            first, out["stdout"] = out["stdout"].split("\n", 1)
            require(json.loads(first)["tasks"]["verify"] == task, "Inline inspection changed")
            self.record(out, task)
            require(out["samples"], "Missing resource samples")
            return out["samples"]
        setup_ms = (time.monotonic_ns() - begin) / 1e6
        out = timed(cmd, env, cwd=self.project, feedback=b"workflow ready", reply=lambda line: approve(json.loads(line)))
        wall_ns = time.monotonic_ns() - begin
        wall_ms = wall_ns / 1e6
        inspection_ms = setup_ms + out["inspection_ms"]
        row = dict(self.record(out, task), wall_ms=wall_ms, run_ms=wall_ms - inspection_ms,
                   inspection_ms=inspection_ms, feedback_ms=setup_ms + out["feedback_ms"])
        if self.matched:
            phases = trace(out["stderr"])
            require(0 < phases["execute_ns"] <= phases["total_ns"] <= wall_ns,
                    "Invalid scheduler duration for measured wall time")
            row.update({key.removesuffix("_ns") + "_ms": phases[key] / 1e6 for key in PHASES})
            # Inspection overlaps the trace. Subtract only supervised execution from the full clock.
            row.update(trace_total_ms=phases["total_ns"] / 1e6,
                       outside_trace_ms=(wall_ns - phases["total_ns"]) / 1e6,
                       non_execute_ms=(wall_ns - phases["execute_ns"]) / 1e6)
        return row

    def record(self, out, task):
        prepared = [line for line in out["stderr"].splitlines() if line.startswith("workflow prepared ")]
        expected = [f"workflow prepared {self.workers} workers"] if self.workers else []
        require(prepared == expected, "Unexpected worker preparation")
        record = super().record(out, task)
        if self.native:
            if self.workers:
                details = json.loads(out["stdout"].splitlines()[-1])["details"]
                require(details.get("requested_workers") == details.get("effective_workers") == self.workers,
                        "Unexpected worker allocation")
            self.check_contract(task)
            record["source_hash"] = task["source_hash"]
        return record

    def fingerprint(self):
        files = [(str(p.relative_to(self.project)), p.stat().st_mode, digest(p))
                 for p in sorted(self.project.rglob("*")) if p.is_file()]
        return hashlib.sha256(json.dumps(files).encode()).hexdigest()


def order(names, index):
    pivot = (index // 2) % len(names)
    sequence = names[pivot:] + names[:pivot]
    return sequence[::-1] if index % 2 else sequence


def verify_round(records, edits=None):
    inputs = {record["inputs"] for record in records}
    outputs = {record["output_sha256"] for record in records}
    sources = {record["source_hash"] for record in records if "source_hash" in record}
    require(len(inputs) == len(outputs) == 1 and len(sources) <= 1, "Different workflow inputs or output")
    if edits is not None:
        identities = {("inputs", inputs.pop()), ("output", outputs.pop())}
        require(edits.isdisjoint(identities), "An edited input or its export was repeated")
        edits.update(identities)


def contrast(reference, candidate):
    require(len(reference) == len(candidate) > 0, "Missing paired measurements")
    old, new = (statistics.median(r["wall_ms"] for r in rows) for rows in (reference, candidate))
    changes = paired(dict(baseline=reference, candidate=candidate), "wall_ms")
    result = dict(median_change_pct=100 * (new / old - 1), paired_change_pct=changes)
    if "admission_ms" in reference[0]:
        result["admission_delta_ms"] = distribution(
            b["admission_ms"] - a["admission_ms"] for a, b in zip(reference, candidate))
    if "non_execute_ms" in candidate[0]:
        for phase in ("wall", "non_execute"):
            key = phase + "_ms"
            if key in reference[0]:
                result[phase + "_delta_ms"] = paired_summary(
                    [b[key] - a[key] for a, b in zip(reference, candidate)])
    return result


def verdict(warm, edited):
    changes = (warm, edited)
    if any(item["paired_change_pct"]["count"] < 20 for item in changes):
        return "smoke"
    if all(item["median_change_pct"] < 0 and item["paired_change_pct"]["median_ci95"][1] < 0
           for item in changes):
        return "faster"
    if all(item["median_change_pct"] > 0 and item["paired_change_pct"]["median_ci95"][0] > 0
           for item in changes):
        return "slower"
    return "inconclusive"


def compare(args, base, report):
    names = ["node", "baseline", "candidate"]
    if args.runtime:
        names.append("runtime")
    if args.node_arg or args.workers:
        names.append("tuned")
    if args.legacy:
        names.append("legacy")
    trials = {name: SpeedTrial(base / name, args, name) for name in names}
    programs = dict(baseline=args.baseline, candidate=args.binary)
    runtime_by_route = {name: trial.runtime for name, trial in trials.items()}
    for name in sorted(set(runtime_by_route.values())):
        programs[name] = trials[name].executable
    hashes = {k: digest(v) for k, v in programs.items()}
    runtimes = {name: dict(version=subprocess.check_output(
        [programs[name], "--version"], text=True, env=trials[name].env, timeout=5).strip(),
        sha256=hashes[name]) for name in sorted(set(runtime_by_route.values()))}
    report.update(routes=names, node=runtimes["node"]["version"], sha256=hashes,
                  runtimes=runtimes, runtime_by_route=runtime_by_route,
                  expected=trials["node"].expected, host_before=host(),
                  rows={}, summary={}, comparisons={}, resources={})
    if args.node_arg:
        report["tuned_args_sha256"] = hashlib.sha256(json.dumps(args.node_arg).encode()).hexdigest()
    if args.workers:
        report["workers_by_route"] = {name: trial.workers for name, trial in trials.items()}

    original = trials["node"].fingerprint()
    edits = set()
    for mode, count in (("fresh", min(args.runs, 2 * len(names))), ("warm", args.runs), ("edited", args.runs)):
        rows = report["rows"][mode] = {name: [] for name in names}
        if mode == "warm":
            for trial in trials.values():
                trial.run()
        for index in range(count):
            for position, name in enumerate(order(names, index)):
                trial = (SpeedTrial(base / f"fresh-{index}-{name}", args, name)
                         if mode == "fresh" else trials[name])
                if mode == "edited":
                    trial.edit(index)
                inputs = trial.fingerprint()
                require((inputs != original) == (mode == "edited"), "Unexpected workflow revision")
                record = trial.run()
                require(inputs == trial.fingerprint(), "Fixture modified during run")
                require(trial.node_identity == trials[trial.runtime].node_identity,
                        "Node identity changed during comparison")
                rows[name].append(dict(record, inputs=inputs, position=position))
            verify_round([rows[name][-1] for name in names], edits if mode == "edited" else None)
        report["summary"][mode] = {
            name: {key: distribution(r[key] for r in records)
                   for key in records[0] if key.endswith("_ms")}
            for name, records in rows.items()}
        report["comparisons"][mode] = {
            name: contrast(records, rows["candidate"])
            for name, records in rows.items() if name != "candidate"}
        if mode == "warm":
            samples = {name: [] for name in names}
            for index in range(min(args.runs, 6)):
                for name in order(names, index):
                    samples[name].extend(trials[name].run(sample=True))
            report["resources"] = {name: dict(count=len(values), **usage(values))
                                   for name, values in samples.items()}
    report["host_after"] = host()
    require(report["sha256"] == {k: digest(v) for k, v in programs.items()}, "A binary changed")
    changes = report["comparisons"]
    report["against"] = {name: verdict(changes["warm"][name], changes["edited"][name])
                         for name in changes["warm"]}
    report["default_node_verdict"] = report["against"]["node"]
    report["verdict"] = report["against"][report["target"]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--baseline", required=True, type=Path)
    parser.add_argument("--runs", type=int, default=40)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--legacy", action="store_true", help="Also compare the candidate's legacy lock")
    parser.add_argument("--inline", action="store_true",
                        help="Review and approve the candidate inside the timed verify command")
    parser.add_argument("--workers", type=int, choices=[2],
                        help="Use two approved workers for the candidate and a matched direct Node route")
    parser.add_argument("--matched-baseline", action="store_true",
                        help="Also use --inline --workers 2 for the baseline and report both CLI traces")
    parser.add_argument("--record", choices=("homebrew", "standalone"),
                        help="Add a completed matched run to docs/benchmarks.md using this Node build label")
    parser.add_argument("--runtime", type=Path,
                        help="Absolute path to node for candidate, legacy and an extra direct comparison")
    parser.add_argument("--node-arg", action="append", default=[],
                        help="Also run tuned direct Node with this trusted flag (repeatable, use --node-arg=...)")
    args = parser.parse_args()
    if args.matched_baseline and not (args.inline and args.workers == 2):
        parser.error("--matched-baseline requires --inline --workers 2")
    if args.record and (not args.matched_baseline or args.runs < 20):
        parser.error("--record requires --matched-baseline and at least 20 runs")
    if args.workers and (args.legacy or args.node_arg or args.runtime):
        parser.error("--workers cannot be combined with --legacy, --node-arg or --runtime")
    if sys.platform != "darwin" or args.runs < 1:
        parser.error("Use macOS and positive --runs")
    if not shutil.which("node"):
        parser.error("Expected node on PATH")
    if args.runtime and (not args.runtime.is_absolute() or args.runtime.name != "node"
                         or os.pathsep in str(args.runtime) or not args.runtime.is_file()
                         or not os.access(args.runtime, os.X_OK)):
        parser.error("--runtime requires an absolute path to an executable named node")
    args.binary = args.binary.resolve(strict=True)
    args.baseline = args.baseline.resolve(strict=True)
    report = dict(schema_version=1, runs=args.runs, verdict="invalid", candidate_inline=args.inline,
                  matched_baseline=args.matched_baseline,
                  target="tuned" if args.workers else "runtime" if args.runtime else "node",
                  sample_scope="warm_run_only", interval_ms=1000 * INTERVAL)
    with open(args.output, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
        try:
            with tempfile.TemporaryDirectory() as work:
                compare(args, Path(work).resolve(), report)
        except (InvalidTrial, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as error:
            report["failure"] = type(error).__name__
            raise
        finally:
            json.dump(report, stream, indent=2)
            stream.write("\n")
    if args.record:
        from benchmark_log import record
        record(report, args.record)
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    main()
