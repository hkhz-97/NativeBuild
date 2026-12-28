#!/usr/bin/env python3
"""Run a disposable workflow or small Next.js check on macOS without Docker."""
import argparse
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

from measure_mixed import InvalidTrial, require
from measure_pilot import ENTRY, FIXTURE, STAGES, check_ports
from measure_speed import SpeedTrial, order, verify_round
if sys.platform == "darwin":
    from process_usage import measure, usage


FILES = {"notes.test.mjs", "photos.test.mjs", "package.json", "workflow.mjs", "worker.mjs"}
INTERVAL = 0.01
FAULT = "nb-deliberate-failure"


def check_files(root):
    paths = list(root.iterdir())
    require(not root.is_symlink() and {p.name for p in paths} == FILES
            and all(not p.is_symlink() and p.is_file() for p in paths),
            "Expected only the five regular files of the bundled workflow")


def build(release):
    # Read Cargo's artifact even if a developer changed the target directory or target triple.
    cmd = ["cargo", "build", "--locked", "--offline", "--bin", "nativebuild",
           "--message-format=json-render-diagnostics"]
    lines = subprocess.check_output(cmd + (["--release"] if release else []), cwd=ROOT, text=True)
    artifact, = [item["executable"] for item in map(json.loads, lines.splitlines())
                 if item["reason"] == "compiler-artifact" and item["target"]["name"] == "nativebuild"
                 and item.get("executable")]
    return Path(artifact).resolve(strict=True)


def rejected(out):
    require(out["returncode"] != 0 and not out["stdout"]
            and "Approval does not match" in out["stderr"] and "workflow ready" not in out["stderr"],
            "Expected stale approval rejection before launch")


def failed(out, source, seen):
    require(out["returncode"] != 0 and "ERR_ASSERTION" in out["stderr"] and FAULT in out["stderr"],
            "Expected the deliberately broken HTTP assertion to fail")
    start, end = map(json.loads, out["stdout"].splitlines())
    run_id = end["run_id"]
    require(type(run_id) is int and run_id > 0 and run_id not in seen
            and all(event["task"] == "verify" and event["source_hash"] == source
                    and type(event["run_id"]) is int and event["run_id"] == run_id for event in (start, end))
            and start["status"] == "running" and end["status"] == "failed"
            and end["exit_code"] == out["returncode"] == 1
            and end["checks"].get("full") == end["checks"].get("database") == "failed"
            and end["details"].get("workflow_result") is None,
            "The failed check returned stale or successful evidence")
    seen.add(run_id)


def summary(commands):
    samples = [s for c in commands for s in c["samples"]]
    return dict(wall_ms=sum(c["wall_ms"] for c in commands), usage=usage(samples),
                sample_count=len(samples), missed_samples=sum(c["missed_samples"] for c in commands),
                unsampled_commands=sum(not c["samples"] for c in commands))


