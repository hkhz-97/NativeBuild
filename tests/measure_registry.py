#!/usr/bin/env python3
"""NB-43. Compare image transfers with a direct OCI client on one local registry.

Pass the path of a trusted `crane` executable. The image is synthetic, the
registry listens on localhost, and no worker or VM is used.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import tempfile

from measure_images import CLI, ROOT, run
from measure_scheduler import distribution
from process_usage import measure, usage
from registry_fixture import Registry

PLATFORM = "linux/arm64"


class Side:
    def __init__(self, crane, layout, work, env):
        self.crane, self.layout, self.work, self.env = crane, layout, work, env

    def timed(self, argv, samples):
        out = measure([str(part) for part in argv], self.work, self.env, interval=0.01)
        if out["returncode"]:
            raise SystemExit(f"{argv[1]} failed: {out['stderr'][-300:]}")
        samples.extend(out["samples"])
        return out["wall_ms"], out["stdout"]

    def native(self, args, samples):
        argv = [CLI, *args]
        review, stdout = self.timed(argv, samples)
        transfer, _ = self.timed([*argv, "--approve", json.loads(stdout)["approval"]], samples)
        return dict(total=review + transfer, transfer=transfer)

    def push(self, name, native, samples):
        if native:
            return self.native(["push", self.layout, PLATFORM, name], samples)
        wall, _ = self.timed([self.crane, "push", self.layout, name], samples)
        return dict(total=wall, transfer=wall)

    def pull(self, name, native, samples):
        out = self.work / "pulled"
        try:
            if native:
                return self.native(["pull", name, PLATFORM, out], samples)
            wall, _ = self.timed([self.crane, "pull", "--format=oci", name, out], samples)
            return dict(total=wall, transfer=wall)
        finally:
            shutil.rmtree(out, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--crane", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--mib", type=int, default=80)
    args = parser.parse_args()
    if args.pairs < 2 or args.pairs % 2:
        parser.error("Use an even number of pairs to balance both orders")
    crane = args.crane.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="nb-transfer-") as tmp:
        work = Path(tmp).resolve()
        env = dict(HOME=str(work), NATIVEBUILD_HOME=str(work / "state"), TMPDIR=str(work), PATH="/usr/bin:/bin")
        source, layout = work / "source", work / "layout"
        shutil.copytree(ROOT / "example", source)
        (source / "index.html").write_bytes(os.urandom(args.mib << 20))
        run([CLI, "build", source, PLATFORM, layout], env)
        digest = json.loads((layout / "index.json").read_text())["manifests"][0]["digest"]
        side = Side(crane, layout, work, env)
        rows = {case: [[], []] for case in ("push", "push again", "pull")}
        sent = {case: [[], []] for case in rows}
        samples = {case: [[], []] for case in rows}
        for number in range(args.pairs):
            for native in ((0, 1) if number % 2 == 0 else (1, 0)):
                registry = Registry()
                name = f"{registry.host}/team/app"
                try:
                    for case, step in (("push", lambda s: side.push(name + ":v1", native, s)),
                                       ("push again", lambda s: side.push(name + ":v2", native, s)),
                                       ("pull", lambda s: side.pull(f"{name}@{digest}", native, s))):
                        before = registry.sent
                        rows[case][native].append(step(samples[case][native]))
                        sent[case][native].append(registry.sent - before)
                    if registry.tags != dict(v1=digest, v2=digest):
                        raise SystemExit("The registry serves another digest")
                finally:
                    registry.close()
        report = dict(pairs=args.pairs, image_mib=args.mib, cases={})
        for case, (direct, native) in rows.items():
            report["cases"][case] = dict(
                direct_ms=distribution([row["total"] for row in direct]),
                native_transfer_ms=distribution([row["transfer"] for row in native]),
                native_with_review_ms=distribution([row["total"] for row in native]),
                paired_transfer_pct=distribution([100 * (b["transfer"] / a["total"] - 1) for a, b in zip(direct, native)]),
                bytes_sent=dict(direct=sorted(set(sent[case][0])), native=sorted(set(sent[case][1]))),
                usage=dict(direct=usage(samples[case][0]), native=usage(samples[case][1])))
        print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
