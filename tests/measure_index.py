"""Measure macOS index updates on disposable trees and check each against a fresh scan."""
import argparse
from contextlib import contextmanager, ExitStack
import filecmp
import json
import os
from pathlib import Path
import re
import select
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

from measure_scheduler import distribution
from measure_workflow import paired_summary

if sys.platform == "darwin":
    from process_usage import _ticks, _tree, usage


VARIANTS = ("baseline", "candidate")
INTERVAL = 0.002


def fixture(root, groups, assets):
    """Each test reaches 28 price files through a barrel of relative imports."""
    for group in range(groups):
        folder = root / f"part-{group:03}"
        folder.mkdir(parents=True)
        exports = []
        for i in range(28):
            (folder / f"price-{i:02}.ts").write_bytes(f"export const price{i} = 100000;\n".encode())
            exports.append(f'export {{ price{i} }} from "./price-{i:02}";\n')
        (folder / "prices.ts").write_text("".join(exports))
        (folder / "prices.test.ts").write_text(
            'import { test, expect } from "vitest";\nimport * as prices from "./prices";\n'
            'test("prices", () => expect(Object.values(prices).every(p => p > 0)).toBe(true));\n')
    if assets:
        (root / "public").mkdir()
        for i in range(256):
            (root / "public" / f"asset-{i:03}.bin").write_bytes(bytes([i]) * 65536)


def sample(process):
    now = _ticks()
    tree = _tree(process.pid)
    if len(tree) != 1 or process.pid not in tree or tree[process.pid].exit:
        raise RuntimeError("Expected one live index process")
    state = tree[process.pid]
    return now, state.user + state.system, state.rss


def observe(process, started, previous, idle=0):
    samples = []
    end = started + (idle or 15)
    initial = previous
    interval = 0.1 if idle else INTERVAL
    while True:
        wait = max(0, min(interval, end - time.monotonic()))
        ready = select.select([process.stdout], [], [], wait)[0]
        current = sample(process)
        # A readiness notification can cut the final interval to microseconds.
        # Keep that endpoint for the whole-operation mean. Use completed waits
        # for extrema, unless the entire operation fits in one interval.
        if not samples or (not ready and wait == interval):
            samples.append(dict(cpu_pct=100 * (current[1] - previous[1]) / (current[0] - previous[0]),
                                rss_bytes=current[2]))
        previous = current
        if ready or time.monotonic() >= end:
            break
    if bool(ready) == bool(idle):
        raise RuntimeError("Unexpected update during idle" if idle else "Index update timed out")
    event = None
    if not idle:
        line = os.read(process.stdout.fileno(), 65536)
        if not line.endswith(b"\n") or line.count(b"\n") != 1:
            raise RuntimeError("Expected exactly one complete index event")
        event = json.loads(line)
    elapsed = (time.monotonic() - started) * 1000
    return event, dict(wall_ms=elapsed, samples=samples,
                       mean_cpu=100 * (current[1] - initial[1]) / (current[0] - initial[0]))


@contextmanager
def listener(binary, root, env):
    start, ticks = time.monotonic(), _ticks()
    with subprocess.Popen([binary, "index", ".", "--watch"], env=env, cwd=root,
                          stdout=subprocess.PIPE, stdin=subprocess.DEVNULL) as process:
        try:
            yield process, observe(process, start, (ticks, 0, 0))
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise


def check(event, expected, generation, parsed):
    if (not re.fullmatch(r"[a-f0-9]{64}", event.get("source_hash", ""))
            or event.get("status") != "ready" or event.get("advisory") is not True
            or event.get("generation") != generation or event.get("parsed") != parsed
            or any(event.get(k) != v for k, v in expected.items())):
        raise RuntimeError(f"Incorrect index result at generation {generation}")
    if "files_read" in event or "bytes_read" in event:
        if not (0 < event.get("files_read", 0) <= expected["files"] and event.get("bytes_read", 0) > 0):
            raise RuntimeError("Missing or invalid content read counters")


def record(row, event):
    data = dict(row, scan_ms=event["scan_us"] / 1000)
    for field in ("files_read", "bytes_read", "capture_us", "diff_us", "graph_us"):
        if field in event:
            data[field] = event[field]
    return data


def full_scans(binaries, roots, env, groups, assets, pairs):
    # Changing the enclosing directory mode invalidates its entire subtree.
    # No module contents change, so the second result must reuse all imports.
    expected = dict(modules=30 * groups, files=30 * groups + 256 * int(assets),
                    changed=[], selection="none", tests=[])
    expected["files_read"] = expected["files"]
    expected["bytes_read"] = sum(p.stat().st_size for p in roots["baseline"].rglob("*") if p.is_file())
    starts, rescans = [], []
    previous = None
    for i in range(pairs):
        start, rescan, initial, updated = {}, {}, set(), set()
        for name in VARIANTS if i % 2 == 0 else VARIANTS[::-1]:
            with listener(binaries[name], roots[name], env) as (process, (event, row)):
                check(event, expected, 1, expected["modules"])
                initial.add(event["source_hash"])
                start[name] = record(row, event)
                before = sample(process)
                started = time.monotonic()
                (roots[name] / "src").chmod(0o750 if i % 2 == 0 else 0o700)
                event, row = observe(process, started, before)
                check(event, expected, 2, 0)
                updated.add(event["source_hash"])
                rescan[name] = record(row, event)
        fresh = json.loads(subprocess.check_output([binaries["baseline"], "index", "."],
                                                   env=env, cwd=roots["baseline"], timeout=30))
        check(fresh, expected, 1, expected["modules"])
        if (len(initial) != 1 or (previous and previous != initial)
                or initial == updated or updated != {fresh["source_hash"]}):
            raise RuntimeError("Unexpected hash after full rescan")
        previous = updated
        starts.append(start)
        rescans.append(rescan)
    return dict(starts=starts, rows=rescans)


