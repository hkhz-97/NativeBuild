"""Protocol and result checks for the macOS and Docker comparison. No live services."""
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import comparison_native
import measure_postgres_comparison as compare


class ComparisonTests(unittest.TestCase):
    @patch.object(compare.sp, "check_output")
    def test_require_local_linux_arm64_image_id(self, output):
        digest = "sha256:" + "0" * 64
        output.return_value = "linux arm64 " + digest + "\n"
        self.assertEqual(compare.resolve_image(["docker"], "postgres:18"), digest)
        for value in ("linux arm64 postgres:18", "linux amd64 " + digest, "linux arm64 " + digest + "0"):
            output.return_value = value
            with self.assertRaises(ValueError):
                compare.resolve_image(["docker"], "postgres:18")

    def test_validate_consistent_settings_and_timing_boundaries(self):
        phases = {name + "_ms": 10 for name in compare.PHASES}
        metadata = dict(version="180007", encoding="UTF8")
        row = dict(phases, metadata=metadata, wall_ms=180, restart_server_ms=8, restart_verified=True,
                   isolation_verified=True, teardown_verified=True, workers=4, coverage=11,
                   route="docker", connections_ms=[2] * 13)
        compare.validate(row, metadata)
        compare.validate(dict(row, route="native", container_ms=0), metadata)
        for change in (dict(metadata=dict(metadata, version="180006")), dict(restart_verified=False),
                       dict(isolation_verified=False), dict(teardown_verified=False), dict(coverage=10),
                       dict(workers=3), dict(restart_server_ms=11), dict(connections_ms=[2] * 12),
                       dict(tests_ms=0), dict(container_ms=0), dict(wall_ms=90)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare.validate(dict(row, **change), metadata)

    def test_split_server_events_pin_both_generations(self):
        observer = compare.NativeUsage()
        observer.observe("stderr", b"server 555\n", 0)
        observer.observe("stdout", b"serv", 0)
        observer.observe("stdout", b"er 101\nserver 102\n{}\n", 1)
        self.assertEqual([s.pid for s in observer.servers], [101, 102])

    @patch.object(comparison_native.select, "select", return_value=([True], [], []))
    def test_owner_protocol_ignores_test_harness_text_and_rejects_disconnect(self, _):
        child = Mock(stdout=BytesIO(b"running 1 test\n\nNB48 {\"pid\":101}\n"))
        self.assertEqual(comparison_native.receive(child), {"pid": 101})
        with self.assertRaisesRegex(RuntimeError, "readiness"):
            comparison_native.receive(child)

    @patch.object(comparison_native, "receive")
    @patch.object(comparison_native.sp, "Popen")
    def test_close_pipe_on_client_failure(self, launch, receive):
        with tempfile.TemporaryDirectory() as work:
            receive.return_value = dict(pid=101, host=work, init_ms=10, start_ms=1)
            owner = launch.return_value.__enter__.return_value
            with self.assertRaisesRegex(ValueError, "client error"):
                with comparison_native.native_cluster(Path(work) / "helper"):
                    raise ValueError("client error")
            owner.stdin.close.assert_called_once_with()
            owner.wait.assert_called_once_with(timeout=40)
