"""Time selected local application tests or rehearse the fixed public groups on three Macs."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import time

import app_bundle
import measure
from measure_fleet_app import AppSession
import project_public
import project_runner


class Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"Specify {option_string} only once")
        setattr(namespace, self.dest, values)


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--project", type=Path, action=Once, help="Local disposable checkout only")
    scope.add_argument("--public", action="store_true", help="Bundled 12-file public suite only")
    parser.add_argument("--approve", action=Once, help="Reviewed test-files digest or - to read it from stdin")
    parser.add_argument("--file", action="append", help="One literal relative test path, repeat per file")
    parser.add_argument("--shards", type=int, choices=(1, 3), action=Once, help="Local groups (default 1)")
    parser.add_argument("--workers", type=int, choices=range(1, 5), action=Once, help="Workers per group (default 2)")
    parser.add_argument("--stage-timings", action="store_true",
                        help="Measure preparation, execution and cleanup on local project tasks")
    parser.add_argument("--admission", choices=("local", "fleet"), action=Once)
    parser.add_argument("--host", type=measure.host, action="append", metavar="USER@IP")
    parser.add_argument("--runtime-cache", action="store_true")
    parser.add_argument("--dependency-cache", action="store_true")
    args = parser.parse_args(argv)
    remote = args.host or args.runtime_cache or args.dependency_cache
    if args.project is not None:
        if remote or args.admission:
            parser.error("Project selections run only on this computer")
        if not args.file or not re.fullmatch(r"[a-f0-9]{64}|-", args.approve or ""):
            parser.error("Provide --file and a reviewed --approve digest or -")
        args.shards = args.shards or 1
        args.workers = args.workers or project_runner.WORKERS
    else:
        if args.stage_timings or any(value is not None for value in (args.file, args.approve, args.shards, args.workers)):
            parser.error("Public test groups have a fixed selection and worker count")
        args.admission = args.admission or "local"
        if args.admission == "fleet":
            if (not args.runtime_cache or not args.dependency_cache or len(args.host or []) != 2
                    or len({host.split("@")[1] for host in args.host}) != 2):
                parser.error("Fleet requires both cache flags and two distinct trusted peers")
        elif remote:
            parser.error("Only --public --admission fleet accepts peers and caches")
    return args


def remote_group(peer, index):
    start = time.monotonic()
    peer.pending = True
    reply = peer.exchange(f"shard {index}\n".encode(), 480)
    peer.pending = False
    report = project_public.validate(reply, (index,))
    if report["inspection"]["wall_ms"] + report["test_ms"] > measure.elapsed(start) + 1:
        raise ValueError("Remote measurements exceed dispatch time")
    return report


def fleet(binary, node, source, targets):
    """Require both warm peers before dispatch. Never replay a partial run."""
    peers = [AppSession(target) for target in targets]
    for peer in peers:
        peer.public_shards = peer.dependency_cache = peer.admission_probe = True
    try:
        started = time.monotonic()
        expected = measure.identities(measure.ROOT)
        inventories = measure.parallel([(peer.availability, expected) for peer in peers])
        probe_ms = measure.elapsed(started)
        if any(row is None or row["missing"] for row in inventories):
            raise ValueError("Both trusted peers must have the verified runtime")
        runner = measure.provision(peers, missing=())
        dependencies = measure.parallel([(peer.probe_dependencies,) for peer in peers])
        if not all(row["hit"] for row in dependencies):
            raise ValueError("Both trusted peers must have the verified dependency archive")
        started = time.monotonic()
        hosts = measure.parallel([(project_public.run, binary, node, source, (0,)),
                                  (remote_group, peers[0], 1), (remote_group, peers[1], 2)])
        report = dict(probe_ms=probe_ms, runner=runner, dependencies=dependencies,
                      dispatch_ms=measure.elapsed(started), hosts=hosts)
    finally:
        started = time.monotonic()
        measure.parallel([(peer.close,) for peer in peers])
    return dict(report, cleanup_ms=measure.elapsed(started))


def run(args):
    started = time.monotonic()
    tools = measure.tool_paths(measure.ROOT)
    binary, node = tools["nativebuild"], tools["node"]
    measure.verify(node)
    if args.project is not None:
        approval = sys.stdin.readline(66).removesuffix("\n") if args.approve == "-" else args.approve
        if not re.fullmatch("[a-f0-9]{64}", approval):
            raise ValueError("Invalid approval")
        local = project_runner.local(binary, node, args.project.absolute(), approval, args.file,
                                     args.shards, args.workers, stage_timings=args.stage_timings)
        report = dict(scope="project", admission="local", workers=args.workers, hosts=[local])
    else:
        fixture = app_bundle.fixture
        source = fixture.slot(app_bundle.reviewed_sources()) / "app"
        fixture.validate(source)
        if fixture.modules_digest(source / "node_modules", content=True) != app_bundle.MODULES_SHA256:
            raise ValueError("Unreviewed dependencies")
        ready_ms = measure.elapsed(started)
        if args.admission == "fleet":
            result = fleet(binary, node, source, args.host)
        else:
            dispatch = time.monotonic()
            local = project_public.run(binary, node, source, (0, 1, 2))
            result = dict(hosts=[local], dispatch_ms=measure.elapsed(dispatch))
        report = dict(scope="public", admission=args.admission, workers=project_runner.WORKERS,
                      local_ready_ms=ready_ms, **result)
    return dict(node=measure.VERSION, interval_ms=project_runner.INTERVAL_MS,
                wall_ms=measure.elapsed(started), **report)


def main():
    args = parse(sys.argv[1:])
    try:
        print(json.dumps(run(args), allow_nan=False))
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        sys.exit("Invalid test trial. Check the approval, selection, tools, evidence and any public peers.")


if __name__ == "__main__":
    main()
