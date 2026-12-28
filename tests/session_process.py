"""Measure request windows in one disposable process on macOS."""
import json
import math
import os
import select
import subprocess
import time

from process_usage import _sample, _stop, _ticks, _tree


_CART = b'NB_FAIL ["test/cart.test.mjs","cart total > returns zero for an empty cart",'
_PREVIEWS = {
    _CART + b'"expected +0 to be 1 // Object.is equality"]': "failed",
    _CART + b'"expected 1 to be +0 // Object.is equality"]': "dependency-failed",
}


def _cpu(states):
    return sum(s.user + s.system + s.child_user + s.child_system for s in states.values())


class Session:
    """Launch on the first request. Exclude work between requests from each sample."""

    def __init__(self, argv, cwd, env, *, interval=0.01, timeout=60, preview=False):
        if not all(math.isfinite(x) and x > 0 for x in (interval, timeout)):
            raise ValueError("Expected a positive interval and timeout")
        self.argv, self.cwd, self.env = argv, cwd, env
        self.interval, self.timeout = interval, timeout
        self.process = None
        self.known = {}
        self.pending = b""
        self.preview = preview
        self.preview_pending = b""
        self.last_id = None
        self.teardown = None

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        if self.process is None:
            return
        with self.process.stdin, self.process.stdout:
            try:
                if kind is None:
                    self.teardown = self._measure()
            finally:
                if self.preview:
                    self.process.stderr.close()
                if self.teardown is None:
                    _stop(self.process, self.known)

    def request(self, payload):
        ident = payload["id"]
        if type(ident) is not int or ident < 1 or (self.last_id is not None and ident != self.last_id + 1):
            raise ValueError("Out-of-order session request")
        data = json.dumps(payload).encode() + b"\n"
        if len(data) > select.PIPE_BUF:
            raise ValueError("Oversized session request")
        self.last_id = ident
        return self._measure(data=data)

    def idle(self, seconds):
        if self.process is None or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Expected an active session and positive idle duration")
        return self._measure(idle=seconds)

    def _read(self, expected):
        chunk = os.read(self.process.stdout.fileno(), 65536)
        if not chunk:
            if expected is not None or self.pending.startswith(b"NB_RESULT "):
                raise ValueError("Missing complete session reply")
            return False
        *lines, self.pending = (self.pending + chunk).split(b"\n")
        if len(self.pending) > 1024 * 1024:
            raise ValueError("Oversized session output line")
        reply = None
        for line in lines:
            if not line.startswith(b"NB_RESULT "):
                continue
            try:
                result = json.loads(line[len(b"NB_RESULT "):])
            except ValueError:
                raise ValueError("Invalid session reply") from None
            if (not isinstance(result, dict) or type(result.get("id")) is not int
                    or result["id"] != expected or reply is not None):
                raise ValueError("Unexpected session reply")
            reply = result
        return reply

    def _drain_previews(self, row, started, deadline):
        stream = self.process.stderr
        while not stream.closed and select.select([stream], [], [], 0)[0]:
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                stream.close()
                break
            now = time.monotonic()
            if now > deadline:
                raise subprocess.TimeoutExpired("Session", self.timeout)
            self._preview_chunk(row, chunk, (now - started) * 1000)

    def _preview_chunk(self, row, chunk, elapsed_ms):
        *lines, tail = (self.preview_pending + chunk).split(b"\n")
        for line in lines:
            if not line.startswith(b"NB_FAIL"):
                continue
            if line not in _PREVIEWS or row is None or "preview_ms" in row:
                raise ValueError("Unexpected Vitest failure preview")
            row.update(preview_ms=elapsed_ms, preview_kind=_PREVIEWS[line])
        # Retain only a possible prefix of one of the two expected messages.
        if any(line.startswith(tail) for line in _PREVIEWS):
            self.preview_pending = tail
        elif tail.startswith(b"NB_FAIL"):
            raise ValueError("Invalid Vitest failure preview")
        else:
            self.preview_pending = b""

    def _measure(self, *, data=None, idle=None, observe=None):
        samples, missed = [], 0
        started, previous_ticks = time.monotonic(), _ticks()
        start_ticks = previous_ticks
        deadline = started + (idle if idle is not None else self.timeout)
        row = {}
        if self.process is None:
            self.process = subprocess.Popen(self.argv, cwd=self.cwd, env=self.env, start_new_session=True,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE if self.preview else subprocess.DEVNULL, bufsize=0)
            previous_cpu = 0
        else:
            if self.preview:
                self._drain_previews(None, started, deadline)
                if self.preview_pending:
                    raise ValueError("Unexpected preview between requests")
            states = _tree(self.process.pid)
            previous_cpu = _cpu(states) if states else None

        process = self.process
        if data is not None:
            if process.stdin.write(data) != len(data):
                raise ValueError("Incomplete session request")
        elif idle is None:
            process.stdin.close()

        target = started + self.interval
        reply = None
        while True:
            delay = min(target, deadline) - time.monotonic()
            streams = [process.stdout]
            if self.preview and not process.stderr.closed:
                streams.append(process.stderr)
            ready, _, _ = select.select(streams, [], [], max(0, delay))
            now = time.monotonic()
            if now >= deadline:
                if idle is not None:
                    break
                raise subprocess.TimeoutExpired("Session", self.timeout)
            if self.preview and process.stderr in ready:
                self._drain_previews(row if data is not None else None, started, deadline)
            if process.stdout in ready:
                reply = self._read(self.last_id if data is not None else None)
                if reply is False:
                    if idle is not None:
                        raise ValueError("Session exited while idle")
                    try:
                        code = process.wait(timeout=deadline - now)
                    except subprocess.TimeoutExpired:
                        raise subprocess.TimeoutExpired("Session", self.timeout) from None
                    if code != 0:
                        raise ValueError("Unsuccessful session")
                    break
                if reply is not None:
                    break
            if now < target:
                continue
            target += self.interval
            states = _tree(process.pid)
            ticks = _ticks()
            if target < time.monotonic():
                target = time.monotonic() + self.interval
            if not states or states[process.pid].exit:
                missed += 1
                continue
            self.known = states
            cpu = _cpu(states)
            if previous_cpu is not None and cpu < previous_cpu:
                missed += 1
                continue
            if previous_cpu is None:
                missed += 1
            else:
                samples.append(_sample(states, start_ticks, previous_ticks, ticks, cpu - previous_cpu))
                if observe is not None:
                    observe(states)
            previous_ticks, previous_cpu = ticks, cpu

        if self.preview:
            # A complete result and its preceding preview can become readable together.
            self._drain_previews(row if data is not None else None, started, deadline)
            if self.preview_pending:
                raise ValueError("Incomplete session preview")
        row.update(wall_ms=(time.monotonic() - started) * 1000, samples=samples, missed_samples=missed)
        if data is not None:
            row["reply"] = reply
        return row
