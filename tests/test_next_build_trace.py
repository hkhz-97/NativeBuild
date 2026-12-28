import json
import unittest

from next_build_trace import parse_build_trace


def events():
    names = ("run-turbopack", "run-typescript", "static-check", "static-generation", "output-standalone")
    children = [dict(name=name, traceId="fresh", id=i + 2, parentId=1, timestamp=2000 + i * 1000, duration=750)
                for i, name in enumerate(names)]
    return children + [dict(name="next-build", traceId="fresh", id=1, timestamp=1000, duration=6666,
                            tags=dict(version="16.5.1", bundler="turbopack"))]


def encode(spans):
    return (json.dumps(spans[:2]) + "\n" + json.dumps(spans[2:]) + "\n").encode()


class BuildTraceTests(unittest.TestCase):
    def test_child_clocks_split_only_the_existing_next_typescript_span(self):
        spans = events()
        spans[-1]["tags"]["nativebuildTsc"] = [["show_config", 3020, 130], ["no_emit", 3200, 510]]
        parts = {}
        build = parse_build_trace(encode(spans), 8, set(), typescript=parts)
        self.assertEqual(parts, dict(show_config=.13, no_emit=.51, other=.11))
        self.assertAlmostEqual(sum(parts.values()), build["typescript"])
        self.assertAlmostEqual(sum(build.values()), 8)
        with self.assertRaises(ValueError):
            parse_build_trace(encode(spans), 8, set())

    def test_child_clocks_reject_stale_incomplete_or_overlapping_launches(self):
        config, check = ["show_config", 3020, 130], ["no_emit", 3200, 510]
        for records in (None, {}, [config], [check, config], [config, check, check], [config, config],
                        [config, ["error", 3200, 10]], [config, ["no_emit", 3100, 50]],
                        [["show_config", 2999, 130], check], [config, ["no_emit", 3250, 501]],
                        [config, ["no_emit", 3200, False]], [config, ["no_emit", 3200, 0]],
                        [config, ["no_emit", 3200]], [config, None]):
            spans, seen, parts = events(), set(), {}
            if records is not None:
                spans[-1]["tags"]["nativebuildTsc"] = records
            with self.subTest(records=records), self.assertRaises(ValueError):
                parse_build_trace(encode(spans), 8, seen, typescript=parts)
            self.assertFalse(seen or parts)

    def test_splits_serial_work_across_batches_without_double_counting_concurrent_spans(self):
        spans = events()
        spans.insert(1, dict(spans[0], id=8, parentId=2))
        spans.insert(2, dict(spans[1], id=9, name="turbopack-persistence", parentId=1, duration=3000))
        seen = set()
        result = parse_build_trace(encode(spans), 8.125, seen)
        self.assertAlmostEqual(result.pop("outside_next"), 1.459)
        self.assertEqual(result, dict(turbopack=.75, typescript=.75, static_check=.75,
                                      static_generation=.75, standalone=.75, other_next=2.916))
        self.assertEqual(seen, {"fresh"})
        with self.assertRaises(ValueError):
            parse_build_trace(encode(spans), 8.125, seen)

    def test_only_integer_clock_can_round_down_by_less_than_a_millisecond(self):
        raw = encode(events())
        self.assertEqual(parse_build_trace(raw, 6, set())["outside_next"], 0)
        for build_ms in (6.0, 5, True, float("nan"), float("inf")):
            with self.subTest(build_ms=build_ms), self.assertRaises(ValueError):
                parse_build_trace(raw, build_ms, set())
        spans = events()
        spans[-1]["duration"] = 7000
        with self.assertRaises(ValueError):
            parse_build_trace(encode(spans), 6, set())

    def test_rejects_missing_or_ambiguous_measurements_without_consuming_the_id(self):
        spans = events()
        bad = [b"", b"{", b"{}", b"[null]", encode(spans[:-1]), encode(spans[1:]),
               encode(spans + [spans[-1]]), encode(spans + [dict(spans[1], id=9)])]
        for i, changes in [
                (-1, dict(tags=dict(version="16.5.2", bundler="turbopack"))),
                (-1, dict(tags=dict(version="16.5.1", bundler="webpack"))),
                (-1, dict(traceId="")), (-1, dict(parentId=3)), (0, dict(traceId="another")),
                (0, dict(parentId=5)), (1, dict(parentId=True)), (1, dict(id=2)),
                (0, dict(timestamp=900)), (4, dict(duration=2000)), (1, dict(timestamp=2500)),
                (3, dict(timestamp=1100)), (2, dict(timestamp=False)), (3, dict(duration=-10)),
                (-1, dict(duration=float("inf"))), (4, dict(timestamp=float("nan")))]:
            changed = events()
            changed[i].update(changes)
            bad.append(encode(changed))
        seen = set()
        for index, raw in enumerate(bad):
            with self.subTest(index=index), self.assertRaises(ValueError):
                parse_build_trace(raw, 9, seen)
        self.assertEqual(seen, set())


if __name__ == "__main__":
    unittest.main()
