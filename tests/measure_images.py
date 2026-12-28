"""Opt-in paired image benchmark for the two trusted NativeBuild fixtures.

Build the release CLI first. Use --worker apple, --worker buildkit --socket
/absolute/buildkitd.sock, or --socket /absolute/docker.sock for Docker Buildx.
Only select trusted workers. Builds can use the network, start a VM and populate
shared caches. Keep the seed for reproducibility. Reusing it may warm those edits.
Use --scenario preserved to change content at a fixed size and modification time.
"""
import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
import platform
import random
import re
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

from image_fixture import inspect_fixture
from image_reference import CLI, ROOT, PLATFORM as TARGET

if sys.platform == "darwin":
    from process_usage import measure, usage

PLUGIN = Path("/Applications/Docker.app/Contents/Resources/cli-plugins/docker-buildx")
WORKERS = {"apple": "container", "docker": "docker", "buildkit": "buildctl"}
SCENARIOS = ("edited", "preserved", "warm", "pull", "no-cache")
INTERVAL = 0.1


class BuildFailure(RuntimeError):
    """Public failure details without command arguments or worker output."""


def run(argv, env, samples=None, *, timeout=300):
    if samples is not None and sys.platform == "darwin":
        out = measure(argv, None, env, timeout=timeout, interval=INTERVAL)
        samples.extend(out["samples"])
        code, stdout, stderr, elapsed = (out[k] for k in ("returncode", "stdout", "stderr", "wall_ms"))
    else:
        start = time.monotonic()
        out = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
        elapsed = (time.monotonic() - start) * 1000
        code, stdout, stderr = out.returncode, out.stdout, out.stderr
    if code:
        raise subprocess.CalledProcessError(code, argv[0])
    return stdout.strip(), stderr, elapsed


def reviewed_program(identity):
    """Check the same canonical CLI identity that NativeBuild includes in its approval."""
    cli = identity["cli"]
    path = Path(cli["path"]).resolve(strict=True)
    st = path.stat()
    actual = dict(path=str(path), device=st.st_dev, inode=st.st_ino, size=st.st_size,
                  mtime=list(divmod(st.st_mtime_ns, 10**9)), ctime=list(divmod(st.st_ctime_ns, 10**9)))
    if actual != cli or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Worker executable changed after review")
    return path


def reviewed_apple_home(home, identity):
    """Only address the same per-user store as the approved Apple worker."""
    path = Path(home)
    if not path.is_absolute():
        raise ValueError("Expected an absolute Apple home")
    path = path.resolve(strict=True)
    st = path.stat()
    if not path.is_dir() or dict(path=str(path), device=st.st_dev, inode=st.st_ino) != identity["home"]:
        raise ValueError("Apple home changed after review")
    return str(path)


