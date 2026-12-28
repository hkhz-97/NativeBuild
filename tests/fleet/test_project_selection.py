"""Exercise the local pilot on synthetic trees without launching a test runner."""
import os
from pathlib import Path
import tempfile
import unittest

from project_selection import select


class ProjectSelectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "project"
        self.root.mkdir()

    def write(self, name, size=0):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        return name

    def test_longest_first_has_stable_ties_and_exact_coverage(self):
        files = [self.write(f"src/{k}.test.ts", size)
                 for k, size in zip("abcdefg", (10, 9, 8, 5, 5, 4, 1))]
        expected = [[files[i] for i in indices] for indices in ((0, 5), (1, 4), (2, 3, 6))]
        reversed_files = files[::-1]
        self.assertEqual(select(self.root, files, 3), expected)
        self.assertEqual(select(self.root, reversed_files, 3), expected)
        self.assertEqual(select(self.root, reversed_files, 1), [files])
        self.assertEqual(reversed_files, files[::-1])

    def test_empty_files_fill_all_shards_and_supported_extensions_are_literal(self):
        files = [self.write(f"__tests__/case-{i}.unit.spec.{ext}")
                 for i, ext in enumerate(("ts", "tsx", "js", "jsx", "mts", "cts", "mjs", "cjs"))]
        self.assertEqual(select(self.root, files, 3), [files[i::3] for i in range(3)])
        self.assertEqual(select(self.root, files[:1], 1), [files[:1]])

    def test_count_bounds_and_exact_input_types(self):
        files = [self.write(f"unit/a{i:03}.test.ts") for i in range(513)]
        for n in (1, 3):
            groups = select(self.root, files[:512], n)
            self.assertEqual(len(groups), n)
            self.assertTrue(all(groups))
            self.assertCountEqual([path for group in groups for path in group], files[:512])
        for bad in (0, 2, 4, 3.0, True, None, "1"):
            with self.subTest(shards=bad), self.assertRaises(ValueError):
                select(self.root, files[:3], bad)
        for bad in (None, [], (), files[0], [1], [Path(files[0])], [files[0]] * 2,
                    [files[0], files[0].upper().replace(".TEST.TS", ".test.ts")], files):
            with self.assertRaises(ValueError):
                select(self.root, bad, 1)
        with self.assertRaises(ValueError):
            select(self.root, files[:2], 3)

    def test_reject_patterns_aliases_flags_and_unreviewable_names_even_when_present(self):
        for path in (
            "-a.test.ts", "--watch/a.test.ts", "src/-a.spec.ts", "src/*.test.ts", "?.test.ts",
            "a[1].spec.ts", "{a,b}.test.ts", "@(x).test.ts", "foo:1.test.ts", "x\\a.test.ts",
            "two words.test.ts", "a\ntest.test.ts", "a..b.test.ts", "a./b.test.ts", ".hidden.test.ts",
            "src/.hidden/a.test.ts", "src/a.ts", "a.test.TS", "a.test.mtsx", "a.spec.cjsx",
            "a.spec.ts.snap", "test.ts", "a.test.ts#",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                select(self.root, [self.write(path)], 1)

    def test_reject_ignored_components_case_insensitively_at_every_depth(self):
        for name in ("node_modules", ".git", ".next", "COVERAGE", "demo-oci", "Auth.json",
                     "service-account.json", "target", "Build", "dist", "tmp", "private",
                     "test-results", "playwright-report", "secrets", "credentials.foo",
                     "id_ed25519", "key.pem", "key.pfx", "x.sqlite-wal", "x.db-journal"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                select(self.root, [self.write(f"lib/{name}/a.test.ts")], 1)
        for name in ("credentials.test.ts", "secrets.test.ts", "a.log.test.ts"):
            with self.assertRaises(ValueError):
                select(self.root, [self.write(name)], 1)

    def test_missing_and_noncanonical_filters_are_never_normalized(self):
        name = self.write("src/a.test.ts")
        for bad in ("", "src/missing.test.ts", "src/A.test.ts", "SRC/a.test.ts",
                    "./src/a.test.ts", "src//a.test.ts", "src/./a.test.ts",
                    "src/../src/a.test.ts", "../project/src/a.test.ts", str(self.root / name)):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                select(self.root, [bad], 1)
        (self.root / name).unlink()
        with self.assertRaises(ValueError):
            select(self.root, [name], 1)

    def test_no_links_in_root_parents_or_test_files_and_no_special_files(self):
        name = self.write("src/link-target.test.ts")
        alias = self.base / "project-alias"
        alias.symlink_to(self.root, target_is_directory=True)
        parent = self.base / "parent-alias"
        parent.symlink_to(self.base, target_is_directory=True)
        for root in (alias, parent / "project", self.base / "missing", self.root / name):
            with self.assertRaises(ValueError):
                select(root, [name], 1)
        (self.root / "linked").symlink_to("src", target_is_directory=True)
        (self.root / "alias.test.ts").symlink_to(name)
        (self.root / "dir.spec.ts").mkdir()
        os.mkfifo(self.root / "pipe.test.ts")
        for path in ("linked/link-target.test.ts", "alias.test.ts", "dir.spec.ts", "pipe.test.ts"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                select(self.root, [path], 1)
        os.link(self.root / name, self.base / "outside")
        with self.assertRaises(ValueError):
            select(self.root, [name], 1)

    def test_substring_filters_cannot_expand_to_other_shards_or_unselected_tests(self):
        first = self.write("src/cart.test.ts", 5)
        for prefix in ("node_modules", ".next", ".git", "dist"):
            self.write(f"{prefix}/src/cart.test.tsx")
        self.write("src/cart.test.ts.snap")
        self.assertEqual(select(self.root, [first], 1), [[first]])
        second = self.write("other/src/CART.test.tsx", 4)
        third = self.write("src/other.test.ts", 3)
        with self.assertRaises(ValueError):
            select(self.root, [first], 1)
        self.assertEqual(select(self.root, [first, second], 1), [[first, second]])
        with self.assertRaises(ValueError):
            select(self.root, [first, second, third], 3)
        fourth = self.write("src/extra.test.mts")
        self.write("src/extra.test.mtsx")
        with self.assertRaises(ValueError):
            select(self.root, [fourth], 1)
