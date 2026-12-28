"""Session-scoped capacity sampling. Only the most recent observation is retained."""
import math
import threading
import time


def _monitor_origin(tick_ms):
    # macOS Python 3.9 subtracts a process-local origin from Mach time.
    # Bracket a single tick read and credit only the guaranteed overlap.
    from process_usage import _ticks
    before = time.monotonic() * 1000
    absolute = _ticks() * tick_ms
    return before - absolute, time.monotonic() * 1000 - absolute


class _Occupancy:
    """Keep integrated core-ms and deduplication keys, never process samples."""
    LIMIT = 1024

    def __init__(self, started):
        self.start = started * 1000
        self.end = math.inf
        self.credit = 0.0
        self.seen = set()

    def account(self, samples, tick_ms, low, high):
        boundary = self.end
        # A process_usage series is ordered, with one row per full interval.
        for row in reversed(samples):
            ticks = row["mach_ticks"]
            end = ticks * tick_ms + low
            if end <= self.start or len(self.seen) >= self.LIMIT:
                break
            duration, cpu = row["interval_ms"], row["cpu_pct"]
            if not (math.isfinite(duration) and duration > 0 and math.isfinite(cpu) and cpu >= 0):
                continue
            begin = ticks * tick_ms + high - duration
            overlap = min(boundary, end) - max(begin, self.start)
            boundary = min(boundary, begin)
            if overlap > 0 and ticks not in self.seen:
                self.credit += overlap * min(2, cpu / 100)
                self.seen.add(ticks)


class Monitor:
    INTERVAL = 0.2
    MAX_AGE_MS = 500

    def __init__(self, sample):
        self._sample = sample
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="fleet-capacity")
        self._latest = None
        self._active = None
        self._failure = None
        self.count = 0

    def __enter__(self):
        self._thread.start()
        return self

    def _run(self):
        try:
            while not self._stop.is_set():
                with self._lock:
                    started = time.monotonic()
                    self._active = _Occupancy(started)
                state = self._sample()
                with self._lock:
                    self._active.end = time.monotonic() * 1000
                    self._latest = (started, state, self._active)
                    self._active = None
                    self.count += 1
                self._stop.wait(max(0, self.INTERVAL - (time.monotonic() - started)))
        except Exception as error:
            with self._lock:
                self._latest = None
                self._active = None
                self._failure = error

    def account(self, samples, tick_ms):
        """Credit CPU consumed by a completed command during overlapping observations."""
        if not samples or not math.isfinite(tick_ms) or tick_ms <= 0:
            return
        low, high = _monitor_origin(tick_ms)
        with self._lock:
            if self._latest is not None:
                self._latest[2].account(samples, tick_ms, low, high)
            if self._active is not None:
                self._active.account(samples, tick_ms, low, high)

    def read(self):
        """Age includes the measurement window. Never block waiting for a sample."""
        with self._lock:
            if self._failure is not None:
                raise ValueError("Host monitoring failed") from self._failure
            if self._latest is None or self._stop.is_set():
                return None
            started, state, window = self._latest
            age = (time.monotonic() - started) * 1000
            if not 0 <= age <= self.MAX_AGE_MS:
                return None
            result = dict(state)
            if window.credit and window.end > window.start:
                result["idle_cores"] = min(state["logical_cores"],
                                           state["idle_cores"] + window.credit / (window.end - window.start))
            return result, age

    def __exit__(self, kind, value, traceback):
        self._stop.set()
        self._thread.join()
        self._latest = None
        if kind is None and self._failure is not None:
            raise ValueError("Host monitoring failed") from self._failure