@dataclass(frozen=True)
class Worker:
    provider: str
    socket: Optional[Path]
    scenario: str

    def __post_init__(self):
        if self.provider not in WORKERS or self.scenario not in SCENARIOS:
            raise ValueError("Unsupported worker or scenario")
        if self.provider == "apple":
            if self.socket is not None:
                raise ValueError("Apple Container takes no socket")
        elif not self.socket or not self.socket.is_absolute() or not self.socket.is_socket():
            raise ValueError("Provide the approved worker's absolute Unix socket")
        else:
            object.__setattr__(self, "socket", self.socket.resolve(strict=True))

    @property
    def policy(self):
        return [f"--{self.scenario}"] if self.scenario in ("pull", "no-cache") else []

    @property
    def flags(self):
        endpoint = ["--socket", self.socket] if self.socket else []
        return ["--mode", "auto", "--target", "runtime", "--worker", self.provider, *endpoint, *self.policy]

    def review(self, source, env):
        raw, _, _ = run([CLI, "explain", source, TARGET, *self.flags], env)
        plan = json.loads(raw)
        expected = dict(mode="auto", worker=self.provider, socket=str(self.socket) if self.socket else None,
                        platform=TARGET, target="runtime", reachable_stages=["build", "runtime"],
                        pull=self.scenario == "pull", no_cache=self.scenario == "no-cache", blocked=None)
        if (any(plan[key] != value for key, value in expected.items())
                or not re.fullmatch("[0-9a-f]{64}", plan["approval"] or "")):
            raise ValueError("Fixture build does not match the requested route")
        identity = plan["worker_identity"]
        if not identity["cli"]:
            raise ValueError(f"Missing approved {WORKERS[self.provider]} executable")
        if self.provider == "apple" and identity.get("export_method") != "apple-tag-save-v1":
            raise ValueError("Rebuild the release CLI to compare the same Apple export method")
        if self.provider == "buildkit" and identity.get("local_inputs") != "approval-scoped-v1":
            raise ValueError("Rebuild the release CLI to compare the same BuildKit input policy")
        if self.socket and (not self.socket.is_socket() or not identity["socket"]
                            or Path(identity["socket"]["path"]) != self.socket):
            raise ValueError("Missing or unexpected worker socket")
        return plan

    def direct(self, program, source, work, approval=None):
        export = ["--output", f"type=oci,dest={work / 'image.tar'}"]
        settings = ["--platform", TARGET, "--progress", "plain"]
        if self.provider == "apple":
            tag = f"localhost/nativebuild:{secrets.token_hex(16)}"
            return [program, "build", *settings, "--tag", tag, "--target", "runtime", *self.policy, source]
        endpoint = f"unix://{self.socket}"
        metadata = ["--metadata-file", work / "metadata.json"]
        if self.provider == "docker":
            return [program, "--host", endpoint, "buildx", "build", "--builder", "default",
                    "--provenance=false", *settings, *export, "--target", "runtime", *metadata, *self.policy, source]
        policy = ["--opt", "image-resolve-mode=pull"] if self.scenario == "pull" else self.policy
        if not re.fullmatch("[0-9a-f]{64}", approval or ""):
            raise ValueError("Missing approval for BuildKit local inputs")
        rules, inputs = [], []
        for name in ("context", "dockerfile"):
            key = f"direct-{name}-{approval[:32]}"
            inputs.extend(["--local", f"{key}={source}"])
            rules.append(dict(action="CONVERT", selector=dict(identifier=f"local://{name}"),
                              updates=dict(identifier=f"local://{key}")))
        path = work / "source-policy.json"
        path.write_text(json.dumps(dict(rules=rules)))
        return [program, "--addr", endpoint, "build", "--frontend", "dockerfile.v0",
                *inputs, "--source-policy-file", path,
                "--opt", f"platform={TARGET}", "--opt", "target=runtime", *export,
                *metadata, "--progress", "plain", *policy]


def buildkit_platforms(program, socket, env):
    template = r'{{range .}}{{range .Platforms}}{{printf "%s/%s\n" .OS .Architecture}}{{end}}{{end}}'
    command = [program, "--addr", f"unix://{socket}", "debug", "workers", "--format", template]
    output, _, _ = run(command, env, timeout=15)
    platforms = sorted(set(output.splitlines()))
    if TARGET not in platforms:
        raise ValueError("BuildKit worker does not advertise the requested platform")
    return platforms


def apple_export(cmd, output, env, invoke):
    tag = cmd[cmd.index("--tag") + 1]
    save = [cmd[0], "image", "save", "--platform", TARGET, "--output", output, tag]
    delete = [cmd[0], "image", "delete", "--force", tag]
    failure = None
    try:
        stdout, logs, build_ms = invoke("export", cmd, env)
        if os.path.lexists(output):
            raise ValueError("Unexpected archive before Apple image save")
        _, _, save_ms = invoke("save", save, env)
    except BuildFailure as error:
        failure = error
        raise
    finally:
        try:
            _, _, cleanup_ms = invoke("cleanup", delete, env)
        except BuildFailure as error:
            if failure is not None:
                raise BuildFailure(f"{failure}. {error}") from None
            raise
    return stdout, logs, build_ms + save_ms + cleanup_ms


