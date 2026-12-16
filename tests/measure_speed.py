#!/usr/bin/env python3
"""Compare the bundled workflow on direct Node and two static NativeBuild releases.

Each NativeBuild time includes a fresh inspection and request through cleanup.
Resource samples use separate warm runs and exclude the inspection process.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import struct
import subprocess
import sys
import tempfile

from measure_mixed import InvalidTrial, require
from measure_pilot import ENTRY, Trial, check_proof, digest
from measure_scheduler import INTERVAL, distribution
from measure_workflow import host, paired

if sys.platform == "darwin":
    from process_usage import usage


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
        super().__init__(base, argparse.Namespace(binary=binary, herdr_ci=None), route)
        self.flags = args.node_arg if name == "tuned" else []
        self.runtime = "node"
        if args.runtime and name in ("runtime", "candidate", "legacy"):
            self.runtime = "runtime"
            self.env["PATH"] = str(args.runtime.parent) + os.pathsep + self.env["PATH"]
        self.executable = Path(shutil.which("node", path=self.env["PATH"])).resolve(strict=True)
        if self.runtime == "runtime":
            require(self.executable.samefile(args.runtime), "Requested Node was not selected")
        self.node_identity = nativebuild_tool_identity(self.executable)

    def command(self):
        if self.flags:
            return [ENTRY[0], *self.flags, ENTRY[1]], None
        return super().command()

    def record(self, out, task, jobs):
        record = super().record(out, task, jobs)
        if self.native:
            contract = task["workflow"]
            require(contract["entry"] == ENTRY[1], "Different workflow entry point")
            check_proof(contract["expected_result"], self.expected)
            require(contract["node_identity"] == self.node_identity, "NativeBuild selected a different Node")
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
    if args.node_arg:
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
    parser.add_argument("--runtime", type=Path,
                        help="Absolute path to node for candidate, legacy and an extra direct comparison")
    parser.add_argument("--node-arg", action="append", default=[],
                        help="Also run tuned direct Node with this trusted flag (repeatable, use --node-arg=...)")
    args = parser.parse_args()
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
    report = dict(schema_version=1, runs=args.runs, verdict="invalid",
                  target="runtime" if args.runtime else "node",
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
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))


if __name__ == "__main__":
    main()
