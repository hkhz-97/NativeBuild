"""Connect the MCP server to a simulated Apple Container CLI. No VM starts."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp_client import Client
from review_host import connected, data, wait
from test_mcp import BINARY


class Simulated(unittest.TestCase):
    """The server never uses a client's PATH. It takes this host-supplied tool directory."""

    def attach(self, home, roots, tool="container"):
        self.env = dict(HOME=str(home), TMPDIR=str(home), NATIVEBUILD_HOME=str(home / "state"),
                        PATH="/usr/bin:/bin", NATIVEBUILD_MCP_POSTGRES_BIN=str(home / "tools"))
        self.home, self.roots, self.tool, self.key = home, roots, tool, 0
        context = connected(BINARY, roots, self.env, home)
        self.client, self.host = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)

    def review_only(self):
        client = Client(BINARY, self.roots, env=self.env, cwd=self.home)
        self.addCleanup(client.close)
        client.initialize()
        return client

    def read(self, action, **args):
        return data(self.client.call(self.tool, action=action, **args))

    def submit(self, action, client=None, **args):
        self.key += 1
        return data((client or self.client).call(self.tool, action=action, request_key=f"key-{self.key}", **args))

    def finish(self, job, allow=True):
        self.host.decide(job, allow)
        return wait(self.client, job)

    def change(self, action, status="passed", **args):
        job = self.finish(self.submit(action, **args))
        self.assertEqual(job["status"], status, json.dumps(job, indent=1))
        return job["result"]

    def refused(self, action, reason="", **args):
        with self.assertRaisesRegex(ValueError, reason):
            self.submit(action, **args)

    def invalid(self, action, **args):
        """The closed schema rejects these inputs before any plan."""
        with self.assertRaises(KeyError):
            self.submit(action, **args)
