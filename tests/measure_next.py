"""Compare a trusted disposable Next.js app's npm script with NativeBuild on macOS."""
import argparse
import json
import os
from pathlib import Path
import statistics
import subprocess
import tempfile

from process_usage import measure, usage


def local_inputs(path):
    # TS 7 uses a separate hash format and stores built-in lib names without ./.
    info = json.loads(path.read_text())
    return {f for f in info["fileNames"] if f.startswith("./") and "/node_modules/" not in f}


def compare(args, scratch):
    project = args.disposable.resolve()
    nb = str(args.binary.resolve(strict=True))
    prefix = ["/usr/bin/sandbox-exec", "-f", str(args.profile.resolve())] if args.profile else []
    env = dict(PATH=os.environ["PATH"], HOME=str(scratch), TMPDIR=str(scratch) + "/",
               NATIVEBUILD_HOME=str(scratch / "state"), CI="1", NEXT_TELEMETRY_DISABLED="1")
    if "NATIVEBUILD_TYPESCRIPT_ROOT" in os.environ:
        env["NATIVEBUILD_TYPESCRIPT_ROOT"] = os.environ["NATIVEBUILD_TYPESCRIPT_ROOT"]
    if (any((p / ".git").exists() for p in (project, *project.parents))
            or (project / ".next").exists() or any(project.glob("*.tsbuildinfo"))):
        raise SystemExit("Use a fresh disposable copy outside Git without .next or *.tsbuildinfo")
    if not (project / "src").is_dir() or (project / "src").is_symlink():
        raise SystemExit("Expected a local src directory")
    lock = json.loads((project / "package-lock.json").read_text())["packages"]
    report = dict(node=subprocess.check_output(["node", "-p", "process.versions.node"], env=env,
                                               cwd="/", text=True).strip(),
                  next=lock["node_modules/next"]["version"],
                  typescript=lock["node_modules/typescript"]["version"],
                  interval_ms=100, runs=[])
    probe = project / "src/nativebuild-comparison-probe.ts"

    def run(argv):
        return measure(prefix + argv, project, env, timeout=300, interval=report["interval_ms"] / 1000)

    def inspect():
        check = run([nb, "inspect", "."])
        if check["returncode"]:
            raise RuntimeError(check["stderr"][-500:])
        plan = json.loads(check["stdout"])
        if plan.get("source_profile") != "next" or "typecheck-fast" not in plan["tasks"]:
            raise RuntimeError(plan.get("next_unavailable") or plan.get("typecheck_fast_unavailable")
                               or "Expected a supported Next typecheck and installed native compiler")
        return plan["tasks"]["typecheck-fast"]["approval"], check["wall_ms"]

    def pair(scenario):
        token, inspection = inspect()
        commands = [("npm", ["npm", "run", "typecheck"]),
                    ("nativebuild", [nb, "run", ".", "typecheck-fast", "--approve", token])]
        if (len(report["runs"]) // 2) % 2:
            commands.reverse()
        for runner, cmd in commands:
            result = run(cmd)
            stdout, stderr = result.pop("stdout"), result.pop("stderr")
            if scenario == "error":
                if not result["returncode"] or not any(
                        probe.name in line and "TS2322" in line for line in (stdout + stderr).splitlines()):
                    raise RuntimeError(f"{runner} did not reject the seeded error")
            elif result["returncode"]:
                raise RuntimeError(f"{runner} failed during {scenario}\n{(stdout + stderr)[-1000:]}")
            if runner == "nativebuild":
                event = json.loads(stdout.splitlines()[-1])
                details = result["details"] = event["details"]
                if not details["native"] or details["incremental_restored"] != (scenario != "cold"):
                    raise RuntimeError("Unexpected compiler or incremental state")
                report["native"] = details["typescript"]
            result.update(runner=runner, scenario=scenario, usage=usage(result["samples"]),
                          inspect_ms=inspection if runner == "nativebuild" else 0)
            report["runs"].append(result)
            print(f"{scenario:6} {runner:12} {result['wall_ms']/1000:.3f}s", flush=True)
        if scenario != "error":
            saved, = (scratch / "state/incremental").glob("*.tsbuildinfo")
            inputs = local_inputs(project / "tsconfig.tsbuildinfo")
            if not inputs or inputs != local_inputs(saved):
                raise RuntimeError("Local TypeScript file lists differ")
            if scenario == "cold":
                report["local_files"] = len(inputs)
            elif scenario != "warm" and "./src/" + probe.name not in inputs:
                raise RuntimeError("Edit was outside the compilation")
        if inspect()[0] != token:
            raise RuntimeError("Inputs changed during the pair. Check project configuration and generated files.")

    pair("cold")
    for _ in range(args.runs):
        pair("warm")
    # Keep size and mtime identical across edits, the diagnostic and recovery.
    probe.touch(exist_ok=False)
    try:
        timestamp = probe.stat().st_mtime_ns
        for scenario, value in [("edit", str(100 + i % 900)) for i in range(args.runs)] + [
                ("error", "'x'"), ("fix", "999")]:
            probe.write_text(f"export const value: number = {value}\n")
            os.utime(probe, ns=(timestamp, timestamp))
            pair(scenario)
    finally:
        probe.unlink(missing_ok=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable", type=Path, required=True,
                        help="Trusted scratch copy. Executes project code and writes generated files here.")
    parser.add_argument("--binary", type=Path, default=Path("target/release/nativebuild"))
    parser.add_argument("--runs", type=int, default=5, help="Pairs per warm and edited case")
    parser.add_argument("--profile", type=Path, help="Optional macOS sandbox-exec profile for both commands")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    with tempfile.TemporaryDirectory() as work:
        report = compare(args, Path(work).resolve())
    args.output.write_text(json.dumps(report, indent=2) + "\n")
    for scenario in ("cold", "warm", "edit", "error", "fix"):
        for runner in ("npm", "nativebuild"):
            rows = [r for r in report["runs"] if (r["scenario"], r["runner"]) == (scenario, runner)]
            seconds = statistics.median(r["wall_ms"] for r in rows) / 1000
            stats = usage([s for r in rows for s in r["samples"]])
            total = statistics.median(r["wall_ms"] + r["inspect_ms"] for r in rows) / 1000
            print(f"{scenario:6} {runner:12} median {seconds:.3f}s, including inspection {total:.3f}s", stats)


if __name__ == "__main__":
    main()
