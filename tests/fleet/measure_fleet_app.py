"""Verify the bundled Next.js application on one Mac or compare three independent copies."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time

import app_bundle
import app_worker
import measure


class AppSession(measure.Session):
    application = True

    def availability(self, expected):
        """A stalled or unreachable peer can be dropped before sending any jobs."""
        try:
            return self.probe_application(expected)
        except TimeoutError:
            if self.process is None or self.ready:
                raise
            # Closing the input lets a worker already waiting for start unwind.
            try:
                self.process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                self.process.communicate(timeout=5)
            self.process = None
            return None
        except (ConnectionError, measure.WorkerDisconnected):
            process = self.process
            if process is not None and not self.ready and process.wait(timeout=1) == 255:
                process.stdin.close()
                process.stdout.close()
                self.process = None
                return None
            raise

    def probe_dependencies(self):
        started = time.monotonic()
        self.pending = True
        reply = self.exchange(b"dependencies\n", app_worker.TRANSFER_SECONDS)
        self.pending = False
        elapsed = measure.elapsed(started)
        if (type(reply) is not dict or set(reply) != {"dependencies", "hit", "cache_ms", "restore_ms"}
                or reply["dependencies"] != app_bundle.DEPENDENCIES_SHA256
                or type(reply["hit"]) is not bool
                or any(type(reply[k]) not in (int, float) or not 0 <= reply[k] <= elapsed + 1
                       for k in ("cache_ms", "restore_ms"))
                or reply["cache_ms"] + reply["restore_ms"] > elapsed + 1
                or (not reply["hit"] and reply["restore_ms"] != 0)):
            raise ValueError("Invalid dependency inventory")
        return dict(hit=reply["hit"], cache_ms=reply["cache_ms"],
                    restore_ms=reply["restore_ms"], elapsed_ms=elapsed)

    def upload(self, path):
        started = time.monotonic()
        deadline = started + app_worker.TRANSFER_SECONDS
        size = path.stat().st_size
        if not 0 < size <= app_bundle.MAX_COMPRESSED:
            raise ValueError("Invalid application size")
        self.pending = True
        self.write(f"app {size}\n".encode(), deadline)
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                self.write(chunk, deadline)
        reply = self.exchange(digest.hexdigest().encode(), deadline - time.monotonic())
        self.pending = False
        elapsed = measure.elapsed(started)
        if (type(reply) is not dict or set(reply) != {"payload", "restore_ms"}
                or reply["payload"] != digest.hexdigest()
                or type(reply["restore_ms"]) not in (int, float)
                or not 0 <= reply["restore_ms"] <= elapsed + 1):
            raise ValueError("Worker rejected application")
        return dict(transfer_and_restore_ms=elapsed, restore_ms=reply["restore_ms"])

    def verify(self, command):
        return app_worker.verify_batch(self, command)


def trial(sessions, route):
    # The control runs the same three independent workflows concurrently.
    if route == "local":
        calls = [(sessions[0].verify, b"three\n")]
    elif route == "distributed" and len(sessions) == 3:
        calls = [(s.verify, b"one\n") for s in sessions]
    elif route == "check" and len(sessions) == 1:
        calls = [(sessions[0].verify, b"one\n")]
    else:
        raise ValueError("Invalid application route")
    started = time.monotonic()
    hosts = measure.parallel(calls)
    return dict(wall_ms=measure.elapsed(started), hosts=hosts)


def provision_dependencies(sessions, path, report):
    probes = measure.parallel([(s.probe_dependencies,) for s in sessions])
    missing = [i for i, p in enumerate(probes) if not p["hit"]]
    uploads = [dict(transfer_and_restore_ms=p["elapsed_ms"], restore_ms=p["restore_ms"])
               for p in probes]
    size = pack_ms = 0
    if missing:
        # Verify one complete staging file before any missing worker receives it.
        started = time.monotonic()
        with path.open("xb") as stream:
            app_bundle.write_dependencies(stream)
        size = path.stat().st_size
        pack_ms = measure.elapsed(started)
        replies = measure.parallel([(sessions[i].upload, path) for i in missing])
        for i, reply in zip(missing, replies):
            uploads[i]["transfer_and_restore_ms"] += reply["transfer_and_restore_ms"]
            uploads[i]["restore_ms"] = reply["restore_ms"]
    report.update(app_bytes=size, app_pack_ms=pack_ms, uploads=uploads,
                  dependency_cache=dict(hits=[p["hit"] for p in probes],
                                        sent_bytes=[0 if p["hit"] else size for p in probes],
                                        cache_ms=[p["cache_ms"] for p in probes],
                                        probe_ms=[p["elapsed_ms"] for p in probes]))


def compare(targets, rounds=1, runtime_cache=False, dependency_cache=False):
    if (type(rounds) is not int or rounds not in (1, 2)
            or len(targets) not in (0, 2) or (not targets and rounds != 1)
            or len({measure.host(t).split("@")[1] for t in targets}) != len(targets)):
        raise ValueError("Use loopback once or two distinct trusted peers")
    started = time.monotonic()
    sessions = [AppSession(t) for t in (None, *targets)]
    report = dict(transport="ssh" if targets else "loopback", node=measure.VERSION, rounds=[])
    with tempfile.TemporaryDirectory(prefix="nb-app-bundle-") as directory:
        path = Path(directory) / "app.gz"
        if dependency_cache:
            # Check before connecting, then ship the reviewed bytes in the small bootstrap.
            app_bundle.reviewed_sources()
            for session in sessions:
                session.dependency_cache = True
        else:
            with path.open("xb") as stream:
                app_bundle.write(stream)
            report.update(app_bytes=path.stat().st_size, app_pack_ms=measure.elapsed(started))
        try:
            provision = measure.provision_cached if runtime_cache else measure.provision
            report["runtime"] = provision(sessions)
            if dependency_cache:
                provision_dependencies(sessions, path, report)
            else:
                report["uploads"] = measure.parallel([(s.upload, path) for s in sessions])
            report["setup_ms"] = measure.elapsed(started)
            for i in range(rounds):
                order = ("local", "distributed") if targets else ("check",)
                if i % 2:
                    order = order[::-1]
                report["rounds"].append({route: trial(sessions, route) for route in order})
        finally:
            cleanup = time.monotonic()
            measure.parallel([(s.close,) for s in sessions])
    report.update(cleanup_ms=measure.elapsed(cleanup), elapsed_ms=measure.elapsed(started))
    if targets:
        warm = sum(r["local"]["wall_ms"] - r["distributed"]["wall_ms"] for r in report["rounds"])
        report.update(warm_saving_ms=warm, net_saving_ms=warm - report["setup_ms"] - report["cleanup_ms"])
    return report


def _admit_peers(peers, local, report):
    import app_plan

    gate = report["admission"]
    forced = gate["mode"] == "fleet"
    started = time.monotonic()
    expected = measure.identities(measure.ROOT)
    calls = [(p.availability, expected) for p in peers]
    ready_ms, *inventories = measure.parallel([(local.start,), *calls])
    report["local_ready_ms"] = ready_ms
    gate["probe_ms"] = measure.elapsed(started)
    gate["peers"] = inventories
    if None in inventories:
        if forced:
            raise ValueError("Required SSH connection unavailable")
        return "unavailable"
    check = app_plan.peers(gate, inventories, gate["probe_ms"], local_ready_ms=ready_ms)
    gate["peer_decision"] = check
    if any(p["missing"] for p in inventories):
        if forced:
            raise ValueError("Missing cached runtime")
        return "runtime-miss"
    if not forced and not check["connect"]:
        return check["reason"]

    # Send the fixed runner and reviewed sources only. A cache miss never
    # authorizes a tool or dependency transfer in a standalone run.
    report["runner"] = measure.provision(peers, missing=())
    probes = measure.parallel([(p.probe_dependencies,) for p in peers])
    report["dependencies"] = probes
    if not all(p["hit"] for p in probes):
        if forced:
            raise ValueError("Missing cached dependencies")
        return "dependency-miss"
    return None


def standalone(targets, rounds=1, runtime_cache=False, dependency_cache=False, admission="auto"):
    """Run exactly one placement, without consulting either comparison route."""
    import app_local
    import app_plan

    if (admission not in ("auto", "local", "fleet")
            or type(rounds) is not int or rounds not in (1, 2)
            or type(runtime_cache) is not bool or type(dependency_cache) is not bool
            or len(targets) not in ((0, 2) if admission == "local" else (2,))
            or len({measure.host(t).split("@")[1] for t in targets}) != len(targets)):
        raise ValueError("Invalid standalone application request")
    cached = runtime_cache and dependency_cache
    if admission == "fleet" and not cached:
        raise ValueError("Fleet control requires both caches")

    started = time.monotonic()
    app_bundle.reviewed_sources()
    gate = app_plan.initial(rounds, cached, measure.local_capacity)
    contact = admission == "fleet" or (admission == "auto" and gate["connect"])
    gate.update(mode=admission, contacted=contact, elapsed_ms=measure.elapsed(started))
    report = dict(admission=gate, node=measure.VERSION, rounds=[], jobs=3 * rounds)
    local = app_local.LocalAppSession()
    sessions = [local]
    try:
        if contact:
            peers = [AppSession(t) for t in targets]
            for peer in peers:
                peer.dependency_cache = peer.admission_probe = True
                if admission == "auto":
                    # Bound speculative SSH work even when a host is offline.
                    peer.inventory_timeout = min(5, gate["saving_ms"] / 1000)
            sessions.extend(peers)
            declined = _admit_peers(peers, local, report)
            if declined is not None:
                # Close rejected workers before the first local job. From the
                # first dispatch onward a failure is terminal, never a retry.
                gate["fallback"] = declined
                sessions = [local]
                measure.parallel([(peer.close,) for peer in peers])
        else:
            report["local_ready_ms"] = local.start()
        route = "local" if len(sessions) == 1 else "distributed"
        report.update(route=route, setup_ms=measure.elapsed(started))
        for _ in range(rounds):
            report["rounds"].append(trial(sessions, route))
    finally:
        cleanup = time.monotonic()
        measure.parallel([(s.close,) for s in sessions])
    report.update(cleanup_ms=measure.elapsed(cleanup), elapsed_ms=measure.elapsed(started))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--host", type=measure.host, action="append", metavar="USER@IP",
                       help="Specify twice for two trusted Macs with known SSH host keys")
    scope.add_argument("--loopback", action="store_true", help="Check one disposable local worker")
    parser.add_argument("--runtime-cache", action="store_true",
                        help="Reuse only verified Node and NativeBuild executables on each Mac")
    parser.add_argument("--dependency-cache", action="store_true",
                        help="Keep one verified node_modules archive per Mac (about 398 MiB)")
    parser.add_argument("--rounds", type=int, default=1, choices=(1, 2),
                        help="Run one or two batches per route, reversing order in comparisons")
    parser.add_argument("--admission", choices=("auto", "local", "fleet"),
                        help="Run only the selected placement. Remote jobs require both caches warm.")
    args = parser.parse_args()
    if not args.host and not args.loopback and args.admission != "local":
        parser.error("Choose two trusted peers, --loopback or --admission local")
    if args.host and (len(args.host) != 2 or len({t.split("@")[1] for t in args.host}) != 2):
        parser.error("Choose two distinct trusted peers")
    if args.loopback and (args.rounds != 1 or args.admission):
        parser.error("Loopback checks one worker once")
    if args.admission == "fleet" and not (args.runtime_cache and args.dependency_cache):
        parser.error("--admission fleet requires --runtime-cache and --dependency-cache")
    try:
        options = (args.host or [], args.rounds, args.runtime_cache, args.dependency_cache)
        report = standalone(*options, admission=args.admission) if args.admission else compare(*options)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError):
        parser.exit(1, "Application trial invalid. Check pinned tools, offline app, SSH and cleanup.\n")
    print(json.dumps(report, allow_nan=False))


if __name__ == "__main__":
    main()
