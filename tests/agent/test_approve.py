"""Answer real MCP requests in `nativebuild approve` on a pseudo-terminal."""
import os
import pty
import signal
import subprocess
import threading
import time

from mcp_client import Client
from review_host import data, wait
from test_mcp import BINARY
from test_runs import Runs as Base


class Window:
    def __init__(self, env, *args):
        self.pid, self.terminal = pty.fork()
        if self.pid == 0:
            os.execve(BINARY, [str(BINARY), *(args or ["approve"])], env)
        self.text = ""
        self.code = None
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        while True:
            try:
                chunk = os.read(self.terminal, 4096)
            except OSError:
                return
            if not chunk:
                return
            self.text += chunk.decode()

    def expect(self, text, count=1):
        until = time.monotonic() + 20
        while self.text.count(text) < count:
            if time.monotonic() > until:
                raise AssertionError(f"Missing {text!r} in {self.text!r}")
            time.sleep(.02)

    def answer(self, text):
        os.write(self.terminal, text.encode())

    # A test runner in the background can pass on an ignored SIGINT.
    def close(self, number=signal.SIGTERM):
        if self.code is None:
            os.kill(self.pid, number)
            self.code = os.waitpid(self.pid, 0)[1]
            os.close(self.terminal)


class Approve(Base):
    def window(self):
        window = Window(self.env)
        self.addCleanup(window.close)
        return window

    def client(self):
        client = Client(BINARY, [self.app], env=self.env, cwd=self.work)
        self.addCleanup(client.close)
        client.initialize()
        return client

    def ask(self, client):
        return self.submit(client, "run_task", task="check")

    def test_answers(self):
        client = self.client()
        job = self.ask(client)
        self.assertEqual(job["status"], "review_only")
        self.assertIn("nativebuild approve", job["result"]["message"])
        self.assertFalse(data(client.call("discover"))["execution"])
        window = self.window()
        window.expect("Waiting for requests")
        # The connected client sees the window without a restart.
        self.assertTrue(data(client.call("discover"))["execution"])
        for number, (answer, status) in enumerate((("y\n", "passed"), ("n\n", "refused"), ("\n", "refused"),
                                                   ("yes please\n", "refused"), ("y\n", "passed")), 1):
            with self.subTest(answer=answer):
                job = self.ask(client)
                window.expect("Allow this once?", number)
                window.answer(answer)
                self.assertEqual(wait(client, job)["status"], status)
        self.assertIn(f"project: {self.app}", window.text)
        self.assertNotIn("Ignored", window.text)
        self.assertIn("run code from this project", window.text)
        window.close()
        self.assertEqual(self.ask(client)["status"], "review_only")

    def choose(self, mode, says):
        terminal = Window(self.env, "mode", mode)
        self.addCleanup(terminal.close)
        terminal.expect(says)

    def test_modes(self):
        client = self.client()
        for mode in ("checks", "bypass"):
            result = subprocess.run([BINARY, "mode", mode], env=self.env, capture_output=True,
                                    text=True, stdin=subprocess.DEVNULL)
            self.assertEqual(result.returncode, 1)
            self.assertIn("your own terminal", result.stderr)
        self.assertEqual(self.ask(client)["status"], "review_only")
        self.choose("checks", "without asking")
        self.assertTrue(data(client.call("discover"))["execution"])
        self.assertEqual(wait(client, self.ask(client))["status"], "passed")
        # Later edits would run without another decision.
        watch = dict(project=str(self.app), task="check")
        self.assertEqual(self.submit(client, "watch", **watch)["status"], "review_only")
        self.choose("bypass", "without asking")
        self.assertEqual(wait(client, self.ask(client))["status"], "passed")
        self.assertNotEqual(self.submit(client, "watch", **watch)["status"], "review_only")
        subprocess.run([BINARY, "mode", "ask"], env=self.env, check=True, capture_output=True)
        self.assertEqual(self.ask(client)["status"], "review_only")

    def test_earlier_keys_do_not_answer(self):
        client, window = self.client(), self.window()
        window.expect("Waiting for requests")
        window.answer("y\ny\n")
        time.sleep(.2)
        job = self.ask(client)
        window.expect("Allow this once?")
        time.sleep(.5)
        job = data(client.call("request", handle=job["handle"]))
        self.assertEqual(job["status"], "awaiting_approval")
        data(client.call("request", handle=job["handle"], cancel=True))
        window.expect("ended without an answer")
        self.assertEqual(wait(client, job)["status"], "cancelled")
        job = self.ask(client)
        window.expect("Allow this once?", 2)
        window.answer("y\n")
        self.assertEqual(wait(client, job)["status"], "passed")

    def test_one_window(self):
        window = self.window()
        window.expect("Waiting for requests")
        second = self.window()
        second.expect("Another approval window is open")
        window.close(signal.SIGKILL)
        # The socket of a killed window grants nothing and does not block the next one.
        self.assertTrue((self.state / "approve/socket").exists())
        client = self.client()
        self.assertEqual(self.ask(client)["status"], "review_only")
        self.window().expect("Waiting for requests")

    def test_needs_a_terminal(self):
        done = subprocess.run([BINARY, "approve"], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("your own terminal", done.stderr)
        self.assertFalse(self.state.exists())


# Only the setup of the base class applies here.
for name in dir(Base):
    if name.startswith("test_"):
        setattr(Approve, name, None)
del Base

if __name__ == "__main__":
    import unittest
    unittest.main()
