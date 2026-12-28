import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from measure_index import check, fixture, observe, run


class IndexComparison(unittest.TestCase):
    def test_detects_mismatched_selection_and_stale_generation(self):
        expected = dict(files=30, modules=30, selection="files",
                        tests=["part-000/prices.test.ts"], changed=["part-000/price-00.ts"])
        event = dict(expected, status="ready", generation=2, parsed=1, advisory=True,
                     source_hash="a" * 64, files_read=1, bytes_read=30)
        check(event, expected, 2, 1)
        for key, invalid in (("tests", []), ("selection", "full"), ("changed", []),
                             ("source_hash", "missing"), ("generation", 1), ("parsed", 0),
                             ("status", "unavailable"), ("advisory", False), ("files_read", 31),
                             ("bytes_read", 0)):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                check(dict(event, **{key: invalid}), expected, 2, 1)

    def test_full_reread_requires_all_contents_and_unchanged_imports(self):
        expected = dict(files=30, modules=30, selection="none", tests=[], changed=[],
                        files_read=30, bytes_read=2069)
        event = dict(expected, status="ready", generation=2, parsed=0, advisory=True,
                     source_hash="a" * 64)
        check(event, expected, 2, 0)
        for key, invalid in (("parsed", 1), ("files_read", 29), ("bytes_read", 2068)):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                check(dict(event, **{key: invalid}), expected, 2, 0)

    def test_short_final_interval_contributes_to_mean_without_inflating_peak(self):
        process = Mock()
        with patch("measure_index.select.select", side_effect=[([], [], []), ([1], [], [])]), \
                patch("measure_index.sample", side_effect=[(200, 80, 512), (201, 90, 512)]), \
                patch("measure_index.os.read", return_value=b"{}\n"):
            _, row = observe(process, time.monotonic(), (0, 0, 0))
        self.assertEqual(row["samples"], [dict(cpu_pct=40, rss_bytes=512)])
        self.assertAlmostEqual(row["mean_cpu"], 100 * 90 / 201)

    def test_refuses_two_copies_of_the_same_build_before_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            binaries = {name: root / name for name in ("baseline", "candidate")}
            for path in binaries.values():
                path.write_bytes(b"same executable")
            os.utime(binaries["baseline"], (1, 1))
            with self.assertRaisesRegex(ValueError, "identical bytes"):
                run(binaries, 1, False, 2, 0)

    def test_generated_footprint_and_import_chain(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture(root, 2, False)
            self.assertEqual(len(list(root.rglob("*.ts"))), 60)
            group = root / "part-001"
            self.assertIn('from "./prices"', (group / "prices.test.ts").read_text())
            self.assertIn('from "./price-00"', (group / "prices.ts").read_text())
            self.assertEqual((group / "price-00.ts").read_bytes(), b"export const price0 = 100000;\n")
