"""Offline tests of the opt-in Apple runtime fixture checks."""
import json
from pathlib import Path
import subprocess
import tempfile
import tarfile
import unittest
from unittest.mock import Mock, call, patch

import check_container_run as smoke
import measure_container_run as timing


DIGEST = "sha256:" + "a" * 64
PLAN = dict(manifest_digest=DIGEST, platform="linux/arm64", runtime="apple", approval="b" * 64)


class ContainerRunTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.home = Path(private.name)
        self.layout = self.home / "layout"

    def test_direct_import_keeps_only_the_temporary_name(self):
        (self.layout / "blobs").mkdir(parents=True)
        (self.layout / "oci-layout").write_text("{}")
        original = {"manifests": [{"digest": DIGEST, "annotations": {"io.containerd.image.name": "foreign"}}]}
        (self.layout / "index.json").write_text(json.dumps(original))
        (self.layout / "manifest.json").write_text("untrusted")
        out = self.home / "image.tar"
        timing.repackage(self.layout, out, "localhost/nativebuild:example")
        with tarfile.open(out) as archive:
            self.assertNotIn("manifest.json", archive.getnames())
            desc, = json.load(archive.extractfile("index.json"))["manifests"]
            self.assertEqual(desc["digest"], DIGEST)
            self.assertEqual(desc["annotations"], {"org.opencontainers.image.ref.name": "localhost/nativebuild:example"})
        self.assertEqual(json.loads((self.layout / "index.json").read_text()), original)

    def test_paired_runs_alternate_and_withhold_p95_for_short_samples(self):
        with patch.object(smoke, "invoke", return_value=json.dumps(PLAN)), \
                patch.object(timing, "trial", side_effect=[dict(report_ms=x) for x in (4, 3, 5, 6)]) as trial:
            result = timing.compare("sqlite-web", self.layout, DIGEST, {}, 2)
        self.assertEqual([x.args[0] for x in trial.call_args_list], ["direct", "native", "native", "direct"])
        self.assertEqual(result["report"]["direct"], dict(median_ms=5, p95_ms=None))
        self.assertEqual(result["report"]["native"], dict(median_ms=4, p95_ms=None))

    def test_changed_plan_stops_comparison(self):
        changed = dict(PLAN, approval="c" * 64)
        with patch.object(smoke, "invoke", side_effect=map(json.dumps, [PLAN, changed])), \
                patch.object(timing, "trial") as trial, self.assertRaisesRegex(smoke.Failure, "changed"):
            timing.compare("postgres-suite", self.layout, DIGEST, {}, 2)
        trial.assert_called_once()

    def test_controls_edit_only_disposable_sources(self):
        for name in smoke.FIXTURES:
            fixture = smoke.ROOT / "fixtures" / name
            test = "smoke.mjs" if name == "sqlite-web" else "runtime/smoke.mjs"
            original = (fixture / "Dockerfile").read_text()
            app = (fixture / test).read_text()
            variants = list(smoke.variants(name))
            self.assertEqual([case for case, *_ in variants], ["healthy", "version", "architecture", "asset"])
            for case, change, error in variants:
                with self.subTest(fixture=name, case=case):
                    source = self.home / case / name
                    smoke.prepare(fixture, source, ["Dockerfile", test], change)
                    self.assertEqual((source / test).read_text(), smoke.PROBE + app)
                    recipe = (source / "Dockerfile").read_text()
                    if error:
                        self.assertIn(f"{change}\nUSER 1000:1000", recipe)
                        self.assertEqual(recipe.replace(change + "\n", ""), original)
                    else:
                        self.assertEqual(recipe, original)
            self.assertEqual((fixture / "Dockerfile").read_text(), original)
            self.assertEqual((fixture / test).read_text(), app)

    def test_healthy_run_checks_platform_and_pins_reviewed_digest(self):
        report = {"fixture": "sqlite-web", "ok": True}
        output = smoke.PROBE_OK + "\n" + json.dumps(report)
        with patch.object(smoke, "invoke", side_effect=["", "", json.dumps(PLAN), output]) as invoke:
            self.assertEqual(smoke.run_guest(self.layout, DIGEST, {}, None), report)
        ref = f"{self.layout}@{DIGEST}"
        flags = ["--runtime", "apple"]
        invoke.assert_has_calls([
            call(["container", "plan", ref[:-1] + "0", *flags], {}, reject="manifest digest mismatch"),
            call(["container", "plan", ref, *flags, "--platform", "linux/amd64"], {}, reject="platform mismatch"),
            call(["container", "plan", ref, *flags], {}),
            call(["container", "run", ref, *flags, "--approve", PLAN["approval"]], {}, reject=None),
        ])

    def test_unexpected_plan_blocks_guest(self):
        for key, value in (("runtime", "docker"), ("platform", "linux/amd64"),
                           ("manifest_digest", "sha256:" + "0" * 64), ("approval", "")):
            plan = json.dumps({**PLAN, key: value})
            with self.subTest(key=key), patch.object(smoke, "invoke", return_value=plan) as invoke:
                with self.assertRaisesRegex(smoke.Failure, "Runtime plan"):
                    smoke.run_guest(self.layout, DIGEST, {}, "Missing invoice font")
                self.assertEqual(invoke.call_count, 1)

    def test_healthy_guest_requires_isolation_evidence(self):
        with patch.object(smoke, "invoke", side_effect=["", "", json.dumps(PLAN), '{"ok":true}']):
            with self.assertRaisesRegex(smoke.Failure, "isolation"):
                smoke.run_guest(self.layout, DIGEST, {}, None)

    def test_failed_module_import_can_precede_probe(self):
        with patch.object(smoke, "invoke", side_effect=[json.dumps(PLAN), ""]) as invoke:
            smoke.run_guest(self.layout, DIGEST, {}, "missing cover")
            self.assertEqual(invoke.call_args.kwargs["reject"], "missing cover")

    def test_wrong_exit_or_unrelated_failure_cannot_pass_negative_control(self):
        for code, message in [(0, "missing cover"), (1, "wrong error"), (2, "missing cover")]:
            with self.subTest(code=code), patch.object(subprocess, "Popen") as start:
                job = start.return_value.__enter__.return_value
                job.returncode = code
                job.communicate.return_value = ("", "private output " + message)
                with self.assertRaisesRegex(smoke.Failure, "rejection") as failure:
                    smoke.invoke(["container", "run"], {}, reject="missing cover")
                self.assertNotIn("private output", str(failure.exception))

    def test_timeout_allows_runtime_cleanup(self):
        with patch.object(subprocess, "Popen") as start:
            job = start.return_value.__enter__.return_value
            job.poll.return_value = None
            job.communicate.side_effect = [subprocess.TimeoutExpired("nativebuild", 300), ("", "")]
            with self.assertRaises(subprocess.TimeoutExpired):
                smoke.invoke(["container", "run"], {})
            job.assert_has_calls([call.terminate(), call.communicate(timeout=30)])
            job.kill.assert_not_called()

    def test_reused_manifest_stops_before_a_second_guest(self):
        worker = Mock(provider="apple", flags=["--worker", "apple"])
        worker.review.return_value = dict(approval="c" * 64, worker_identity={}, context=dict(
            files=["Dockerfile", "smoke.mjs"]))
        report = dict(fixture="sqlite-web", version="1.0.0", arch="arm64", ok=True, routes=6, published=1)
        with patch.object(smoke, "invoke", side_effect=[DIGEST, json.dumps(PLAN), DIGEST]), \
                patch.object(smoke, "inspect_fixture"), patch.object(smoke, "run_guest", return_value=report) as run, \
                patch("builtins.print"), self.assertRaisesRegex(smoke.Failure, "distinct manifest"):
            smoke.check("sqlite-web", worker, self.home)
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
