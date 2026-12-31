"""Small standard-library stdio client shared by the CI gate and release probes."""
import argparse
import json
from pathlib import Path
import select
import subprocess

VERSION = "2025-11-25"


class Client:
    def __init__(self, binary, roots=(), current=False, **options):
        args = ["--current-project"] * current + [arg for path in roots for arg in ("--root", str(path))]
        self.proc = subprocess.Popen([binary, "mcp", *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options)
        self.sequence = 0

    def send(self, value):
        if not isinstance(value, bytes):
            value = json.dumps(value, separators=(",", ":")).encode()
        self.proc.stdin.write(value + b"\n")
        self.proc.stdin.flush()

    def receive(self):
        if not select.select([self.proc.stdout], [], [], 20)[0]:
            raise ValueError("MCP reply timed out")
        line = self.proc.stdout.readline(256 * 1024)
        if not line.endswith(b"\n"):
            raise ValueError("Missing or oversized MCP reply")
        return json.loads(line)

    def request(self, method, params=None):
        self.sequence += 1
        self.send(dict(jsonrpc="2.0", method=method, id=self.sequence, params=params or {}))
        response = self.receive()
        if response.get("id") != self.sequence or response.get("jsonrpc") != "2.0":
            raise ValueError("Unexpected MCP response")
        return response

    def initialize(self, version=VERSION):
        params = dict(protocolVersion=version, capabilities={},
                      clientInfo=dict(name="nativebuild-check", version="1"))
        result = self.request("initialize", params)["result"]
        if result["protocolVersion"] != VERSION or "tools" not in result["capabilities"]:
            raise ValueError("Incompatible MCP server")
        self.send(dict(jsonrpc="2.0", method="notifications/initialized"))
        return result

    def call(self, name, /, **args):
        return self.request("tools/call", dict(name="nativebuild_" + name, arguments=args))

    def close(self):
        try:
            self.proc.stdin.close()
            if self.proc.wait(timeout=5) or self.proc.stderr.read() or self.proc.stdout.read():
                raise ValueError("Unexpected MCP output or exit")
        finally:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait()
            self.proc.stdout.close()
            self.proc.stderr.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def expand(client, tools):
    """Replace shortened listings with the full schemas that the server enforces."""
    if not any("every option" in tool["description"] for tool in tools if tool["name"] == "nativebuild_discover"):
        raise ValueError("Partial listings must say where to read every option")
    for tool in tools:
        short = tool["inputSchema"]
        if short.get("additionalProperties") is False:
            continue
        details = client.call("discover", tool=tool["name"])["result"]["structuredContent"]
        full = details["inputSchema"]
        fields = short["properties"]
        if "oneOf" in full:
            actions = [branch["properties"]["action"]["const"] for branch in full["oneOf"]]
            if (details["name"] != tool["name"] or short["required"] != ["action"] or fields != {"action": {"type": "string", "enum": actions}}):
                raise ValueError("A listed tool contradicts its full schema")
            tool["inputSchema"] = full
            continue
        if (details["name"] != tool["name"] or full.get("additionalProperties") is not False
                or short.get("required", []) != full.get("required", [])
                or not set(full.get("required", [])) <= fields.keys() <= full["properties"].keys()
                or any(set(map(str, value.items())) - set(map(str, full["properties"][name].items())) for name, value in fields.items())):
            raise ValueError("A listed tool contradicts its full schema")
        tool["inputSchema"] = full


def tool_list(binary):
    with Client(binary) as client:
        client.initialize()
        response = client.request("tools/list")
        expand(client, response["result"]["tools"])
        if "nextCursor" in response["result"] or not response["result"]["tools"]:
            raise ValueError("Expected a complete tools/list response")
        return json.dumps(response, separators=(",", ":")).encode()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", required=True, type=Path)
    parser.add_argument("--list", required=True, type=Path)
    args = parser.parse_args()
    args.list.write_bytes(tool_list(args.binary.resolve()))