def cache(log):
    # Plain progress labels executable build steps by vertex ID. Ignore FROM and exporter work.
    steps = set(re.findall(r"^#(\d+) +\[[^\]]*\d+/\d+\] +(?!FROM )\w+", log, re.M))
    hits = steps.intersection(re.findall(r"^#(\d+) +CACHED\b", log, re.M))
    done = steps.intersection(re.findall(r"^#(\d+) +DONE\b", log, re.M))
    if not steps or hits | done != steps:
        return None
    return {"hits": len(hits), "apparent_misses": len(done - hits)}


def foreground(samples):
    return dict(sample_count=len(samples), **usage(samples)) if samples else None


def context_transfers(log):
    # BuildKit uses the rewritten source name in its progress labels.
    # Keep only byte counts. The label includes part of the approval digest.
    return re.findall(r"transferring (?:context|(?:direct|nb)-context-[0-9a-f]{32}): "
                      r"([0-9.]+[kMGT]?B) (?:[0-9.]+s )?done\b", log)


def build(side, worker, source, plan, work, env, pooled):
    samples = []

    def invoke(phase, command, environment):
        try:
            if side == "direct" and phase in ("save", "cleanup"):
                reviewed_program(plan["worker_identity"])
            if worker.provider == "apple" and phase in ("export", "save", "cleanup"):
                environment = dict(environment, HOME=reviewed_apple_home(env["HOME"], plan["worker_identity"]))
            return run(command, environment, samples, timeout=10 if phase == "cleanup" else 300)
        except subprocess.CalledProcessError as error:
            status = error.returncode
        except subprocess.TimeoutExpired:
            status = "timeout"
        except OSError:
            status = "unavailable"
        raise BuildFailure(f"fixture={source.name} worker={worker.provider} scenario={worker.scenario} "
                           f"side={side} phase={phase} exit={status}")

    if side == "direct":
        output = work / "image.tar"
        program = reviewed_program(plan["worker_identity"])
        cmd = worker.direct(program, source, work, plan["approval"])
        direct_env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=env["HOME"],
                          DOCKER_CONFIG=env["DOCKER_CONFIG"])
        if worker.provider == "apple":
            stdout, logs, export = apple_export(cmd, output, direct_env, invoke)
            if output.is_symlink() or not output.is_file():
                raise ValueError("Expected a regular Apple OCI archive")
        else:
            stdout, logs, export = invoke("export", cmd, direct_env)
        logs += "\n" + stdout
        info, _, verification = invoke("verify-image", [CLI, "verify-image", output, TARGET], env)
        checked = json.loads(info)
        digest = checked["manifest_digest"]
        if worker.provider != "apple":
            metadata = json.loads((work / "metadata.json").read_bytes())
            if metadata["containerimage.digest"] != checked["root_digest"]:
                raise ValueError("Worker metadata disagrees with the verified export")
        result = dict(export_ms=export, verify_ms=verification, verified_ms=export + verification)
    else:
        output = work / "layout"
        cmd = [CLI, "build", source, TARGET, output, *worker.flags, "--approve", plan["approval"]]
        digest, logs, elapsed = invoke("build", cmd, env)
        result = dict(verified_ms=elapsed)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Expected a manifest digest")
    if output.is_dir():
        result["layout_bytes"] = sum(p.stat().st_size for p in output.rglob("*") if p.is_file())
    else:
        result["archive_bytes"] = output.stat().st_size
    if pooled is not None:
        pooled[side].extend(samples)
    transferred = context_transfers(logs)
    return dict(result, manifest_digest=digest, cache=cache(logs), context_transfers=transferred,
                fixture_digest=inspect_fixture(output, source, digest), foreground=foreground(samples))


def median(rows, side, metric, first=False):
    numbers = [r[side][metric] for r in rows if not first or r["first"] == side]
    return statistics.median(numbers) if numbers else None


