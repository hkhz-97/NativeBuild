"""No external connections. Exercise the batch plan, bundle and cleanup boundaries."""
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

import measure
import worker


def bundle(names):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in names:
            entry = tarfile.TarInfo(name)
            entry.size = 3
            archive.addfile(entry, io.BytesIO(b"abc"))
    data = buffer.getvalue()
    return data


class ControllerTests(unittest.TestCase):
    def test_explicit_peer_selection(self):
        for value in ("localhost", "guest@127.0.0.1", "guest@100.128.1.1",
                      "guest@100.64.0.2;exit", "-o@100.64.0.1"):
            with self.assertRaises(ValueError):
                measure.host(value)
        target = "guest@100.64.0.1"
        cmd = measure.command(target)
        self.assertIn("-oStrictHostKeyChecking=yes", cmd)
        self.assertIn("-oBatchMode=yes", cmd)
        self.assertEqual(cmd[-2], target)
        self.assertNotIn(target, cmd[-1])
        self.assertEqual(measure.command(None)[0], measure.PYTHON)
        with patch.object(measure, "compare") as compare, patch("sys.stderr", io.StringIO()):
            for args in ([], ["--host", target], ["--host", target, "--host", "other@100.64.0.1"],
                         ["--loopback", "--slots", "6", "--jobs", "9"]):
                with patch.object(sys, "argv", ["measure.py", *args]), self.assertRaises(SystemExit):
                    measure.main()
            compare.assert_not_called()

    def test_equal_coverage_and_concurrency(self):
        for route in measure.ROUTES:
            for slots in (3, 6):
                plan = measure.assign(route, 12, "tiny", slots)
                self.assertEqual(len(plan), 3 if route == "distributed" else 1)
                self.assertEqual(sum(p[0] for p in plan), 1 if route == "serial" else slots)
                result = [worker.dispatch(dict(slots=n, jobs=jobs, workload=workload),
                                          lambda i, case: (i, case)) for n, jobs, workload in plan]
                self.assertEqual(sorted(row for host in result for row in host),
                                 [(i, "tiny") for i in range(12)])

    def test_no_exec_or_arbitrary_input(self):
        request = dict(slots=1, jobs=[0], workload="tiny")
        for change in (dict(slots=True), dict(slots=2), dict(workload="shell"),
                       dict(project="."), dict(jobs=[0, 0]), dict(jobs=[False]),
                       dict(jobs=[worker.MAX_JOBS]), dict(jobs=[])):
            with self.assertRaises(ValueError):
                worker.dispatch({**request, **change}, self.fail)

    def test_bundle_requires_exact_inventory(self):
        data = bundle(worker.FILES)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            worker.unpack(root, data)
            self.assertEqual(sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()),
                             sorted(worker.FILES))
        for payload in (bundle(worker.FILES[:-1]),
                                  bundle([*worker.FILES, worker.FILES[0]]),
                                  bundle(["../outside"]), bundle([".env"])):
            with tempfile.TemporaryDirectory() as work, self.assertRaises(ValueError):
                worker.unpack(Path(work), payload)

    def test_send_same_verified_payload_to_every_worker(self):
        copies = []

        class Reader:
            def start(self, stream):
                data = io.BytesIO()
                while True:
                    frame = stream.get(timeout=2)
                    if isinstance(frame, str):
                        data.write(bytes(4) + frame.encode("ascii"))
                        break
                    data.write(frame)
                data.seek(0)
                copies.append(worker.read_bundle(data))
                return 1

        with patch.object(measure, "members", return_value=[(n, b"abc") for n in worker.FILES]):
            report = measure.provision([Reader() for _ in range(3)])
        self.assertEqual(len(copies), 3)
        self.assertEqual(len(set(copies)), 1)
        self.assertTrue(report["setup_includes_pack"])
        self.assertEqual(report["bundle_bytes"], len(copies[0][0]))
        with tempfile.TemporaryDirectory() as work:
            worker.unpack(Path(work), copies[0][0])

    def test_packaging_failure_releases_blocked_readers(self):
        done = []

        class Reader:
            def start(self, stream):
                while stream.get(timeout=2) is not None:
                    pass
                done.append(True)

        with patch.object(measure, "members", side_effect=ValueError("input changed")), \
                self.assertRaisesRegex(ValueError, "input changed"):
            measure.provision([Reader() for _ in range(3)])
        self.assertEqual(done, [True] * 3)

    def test_every_session_closes_on_setup_or_validation_failure(self):
        for failed in ("start", "run"):
            closed = []

            class FakeSession:
                def __init__(self, target):
                    self.target = target

                def start(self, *_):
                    if failed == "start" and self.target == "bad":
                        raise ValueError("setup")
                    return 0

                def run(self, _):
                    raise ValueError("validation")

                def close(self):
                    closed.append(self.target)

            with patch.object(measure, "Session", FakeSession), \
                    patch.object(measure, "package"), \
                    self.assertRaisesRegex(ValueError, "setup" if failed == "start" else "validation"):
                measure.compare(["bad", "good"], 3, 1, ["tiny"], 3)
            self.assertCountEqual(closed, [None, "bad", "good"])

    def test_timeout_drains_late_result_before_worker_cleanup(self):
        # A local subprocess stands in for a peer finishing an active batch.
        with tempfile.TemporaryDirectory() as work:
            marker = Path(work) / "clean"
            script = """
import sys
from pathlib import Path
sys.stdin.buffer.read()
print("[]")
Path(sys.argv[1]).touch()
"""
            session = measure.Session(None)
            session.ready = True
            session.process = subprocess.Popen(
                [sys.executable, "-I", "-B", "-c", script, str(marker)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
            with patch.object(session, "exchange", side_effect=TimeoutError) as exchange:
                try:
                    with self.assertRaises(TimeoutError):
                        session.run((1, list(range(12)), "cpu"))
                finally:
                    session.close()
                self.assertEqual(exchange.call_count, 1)
                self.assertGreaterEqual(exchange.call_args.args[1], 12 * worker.WAVE_SECONDS)
            self.assertTrue(marker.exists())
            self.assertEqual(session.process.returncode, 0)

    def test_full_cost_includes_first_wave_and_cleanup(self):
        def fake_summary(_):
            return {"routes": {name: {"total_ms": value} for name, value in
                               zip(measure.ROUTES, (300, 200, 125))}}

        with patch.object(measure, "provision", return_value={"setup_ms": 5, "pack_ms": 2}), \
                patch.object(measure, "parallel", return_value=[1, 2, 3]), \
                patch.object(measure, "trial", return_value={"wall_ms": 10}), \
                patch.object(measure, "elapsed", return_value=5), \
                patch.object(measure, "summarize", side_effect=fake_summary):
            report = measure.compare(["a", "b"], 3, 1, ["tiny", "cpu"], 3)
        self.assertEqual(report["distribution_cost_ms"], 20)
        self.assertEqual(report["net_saving_ms"], 130)


if __name__ == "__main__":
    unittest.main()
