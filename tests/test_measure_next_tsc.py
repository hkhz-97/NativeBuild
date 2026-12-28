import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import measure_next_tsc as replay


class NextCompilerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve()
        self.source = self.project / replay.quick_types.PROBE
        self.validator = self.project / replay.VALIDATOR
        self.source.parent.mkdir(parents=True)
        self.validator.parent.mkdir(parents=True)
        self.source.write_bytes(b'export const version: string = "000";\n')
        self.validator.write_bytes(b"// generated\n")

    def test_same_size_route_failure_and_recovery(self):
        replay.edit(self.project, "route", 0)
        before, stamp = self.validator.read_bytes(), self.validator.stat().st_mtime_ns
        replay.edit(self.project, "route-error", 0)
        self.assertNotEqual(before, self.validator.read_bytes())
        self.assertEqual(len(before), self.validator.stat().st_size)
        self.assertEqual(stamp, self.validator.stat().st_mtime_ns)
        replay.edit(self.project, "route-repair", 0)
        self.assertEqual(before, self.validator.read_bytes())
        self.assertEqual(stamp, self.validator.stat().st_mtime_ns)
        with self.assertRaises(ValueError):
            replay.edit(self.project, "route-repair", 0)

    def test_require_the_exact_error_and_a_clean_repair(self):
        replay.edit(self.project, "route", 0)
        replay.edit(self.project, "route-error", 0)
        line = f"{replay.VALIDATOR}(3,7): error TS2322: Type is not assignable.\n"
        source = f"{replay.quick_types.PROBE}(1,14): error TS2322: Type is not assignable.\n"
        valid = dict(returncode=2, stdout=line, stderr="")
        replay.outcome(self.project, "route-error", valid)
        replay.outcome(self.project, "error", dict(valid, stdout=source))
        success = dict(returncode=0, stdout="", stderr="")
        replay.outcome(self.project, "route-repair", success)
        for phase, result in [
            ("route-error", success), ("error", valid), ("repair", valid),
            ("route-error", dict(valid, stdout=line + line)),
            ("route-error", dict(valid, stdout=line.replace("(3,7)", "(1,7)"))),
            ("route-error", dict(valid, stdout=source)), ("route-error", dict(valid, returncode=0)),
            ("repair", dict(success, stderr="warning")),
        ]:
            with self.subTest(phase=phase, result=result), self.assertRaises(ValueError):
                replay.outcome(self.project, phase, result)

    def test_build_info_must_cover_both_current_versions(self):
        names = ["../../" + str(replay.quick_types.PROBE), "../types/validator.ts"]
        versions = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.source, self.validator)]

        def saved(paths, info):
            return json.dumps(dict(fileNames=paths, fileInfos=info, version="5.9.3")).encode()

        self.assertEqual(replay.check_versions(self.project, saved(names, [versions[0], {"version": versions[1]}])), 2)
        for paths, info in [(names, versions[:1]), (names[:1], versions[:1]), (names, versions[::-1]),
                            (names + names, versions + versions)]:
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                replay.check_versions(self.project, saved(paths, info))
        for path in (self.source, self.validator):
            before = path.read_bytes()
            path.write_bytes(b"changed")
            with self.assertRaises(ValueError):
                replay.check_versions(self.project, saved(names, versions))
            path.write_bytes(before)

    def test_project_and_next_checks_use_identical_inputs_and_separate_clocks(self):
        info = self.project / replay.INFO
        info.parent.mkdir()
        calls = []

        def request(host, project=False):
            calls.append((host, project, info.read_bytes()))
            info.write_bytes(b"seed" if project else b"final")
            return (dict(wall_ms=4 if project else 7, missed_samples=1, samples=[dict(elapsed_ms=2)]),
                    dict(returncode=0, stdout="", stderr=""))

        hosts = dict(tsc="fresh", session="shared")
        with patch.object(replay, "request", side_effect=request), patch.object(replay, "check_versions", return_value=2):
            rows, saved = replay.pair(self.project, "edited", 1, replay.RUNNERS, hosts, [], {}, b"last", True)
        self.assertEqual(calls, [("fresh", True, b"last"), ("fresh", False, b"seed"),
                                 ("shared", True, b"last"), ("shared", False, b"seed")])
        self.assertEqual(saved, b"seed")
        for row in rows:
            self.assertTrue(row["next_changed_checkpoint"])
            self.assertEqual((row["project_ms"], row["next_ms"], row["wall_ms"]), (4, 7, 11))
            self.assertEqual(row["missed_samples"], 2)
            self.assertEqual([s["elapsed_ms"] for s in row["samples"]], [2, 6])

    def test_isolated_replay_keeps_the_untimed_project_checkpoint(self):
        info = self.project / replay.INFO
        info.parent.mkdir()

        def request(host):
            self.assertEqual(info.read_bytes(), b"project")
            info.write_bytes(b"next")
            return {}, dict(returncode=0, stdout="", stderr="")

        hosts = dict(tsc="fresh", session="shared")
        with patch.object(replay, "request", side_effect=request), patch.object(replay, "check_versions", return_value=2):
            rows, saved = replay.pair(self.project, "edited", 1, replay.RUNNERS, hosts, [], {}, b"project", False)
        self.assertEqual(saved, b"project")
        self.assertTrue(all(row["next_changed_checkpoint"] for row in rows))

    def test_never_accept_different_results_or_promote_an_error(self):
        info = self.project / replay.INFO
        info.parent.mkdir()
        failure = f"{replay.quick_types.PROBE}(1,14): error TS2322: Type is not assignable."
        hosts = dict(tsc="fresh", session="shared")

        def request(host):
            self.assertEqual(info.read_bytes(), b"good")
            info.write_bytes(b"failed" if host == "fresh" else other_info)
            message = failure if host == "fresh" else other_error
            return {}, dict(returncode=2, stdout=message, stderr="")

        def run():
            return replay.pair(self.project, "error", 0, replay.RUNNERS, hosts, [], {}, b"good", True)

        with patch.object(replay, "request", side_effect=request), patch.object(replay, "check_versions", return_value=2):
            other_info, other_error = b"failed", failure
            self.assertEqual(run()[1], b"good")
            for other_info, other_error in [(b"different", failure), (b"failed", failure + " different")]:
                with self.assertRaisesRegex(ValueError, "Different checkpoints"):
                    run()