class QuickTrial(SpeedTrial):
    def __init__(self, base, binary, name):
        args = argparse.Namespace(binary=binary, runtime=None, workers=2, node_arg=[])
        super().__init__(base, args, "candidate" if name == "nativebuild" else "tuned")
        self.name = name
        self.approval = None
        if name == "npm":
            # Keep npm metadata outside the strict workflow manifest and the measured input.
            npm = shutil.which("npm", path=self.env["PATH"])
            require(npm is not None, "Install npm for the optional comparison")
            self.npm = Path(npm).resolve(strict=True)
            require(self.npm.name == "npm-cli.js", "Expected an npm CLI from a Node installation")
            command = 'cd project && TMPDIR="$HOME/tmp" "$npm_node_execpath" workflow.mjs'
            package = dict(private=True, scripts={"verify": command})
            (base / "package.json").write_text(json.dumps(package))
            self.env.update(npm_config_offline="true", npm_config_update_notifier="false",
                            npm_config_audit="false", npm_config_fund="false")
            # npm keeps its own compile cache. Leave the workflow temp directory empty.
            (base / "npm-tmp").mkdir()
            self.env["TMPDIR"] = str(base / "npm-tmp")

    def invoke(self, cmd, cwd=None):
        env = self.env
        if self.native and cmd[1] == "verify":
            env = dict(env, NATIVEBUILD_MEASURE_SCHEDULER="1")
        return measure(cmd, cwd or self.project, env, timeout=15, interval=INTERVAL)

    def verify(self, approval):
        return self.invoke([self.binary, "verify", self.project, "--workers", "2", "--approve", approval])

    def inspect(self):
        info = self.invoke([self.binary, "inspect", self.project, "--workers", "2"])
        require(info["returncode"] == 0, "Could not inspect the bundled workflow")
        task = json.loads(info["stdout"])["tasks"]["verify"]
        self.check_contract(task)
        return info, task

    def positive(self):
        inputs = self.fingerprint()
        task, commands = None, []
        if self.native:
            info, task = self.inspect()
            self.approval = task["approval"]
            commands.append(info)
            result = self.verify(self.approval)
        elif self.name == "npm":
            result = self.invoke([self.executable, self.npm, "run", "verify"], self.project.parent)
        else:
            result = self.invoke([self.executable, ENTRY[1]])
        require(not result["returncode"], f"{self.name} failed\n{result['stderr'][-1200:]}")
        proof = self.record(result, task)
        require(inputs == self.fingerprint(), "The run changed a workflow input")
        return dict(inputs=inputs, **proof), summary([*commands, result])

    def negative(self):
        path = self.project / "notes.test.mjs"
        text = path.read_text()
        expected = 'content: "paper"'
        require(text.count(expected) == 1, "The note assertion changed")
        path.write_text(text.replace(expected, f'content: "{FAULT}"'))
        stale = self.verify(self.approval)
        rejected(stale)
        self.drained()
        info, task = self.inspect()
        require(task["approval"] != self.approval, "Approval survived a source edit")
        failure = self.verify(task["approval"])
        failed(failure, task["source_hash"], self.seen)
        check_ports(failure["stderr"])
        self.drained()
        return dict(stale=summary([stale]), failure=summary([info, failure]))


def run(binary, compare=False):
    check_files(FIXTURE)
    start = time.monotonic()
    names = ("nativebuild", "node", "npm") if compare else ("nativebuild",)
    rows = {}
    with tempfile.TemporaryDirectory(prefix="nativebuild-quick-") as directory:
        require(not Path(directory).resolve().is_relative_to(FIXTURE), "Keep TMPDIR outside the fixture")
        trials = {name: QuickTrial(Path(directory).resolve() / name, binary, name) for name in names}
        original = None
        for index, phase in enumerate(("fresh", "warm", "edited")):
            if phase == "edited":
                controls = trials["nativebuild"].negative()
                print("PASS  stale approval rejected and broken assertion detected", flush=True)
                for trial in trials.values():
                    trial.edit(1)
            rows[phase], records = {}, []
            for name in order(names, 2 * index):
                proof, rows[phase][name] = trials[name].positive()
                records.append(proof)
            verify_round(records)
            identity = (records[0]["inputs"], records[0]["output_sha256"])
            if phase == "fresh":
                original = identity
            elif phase == "warm":
                require(identity == original, "Unchanged work produced a different export")
            else:
                require(all(a != b for a, b in zip(identity, original)), "Edit reused an earlier input or export")
            print(f"PASS  {phase:<6} " + "  ".join(
                f"{name} {rows[phase][name]['wall_ms']:.1f} ms" for name in names), flush=True)
    return dict(wall_ms=(time.monotonic() - start) * 1000, interval_ms=1000 * INTERVAL,
                stages=STAGES, workers=2, rows=rows, controls=controls)


def save(path, report):
    with open(path, "x", opener=lambda name, flags: os.open(name, flags, 0o600)) as file:
        json.dump(report, file, indent=2)
        file.write("\n")


