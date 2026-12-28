"""Offline checks for the Linux image report. No worker or container starts."""
import json
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "tools")]
import ci_parity
import linux_images as images


class LinuxImages(unittest.TestCase):
    def report(self, codes):
        route = mock.Mock(return_value=("sha256:" + "a" * 64, ["run"], "image"))
        with mock.patch.object(images, "execute", side_effect=["b" * 40 + "\n", ""]), \
                mock.patch.object(images.platform, "machine", return_value="aarch64"), \
                mock.patch.object(images.time, "monotonic", side_effect=[10, 12]), \
                mock.patch.object(images, "smoke", side_effect=codes):
            return json.loads(json.dumps(images.report(route, "sqlite-web")))

    def test_reports_feed_the_comparison(self):
        good = self.report([0, 1])
        self.assertTrue(ci_parity.compare(good, good)["parity"])
        for codes in ([1, 1], [0, 0], [0, 125]):
            self.assertFalse(ci_parity.compare(good, self.report(codes))["parity"], codes)

    def test_rejects_uncommitted_fixtures(self):
        with mock.patch.object(images, "execute", side_effect=["b" * 40, " M app.js"]):
            with self.assertRaisesRegex(ValueError, "Commit the fixture"):
                images.report(mock.Mock(), "sqlite-web")

    def test_workflows_pin_actions_and_have_no_write_access(self):
        for path in (images.ROOT / ".github/workflows").glob("*.yml"):
            text = path.read_text()
            for action in re.findall(r"uses: (\S+)", text):
                self.assertRegex(action, r"@[0-9a-f]{40}$")
            self.assertIn("permissions:\n  contents: read\n", text)
            self.assertNotRegex(text, r"(?m)^\s+[a-z-]+: write|secrets\.")


if __name__ == "__main__":
    unittest.main()
