"""Opt-in paired smoke timing on macOS. Creates VMs and temporary local image tags.

Only the two trusted fixtures are built, each with the in-guest isolation probe.
Both routes start from the same verified local layout. Build and review are untimed.
"""
import argparse
import io
import json
import math
from pathlib import Path
import secrets
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

import check_container_run as smoke
from measure_images import Worker, reviewed_apple_home, reviewed_program

if sys.platform == "darwin":
    from process_usage import measure, usage


def repackage(layout, archive, tag):
    # The fixture verifier already checked the complete single-platform layout.
    # Retain no original names or Docker compatibility manifest in the import.
    desc, = json.loads((layout / "index.json").read_bytes())["manifests"]
    desc["annotations"] = {"org.opencontainers.image.ref.name": tag}
    index = json.dumps({"schemaVersion": 2, "manifests": [desc]}).encode()
    with tarfile.open(archive, "x", format=tarfile.USTAR_FORMAT) as tar:
        tar.add(layout / "oci-layout", arcname="oci-layout")
        tar.add(layout / "blobs", arcname="blobs")
        header = tarfile.TarInfo("index.json")
        header.size = len(index)
        tar.addfile(header, io.BytesIO(index))


def direct(call, layout, digest, env, identity):
    # Use the same CLI and per-user service as the approved runtime.
    def apple(*args, guest=False):
        home = reviewed_apple_home(env["HOME"], identity)
        tool = reviewed_program(identity)
        return call([tool, *args], dict(HOME=home, PATH="/usr/bin:/bin:/usr/sbin:/sbin"), guest)

    verified = json.loads(call([smoke.CLI, "verify-image", layout, smoke.TARGET], env))
    if verified["manifest_digest"] != digest:
        raise smoke.Failure("Direct fixture digest changed")
    tag = "localhost/nativebuild:" + secrets.token_hex(16)

    def verify_import():
        item, = json.loads(apple("image", "inspect", tag))
        variant, = item["variants"]
        if item["configuration"]["name"] != tag or variant["digest"] != digest:
            raise smoke.Failure("Unexpected direct image identity")

    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / "image.tar"
        repackage(layout, archive, tag)
        apple("image", "load", "--input", archive)
        try:
            verify_import()
            return apple("run", "--rm", "--platform", smoke.TARGET, "--uid", "1000", "--gid", "1000",
                         "--cpus", "2", "--memory", "2048M", "--network", "none", "--no-dns",
                         "--read-only", "--cap-drop", "ALL", "--tmpfs", "/tmp:rw,mode=1777",
                         "--tmpfs", "/data:rw,mode=1777", tag, guest=True)
        finally:
            verify_import()
            apple("image", "delete", tag)


def trial(side, name, layout, digest, env, plan):
    samples, missed, unsampled = [], 0, 0
    report_ms = None
    observed = bytearray()

    def call(command, environment, guest=False):
        nonlocal missed, unsampled
        offset = (time.monotonic() - started) * 1000

        def observe(stream, chunk, elapsed):
            nonlocal report_ms
            if stream == "stdout" and report_ms is None:
                observed.extend(chunk)
                if b'"ok":true' in observed:
                    report_ms = offset + elapsed

        result = measure(command, None, environment, timeout=520, interval=.1,
                         observe=observe if guest else None)
        samples.extend(result["samples"])
        missed += result["missed_samples"]
        unsampled += not result["samples"]
        if result["returncode"]:
            raise smoke.Failure(f"{side} {command[1]} exited with code {result['returncode']}")
        return result["stdout"].strip()

    started = time.monotonic()
    if side == "direct":
        output = direct(call, layout, digest, env, plan["runtime_identity"])
    else:
        output = call([smoke.CLI, "container", "run", f"{layout}@{digest}", "--runtime", "apple",
                       "--approve", plan["approval"]], env, True)
    wall = (time.monotonic() - started) * 1000
    lines = output.splitlines()
    if (report_ms is None or lines.count(smoke.PROBE_OK) != 1
            or json.loads(lines[-1]) != smoke.expected_report(name)):
        raise smoke.Failure("Missing isolation check or invalid guest report")
    return dict(report_ms=report_ms, wall_ms=wall, sample_count=len(samples), missed_samples=missed,
                unsampled_commands=unsampled, usage=usage(samples) if samples else None)


def compare(name, layout, digest, env, pairs):
    def review():
        return json.loads(smoke.invoke(["container", "plan", f"{layout}@{digest}", "--runtime", "apple"], env))

    plan = review()
    if plan["manifest_digest"] != digest or plan["runtime"] != "apple" or plan["platform"] != smoke.TARGET:
        raise smoke.Failure("Unexpected runtime plan")
    order = ["direct", "native"]
    rows = []
    for _ in range(pairs):
        row = dict(first=order[0])
        for side in order:
            row[side] = trial(side, name, layout, digest, env, plan)
            if review() != plan:
                raise smoke.Failure("Image or runtime changed")
        rows.append(row)
        order.reverse()
    summary = {}
    for side in order:
        durations = sorted(r[side]["report_ms"] for r in rows)
        summary[side] = dict(median_ms=statistics.median(durations),
                             p95_ms=durations[math.ceil(.95 * pairs) - 1] if pairs >= 20 else None)
    return dict(fixture=name, pairs=pairs, interval_ms=100, report=summary, rows=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=["apple"], required=True)
    parser.add_argument("--pairs", type=int, default=2)
    args = parser.parse_args()
    if sys.platform != "darwin" or args.pairs < 2 or args.pairs % 2:
        parser.error("Use an even number of pairs on macOS, at least two")
    try:
        worker = Worker(args.worker, None, "warm")
        for name in smoke.FIXTURES:
            with tempfile.TemporaryDirectory() as tmp:
                case, layout, digest, env, error = next(smoke.builds(name, worker, Path(tmp).resolve()))
                if case != "healthy" or error:
                    raise smoke.Failure("Expected healthy fixture")
                print(json.dumps(compare(name, layout, digest, env, args.pairs)), flush=True)
    except smoke.Failure as exc:
        sys.exit(str(exc))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Runtime comparison incomplete ({type(exc).__name__})")


if __name__ == "__main__":
    main()
