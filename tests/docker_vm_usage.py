"""Sample the shared Docker Desktop VM host process on macOS, excluding children."""
import math
import re
import subprocess
from threading import Event, Thread

from process_usage import _read, _sample, _ticks


_DOCKER_DISK = re.compile(rb"n/(?:.*/)?com\.docker\.docker/Data/vms/[0-9]+/data/Docker\.raw")


def _vm_pids():
    listing = subprocess.check_output(["/bin/ps", "-Aww", "-o", "pid=", "-o", "comm="],
                                      stderr=subprocess.DEVNULL, timeout=5)
    matches = []
    for line in listing.splitlines():
        fields = line.split(None, 1)
        if (len(fields) != 2 or not fields[0].isdigit()
                or fields[1].rsplit(b"/", 1)[-1] != b"com.apple.Virtualization.VirtualMachine"):
            continue
        # Multiple apps can use the Apple VM executable. Require Docker's open disk.
        pid = int(fields[0])
        files = subprocess.check_output(["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-Fn"],
                                        stderr=subprocess.DEVNULL, timeout=5)
        if any(_DOCKER_DISK.fullmatch(field) for field in files.splitlines()):
            matches.append(pid)
    return matches


class VMUsage:
    """One measurement window. CPU includes all VM workloads, at 100% per core."""

    def __init__(self, interval=0.01):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("Expected a positive sampling interval")
        self.samples = []
        self.missed_samples = 0
        self.unavailable = None
        self._interval = interval
        self._stop = Event()
        self._thread = None
        self._start = None

    def __enter__(self):
        try:
            matches = _vm_pids()
        except (OSError, subprocess.SubprocessError):
            self.unavailable = "listing_failed"
            return self
        if len(matches) != 1:
            self.unavailable = "ambiguous" if matches else "not_found"
            return self
        self._pid = matches[0]
        self._capture()
        if self.unavailable is None:
            self._thread = Thread(target=self._monitor, daemon=True)
            self._thread.start()
        return self

    def _capture(self):
        try:
            state = _read(self._pid)
        except PermissionError:
            self.unavailable = "permission_denied"
        except ProcessLookupError:
            self.unavailable = "ended"
        except OSError:
            self.unavailable = "read_failed"
        else:
            ticks = _ticks()
            cpu = state.user + state.system
            if state.exit or (self._start is not None and state.start != self._start):
                self.unavailable = "ended"
            elif self._start is None:
                self._start, self._first = state.start, ticks
            elif ticks <= self._previous or cpu < self._cpu:
                # Retain the last complete baseline across a bad reading.
                self.missed_samples += 1
                return
            else:
                self.samples.append(_sample({self._pid: state}, self._first, self._previous, ticks,
                                            cpu - self._cpu))
            self._previous, self._cpu = ticks, cpu
        if self.unavailable:
            self.missed_samples += 1

    def _monitor(self):
        while not self.unavailable and not self._stop.wait(self._interval):
            self._capture()

    def __exit__(self, *_):
        if self._thread:
            self._stop.set()
            self._thread.join()
        if not self.samples and not self.unavailable:
            self.unavailable = "no_samples"
