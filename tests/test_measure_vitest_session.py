"""Verify the Vitest session workload without starting Node or sampling processes."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import quick_app
import quick_tests
import measure_vitest_session as session


class VitestSession(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.template = {Path(key): data for key, data in quick_app.fixture.template().items()}
        for path, data in self.template.items():
            file = self.project / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(data)
        for name in ("cache", ".next", ".nativebuild", "node_modules"):
            (self.project / name).mkdir()
        self.phases = list(session.cases(2))
        self.fixed = self.phases[2][1]
        self.broken = self.phases[3][1]

    def test_isolated_edits_keep_the_expanded_suite_identities(self):
        self.assertEqual([name for name, _, _ in self.phases],
                         ["failed", "skipped", "fixed", "dependency-failed", "dependency-fixed",
                          "repeat", "repeat-2"])
        expected = [result for _, _, result in quick_tests.scenarios(
            self.template[quick_tests.PROBE], expanded=True)]
        self.assertEqual([row[2] for row in self.phases], [expected[i] for i in (0, 1, 2, 0, 2, 2, 2)])
        leaf = Path("src/empty.mjs")
        self.assertEqual(self.fixed[leaf], b"export default 0;\n")
        self.assertEqual(self.broken, {**self.fixed, leaf: b"export default 1;\n"})
        self.assertEqual(self.phases[4][1], self.fixed)
        for (_, before, _), (_, after, _) in zip(self.phases[4:], self.phases[5:]):
            changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
            self.assertEqual(changed, {quick_tests.PROBE, Path("src/edit.txt")})

    def test_larger_suites_keep_all_controls_and_add_distinct_cart_batches(self):
        for size, total in ((24, 534), (48, 1110)):
            with self.subTest(size=size):
                phases = list(session.cases(2, suite_files=size))
                self.assertEqual([name for name, _, _ in phases], [name for name, _, _ in self.phases])
                extra = {Path(f"test/cart-{n:02}.test.mjs") for n in range(11, size - 1)}
                for (_, files, counts), (_, base, expected) in zip(phases, self.phases):
                    self.assertEqual(files.keys() - base.keys(), extra)
                    self.assertEqual({path: files[path] for path in base}, base)
                    self.assertEqual(counts["total"], total)
                    self.assertEqual(counts["files"], size)
                    self.assertEqual(counts["passed"], expected["passed"] + total - 246)
                    for key in ("failed", "skipped", "todo", "nonpassing_files_sha256"):
                        self.assertEqual(counts.get(key), expected.get(key))
                    self.assertNotEqual(counts["identity_sha256"], expected["identity_sha256"])
                results = [counts for _, _, counts in phases]
                self.assertEqual(len({r["identity_sha256"] for r in results}), 3)
                self.assertEqual(results[3:], [results[0], results[2], results[2], results[2]])
                for n in range(11, size - 1):
                    body = phases[2][1][Path(f"test/cart-{n:02}.test.mjs")]
                    self.assertTrue(body.startswith(session.GUARD))
                    self.assertEqual(body.count(b'  it("ships '), 24)
                    self.assertIn(f"ships {n} at {2400 + n} cents".encode(), body)

    def test_invalid_suite_sizes_and_price_combinations_are_rejected(self):
        self.assertEqual(list(session.cases(2, suite_files=12)), self.phases)
        for size in (0, 11, 12.0, "24", 36, 49):
            with self.subTest(size=size), self.assertRaises(ValueError):
                list(session.cases(2, suite_files=size))
        for size in (24, 48):
            with self.subTest(size=size), self.assertRaises(ValueError):
                list(session.cases(2, prices=True, suite_files=size))

    def test_order_cases_preserve_repeats_and_fail_the_same_cart_test(self):
        cart, shipping = quick_tests.BASE_TESTS
        shared = {shipping, session.LEAF}
        names = ("direct", "direct-again", "direct-fixed", "shared", "shared-again", "shared-fixed")
        for size in (12, 24, 48):
            with self.subTest(size=size):
                original = list(session.cases(2, suite_files=size))
                rows = list(session.order_cases(session.cases(2, suite_files=size)))
                self.assertEqual(rows[:5] + rows[5::7], original)
                failed, passed = original[0][2], original[2][2]
                for index, start in enumerate((5, 12), 1):
                    block = rows[start:start + 7]
                    self.assertEqual([r[0] for r in block[1:]], [f"{name}-{index}" for name in names])
                    self.assertEqual([r[2] for r in block[1:]], [failed, failed, passed] * 2)
                    files = [r[1] for r in block]
                    for before, after, paths in zip(files, files[1:], [{cart}] * 3 + [shared, {shipping}, shared]):
                        self.assertEqual(before.keys(), after.keys())
                        self.assertEqual({p for p in before if before[p] != after[p]}, paths)
                    self.assertEqual(files[3], files[0])
                    self.assertEqual(files[6], files[0])
                    self.assertIn(b"expect(subtotal([])).toBe(1)", files[1][cart])
                    self.assertEqual(files[4][session.LEAF], original[3][1][session.LEAF])
                    self.assertIn(b'from "../src/empty.mjs"', files[4][shipping])
                    self.assertIn(b"empty !== 1", files[4][shipping])
                    for step, path in ((1, cart), (4, shipping)):
                        self.assertEqual(files[step + 1][path], files[step][path].replace(b"// Edit", b"// Fail"))

    def test_dependency_replacement_preserves_size_and_mtime(self):
        session.install(self.project, self.template, self.fixed)
        leaf = self.project / "src/empty.mjs"
        before = leaf.stat()
        session.install(self.project, self.fixed, self.broken)
        after = leaf.stat()
        self.assertNotEqual(before.st_ino, after.st_ino)
        self.assertEqual((before.st_size, before.st_mtime_ns), (after.st_size, after.st_mtime_ns))
        session.verify(self.project, self.broken)

    def test_install_refuses_to_overwrite_unexpected_bytes(self):
        session.install(self.project, self.template, self.fixed)
        leaf = self.project / "src/empty.mjs"
        leaf.write_bytes(b"export default 2;\n")
        with self.assertRaises(ValueError):
            session.install(self.project, self.fixed, self.broken)
        self.assertEqual(leaf.read_bytes(), b"export default 2;\n")

    def test_verify_rejects_extras_mutations_and_links_with_identical_bytes(self):
        session.verify(self.project, self.template)
        extra = self.project / "src/extra.mjs"
        extra.touch()
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)
        extra.unlink()
        probe = self.project / quick_tests.PROBE
        original = self.root / "original"
        probe.rename(original)
        probe.write_bytes(b"changed")
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)
        for link in (os.symlink, os.link):
            with self.subTest(link=link.__name__), self.assertRaises(ValueError):
                probe.unlink()
                link(original, probe)
                session.verify(self.project, self.template)

    def test_verify_rejects_linked_root_and_parent_with_identical_contents(self):
        alias = self.root / "alias"
        alias.symlink_to(self.project, target_is_directory=True)
        with self.assertRaises(ValueError):
            session.verify(alias, self.template)
        source = self.project / "src"
        original = self.root / "original"
        source.rename(original)
        source.symlink_to(original, target_is_directory=True)
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)

    def test_verify_rejects_stale_sibling_above_the_leaf_directory(self):
        path = Path("src/area-01/items/extra-0000.mjs")
        files = {**self.template, path: b"one"}
        session.install(self.project, self.template, files)
        (self.project / "src/area-01/obsolete").mkdir()
        with self.assertRaisesRegex(ValueError, "Unexpected fixture contents"):
            session.verify(self.project, files)

    def test_verify_rejects_cache_entries_and_invalid_outputs(self):
        cache = self.project / "cache/stale"
        cache.touch()
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)
        cache.unlink()
        output = self.project / ".nativebuild"
        output.rmdir()
        output.symlink_to(self.project / "cache", target_is_directory=True)
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)
        output.unlink()
        output.touch()
        with self.assertRaises(ValueError):
            session.verify(self.project, self.template)

    @unittest.skipUnless(sys.platform == "darwin", "macOS sampler")
    def test_teardown_only_counts_towards_active_time(self):
        def sample(ms):
            return dict(wall_ms=ms, samples=[], missed_samples=0)

        rows = [dict(phase=phase, tests=expected, runners={
            "fresh": dict(sample(4), teardown=sample(2)), "session": sample(3), "nativebuild": sample(8)
        }) for phase, _, expected in self.phases]
        rows[3]["stale_refusal"] = sample(30)
        rows[4]["idle"] = sample(50)
        rows[-1]["idle"] = sample(70)
        summary = session.summarize(dict(rows=rows, teardown=sample(5)))
        self.assertEqual(summary["idle"]["dependency-fixed"]["wall_ms"], 50)
        self.assertEqual(summary["idle"]["repeat-2"]["wall_ms"], 70)
        self.assertEqual(summary["active_ms"], {"fresh": 42, "session": 26, "nativebuild": 56})
        self.assertEqual(summary["paired_ms"]["median"], -1)
        self.assertEqual(summary["session_faster"], 2)
        self.assertEqual(summary["stale_refusals"], 1)
        self.assertEqual(summary["suite_requests"], 21)
        self.assertEqual(summary["outcomes"], 21 * 246)
