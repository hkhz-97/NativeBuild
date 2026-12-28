"""Verify capacity arithmetic and the live macOS counter interfaces."""
import ctypes
import json
import os
import sys
import unittest
from unittest.mock import patch

import capacity


class CapacityTests(unittest.TestCase):
    def test_idle_uses_deltas_and_all_four_tick_types(self):
        start = [100, 200, 300, 400, 10, 20, 30, 40]
        end = [101, 202, 305, 402, 10, 20, 40, 40]
        self.assertEqual(capacity._capacity_idle(start, end), 1.5)
        self.assertEqual(capacity._capacity_idle([0] * 4, [1, 0, 0, 0]), 0.0)
        self.assertEqual(capacity._capacity_idle([0] * 4, [0, 0, 1, 0]), 1.0)

    def test_reject_stale_reset_or_inconsistent_counters(self):
        for before, after in (([], []), ([1], [2]), ([0] * 4, [1] * 8),
                              ([1] * 4, [1] * 4), ([1] * 4, [0, 5, 6, 7])):
            with self.subTest(after=after), self.assertRaises(ValueError):
                capacity._capacity_idle(before, after)

    def test_vm_uses_only_free_and_inactive_pages(self):
        class FakeMach:
            def host_statistics64(self, host, flavor, stats, count):
                stats[:4] = [3, 100, 5, 200]
                return 0

        with patch.object(capacity, "_capacity_c", wraps=ctypes) as c:
            c.c_uint32 = ctypes.c_uint32
            c.c_size_t.in_dll.return_value.value = 16384
            self.assertEqual(capacity._capacity_available(FakeMach(), 1), 8 * 16384)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_live_snapshot_has_only_finite_capacity_values(self):
        values = capacity.snapshot()
        self.assertEqual(set(values), {"logical_cores", "idle_cores", "available_bytes", "load_1m"})
        self.assertIs(type(values["logical_cores"]), int)
        self.assertEqual(values["logical_cores"], os.cpu_count())
        self.assertIs(type(values["idle_cores"]), float)
        self.assertTrue(0 <= values["idle_cores"] <= values["logical_cores"])
        self.assertIs(type(values["available_bytes"]), int)
        self.assertGreaterEqual(values["available_bytes"], 0)
        self.assertIs(type(values["load_1m"]), float)
        self.assertGreaterEqual(values["load_1m"], 0)
        json.dumps(values, allow_nan=False)

    @unittest.skipUnless(sys.platform == "darwin", "Requires macOS")
    def test_invalid_load_releases_host_and_fails(self):
        lib = capacity._capacity_mach()
        with patch.object(capacity, "_capacity_mach", return_value=lib), \
                patch.object(lib, "mach_port_deallocate", wraps=lib.mach_port_deallocate) as release, \
                patch.object(os, "getloadavg", return_value=(float("nan"), 0, 0)), \
                self.assertRaises(ValueError):
            capacity.snapshot()
        release.assert_called_once()


if __name__ == "__main__":
    unittest.main()
