import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from benchmark_log import MARKER, ROUTES, record, typecheck_table, validate_typecheck_timings
from measure_speed import main


def comparison():
    stats = dict(count=20, median=-1.25, median_ci95=[-2, -1])
    return dict(
        schema_version=1, runs=20, candidate_inline=True, matched_baseline=True,
        target="tuned", verdict="slower", node="v26.12.1",
        against=dict(node="faster", baseline="inconclusive", tuned="slower"),
        sha256=dict(candidate="b" * 64, baseline="a" * 64),
        workers_by_route=dict(node=None, tuned=2, baseline=2, candidate=2),
        host_before=["1", "/private/machine"], host_after=["2", "private swap details"],
        expected=dict(tests=["private test title"]),
        summary={mode: {route: dict(wall_ms=dict(count=count, median=54, p95=60))
                        for route in ROUTES}
                 for mode, count in (("fresh", 8), ("warm", 20), ("edited", 20))},
        resources={route: dict(count=32, cpu_pct=dict(low=0, median=95, peak=210),
                               rss_bytes=dict(low=2**20, median=3 * 2**20, peak=5 * 2**20))
                   for route in ROUTES},
        comparisons={mode: {route: dict(wall_delta_ms=dict(stats)) for route in ROUTES}
                     for mode in ("warm", "edited")})


class TypecheckTimingTests(unittest.TestCase):
    def setUp(self):
        self.runners = {"npm": "npm", "node": "Direct Node", "nativebuild": "NativeBuild"}
        self.rows = []
        for i in range(7):
            self.rows.extend([
                dict(runner="npm", stages_ms=dict(typecheck=90 + i)),
                dict(runner="node", stages_ms=dict(typecheck=70 + i),
                     typecheck_timings_ms=dict(typegen=10 + i, tsc=60)),
                dict(runner="nativebuild", stages_ms=dict(typecheck=80 + i, build=200),
                     typecheck_timings_ms=dict(typegen=11 + i, tsc=58, validate=0.125,
                                               restore=0, publish=0.875, handoff=100 + i)),
            ])

    def test_first_and_edited_medians_keep_handoff_separate(self):
        validate_typecheck_timings(self.rows, True)
        table = typecheck_table(self.rows, self.runners, "edited")
        self.assertIn("| First · npm | 90.000 | — | — | — | — | — | — |", table)
        self.assertIn("| 6 edited · Direct Node | 73.500 | 13.500 | 60.000 | — | — | — | — |", table)
        self.assertIn("| 6 edited · NativeBuild | 83.500 | 14.500 | 58.000 | 0.125 | 0.000 | 0.875 | 103.500 |", table)

    def test_each_runner_can_omit_clocks_for_every_round(self):
        for row in self.rows[2::3]:
            del row["typecheck_timings_ms"]
        validate_typecheck_timings(self.rows, True)
        self.assertIn("| 6 warm · NativeBuild | 83.500 | — | — | — | — | — | — |",
                      typecheck_table(self.rows, self.runners, "warm"))
        for row in self.rows[1::3]:
            del row["typecheck_timings_ms"]
        validate_typecheck_timings(self.rows, True)
        self.assertEqual(typecheck_table(self.rows, self.runners, "warm"), [])

    def test_rejects_wrong_runner_task_and_incomplete_rounds(self):
        node, native = self.rows[1:3]
        for rows, verify in (([node], False), ([native], False), ([dict(node, runner="npm")], True),
                             ([node, dict(runner="node")], True), ([dict(runner="nativebuild"), native], True)):
            with self.subTest(rows=rows, verify=verify), self.assertRaises(ValueError):
                validate_typecheck_timings(rows, verify)

    def test_rejects_invalid_clocks_or_totals_outside_one_ms_tolerance(self):
        node, native = self.rows[1:3]
        direct = node["typecheck_timings_ms"]
        full = native["typecheck_timings_ms"]
        validate_typecheck_timings([dict(node, typecheck_timings_ms=dict(direct, tsc=61)),
                                    dict(native, typecheck_timings_ms=dict(full, tsc=69, handoff=201))], True)
        for row, invalid in ((node, None), (node, []), (node, full), (native, direct), (native, dict(full, extra=0)),
                             (native, dict(full, validate=-1)), (native, dict(full, publish=True)),
                             (native, dict(full, handoff=float("inf"))), (node, dict(direct, tsc=float("nan"))),
                             (node, dict(direct, tsc="60")), (node, dict(direct, tsc=61.1)),
                             (node, dict(direct, tsc=58.9)), (native, dict(full, tsc=69.1)),
                             (native, dict(full, handoff=201.1))):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_typecheck_timings([dict(row, typecheck_timings_ms=invalid)], True)


class BenchmarkLogTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.log = Path(work.name) / "benchmarks.md"
        self.original = f"# History\n\n{MARKER}\n\nEarlier run\n"
        self.log.write_text(self.original)

    def test_records_all_verdicts_once_without_private_fields(self):
        data = comparison()
        record(data, "standalone", self.log)
        record(data, "standalone", self.log)
        text = self.log.read_text()
        self.assertEqual(text.count("Standalone Node"), 1)
        self.assertNotIn("private", text)
        for value in ("0.0 / 95.0 / 210.0", "1.0 / 3.0 / 5.0", "memory pressure",
                      "slower", "inconclusive", "faster", "-1.25 (-2.00 to -1.00)"):
            self.assertIn(value, text)
        data["sha256"]["candidate"] = "c" * 64
        record(data, "homebrew", self.log)
        text = self.log.read_text()
        self.assertLess(text.index("Homebrew Node"), text.index("Standalone Node"))
        self.assertTrue(text.endswith("Earlier run\n"))

    def test_rejects_bad_reports_and_ambiguous_markers_without_writing(self):
        for change in (dict(failure="timeout"), dict(matched_baseline=False), dict(runs=19),
                       dict(node="private\n# heading"), dict(verdict="invalid")):
            with self.assertRaises(ValueError):
                record(dict(comparison(), **change), "homebrew", self.log)
        data = comparison()
        data["resources"]["tuned"]["rss_bytes"]["peak"] = float("nan")
        with self.assertRaises(ValueError):
            record(data, "standalone", self.log)
        self.assertEqual(self.log.read_text(), self.original)
        for text in ("missing", self.original + MARKER):
            self.log.write_text(text)
            with self.assertRaises(ValueError):
                record(comparison(), "standalone", self.log)
            self.assertEqual(self.log.read_text(), text)

    @patch("measure_speed.sys.platform", "darwin")
    def test_cli_writes_private_report_before_recording_and_skips_failures(self):
        output = self.log.with_suffix(".json")
        args = ["measure_speed", "--baseline", sys.executable, "--binary", sys.executable,
                "--inline", "--workers", "2", "--matched-baseline", "--runs", "20",
                "--record", "homebrew", "--output", str(output)]

        def append(report, build):
            self.assertEqual(json.loads(output.read_text()), report)
            record(report, build, self.log)

        with patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO), \
                patch("benchmark_log.record", side_effect=append) as write, \
                patch("measure_speed.compare") as run:
            run.side_effect = ValueError("unverified")
            with self.assertRaises(ValueError):
                main()
            write.assert_not_called()
            self.assertEqual(self.log.read_text(), self.original)
            output.unlink()
            run.side_effect = lambda args, base, report: report.update(comparison())
            main()
            write.assert_called_once()
            self.assertIn("Homebrew Node", self.log.read_text())
