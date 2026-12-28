import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import verify_type_graph as graph


class VerifyTypeGraphTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.project = Path(work.name).resolve()
        self.path = self.project / "tsconfig.tsbuildinfo"
        fixture = graph.quick_app.fixture.FIXTURE
        self.originals = {}
        for name in (graph.ROUTE, graph.quick_types.PROBE, Path("src/cart.mjs"),
                     Path("test/cart.test.mjs"), Path("test/shipping.test.mjs")):
            target = self.project / name
            target.parent.mkdir(parents=True, exist_ok=True)
            self.originals[name] = (fixture / name).read_bytes()
            target.write_bytes(self.originals[name])
        self.generated = graph.install(self.project)

    def evidence(self, prefix="./"):
        names = [graph.ROUTE, *self.generated]
        versions = [hashlib.sha256((self.project / name).read_bytes()).hexdigest() for name in names]
        versions[0] = dict(version=versions[0])
        return dict(fileNames=[prefix + str(name) for name in names], fileInfos=versions)

    def check(self, data, prefix="./"):
        self.path.write_text(json.dumps(data))
        graph.check(self.project, self.path, prefix, self.generated)

    def test_graph_keeps_the_edited_probe_and_test_sources_unchanged(self):
        self.assertEqual(len(self.generated), 273)
        self.assertEqual(self.generated, graph.type_graph_files())
        self.assertNotEqual((self.project / graph.ROUTE).read_bytes(), self.originals.pop(graph.ROUTE))
        for name, source in self.originals.items():
            self.assertEqual((self.project / name).read_bytes(), source)
        for prefix in ("./", "../../"):
            self.check(self.evidence(prefix), prefix)

    def test_missing_stale_and_duplicate_compiler_entries_fail(self):
        for name in (graph.ROUTE, Path("src/catalog.ts"), Path("src/group-15/item-15.ts")):
            with self.subTest(name=name):
                data = self.evidence()
                i = data["fileNames"].index("./" + str(name))
                data["fileInfos"][i] = dict(version="stale")
                with self.assertRaisesRegex(ValueError, "Stale compiled"):
                    self.check(data)
                data["fileNames"].pop(i)
                data["fileInfos"].pop(i)
                with self.assertRaisesRegex(ValueError, "Missing compiled"):
                    self.check(data)
        data = self.evidence()
        for values in data.values():
            values.append(values[-1])
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.check(data)

    def test_recompiled_changed_input_is_not_the_requested_graph(self):
        for name in (graph.ROUTE, Path("src/group-01/item-03.ts")):
            target = self.project / name
            original = target.read_bytes()
            target.write_bytes(original + b"\n")
            with self.assertRaisesRegex(ValueError, "Changed generated"):
                self.check(self.evidence())
            target.write_bytes(original)
