#!/usr/bin/env python3
"""Compare serial, independent Node workflows with one approved NativeBuild batch.

Both routes share a Node executable. Sampling and external evidence checks
run outside the clock. NativeBuild time includes inspection through cleanup.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from measure_mixed import InvalidTrial, require
from measure_pilot import digest
from measure_scheduler import INTERVAL, distribution
from measure_speed import SpeedTrial, contrast, order
from measure_workflow import host

if sys.platform == "darwin":
    from process_usage import usage


class RepeatTrial(SpeedTrial):
    def __init__(self, base, args, name):
        route = "runtime" if name == "node" and args.runtime else name
        super().__init__(base, args, route)
        self.count = args.count
        if self.native:
            self.repetitions = args.count

    def command(self):
        if not self.native:
            return super().command()
        repeat = ["--repeat", str(self.count)]
        task = self.cli("inspect", self.project, *repeat)["tasks"]["verify"]
        require(task["workflow"]["repetitions"] == self.count, "Incorrect approval scope")
        return [self.binary, "verify", self.project, *repeat, "--approve", task["approval"]], task

    def batch(self, sample=False):
        if self.native:
            return self.run(sample=sample)
        runs = [self.run(sample=sample) for _ in range(self.count)]
        if sample:
            return [point for samples in runs for point in samples]
        walls = [row["run_ms"] for row in runs]
        return dict(wall_ms=sum(walls), child_ms=walls, output_sha256=self.expected["output_sha256"])


def compare(args, base, report):
    names = ("node", "candidate")
    trials = {name: RepeatTrial(base / name, args, name) for name in names}
    direct, candidate = trials.values()
    require(direct.node_identity == candidate.node_identity, "Different Node executables")
    inputs = direct.fingerprint()
    programs = dict(node=direct.executable, candidate=args.binary)
    report.update(node=subprocess.check_output(["node", "--version"], env=direct.env, text=True,
                                                timeout=5).strip(),
                  sha256={k: digest(v) for k, v in programs.items()}, inputs=inputs,
                  expected=direct.expected, host_before=host(), rows={name: [] for name in names})
    for trial in trials.values():
        require(trial.fingerprint() == inputs, "Different workflow fixture")
        trial.batch()
    rows = report["rows"]
    for index in range(args.runs):
        for position, name in enumerate(order(names, index)):
            trial = trials[name]
            row = trial.batch()
            require(trial.fingerprint() == inputs, "Workflow fixture changed")
            rows[name].append(dict(row, position=position))
    report["host_after"] = host()
    report["summary"] = {name: distribution(r["wall_ms"] for r in results)
                         for name, results in rows.items()}
    samples = {name: [] for name in names}
    for index in range(min(args.runs, 4)):
        for name in order(names, index):
            samples[name].extend(trials[name].batch(sample=True))
    report["resources"] = {name: dict(count=len(values), **usage(values))
                           for name, values in samples.items()}
    require(report["sha256"] == {k: digest(v) for k, v in programs.items()}, "A binary changed")
    result = report["comparison"] = contrast(rows["node"], rows["candidate"])
    if args.runs < 20:
        report["verdict"] = "smoke"
    else:
        low, high = result["paired_change_pct"]["median_ci95"]
        change = result["median_change_pct"]
        report["verdict"] = ("faster" if max(high, change) < 0 else
                             "slower" if min(low, change) > 0 else "inconclusive")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--runtime", type=Path, help="Absolute path to node for both routes")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--count", type=int, default=4)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.runs < 1 or not 2 <= args.count <= 16:
        parser.error("Use macOS, positive --runs and --count from 2 to 16")
    if args.runtime and (not args.runtime.is_absolute() or args.runtime.name != "node"
                         or os.pathsep in str(args.runtime) or not args.runtime.is_file()
                         or not os.access(args.runtime, os.X_OK)):
        parser.error("--runtime requires an absolute path to an executable named node")
    args.binary = args.binary.resolve(strict=True)
    report = dict(schema_version=1, runs=args.runs, count=args.count, verdict="invalid",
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
