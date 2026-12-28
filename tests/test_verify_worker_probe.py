import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import verify_worker_probe as probe


class WorkerProbeTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="nativebuild-quick-")
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.project = self.root / "app"
        self.entry = self.project / "node_modules/vitest/vitest.mjs"
        self.entry.parent.mkdir(parents=True)
        self.entry.write_bytes(probe.ENTRY)
        self.marker = self.root / "workers.json"

    def test_only_disposable_original_entry_can_be_instrumented(self):
        with self.assertRaises(ValueError):
            probe.install(self.project, self.root.parent)
        self.entry.write_bytes(probe.ENTRY + b"\n")
        with self.assertRaises(ValueError):
            probe.install(self.project, self.root)
        self.entry.write_bytes(probe.ENTRY)
        self.marker.touch()
        with self.assertRaises(ValueError):
            probe.install(self.project, self.root)
        self.assertEqual(self.entry.read_bytes(), probe.ENTRY)

    def evidence(self, workers=2):
        rows = []
        for i in range(12):
            # Next batch starts before this one exits.
            base = (i // workers) * 6
            row = {key: (base + offset) * 1000000 for offset, key in
                   enumerate(("spawn", "start", "online", "started", "run", "finished", "stopped", "exit"), 1)}
            rows.append(dict(row, workers=workers, vite=False))
        return dict(ticket=self.marker.with_suffix(".ticket").read_text(), total=40000000,
                    clean=True, files=12, rows=rows)

    def test_overlapping_shutdown_and_replay(self):
        marker = probe.install(self.project, self.root)
        for workers in (2, 4):
            evidence = self.evidence(workers)
            marker.write_text(json.dumps(evidence))
            result = probe.read(marker, workers, 12, True)
            window = (12 // workers - 1) * 6 + 1
            self.assertEqual(result, dict(entry_to_spawn=1, first_spawn_to_run=4, run_window=window,
                                         finish_to_exit=35-window, median_startup=3, median_shutdown=2, total=40))
            self.assertFalse(marker.exists())
            marker.write_text(json.dumps(evidence))
            with self.assertRaisesRegex(ValueError, "Stale"):
                probe.read(marker, workers, 12, True)
            marker.unlink()

    def test_reject_incomplete_or_incompatible_workers(self):
        marker = probe.install(self.project, self.root)
        for change in (dict(exit=None), dict(stopped=1), dict(online=1.5), dict(started=0),
                       dict(workers=4), dict(vite=True)):
            evidence = self.evidence()
            evidence["rows"][-1].update(change)
            marker.write_text(json.dumps(evidence))
            with self.subTest(change=change), self.assertRaises(ValueError):
                probe.read(marker, 2, 12, True)
        for change in (dict(clean=False), dict(total=35000000), dict(files=11), dict(rows=[])):
            marker.write_text(json.dumps(dict(self.evidence(), **change)))
            with self.subTest(change=change), self.assertRaises(ValueError):
                probe.read(marker, 2, 12, True)

    @unittest.skipUnless(shutil.which("node"), "Requires Node.js")
    def test_observe_real_worker_threads_in_a_stub_launcher(self):
        marker = probe.install(self.project, self.root)
        dist = self.entry.parent / "dist"
        (dist / "workers").mkdir(parents=True)
        (dist / "cli.js").write_text("""
const { Worker } = require("node:worker_threads");
for (const filepath of ["a", "b"]) {
  const worker = new Worker(__dirname + "/workers/threads.js");
  function send(type, context) {
    worker.postMessage({__vitest_worker_request__: true, type, context});
  }
  worker.on("message", ({type}) => {
    if (type === "started") send("run", {files: [{filepath}]});
    if (type === "testfileFinished") send("stop");
  });
  send("start", {pool: "threads", config: {maxWorkers: 2, isolate: true, experimental: {viteModuleRunner: true}}});
}
""")
        (dist / "workers/threads.js").write_text("""
const { parentPort } = require("node:worker_threads");
parentPort.on("message", ({type}) => {
  const response = {start: "started", run: "testfileFinished", stop: "stopped"}[type];
  parentPort.postMessage({__vitest_worker_response__: true, type: response});
  if (type === "stop") parentPort.close();
});
""")
        subprocess.run(["node", self.entry], cwd=self.project, env={}, check=True, timeout=10,
                       executable=shutil.which("node"))
        result = probe.read(marker, 2, 2, False)
        self.assertGreater(result["median_shutdown"], 0)
        self.assertAlmostEqual(result["total"], sum(result[k] for k in (
            "entry_to_spawn", "first_spawn_to_run", "run_window", "finish_to_exit")))