def table(groups, repeats=None):
    def timing_cells(values):
        return " ".join(f"{value:10.3f}" if value is not None else f"{'—':>10}" for value in values)

    def triple(row, key, scale=1):
        info = row["usage"][key]
        if info["low"] is None:
            return "unavailable"
        return "/".join(f"{info[k] / scale:.1f}" for k in ("low", "median", "peak"))

    width = max(7, max(map(len, groups), default=0))
    lines = ["One run per scenario. CPU and RSS show low/median/peak across live intervals.",
             f"{'Phase':<{width}} {'Runner':<12} {'ms':>8} {'CPU %':>22} {'RSS MiB':>22}  Missed/unsampled"]
    for phase, rows in groups.items():
        for name, row in rows.items():
            total = row["total_ms"] if "total_ms" in row else row["wall_ms"]
            lines.append(f"{phase:<{width}} {name:<12} {total:8.1f} {triple(row, 'cpu_pct'):>22} "
                         f"{triple(row, 'rss_bytes', 2**20):>22}  "
                         f"{row['missed_samples']}/{row['unsampled_commands']}")
    failures = [(phase, name, row) for phase, rows in groups.items() for name, row in rows.items()
                if "failure_timings_ms" in row]
    if failures:
        lines.extend(["", "Vitest failure feedback (ms) including inspection. A dash means unavailable.",
                      f"{'Phase':<{width}} {'Runner':<12} {'Title':>10} {'Assertion':>10} {'Summary':>10} {'Exit':>10}"])
        for phase, name, row in failures:
            clocks = row["failure_timings_ms"]
            times = (clocks.get("title"), clocks.get("assertion"), clocks.get("summary"), row["total_ms"])
            lines.append(f"{phase:<{width}} {name:<12} " + timing_cells(times))
    if any("typecheck_timings_ms" in row for rows in groups.values() for row in rows.values()):
        lines.extend(["", "Typecheck wall time (ms). npm reports only the combined total. A dash means unavailable.",
                      f"{'Phase':<{width}} {'Runner':<12} {'Total':>10} {'typegen':>10} {'tsc':>10}"])
        for phase, rows in groups.items():
            for name, row in rows.items():
                clocks = row.get("typecheck_timings_ms", {})
                times = (row.get("typecheck_ms"), clocks.get("typegen"), clocks.get("tsc"))
                lines.append(f"{phase:<{width}} {name:<12} " + timing_cells(times))
    if repeats:
        count = repeats["nativebuild"]["total_ms"]["count"]
        show_assertions = "assertion_ms" in repeats["nativebuild"]
        columns = f"{'Assertion':>10} " if show_assertions else ""
        lines.extend(["", f"{count} repeated edits only. Times are medians in ms. CPU and RSS pool live samples.",
                      f"{'Runner':<12} {columns}{'Exit':>10} {'CPU %':>22} {'RSS MiB':>22}  Missed/unsampled"])
        for name, row in repeats.items():
            times = timing_cells([row["total_ms"]["median"]])
            if show_assertions:
                assertion = row["assertion_ms"]
                times = timing_cells([assertion["median"] if assertion else None]) + " " + times
            lines.append(f"{name:<12} {times} {triple(row, 'cpu_pct'):>22} {triple(row, 'rss_bytes', 2**20):>22}  "
                         f"{row['missed_samples']}/{row['unsampled_commands']}")
        for name, row in repeats.items():
            delta = row.get("nativebuild_minus_reference_ms")
            if delta:
                ci = delta.get("median_ci95")
                bounds = f" (within-sequence 95% interval {ci[0]:+.2f} to {ci[1]:+.2f} ms)" if ci else ""
                lines.append(f"NativeBuild minus {name}, paired median {delta['median']:+.2f} ms{bounds}, "
                             f"NativeBuild faster on {delta['faster']}/{count} edits.")
    return "\n".join(lines)


