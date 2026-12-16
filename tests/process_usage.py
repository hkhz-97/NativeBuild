"""Sample a foreground command tree on macOS, with 100% CPU per logical core.

CPU includes work by children that their parents have waited for. RSS is a
snapshot of live processes, so shared pages may be counted more than once.
Short-lived allocations between samples and detached orphans may be missed.
"""
import ctypes as C
import os
import select
import signal
import statistics
import subprocess
import tempfile
import time
from contextlib import closing, suppress


# Darwin sys/resource.h, rusage_info_v1. CPU counters use Mach absolute ticks.
class _Usage(C.Structure):
    _fields_ = [
        ("uuid", C.c_ubyte * 16),
        ("user", C.c_uint64), ("system", C.c_uint64),
        ("wakeups_pageins_wired", C.c_uint64 * 4),
        ("rss", C.c_uint64), ("footprint", C.c_uint64),
        ("start", C.c_uint64), ("exit", C.c_uint64),
        ("child_user", C.c_uint64), ("child_system", C.c_uint64),
        ("child_wakeups_pageins_elapsed", C.c_uint64 * 4),
    ]


_proc = C.CDLL("/usr/lib/libproc.dylib", use_errno=True)
_proc.proc_pid_rusage.argtypes = [C.c_int, C.c_int, C.POINTER(_Usage)]
_proc.proc_listchildpids.argtypes = [C.c_int, C.c_void_p, C.c_int]
_ticks = C.CDLL(None).mach_absolute_time
_ticks.restype = C.c_uint64


def _read(pid):
    info = _Usage()
    if _proc.proc_pid_rusage(pid, 1, C.byref(info)):
        raise OSError(C.get_errno(), "Cannot read process usage")
    return info


def _children(pid):
    size = 16
    while True:
        ids = (C.c_int * size)()
        count = _proc.proc_listchildpids(pid, ids, C.sizeof(ids))
        if count < 0:
            raise OSError(C.get_errno(), "Cannot list child processes")
        if count < size:
            return ids[:count]
        size *= 2


def _tree(root):
    # Reaping moves a child's cumulative CPU into its parent. Retry if that
    # transfer occurred during enumeration, so the child isn't counted twice.
    for _ in range(3):
        states = {}
        pending = [root]
        try:
            while pending:
                pid = pending.pop()
                info = states[pid] = _read(pid)
                if not info.exit:
                    pending.extend(_children(pid))
            for pid, info in states.items():
                if not info.exit:
                    after = _read(pid)
                    if (info.start, info.child_user, info.child_system) != (
                            after.start, after.child_user, after.child_system):
                        break
            else:
                return states
        except ProcessLookupError:
            continue
    return {}


def _stop(process, known):
    with suppress(OSError):
        known.update(_tree(process.pid))
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    # NativeBuild places some descendants in a separate process group.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        for pid, info in known.items():
            if pid != process.pid:
                with suppress(ProcessLookupError):
                    if _read(pid).start == info.start:
                        os.kill(pid, sig)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            process.kill()
    process.wait()


def measure(argv, cwd, env, *, timeout=180, interval=0.1, include_ticks=False):
    """Run a command in its own session. Include only full, live sampling intervals."""
    if timeout <= 0 or interval <= 0:
        raise ValueError("timeout and interval must be positive")
    samples, known = [], {}
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr, closing(select.kqueue()) as queue:
        started, previous_ticks, previous_cpu = time.monotonic(), _ticks(), 0
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stdout, stderr=stderr,
                                   start_new_session=True)
        try:
            event = select.kevent(process.pid, filter=select.KQ_FILTER_PROC,
                                  flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                  fflags=select.KQ_NOTE_EXIT)
            with suppress(ProcessLookupError):
                queue.control([event], 0)
            deadline = started + timeout
            target = started + interval
            while process.poll() is None:
                delay = min(deadline, target) - time.monotonic()
                if delay > 0 and queue.control(None, 1, delay):
                    break
                if time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(argv, timeout)
                if time.monotonic() < target:
                    continue
                ticks = _ticks()
                states = _tree(process.pid)
                if process.poll() is not None:
                    break
                target += interval
                if target < time.monotonic():
                    target = time.monotonic() + interval
                if not states or states[process.pid].exit:
                    continue
                known = states
                live = [s for s in states.values() if not s.exit]
                cpu = sum(s.user + s.system + s.child_user + s.child_system for s in states.values())
                if cpu >= previous_cpu:
                    samples.append(dict(elapsed_ms=(time.monotonic() - started) * 1000,
                                        cpu_pct=100 * (cpu - previous_cpu) / (ticks - previous_ticks),
                                        rss_bytes=sum(s.rss for s in live), processes=len(live)))
                    if include_ticks:
                        samples[-1]["mach_ticks"] = ticks
                previous_ticks, previous_cpu = ticks, cpu
            code = process.wait()
            wall_ms = (time.monotonic() - started) * 1000
        except BaseException:
            _stop(process, known)
            raise
        stdout.seek(0)
        stderr.seek(0)
        return dict(returncode=code, stdout=stdout.read().decode(errors="replace"),
                    stderr=stderr.read().decode(errors="replace"), wall_ms=wall_ms, samples=samples)


def usage(samples):
    """Summarize live samples. A sub-interval command has no measured extrema."""
    report = {}
    for key in ("cpu_pct", "rss_bytes"):
        values = [sample[key] for sample in samples]
        report[key] = dict(low=min(values, default=None), peak=max(values, default=None),
                           median=statistics.median(values) if values else None)
    return report
