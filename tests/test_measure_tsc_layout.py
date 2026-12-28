from contextlib import contextmanager, nullcontext, redirect_stderr
import hashlib
import io
import json
from itertools import permutations
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import measure_tsc_layout as layout
import measure_tsc_session as session


class CompilerLayoutTests(unittest.TestCase):
    def test_memory_requires_complete_orders_and_excludes_collect(self):
        with patch.object(session.sys, "platform", "darwin"), patch.object(layout.quick_app.fixture, "prepare") as prep:
            for args in (["--edits", "5"], ["--edits", "0"], ["--collect"]):
                with patch.object(session.sys, "argv", ["compare", "--memory", "screen", *args]), \
                        redirect_stderr(io.StringIO()), self.assertRaises((ValueError, SystemExit)):
                    session.main()
            prep.assert_not_called()

    def test_memory_matches_all_orders_and_checks_caches_after_shutdown(self):
        live = set()
        flags = []

        @contextmanager
        def host(command, root, env, **kwargs):
            live.add(root)
            flags.append((command[1:-1], env.get("NATIVEBUILD_GC_ON_SUCCESS")))
            yield Mock(teardown={"wall_ms": 3})
            live.remove(root)

        def checked(copy, peer, files, request, phase, index):
            self.assertIn(copy[3], live)
            return dict(phase=phase, round=index), (0, (), {"x": "v"})

        for mode, names, expected in [
                ("screen", ("default", "small", "collect"),
                 [([], None), (["--max-semi-space-size=2"], None), (["--expose-gc"], "1")]),
                ("limits", ("default", "four", "eight"),
                 [([], None), (["--max-semi-space-size=4"], None), (["--max-semi-space-size=8"], None)])]:
            flags.clear()
            copies = [nullcontext((None, None, None, Path(name))) for name in names]
            with patch.object(session.quick_app.fixture, "node_path", return_value="node"), \
                    patch.object(session.quick_app, "checkout", side_effect=copies), \
                    patch.object(session.quick_app, "focused_env", side_effect=lambda *args: {}), \
                    patch.object(layout, "prepare"), patch.object(session, "check", side_effect=checked), \
                    patch.object(session, "Session", host, create=True), \
                    patch.object(session, "_read", return_value=Mock(rss=123), create=True), \
                    patch.object(session.quick_app.fixture, "node_cache_files",
                                 side_effect=lambda _: self.assertFalse(live)) as caches:
                rows = list(session.compare(None, 12, 0, False, mode))
            self.assertEqual(flags, expected)
            self.assertEqual(caches.call_count, 3)
            self.assertEqual([r["phase"] for r in rows[::3]], [phase for phase, _ in layout.phases(12)] + ["exit"])
            self.assertTrue(all(r["after_bytes"] == 123 for r in rows[:-3]))
            edits = [r["runner"] for r in rows if r["phase"] == "edited"]
            for offset in (0, 18):
                orders = {tuple(edits[i:i + 3]) for i in range(offset, offset + 18, 3)}
                self.assertEqual(orders, set(permutations(names)))

    def test_compare_normalized_versions_and_reject_duplicate_or_external_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "app"
            project.mkdir()
            source = project / "probe.ts"
            source.touch()
            modules = project / "node_modules"
            modules.mkdir()
            (modules / "library.ts").touch()

            def read(names):
                info = dict(fileNames=names, fileInfos=[{"version": "src"}, "lib"])
                (project / "tsconfig.tsbuildinfo").write_text(json.dumps(info))
                return layout.inputs(project)

            original = read(["./probe.ts", "./node_modules/library.ts"])
            self.assertEqual(original, {Path("probe.ts"): "src", Path("node_modules/library.ts"): "lib"})
            modules.rename(root / "deps")
            modules.symlink_to(root / "deps")
            self.assertEqual(read(["./probe.ts", "../deps/library.ts"]), original)
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                read(["./node_modules/library.ts", "../deps/library.ts"])
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                read(["./probe.ts"])
            (root / "outside.ts").touch()
            with self.assertRaises(ValueError):
                read(["./probe.ts", "../outside.ts"])

    def test_require_complete_diagnostic_intervals(self):
        sample = {name: dict(calls=1, ms=1.5) for name in
                  ("program", "stat", "readdir", "read", "realpath", "parse", "resolve")}
        self.assertEqual(layout.profile(json.dumps(sample), 2), sample)
        for invalid in (dict(calls=1, ms=-1), dict(calls=1, ms=2), dict(calls=0, ms=0),
                        dict(calls=1, ms=float("nan"))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                layout.profile(json.dumps(dict(sample, parse=invalid)), 2)
        with self.assertRaises(ValueError):
            layout.profile(json.dumps(sample), 1)
        del sample["resolve"]
        with self.assertRaises(ValueError):
            layout.profile(json.dumps(sample), 2)

    @patch.object(layout.quick_app.fixture, "node_path", return_value="node")
    @patch.object(layout.quick_app, "checkout", side_effect=lambda *args: nullcontext(None))
    @patch.object(layout, "prepare")
    @patch.object(layout, "run")
    def test_pair_each_edit_before_reporting_and_require_repair(self, run, *_):
        run.side_effect = lambda _, name, phase, i, *args: (dict(name=name, phase=phase, index=i), {"a": "x"})
        rows = list(layout.trials(None, 2, {}, False))
        self.assertEqual([r["phase"] for r in rows[::2]], ["cold", "warm", "edited", "edited", "error", "repair"])
        self.assertEqual([r["name"] for r in rows[4:8]], ["directory", "symlink", "symlink", "directory"])
        self.assertEqual([r["index"] for r in rows[4:8]], [1, 1, 2, 2])
        run.side_effect = [({}, {"a": "x"}), ({}, {"a": "y"})]
        with self.assertRaisesRegex(ValueError, "Different compiler inputs"):
            next(layout.trials(None, 1, {}, False))

    def test_require_exact_pairs_and_report_missing_samples(self):
        rows = [dict(phase="edited", runner=name, round=i, wall_ms=wall, samples=[])
                for i, times in enumerate(((20, 10), (40, 50)), 1)
                for name, wall in zip(("tsc", "session"), times)]
        output = io.StringIO()
        stats = {"cpu_pct": dict(low=None), "rss_bytes": dict(low=None)}
        with patch.object(layout.quick_app, "usage", return_value=stats, create=True):
            layout.report(rows, "tsc", "session", output)
        self.assertIn("1/2 edits faster, paired median +0.0 ms", output.getvalue())
        self.assertIn("unavailable", output.getvalue())
        for incomplete in (rows[:-1], [*rows, rows[0]]):
            with self.assertRaises(ValueError):
                layout.report(incomplete, "tsc", "session", output)

    def test_host_rotates_snapshot_and_restores_only_successful_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            project = root / "app"
            probe = project / layout.quick_types.PROBE
            probe.parent.mkdir(parents=True)
            (project / "node_modules").mkdir()
            probe.write_text('export const version = "nb-quick-v1";\n')
            host = Mock()
            restored = []

            def compile_probe(payload):
                request = payload["id"]
                snapshot = root / f"snapshot-{request}"
                info = snapshot / session.INFO
                restored.append(info.read_bytes() if info.exists() else None)
                version = hashlib.sha256((snapshot / layout.quick_types.PROBE).read_bytes()).hexdigest()
                info.write_text(json.dumps(dict(fileNames=[f"./{layout.quick_types.PROBE}"], fileInfos=[version])))
                error = f"{layout.quick_types.PROBE}(1,14): error TS2322: mismatch" if request == 2 else ""
                return dict(reply=dict(returncode=2 if error else 0, stdout=error, stderr="", compilations=1))

            host.request.side_effect = compile_probe
            for i, phase in enumerate(("cold", "error", "repair"), 1):
                row, _ = session.check((None, None, project, root), host, {}, i, phase, 1)
                self.assertEqual(row["diagnostics"], int(phase == "error"))
                self.assertFalse((root / f"snapshot-{i}").exists())
            self.assertIsNone(restored[0])
            self.assertIsNotNone(restored[1])
            self.assertEqual(restored[1], restored[2])
            self.assertNotEqual(restored[1], (project / session.INFO).read_bytes())