def application(binary, compare, online, variant, *, inline=False, threads=False, expanded=False,
                module_graph=False, native_imports=False, workers=2, repeat_failure=False,
                repeat_success=False, single_file=False, public_assets=False, aged_cache=False, selected_files=None,
                generated_types=False):
    import prepare_quick_app
    import quick_app

    print("Preparing the locked Next.js fixture" + (" with registry access" if online else " offline"), flush=True)
    source = prepare_quick_app.prepare(offline=not online)
    if variant in ("tests", "tests-in-place", "tests-in-place-compile-cache"):
        import quick_tests
        live = variant != "tests"
        compile_cache = variant == "tests-in-place-compile-cache"
        mode = "in place on a disposable copy" if live else "in isolated snapshots"
        if compile_cache:
            mode += " with a per-copy Node compile cache (cold, then warm)"
            if not (repeat_failure or repeat_success):
                mode += " and cold Vite caches"
        if repeat_failure:
            edits = "a second failing edit" if repeat_failure == 1 else f"{repeat_failure} additional failing edits"
            mode += f" with {edits} using each copy's prior Vitest results"
        if repeat_success:
            edits = "one passing edit" if repeat_success == 1 else f"{repeat_success} passing edits"
            mode += f" with {edits} after recovery using each copy's prior Vitest results"
        if threads:
            mode += " using isolated Vitest threads"
        if inline:
            mode += " with inline review"
        if single_file:
            mode += f" for {quick_tests.PROBE} only"
        if public_assets:
            mode += " with 576 static files in 24 public subdirectories"
        if aged_cache:
            mode += f" with {quick_tests.AGED_CACHE_FILES} older Node cache files after the first failure"
        if selected_files:
            paths = ", ".join(map(str, quick_tests.BASE_TESTS[:selected_files]))
            mode += f" for {paths} only on the 12-file fixture"
        elif expanded:
            mode += " across 246 tests in 12 files"
        if generated_types:
            mode += f" with {quick_tests.TYPE_GROUPS * quick_tests.TYPES_PER_GROUP} declarations in .next/types"
        if module_graph:
            mode += f" with {282 if module_graph == 'prices' else 42} generated source modules"
        if native_imports:
            mode += " using native ESM imports"
        if module_graph == "mixed":
            mode += " plus 34 extra files for source capture (not imported by Vitest)"
        if module_graph in ("flat", "nested"):
            mode += f" plus 576 extra files for source capture ({module_graph}, not imported by Vitest)"
        print(f"Checking Vitest failures, skips, todo and recovery {mode} (worker limit {workers})", flush=True)
        return quick_tests.run(binary, source, compare=compare, in_place=live, compile_cache=compile_cache,
                               inline=inline, threads=threads, expanded=expanded,
                               module_graph=module_graph, native_imports=native_imports, workers=workers,
                               repeat_failure=repeat_failure, repeat_success=repeat_success, single_file=single_file,
                               public_assets=public_assets, aged_cache=aged_cache, selected_files=selected_files,
                               generated_types=generated_types)
    if variant == "types":
        import quick_types
        print("Checking type generation, a deliberate type error and recovery", flush=True)
        return quick_types.run(binary, source, compare=compare)
    if compare:
        if variant == "in-place":
            print("Comparing full verification with npm and direct Node on disposable copies", flush=True)
            return quick_app.compare(binary, source, in_place=True)
        reuse_compiler = variant == "compiler"
        detail = " with private SWC reuse" if reuse_compiler else ""
        print(f"Comparing first and edited production builds{detail} against npm", flush=True)
        return quick_app.compare(binary, source, reuse_compiler=reuse_compiler)
    print("Running lint, type checks, Vitest and a production build", flush=True)
    return quick_app.run(binary, source)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--binary", type=Path, help="use a specific nativebuild executable and skip Cargo")
    mode.add_argument("--release", action="store_true", help="build the release profile instead of debug")
    parser.add_argument("--compare", action="store_true",
                        help="compare with npm, plus direct Node for workflow, type checks, tests and in-place verification")
    parser.add_argument("--app", action="store_true",
                        help="run the bundled Next.js check or paired builds with --compare (uses release)")
    variants = parser.add_mutually_exclusive_group()
    variants.add_argument("--tests", action="store_const", dest="variant", const="tests",
                          help="check Vitest failures, skips and recovery in --app without a build")
    variants.add_argument("--types", action="store_const", dest="variant", const="types",
                          help="check the project compiler and error recovery in --app without a build")
    variants.add_argument("--reuse-compiler", action="store_const", dest="variant", const="compiler",
                          help="require private SWC reuse on the edited build in --app --compare")
    parser.add_argument("--in-place", action="store_true",
                        help="use disposable checkouts for --app --tests or full verification with --app --compare")
    repeat = parser.add_mutually_exclusive_group()
    for flag, edits in (("--repeat-failure", "additional failing edits"), ("--repeat-success", "passing edits after recovery")):
        repeat.add_argument(flag, nargs="?", const=True, default=False, type=int,
                            choices=range(1, 25), metavar="COUNT",
                            help=f"run 1 to 24 {edits} using prior Vitest results "
                                 "in --app --tests --in-place (one edit if COUNT is omitted)")
    parser.add_argument("--compile-cache", action="store_true",
                        help="keep a Node compile cache per copy for --app --tests --in-place")
    parser.add_argument("--workers", type=int, choices=range(1, 5),
                        help="set the Vitest worker limit for all --app --tests runners (default 2)")
    parser.add_argument("--single-file", action="store_true",
                        help="select only test/cart.test.mjs in --app --tests, in isolation or with "
                             "--in-place --compile-cache --threads")
    parser.add_argument("--selected-files", type=int, choices=(1, 2),
                        help="run cart (1) or cart and shipping (2) on the 12-file fixture with "
                             "--app --tests --expanded --in-place --compile-cache --threads")
    parser.add_argument("--public-assets", action="store_true",
                        help="add 576 static files in 24 public subdirectories to --app --tests --single-file")
    parser.add_argument("--aged-cache", action="store_true",
                        help="add 4096 unused Node cache files after the first failure in a repeated --single-file check")
    parser.add_argument("--expanded", action="store_true",
                        help="exercise 246 Vitest tests in 12 files on disposable --app --tests copies")
    parser.add_argument("--generated-types", action="store_true",
                        help="stage 2048 declarations in .next/types for --app --tests --in-place --compile-cache --expanded")
    parser.add_argument("--module-graph", nargs="?", const=True, default=False, choices=("prices", "mixed", "flat", "nested"),
                        help="generate 42 source modules or 282 with prices (implies --expanded). "
                             "For source capture only, mixed adds 34 files and flat or nested adds "
                             "576 files in src or 24 subdirectories")
    parser.add_argument("--native-imports", action="store_true",
                        help="use Vitest's experimental native ESM imports on the --module-graph --threads fixture")
    parser.add_argument("--threads", action="store_true",
                        help="use isolated Vitest threads for --app --tests --in-place --compile-cache")
    parser.add_argument("--inline", action="store_true",
                        help="review and run --app --tests --in-place in a single NativeBuild process")
    parser.add_argument("--online", action="store_true",
                        help="allow fetching missing locked packages for initial --app setup")
    parser.add_argument("--output", type=Path, help="new JSON file with timings and CPU/RSS samples summarized")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("The development check currently requires macOS process sampling")
    focused = args.variant in ("types", "tests")
    if focused and not args.app:
        parser.error(f"--{args.variant} requires --app")
    if args.variant == "compiler" and not (args.app and args.compare):
        parser.error("--reuse-compiler requires --app --compare")
    if args.workers is not None and args.variant != "tests":
        parser.error("--workers requires --app --tests")
    if args.module_graph:
        if args.variant != "tests":
            parser.error("--module-graph requires --app --tests")
        args.expanded = True
    if args.expanded and args.variant != "tests":
        parser.error("--expanded requires --app --tests")
    if args.selected_files and not (args.expanded and args.threads and not args.module_graph):
        parser.error("--selected-files requires --expanded --in-place --compile-cache --threads without --module-graph")
    if args.public_assets and not args.single_file:
        parser.error("--public-assets requires --app --tests --single-file")
    repeated = args.repeat_failure or args.repeat_success
    if args.aged_cache and not (args.single_file and repeated):
        parser.error("--aged-cache requires --single-file with --repeat-failure or --repeat-success")
    if args.single_file:
        if args.variant != "tests" or args.expanded:
            parser.error("--single-file requires --app --tests without --expanded or --module-graph")
        if args.in_place and not args.threads:
            parser.error("--single-file --in-place requires --compile-cache --threads")
    if args.compile_cache and not (args.app and args.variant == "tests" and args.in_place):
        parser.error("--compile-cache requires --app --tests --in-place")
    if args.generated_types and not (args.compile_cache and args.expanded):
        parser.error("--generated-types requires --app --tests --in-place --compile-cache --expanded")
    if args.threads and not args.compile_cache:
        parser.error("--threads requires --app --tests --in-place --compile-cache")
    if args.native_imports and not (args.module_graph and args.threads):
        parser.error("--native-imports requires --module-graph --threads")
    if args.inline and not (args.app and args.variant == "tests" and args.in_place):
        parser.error("--inline requires --app --tests --in-place")
    if repeated and not (args.app and args.variant == "tests" and args.in_place):
        parser.error("--repeat-failure and --repeat-success require --app --tests --in-place")
    if args.in_place:
        if args.variant == "tests":
            args.variant = "tests-in-place-compile-cache" if args.compile_cache else "tests-in-place"
        elif args.variant is None and args.app and args.compare:
            args.variant = "in-place"
        else:
            parser.error("--in-place requires --app --tests or --app --compare without other variants")
    if args.online and not args.app:
        parser.error("--online requires --app")
    if args.output and os.path.lexists(args.output):
        parser.error("--output must be a new file")
    try:
        started = time.monotonic()
        binary = args.binary.resolve(strict=True) if args.binary else build(args.release or args.app)
        if args.app:
            report = application(binary, args.compare, args.online, args.variant,
                                 inline=args.inline, threads=args.threads, expanded=args.expanded,
                                 module_graph=args.module_graph, native_imports=args.native_imports,
                                 workers=args.workers or 2, repeat_failure=args.repeat_failure,
                                 repeat_success=args.repeat_success, single_file=args.single_file, public_assets=args.public_assets,
                                 aged_cache=args.aged_cache, selected_files=args.selected_files,
                                 generated_types=args.generated_types)
            message = ("four fresh builds and four HTTP checks" if args.compare
                       else "lint, types, six tests, two builds, stale approval and two HTTP checks")
            if args.variant == "types":
                message = "type generation, TS2322 and recovery"
            elif focused:
                mode = "in-place Vitest" if args.in_place else "isolated Vitest"
                if args.compile_cache:
                    mode += " with a Node compile cache"
                if args.threads:
                    mode += " and isolated threads"
                if args.native_imports:
                    mode += " using native ESM imports"
                identities = "246" if args.expanded else "six"
                if args.single_file:
                    mode += " on one selected file"
                    identities = "three"
                if args.selected_files:
                    mode += " on " + ("one selected file" if args.selected_files == 1 else "two selected files")
                    mode += " from the 12-file fixture"
                    identities = "three" if args.selected_files == 1 else "six"
                failures = "expected failure"
                if args.repeat_failure:
                    count = "two" if args.repeat_failure == 1 else str(1 + args.repeat_failure)
                    failures = f"{count} expected failures"
                message = f"{mode}, {identities} identities, {failures}, skip, todo and recovery"
                if args.repeat_success:
                    message += ", then " + ("one passing edit" if args.repeat_success == 1
                                            else f"{args.repeat_success} passing edits")
            elif args.variant == "in-place":
                message = "six verified builds, six tests per run and six HTTP checks"
            elif args.variant == "compiler":
                message += ", private compiler restored on edit"
        else:
            report = run(binary, args.compare)
            message = "seven stages, two workers, cleanup and recovery"
        report["elapsed_ms"] = (time.monotonic() - started) * 1000
        if focused or args.compare:
            groups = report["rows"] if focused or not args.app else {k: report[k] for k in ("first", "edited")}
            print(table(groups, report.get("repeat_summary")))
        if args.output:
            workload = "next" if args.app else "workflow"
            if focused:
                workload = "next-types" if args.variant == "types" else "next-tests"
            report.update(schema_version=1, workload=workload,
                          comparison=args.compare, profile="provided" if args.binary
                          else "release" if args.release or args.app else "debug")
            save(args.output, report)
        print(f"PASS  {message} in {report['wall_ms']:.0f} ms "
              f"({report['elapsed_ms']:.0f} ms with setup). Local smoke check only.")
    except (InvalidTrial, OSError, subprocess.SubprocessError, ValueError, KeyError, RuntimeError) as error:
        parser.exit(1, f"FAIL  {error}\n")


if __name__ == "__main__":
    main()
