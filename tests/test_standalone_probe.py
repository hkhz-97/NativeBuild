import errno
import hashlib
from http.client import HTTPResponse
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from standalone_probe import clone, probe_export, read_route


class DirectoryCloneTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "server.js").write_text("original")
        (self.source / "alias").symlink_to("server.js")

    def test_native_copy_and_cross_volume_fallback_keep_writes_private(self):
        direct, fallback = self.root / "direct", self.root / "fallback"
        clone(self.source, direct)
        with patch("standalone_probe._clonefile", return_value=-1), \
                patch("standalone_probe.ctypes.get_errno", return_value=errno.EXDEV):
            clone(self.source, fallback)
        for copy in (direct, fallback):
            self.assertTrue((copy / "alias").is_symlink())
            (copy / "alias").write_text("changed")
            self.assertEqual((copy / "server.js").read_text(), "changed")
            self.assertEqual((self.source / "server.js").read_text(), "original")

    def test_never_merge_stale_destinations_or_follow_directory_aliases(self):
        link = self.root / "alias"
        link.symlink_to(self.source)
        with patch("standalone_probe._clonefile") as syscall:
            for source, target in ((self.source, self.source / "inside"), (self.source, link / "inside"),
                                   (link, self.root / "new"), (self.source, link)):
                with self.assertRaises((ValueError, FileExistsError)):
                    clone(source, target)
            syscall.assert_not_called()

    def test_partial_clone_and_access_failure_do_not_fall_back_onto_stale_data(self):
        dest = self.root / "copy"

        def partial(*args):
            dest.mkdir()
            (dest / "old").touch()
            return -1

        with patch("standalone_probe._clonefile", return_value=-1), \
                patch("standalone_probe.ctypes.get_errno", return_value=errno.EACCES):
            with self.assertRaises(PermissionError):
                clone(self.source, dest)
        with patch("standalone_probe._clonefile", side_effect=partial), \
                patch("standalone_probe.ctypes.get_errno", return_value=errno.ENOTSUP):
            with self.assertRaises(FileExistsError):
                clone(self.source, dest)
        self.assertEqual(list(dest.iterdir()), [dest / "old"])


class StandaloneProbeTests(unittest.TestCase):
    def test_require_the_loopback_listener_and_exact_body_without_following_redirects(self):
        process = Mock(pid=123)
        process.poll.return_value = None
        expected = hashlib.sha256(b"current").hexdigest()
        with patch("standalone_probe.socket.socket") as sock, patch("standalone_probe.HTTPConnection") as client, \
                patch("standalone_probe.subprocess.run") as listeners:
            sock.return_value.__enter__.return_value.connect_ex.return_value = 0
            listeners.return_value = Mock(returncode=0, stdout="p123\nn*:1234\n")
            with self.assertRaisesRegex(RuntimeError, "loopback"):
                read_route(process, 1234, "nb-measure-edit", expected)
            client.assert_not_called()
            listeners.return_value.stdout = "p123\nn127.0.0.1:1234\n"
            http = client.return_value
            response = http.getresponse.return_value
            response.status = 200
            response.length = 0
            response.read.return_value = b"current"
            read_route(process, 1234, "nb-measure-edit", expected)
            http.request.assert_called_once_with("GET", "/nb-measure-edit")
            for status, body in [(200, b"old"), (302, b"current")]:
                response.status = status
                response.read.return_value = body
                with self.assertRaisesRegex(RuntimeError, "differs"):
                    read_route(process, 1234, "nb-measure-edit", expected)
            # A bounded HTTPResponse.read can return the exact expected prefix
            # at EOF despite a larger declared Content-Length.
            connection = Mock()
            connection.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\ncurrent")
            partial = HTTPResponse(connection)
            partial.begin()
            http.getresponse.return_value = partial
            with self.assertRaisesRegex(RuntimeError, "differs"):
                read_route(process, 1234, "nb-measure-edit", expected)
            self.assertEqual(http.close.call_count, 4)

    def test_reject_links_and_stop_the_server_even_when_the_check_fails(self):
        with tempfile.TemporaryDirectory() as root:
            scratch = Path(root).resolve()
            project = scratch / "app"
            project.mkdir()
            server = project / "server.js"
            target = scratch / "elsewhere"
            target.touch()
            server.symlink_to(target)
            with self.assertRaisesRegex(RuntimeError, "entry point"):
                probe_export(project, "nb-measure-x", "", scratch, "")
            server.unlink()
            server.touch()
            with patch("standalone_probe.socket.socket") as sock, patch("standalone_probe.subprocess.Popen") as popen, \
                    patch("standalone_probe.read_route", side_effect=RuntimeError("test failed")), \
                    patch("standalone_probe._stop") as stop:
                sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
                popen.return_value.poll.return_value = None
                with self.assertRaisesRegex(RuntimeError, "test failed"):
                    probe_export(project, "nb-measure-x", "", scratch, "", ["sandbox-exec", "-f", "policy"])
                args, options = popen.call_args
                self.assertEqual(args[0][:3], ["sandbox-exec", "-f", "policy"])
                self.assertTrue(options["start_new_session"])
                self.assertEqual(options["env"]["HOSTNAME"], "127.0.0.1")
                self.assertFalse(options["cwd"].parent.exists())
                stop.assert_called_once_with(popen.return_value, {})