def distribution(rows, side):
    values = sorted(r[side]["verified_ms"] for r in rows)
    return dict(low=values[0], median=statistics.median(values), peak=values[-1],
                p95=values[math.ceil(0.95 * len(values)) - 1] if len(values) >= 20 else None)


def host_memory():
    if sys.platform == "darwin":
        data = subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level",
                                        "vm.swapusage"], text=True, timeout=5).splitlines()
        return dict(pressure_level=int(data[0]), swap=data[1])


def write_edit(target, original, seed, trial, *, preserve):
    data = original + f"\n// NativeBuild {seed:016x} {trial:06d}\n".encode()
    if preserve:
        before = target.stat()
        if trial and len(data) != before.st_size:
            raise ValueError("Expected fixed-width edits")
    target.write_bytes(data)
    if preserve:
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        if target.stat().st_mtime_ns != before.st_mtime_ns:
            raise ValueError("Edited source timestamp changed")


def compare(name, edit, args, worker, home, env, rng, identity):
    starts = ["direct", "native"] * (args.runs // 2)
    if args.runs % 2:
        starts.append(rng.choice(["direct", "native"]))
    rng.shuffle(starts)
    rows = []
    source = home / name
    # Keep one private context per fixture, restricted to the reviewed transfer list.
    fixture = ROOT / "fixtures" / name
    review = worker.review(fixture, env)
    if review["worker_identity"] != identity:
        raise ValueError("Worker changed since preflight")
    for filename in review["context"]["files"]:
        target = source / filename
        target.parent.mkdir(exist_ok=True, parents=True)
        shutil.copy2(fixture / filename, target)
    for folder in source.rglob("*"):
        if folder.is_dir():
            shutil.copystat(fixture / folder.relative_to(source), folder)
    target = source / edit
    original = target.read_bytes()
    preserved = worker.scenario == "preserved"
    edited = preserved or worker.scenario == "edited"
    seen_approvals, seen_digests = set(), set()
    if preserved:
        # Check the copied inputs before adding a fixed-width sentinel to the initial pair.
        baseline = worker.review(source, env)
        if baseline["worker_identity"] != identity or baseline["context"] != review["context"]:
            raise ValueError("Worker or initial fixture changed")
        seen_approvals.add(baseline["approval"])
        seen_digests.add(baseline["context"]["digest"])
    pooled = {"direct": [], "native": []}
    before = host_memory()
    for trial, first in enumerate(["direct", *starts]):
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            work = Path(tmp)
            if preserved or (edited and trial):
                write_edit(target, original, args.seed, trial, preserve=preserved)
            plan = worker.review(source, env)
            ctx = plan["context"]
            if plan["worker_identity"] != identity or (not trial and not preserved and ctx != review["context"]):
                raise ValueError("Worker or initial fixture changed")
            if edited and (plan["approval"] in seen_approvals or ctx["digest"] in seen_digests):
                raise ValueError("Expected fresh approval and context digest for every edit")
            seen_approvals.add(plan["approval"])
            seen_digests.add(ctx["digest"])
            row = dict(first=first, source_digest=ctx["digest"], context_bytes=ctx["bytes"],
                       files=len(ctx["files"]))
            for side in [first, "native" if first == "direct" else "direct"]:
                row[side] = build(side, worker, source, plan, work, env, pooled if trial else None)
                if worker.review(source, env) != plan:
                    raise ValueError("Worker or source changed during a pair")
            row["same_digest"] = row["direct"]["manifest_digest"] == row["native"]["manifest_digest"]
            if row["direct"]["fixture_digest"] != row["native"]["fixture_digest"]:
                raise ValueError("Fixture runtime settings or assets differ between routes")
            rows.append(row)
    if not edited and len(seen_digests) != 1:
        raise ValueError("Context digests disagree with the scenario")
    initial = rows.pop(0)
    direct = median(rows, "direct", "verified_ms")
    native = median(rows, "native", "verified_ms")
    overhead = 100 * (native / direct - 1)
    target_runs = 20 if worker.scenario == "warm" else 5
    return dict(fixture=name, worker=worker.provider, scenario=worker.scenario, runs=len(rows),
                host_before=before, host_after=host_memory(), guest_memory_bytes=None, vm_startup_ms=None,
                foreground={side: foreground(data) for side, data in pooled.items()},
                direct_export_ms=median(rows, "direct", "export_ms"),
                direct_verified_ms=direct, native_verified_ms=native,
                verified_overhead_pct=round(overhead, 2), investigate=overhead > 5,
                sample_size_sufficient=len(rows) >= target_runs,
                direct_first_verified_ms=median(rows, "direct", "verified_ms", True),
                native_first_verified_ms=median(rows, "native", "verified_ms", True),
                verified_ms={side: distribution(rows, side) for side in ("direct", "native")},
                digest_mismatches=sum(not r["same_digest"] for r in rows),
                initial_pair=initial, samples=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", choices=WORKERS, default="docker")
    parser.add_argument("--socket", type=Path)
    parser.add_argument("--scenario", choices=SCENARIOS, default="edited")
    parser.add_argument("--runs", type=int, default=6)
    parser.add_argument("--seed", type=int, default=secrets.randbits(64))
    args = parser.parse_args()
    try:
        worker = Worker(args.worker, args.socket, args.scenario)
    except ValueError as exc:
        parser.error(str(exc))
    if args.runs < 1:
        parser.error("Provide positive --runs")
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp).resolve()
        config = home / "client"
        config.mkdir()
        if worker.provider == "docker" and PLUGIN.is_file():
            plugins = config / "cli-plugins"
            plugins.mkdir()
            (plugins / PLUGIN.name).symlink_to(PLUGIN)
        env = dict(PATH=os.environ["PATH"], HOME=os.environ["HOME"] if args.worker == "apple" else tmp,
                   DOCKER_CONFIG=str(config), NATIVEBUILD_HOME=str(home / "state"))
        plan = worker.review(ROOT / "fixtures/sqlite-web", env)
        identity = plan["worker_identity"]
        program = reviewed_program(identity)
        info = dict(worker=args.worker, scenario=args.scenario, seed=args.seed, platform=TARGET,
                    host=platform.machine(), python=platform.python_version(),
                    worker_identity=hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
                    worker_memory_limit_bytes=None, nativebuild=run([CLI, "--version"], env)[0],
                    interval_ms=1000 * INTERVAL if sys.platform == "darwin" else None,
                    notes="First direct-led pair recorded separately. Cold state and VM startup unverified. "
                          "Shared caches favor the second builder. Digest differences may reflect timestamps. "
                          "Foreground CPU uses 100% per core. RSS may double count shared pages. Short peaks, "
                          "background services and VMs may be missed. Independent fixture checks are untimed.")
        if args.worker == "docker":
            docker = [program, "--host", f"unix://{worker.socket}"]
            info.update(worker_memory_limit_bytes=int(run(docker + ["info", "--format", "{{.MemTotal}}"], env)[0]),
                        docker=run(docker + ["version", "--format", "{{.Client.Version}} / {{.Server.Version}}"], env)[0],
                        buildx=run(docker + ["buildx", "version"], env)[0])
        else:
            info["client_version"] = run([program, "--version"], env)[0]
            if worker.provider == "buildkit":
                info["worker_platforms"] = buildkit_platforms(program, worker.socket, env)
            else:
                info["export_method"] = identity["export_method"]
        print(json.dumps(info), flush=True)
        rng = random.Random(args.seed)
        for name, edit in [("sqlite-web", "app.js"), ("postgres-suite", "total.mjs")]:
            result = compare(name, edit, args, worker, home, env, rng, identity)
            print(json.dumps(result), flush=True)


if __name__ == "__main__":
    try:
        main()
    except BuildFailure as error:
        sys.exit(f"Image benchmark incomplete. {error}")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        sys.exit(f"Image benchmark incomplete. {type(error).__name__}")