def run(binaries, groups, assets, edits, idle, full=False):
    if filecmp.cmp(binaries["baseline"], binaries["candidate"], shallow=False):
        raise ValueError("Both index executables have identical bytes. Rebuild in separate target directories.")
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        base = Path(tmp).resolve()
        roots = {v: base / v for v in VARIANTS}
        source = roots["baseline"] / "src" if full else roots["baseline"]
        fixture(source, groups, assets)
        if full:
            source.chmod(0o700)
        shutil.copytree(roots["baseline"], roots["candidate"])
        env = dict(PATH=os.environ["PATH"], HOME=str(base), NATIVEBUILD_HOME=str(base / "state"))
        if full:
            result = full_scans(binaries, roots, env, groups, assets, edits)
            if (base / "state").exists():
                raise RuntimeError("Index created state")
            return result
        counts = dict(modules=30 * groups, files=30 * groups + 256 * int(assets))
        processes, startup, rest = {}, {}, {}
        hashes = set()
        for name in VARIANTS:
            process, (event, row) = stack.enter_context(listener(binaries[name], roots[name], env))
            check(event, dict(counts, changed=[], selection="none", tests=[]), 1, counts["modules"])
            hashes.add(event["source_hash"])
            processes[name], startup[name] = process, record(row, event)
        if len(hashes) != 1:
            raise RuntimeError("Startup hashes differ")
        if idle:
            for name, process in processes.items():
                previous = sample(process)
                _, rest[name] = observe(process, time.monotonic(), previous, idle)
        rows = []
        changed, tests = set(), set()
        for i in range(1, edits + 1):
            folder = f"part-{(i - 1) % min(6, groups):03}"
            relative = f"{folder}/price-00.ts"
            changed.add(relative)
            tests.add(f"{folder}/prices.test.ts")
            expected = dict(counts, changed=sorted(changed), selection="files", tests=sorted(tests))
            events, pair = {}, {}
            for name in VARIANTS if i % 2 else VARIANTS[::-1]:
                path = roots[name] / relative
                stamp = path.stat()
                stage = base / "edit"
                stage.write_bytes(f"export const price0 = {100000+i};\n".encode())
                os.utime(stage, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                previous = sample(processes[name])
                started = time.monotonic()
                stage.replace(path)
                event, row = observe(processes[name], time.monotonic(), previous)
                check(event, expected, i + 1, 1)
                events[name], pair[name] = event, record(row, event)
            args = [arg for path in sorted(changed) for arg in ("--changed", path)]
            fresh = json.loads(subprocess.check_output([binaries["baseline"], "index", ".", *args],
                                                       env=env, cwd=roots["baseline"], timeout=30))
            check(fresh, expected, 1, counts["modules"])
            digest = fresh["source_hash"]
            if digest in hashes or any(e["source_hash"] != digest for e in events.values()):
                raise RuntimeError("Missing or stale content digest")
            hashes.add(digest)
            rows.append(pair)
        if (base / "state").exists():
            raise RuntimeError("Index created state")
        return dict(startup=startup, idle=rest, rows=rows)


def summarize(pairs):
    summary = {}
    for name in VARIANTS:
        rows = [pair[name] for pair in pairs]
        summary[name] = dict(wall_ms=distribution([r["wall_ms"] for r in rows]),
                             scan_ms=distribution([r["scan_ms"] for r in rows]),
                             usage=usage([s for r in rows for s in r["samples"]]))
        if "bytes_read" in rows[0]:
            summary[name]["median_bytes_read"] = statistics.median(r["bytes_read"] for r in rows)
    delta = [pair["candidate"]["wall_ms"] - pair["baseline"]["wall_ms"] for pair in pairs]
    summary.update(paired_ms=paired_summary(delta), verified_pairs=len(delta), mismatches=0)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--groups", type=int, default=100, choices=(1, 10, 100))
    parser.add_argument("--assets", action="store_true", help="include 16 MiB of static assets")
    parser.add_argument("--edits", type=int, default=24)
    parser.add_argument("--full", action="store_true", help="measure paired launches and full rereads")
    parser.add_argument("--idle", type=int, default=0, help="idle seconds per listener")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if sys.platform != "darwin" or not 2 <= args.edits <= 100 or args.edits % 2 or not 0 <= args.idle <= 300:
        parser.error("Use macOS, 2 to 100 even edits and 0 to 300 idle seconds")
    if args.full and args.idle:
        parser.error("Use --idle with the persistent edit comparison")
    binaries = {name: getattr(args, name).resolve(strict=True) for name in VARIANTS}
    data = run(binaries, args.groups, args.assets, args.edits, args.idle, args.full)
    summary = summarize(data["rows"])
    if args.full:
        summary["startup"] = summarize(data["starts"])
    print(json.dumps(summary, indent=2))
    if args.output:
        with args.output.open("x") as stream:
            json.dump(dict(data, summary=summary, groups=args.groups, assets=args.assets), stream)


if __name__ == "__main__":
    main()
